# xo cowork dispatcher - executes .cmd job files dropped in ~/.xo/cowork/inbox by Cowork sessions.
#
# A tray app, not a console loop: the operator should be able to SEE what is
# running on their machine. The Scheduled Task launches it through
# `conhost --headless`, so there is no console window; the notification-area
# icon is the only thing on screen. Right-click it for the outbox, the last
# output, Pause/Resume and Quit.
#
# Machine-neutral on purpose: it resolves its own base from the environment
# rather than from anything the installer rewrites. XO_HOME wins when set
# (every xo command honours it); otherwise the default ~/.xo.
#
# Event-driven, for the battery. A FileSystemWatcher on inbox/ wakes the
# dispatcher the moment a job file lands; a 10 s timer is only the heartbeat
# and a backstop scan in case a change notification is ever lost. Idle, it
# does one small file write every 10 s and nothing else. While a job runs the
# timer ticks every second to notice the job's exit and keep the heartbeat
# fresh. There is no idle exit: the icon should not vanish on its own.
#
# Files it reads and writes under <xo home>/cowork/:
#   inbox/*.cmd      jobs in, run oldest-first by name
#   running/         a job is moved here (claimed) BEFORE it executes, with
#                    <name>.pid (its cmd.exe's pid and creation time);
#                    strays are retired by Invoke-OrphanSweep
#   outbox/          <name>.cmd, <name>.out.txt, <name>.err.txt, and LAST
#                    <name>.exit.txt -- exit.txt is the "done" signal, so
#                    everything else is already in place when it appears,
#                    and it appears whole (written as .exit.tmp, renamed)
#   heartbeat.txt    "<time> pid=<pid> start=<filetime>", rewritten every
#                    ~10 s (~1 s during a job); removed on exit
#   stop.txt         any content: exit after the current job, if any
#   paused.txt       present = paused: jobs stay queued in inbox/. It is a
#                    file so the pause survives a restart, and so a Cowork
#                    session can see why nothing is being picked up.
#   dispatcher.log   errors only
#
# Two streams, two files. The job is started with Start-Process so its OWN
# exit code can be recorded (not PowerShell's), and Start-Process cannot
# redirect stdout and stderr to the same file. So each job writes
# <name>.out.txt (stdout) and <name>.err.txt (stderr); if stderr is not
# empty it is ALSO appended to out.txt under a marker line, so out.txt stays
# the one file worth reading. The appended tail is not interleaved with
# stdout - it is the whole stderr, after the whole stdout.
#
# Single instance: a Global mutex, held for the life of the run. The
# heartbeat file is liveness for the skill's preflight, NOT the guard; two
# dispatchers are kept apart by the mutex alone. Jobs are additionally
# claimed by moving them into cowork/running/ BEFORE they execute, so a
# second process that somehow got past the mutex still cannot see a claimed
# job in inbox.
#
# ASCII only: Windows PowerShell 5.1 reads a BOM-less script as ANSI.

$xoHome  = if ($env:XO_HOME) { $env:XO_HOME } else { Join-Path $env:USERPROFILE '.xo' }
$base    = Join-Path $xoHome 'cowork'
$inbox   = Join-Path $base 'inbox'
$outbox  = Join-Path $base 'outbox'
$running = Join-Path $base 'running'
$hb      = Join-Path $base 'heartbeat.txt'
$stop    = Join-Path $base 'stop.txt'
$pauseFile = Join-Path $base 'paused.txt'
$logFile = Join-Path $base 'dispatcher.log'
New-Item -ItemType Directory -Force -Path $inbox, $outbox, $running | Out-Null

# cmd.exe by absolute path: a bare name lets CreateProcess search the
# current directory first, which is a job's own working directory.
$cmdExe = Join-Path ([System.Environment]::GetFolderPath('System')) 'cmd.exe'
if (-not (Test-Path $cmdExe)) { $cmdExe = Join-Path $env:SystemRoot 'System32\cmd.exe' }

$IdleTickMs = 10000
$BusyTickMs = 1000

# How long a stop request waits for an exit code that is not on disk yet.
# (The XO_DISPATCHER_* overrides exist so the suite can exercise these
# paths in seconds rather than minutes; nothing sets them in normal use.)
$StopGraceSeconds = if ($env:XO_DISPATCHER_STOP_GRACE) { [int]$env:XO_DISPATCHER_STOP_GRACE } else { 60 }
# How long a job that has been claimed but whose process identity is not
# recorded yet counts as alive. It covers the moment between Start-Process
# and the .pid write; a dispatcher that died in there leaves the job to be
# retired once the grace has passed.
$StartingGraceSeconds = if ($env:XO_DISPATCHER_STARTING_GRACE) { [int]$env:XO_DISPATCHER_STARTING_GRACE } else { 60 }
# Stderr is copied onto out.txt in bounded pieces, so a huge one cannot
# hold the tray (and every other callback) for the length of the copy.
$StderrChunkBytes = if ($env:XO_DISPATCHER_STDERR_CHUNK) { [int]$env:XO_DISPATCHER_STDERR_CHUNK } else { 4MB }

# Real single-instance primitive. Global\ so a scheduled-task start in
# another session collides with an interactive one; if the Global namespace
# is denied, fall back to a session-local mutex rather than running blind.
# The name carries a digest of THIS base, so one dispatcher per xo home:
# a different XO_HOME is a different queue and may run alongside.
$md5    = [System.Security.Cryptography.MD5]::Create()
$digest = ($md5.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($base.ToLowerInvariant())) |
           ForEach-Object { $_.ToString('x2') }) -join ''
$md5.Dispose()
$mutexName = 'xo-cowork-dispatcher-' + $digest
$mutex = $null
$held  = $false
try {
  $mutex = New-Object System.Threading.Mutex($false, ('Global\' + $mutexName))
} catch {
  $mutex = New-Object System.Threading.Mutex($false, ('Local\' + $mutexName))
}
try {
  $held = $mutex.WaitOne(0)
} catch [System.Threading.AbandonedMutexException] {
  # Previous holder died without releasing. We now own it.
  $held = $true
}
if (-not $held) { exit 0 }

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

function Write-Log([string]$message) {
  try {
    if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 1MB)) {
      Remove-Item -Path $logFile -Force -ErrorAction SilentlyContinue
    }
    Add-Content -Path $logFile -Value ((Get-Date -Format o) + ' ' + $message)
  } catch { }
}

# An exception escaping a WinForms callback would otherwise put up a modal
# error dialog nobody is there to click. Log it and keep going.
try {
  [System.Windows.Forms.Application]::SetUnhandledExceptionMode(
    [System.Windows.Forms.UnhandledExceptionMode]::CatchException)
} catch { }
[System.Windows.Forms.Application]::add_ThreadException({
  param($sender, $e)
  Write-Log ('unhandled: ' + $e.Exception.Message)
})

# "<ISO time> pid=<pid> start=<creation FILETIME>": the time for a glance,
# the process identity for `xo cowork setup`, which must tell a live
# dispatcher from a heartbeat file a killed one left behind.
$heartbeatTail = ' pid={0} start={1}' -f $PID, (Get-Process -Id $PID).StartTime.ToFileTimeUtc()
function Write-Heartbeat { ((Get-Date -Format o) + $heartbeatTail) | Set-Content -Path $hb -ErrorAction SilentlyContinue }

# --- state -------------------------------------------------------------------

$script:job      = $null      # @{ Name; Proc; Claimed; Out; Err } while one runs
$script:paused   = Test-Path $pauseFile
$script:stopping = $false
$script:exited   = $false
$script:lastJob  = ''
$script:lastCode = ''
$script:stopSince = $null

# --- tray --------------------------------------------------------------------

function New-DotIcon([int]$r, [int]$g, [int]$b) {
  $bmp = New-Object System.Drawing.Bitmap 32, 32
  $gfx = [System.Drawing.Graphics]::FromImage($bmp)
  $gfx.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
  $gfx.Clear([System.Drawing.Color]::Transparent)
  $brush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, $r, $g, $b))
  $pen = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(200, 255, 255, 255)), 2
  $gfx.FillEllipse($brush, 3, 3, 26, 26)
  $gfx.DrawEllipse($pen, 3, 3, 26, 26)
  $brush.Dispose(); $pen.Dispose(); $gfx.Dispose()
  [System.Drawing.Icon]::FromHandle($bmp.GetHicon())
}

$iconIdle   = New-DotIcon 46 158 91     # green: waiting for work
$iconBusy   = New-DotIcon 47 111 214    # blue: running a job
$iconPaused = New-DotIcon 216 154 30    # amber: paused, jobs stay queued

$tray = New-Object System.Windows.Forms.NotifyIcon
$menu = New-Object System.Windows.Forms.ContextMenuStrip
$itemStatus = $menu.Items.Add('xo dispatcher')
$itemStatus.Enabled = $false
[void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
$itemOutbox = $menu.Items.Add('Open outbox')
$itemLast   = $menu.Items.Add('Open last output')
$itemPause  = $menu.Items.Add('Pause')
[void]$menu.Items.Add((New-Object System.Windows.Forms.ToolStripSeparator))
$itemQuit   = $menu.Items.Add('Quit')
$tray.ContextMenuStrip = $menu

function Update-Tray {
  if ($script:job) {
    $tray.Icon = $iconBusy
    $status = 'running ' + $script:job.Name
  } elseif ($script:paused) {
    $tray.Icon = $iconPaused
    $status = 'paused - jobs stay queued'
  } else {
    $tray.Icon = $iconIdle
    $status = 'idle'
    if ($script:lastJob) { $status += ', last ' + $script:lastJob + ' (exit ' + $script:lastCode + ')' }
  }
  if ($script:stopping) { $status = 'stopping after ' + $status }
  $itemStatus.Text = 'xo dispatcher: ' + $status
  $itemPause.Text = if ($script:paused) { 'Resume' } else { 'Pause' }
  # NotifyIcon.Text throws past 63 characters.
  $tip = 'xo dispatcher: ' + $status
  if ($tip.Length -gt 63) { $tip = $tip.Substring(0, 60) + '...' }
  $tray.Text = $tip
}

$itemOutbox.add_Click({ try { Invoke-Item -LiteralPath $outbox } catch { Write-Log ('open outbox: ' + $_.Exception.Message) } })
$tray.add_DoubleClick({ try { Invoke-Item -LiteralPath $outbox } catch { } })
$itemLast.add_Click({
  try {
    $last = Get-ChildItem -Path $outbox -Filter *.out.txt -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($last) { Invoke-Item -LiteralPath $last.FullName }
  } catch { Write-Log ('open last output: ' + $_.Exception.Message) }
})
$itemPause.add_Click({
  try {
    if (Test-Path $pauseFile) { Remove-Item -Path $pauseFile -Force }
    else { 'paused from the tray ' + (Get-Date -Format o) | Set-Content -Path $pauseFile }
  } catch { Write-Log ('pause: ' + $_.Exception.Message) }
  Invoke-Tick
})
# Quit is stop.txt, so it waits for a running job exactly as a Cowork
# session's stop does. The Scheduled Task starts it again at the next logon
# or 15-minute check; Pause is the way to leave it doing nothing.
$itemQuit.add_Click({
  try { 'quit from the tray' | Set-Content -Path $stop } catch { Write-Log ('quit: ' + $_.Exception.Message) }
  Invoke-Tick
})

# --- jobs --------------------------------------------------------------------

# --- completion: a small transaction, retried until it lands -------------
#
# A finished job is published in four steps, each idempotent, in an order
# that never shows a reader "done" before it is true:
#   1. record the exit code in <name>.exit.tmp      (durable before anything moves)
#   2. append stderr to out.txt, once               (streamed, never loaded whole)
#   3. move the job file running/ -> outbox/
#   4. rename <name>.exit.tmp -> <name>.exit.txt    (atomic; the "done" signal)
# with running/<name>.pid deleted just before step 4. A step that fails
# leaves the job in $script:finishing and the next tick resumes from the
# first step not yet done. After a dispatcher death the files themselves
# say where it got to: a job still in running/ is picked up by
# Invoke-OrphanSweep (which keeps a recorded exit.tmp rather than
# overwriting it with 127), and an exit.tmp
# whose job already reached outbox/ is finished by Restore-Publications.

$script:finishing = @{}   # name -> @{ Name; Claimed; Out; Err; Code; Note; OutBase; Written; Offset }

function Add-Completion([string]$name, [string]$claimed, [string]$out, [string]$err, $code, [string]$note) {
  $script:finishing[$name] = @{
    Name = $name; Claimed = $claimed; Out = $out; Err = $err
    Code = "$code"; Note = $note; OutBase = $null; Written = 0; Offset = 0
  }
  Complete-Pending
}

# Returns $true once every step has landed.
function Invoke-CompletionSteps($c) {
  $name   = $c.Name
  $tmp    = Join-Path $outbox ($name + '.exit.tmp')
  $final  = Join-Path $outbox ($name + '.exit.txt')
  $target = Join-Path $outbox ($name + '.cmd')
  try {
    if (-not (Test-Path -LiteralPath $final -PathType Leaf) -and
        -not (Test-Path -LiteralPath $tmp -PathType Leaf)) {
      [System.IO.File]::WriteAllText($tmp, $c.Code + "`r`n")
    }
    if (-not (Update-Stderr $c)) { return $false }
    if (Test-Path -LiteralPath $c.Claimed) {
      Move-Item -LiteralPath $c.Claimed -Destination $target -Force -ErrorAction Stop
    }
    # Housekeeping before the "done" signal, so exit.txt stays the last
    # thing to change: a reader that sees it sees a finished job.
    Remove-Item -LiteralPath (Join-Path $running ($name + '.pid')) -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $outbox ($name + '.stderr.done')) -Force -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $tmp -PathType Leaf) {
      Move-Item -LiteralPath $tmp -Destination $final -Force -ErrorAction Stop
    }
    $script:lastJob  = $name
    $script:lastCode = $c.Code
    return $true
  } catch {
    Write-Log ('completing ' + $name + ' (will retry): ' + $_.Exception.Message)
    return $false
  }
}

function Complete-Pending {
  foreach ($name in @($script:finishing.Keys)) {
    if (Invoke-CompletionSteps $script:finishing[$name]) { $script:finishing.Remove($name) }
  }
  # Work still to do (a retry, or the next chunk of a large stderr): come
  # back in a second rather than at the idle backstop.
  if ($script:finishing.Count -gt 0 -and $timer) { $timer.Interval = $BusyTickMs }
}

# stderr (and the orphan note, if any) onto the end of out.txt as bytes: no
# re-encoding, and never the whole file at once. Returns $true when the
# append is complete.
#
# Exactly once, across retries AND across a dispatcher death: the finished
# append is marked by <name>.stderr.done in outbox (deleted with the rest of
# the job's housekeeping at the end), and a retry first truncates out.txt
# back to what this append had durably added, so a copy cut off midway
# cannot leave the same bytes twice.
function Update-Stderr($c) {
  $marker = Join-Path $outbox ($c.Name + '.stderr.done')
  if (Test-Path -LiteralPath $marker) { return $true }
  $errLength = 0
  if (Test-Path -LiteralPath $c.Err) { $errLength = (Get-Item -LiteralPath $c.Err).Length }
  if ($errLength -eq 0 -and -not $c.Note) {
    [System.IO.File]::WriteAllText($marker, '')
    return $true
  }
  if ($null -eq $c.OutBase) {
    $c.OutBase = 0
    if (Test-Path -LiteralPath $c.Out) { $c.OutBase = (Get-Item -LiteralPath $c.Out).Length }
    $c.Written = 0
    $c.Offset  = 0
  }
  $dst = [System.IO.File]::Open($c.Out, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
  try {
    # Drop anything a failed attempt left behind, then continue from there.
    $dst.SetLength($c.OutBase + $c.Written)
    $dst.Seek(0, [System.IO.SeekOrigin]::End) | Out-Null
    if ($c.Written -eq 0) {
      $head = ''
      if ($c.Note) { $head += $c.Note + "`r`n" }
      if ($errLength -gt 0) { $head += "--- stderr ---`r`n" }
      $bytes = [System.Text.Encoding]::ASCII.GetBytes($head)
      $dst.Write($bytes, 0, $bytes.Length)
      $dst.Flush()
      $c.Written = $bytes.Length
    }
    if ($errLength -gt 0) {
      $src = [System.IO.File]::OpenRead($c.Err)
      try {
        $src.Seek($c.Offset, [System.IO.SeekOrigin]::Begin) | Out-Null
        $buffer = New-Object byte[] 65536
        $budget = $StderrChunkBytes
        while ($budget -gt 0) {
          $want = [Math]::Min($buffer.Length, $budget)
          $read = $src.Read($buffer, 0, $want)
          if ($read -le 0) { break }
          $dst.Write($buffer, 0, $read)
          $dst.Flush()
          $c.Offset  += $read
          $c.Written += $read
          $budget    -= $read
        }
      } finally { $src.Dispose() }
    }
  } finally { $dst.Dispose() }
  if ($c.Offset -lt $errLength) { return $false }   # more next tick
  [System.IO.File]::WriteAllText($marker, '')
  return $true
}

# After a death between step 3 and step 4: the job file is in outbox/ and
# its exit code is in exit.tmp. Nothing is in running/, so the sweep never
# sees it; finish the rename here, once, at startup.
function Restore-Publications {
  Get-ChildItem -Path $outbox -Filter *.exit.tmp -ErrorAction SilentlyContinue | ForEach-Object {
    $name = $_.Name.Substring(0, $_.Name.Length - '.exit.tmp'.Length)
    if (Test-Path -LiteralPath (Join-Path $running ($name + '.cmd'))) { return }   # the sweep's
    if (-not (Test-Path -LiteralPath (Join-Path $outbox ($name + '.cmd')))) { return }
    try {
      Move-Item -LiteralPath $_.FullName -Destination (Join-Path $outbox ($name + '.exit.txt')) -Force -ErrorAction Stop
    } catch { Write-Log ('restoring ' + $name + ': ' + $_.Exception.Message) }
  }
}

# --- strays in running/ ----------------------------------------------------
#
# Anything in running/ that is neither the job this dispatcher is running
# nor one it is finishing is wreckage: a dispatcher that died (or was
# killed) mid-job. It is retired to outbox -- never re-run, it may have had
# effects -- but NOT while its cmd.exe still runs: a killed dispatcher does
# not take its job's cmd.exe with it. Each job's process identity (pid plus
# creation time, which a recycled pid cannot match) is written to
# running/<name>.pid when it starts, so the check is exact and costs one
# process lookup per stray -- no command-line matching, no WMI query. The
# file is written as "starting" before the process exists and rewritten
# with the identity after, so the gap is covered too ($StartingGraceSeconds).
# A stray with no .pid file at all (a death between the claim and the
# marker) is dead.

function Test-JobAlive([string]$name) {
  $pidFile = Join-Path $running ($name + '.pid')
  if (-not (Test-Path -LiteralPath $pidFile)) { return $false }
  try {
    $text = ([System.IO.File]::ReadAllText($pidFile)).Trim()
    if ($text -eq 'starting') {
      # The identity was not recorded yet. Alive until the grace expires:
      # a job that really did start must not be retired under it.
      return ((Get-Date) - (Get-Item -LiteralPath $pidFile).LastWriteTime).TotalSeconds -lt $StartingGraceSeconds
    }
    $parts = $text -split '\s+'
    $proc = Get-Process -Id ([int]$parts[0]) -ErrorAction SilentlyContinue
    if (-not $proc) { return $false }
    return ($proc.StartTime.ToFileTimeUtc() -eq [long]$parts[1])
  } catch {
    # Could not tell. Leaving a job in running/ is recoverable; calling a
    # live one dead is not.
    Write-Log ('checking ' + $name + ': ' + $_.Exception.Message)
    return $true
  }
}

function Invoke-OrphanSweep {
  $strays = @(Get-ChildItem -Path $running -Filter *.cmd -ErrorAction SilentlyContinue |
              Where-Object {
                (-not $script:job -or $_.FullName -ne $script:job.Claimed) -and
                -not $script:finishing.ContainsKey($_.BaseName)
              })
  foreach ($stray in $strays) {
    $name = $stray.BaseName
    if (Test-JobAlive $name) { continue }
    $out = Join-Path $outbox ($name + '.out.txt')
    $err = Join-Path $outbox ($name + '.err.txt')
    # A recorded exit.tmp is the real code; 127 only when there is none.
    $recorded = Test-Path -LiteralPath (Join-Path $outbox ($name + '.exit.tmp')) -PathType Leaf
    $note = if ($recorded) { '' } else { 'xo dispatcher: job was still running when the dispatcher exited; not re-run.' }
    Add-Completion $name $stray.FullName $out $err 127 $note
  }
}

# --- running a job ----------------------------------------------------------

function Start-NextJob {
  while (-not $script:job) {
    $next = Get-ChildItem -Path $inbox -Filter *.cmd -ErrorAction SilentlyContinue |
            Sort-Object Name | Select-Object -First 1
    if (-not $next) { return }

    # Claim first, execute second. The move is the atomic act: whoever
    # lands the rename owns the job, and a loser sees the file gone.
    $name    = $next.BaseName
    $claimed = Join-Path $running ($name + '.cmd')
    try {
      Move-Item -LiteralPath $next.FullName -Destination $claimed -ErrorAction Stop
    } catch {
      # Taken by someone else, or still held open by whoever is writing it.
      # Either way, not now: the file's next change event or the backstop
      # tick comes back for it. Retrying here would spin on a locked file.
      return
    }

    $out = Join-Path $outbox ($name + '.out.txt')
    $err = Join-Path $outbox ($name + '.err.txt')
    $pidPath = Join-Path $running ($name + '.pid')
    try {
      # Written BEFORE the process exists: a dispatcher that dies in the
      # moment between starting cmd.exe and recording its identity would
      # otherwise leave a live job looking like wreckage.
      [System.IO.File]::WriteAllText($pidPath, 'starting')
    } catch { Write-Log ('starting marker for ' + $name + ': ' + $_.Exception.Message) }
    try {
      # The job path is quoted for cmd; Start-Process passes the array
      # through without quoting it for us. Paths with spaces and
      # apostrophes survive this - no /c command string is composed.
      $proc = Start-Process -FilePath $cmdExe `
        -ArgumentList @('/d', '/c', ('"' + $claimed + '"')) `
        -RedirectStandardOutput $out -RedirectStandardError $err `
        -PassThru -NoNewWindow -ErrorAction Stop
      # Touch .Handle so .NET caches it: without -Wait, the Process object
      # loses its handle when the child exits and .ExitCode comes back
      # $null. This one line is what makes the job's exit code recordable.
      $null = $proc.Handle
      $script:job = @{ Name = $name; Proc = $proc; Claimed = $claimed; Out = $out; Err = $err }
      $timer.Interval = $BusyTickMs
      try {
        [System.IO.File]::WriteAllText($pidPath,
          ('{0} {1}' -f $proc.Id, $proc.StartTime.ToFileTimeUtc()))
      } catch { Write-Log ('pid file for ' + $name + ': ' + $_.Exception.Message) }
    } catch {
      Add-Completion $name $claimed $out $err 127 ('xo dispatcher: could not start the job: ' + $_.Exception.Message)
    }
  }
}

function Update-Job {
  $j = $script:job
  if (-not $j.Proc.HasExited) { return }
  $code = 127
  try {
    $j.Proc.WaitForExit()
    $code = $j.Proc.ExitCode
  } catch {
    Write-Log ('exit code of ' + $j.Name + ': ' + $_.Exception.Message)
  }
  $script:job = $null
  $timer.Interval = $IdleTickMs
  Add-Completion $j.Name $j.Claimed $j.Out $j.Err $code ''
}

function Stop-Dispatcher {
  $script:exited = $true
  $timer.Stop()
  $watchInbox.EnableRaisingEvents = $false
  $watchBase.EnableRaisingEvents = $false
  $tray.Visible = $false
  $context.ExitThread()
}

# Every wake-up -- timer, file event, menu click -- runs this one function,
# on the UI thread, so nothing here ever runs concurrently with itself.
# Exit codes that exist only in memory: a finished job whose exit.tmp could
# not be written yet. Stopping there would lose the code and the next
# dispatcher would publish 127 instead.
function Get-UnrecordedCompletions {
  @($script:finishing.Values | Where-Object {
      -not (Test-Path -LiteralPath (Join-Path $outbox ($_.Name + '.exit.tmp')) -PathType Leaf) -and
      -not (Test-Path -LiteralPath (Join-Path $outbox ($_.Name + '.exit.txt')) -PathType Leaf)
    })
}

function Invoke-Tick {
  try {
    if ($script:job) {
      Update-Job
    }
    # Before the stop check: a completion waiting to be retried must get
    # its chance, and its exit code must reach disk, before anyone exits.
    Complete-Pending
    # Recomputed every time, never latched: a stop.txt that is withdrawn
    # while a job runs must not leave the dispatcher refusing work forever.
    $script:stopping = Test-Path $stop
    if (-not $script:stopping) { $script:stopSince = $null }
    if ($script:stopping -and -not $script:job) {
      $unrecorded = Get-UnrecordedCompletions
      if ($unrecorded.Count -eq 0) {
        Remove-Item -Path $stop -Force -ErrorAction SilentlyContinue
        Stop-Dispatcher
        return
      }
      # Hold the stop while those retries run -- but not forever: an outbox
      # that never accepts a write must not pin the dispatcher.
      if ($null -eq $script:stopSince) { $script:stopSince = Get-Date }
      if (((Get-Date) - $script:stopSince).TotalSeconds -ge $StopGraceSeconds) {
        Write-Log ('stopping with ' + $unrecorded.Count + ' exit code(s) unrecorded: ' +
                   (($unrecorded | ForEach-Object { $_.Name }) -join ', '))
        Remove-Item -Path $stop -Force -ErrorAction SilentlyContinue
        Stop-Dispatcher
        return
      }
    }
    $script:paused = Test-Path $pauseFile
    Write-Heartbeat
    Invoke-OrphanSweep
    if (-not $script:job -and -not $script:paused -and -not $script:stopping) {
      Start-NextJob
    }
    Update-Tray
  } catch {
    Write-Log ('tick: ' + $_.Exception.Message)
  }
}

# --- run ---------------------------------------------------------------------

try {
  Write-Heartbeat

  # We hold the mutex, so nothing else is claiming jobs: anything already
  # in running/ is wreckage (see Invoke-OrphanSweep). The first tick below
  # sweeps it too; this runs it before the tray appears. Restore-Publications
  # finishes any publication a death interrupted after the job file had
  # already reached outbox/.
  Restore-Publications
  Invoke-OrphanSweep

  # Change notifications and the timer are delivered through this hidden
  # form's message queue, i.e. on this thread, inside Application.Run.
  $sync = New-Object System.Windows.Forms.Form
  $sync.ShowInTaskbar = $false
  $null = $sync.Handle

  $timer = New-Object System.Windows.Forms.Timer
  $timer.Interval = $IdleTickMs
  $timer.add_Tick({ Invoke-Tick })

  $watchInbox = New-Object System.IO.FileSystemWatcher $inbox, '*.cmd'
  # LastWrite too: a job file that was still open when Created fired could
  # not be claimed then, and its writer closing it is the next chance.
  $watchInbox.NotifyFilter = [System.IO.NotifyFilters]::FileName -bor [System.IO.NotifyFilters]::LastWrite
  $watchInbox.SynchronizingObject = $sync
  $watchInbox.add_Created({ Invoke-Tick })
  $watchInbox.add_Changed({ Invoke-Tick })
  $watchInbox.add_Renamed({ Invoke-Tick })

  # stop.txt and paused.txt appearing or going away take effect at once too.
  $watchBase = New-Object System.IO.FileSystemWatcher $base, '*.txt'
  $watchBase.NotifyFilter = [System.IO.NotifyFilters]::FileName
  $watchBase.SynchronizingObject = $sync
  $watchBase.add_Created({ Invoke-Tick })
  $watchBase.add_Deleted({ Invoke-Tick })
  $watchBase.add_Renamed({ Invoke-Tick })

  $context = New-Object System.Windows.Forms.ApplicationContext
  Update-Tray
  $tray.Visible = $true
  $watchInbox.EnableRaisingEvents = $true
  $watchBase.EnableRaisingEvents = $true
  $timer.Start()
  Invoke-Tick
  if (-not $script:exited) {
    [System.Windows.Forms.Application]::Run($context)
  }
} catch {
  Write-Log ('fatal: ' + $_.Exception.Message)
} finally {
  if ($tray) { $tray.Visible = $false; $tray.Dispose() }
  if ($watchInbox) { $watchInbox.Dispose() }
  if ($watchBase) { $watchBase.Dispose() }
  if ($timer) { $timer.Dispose() }
  Remove-Item -Path $hb -Force -ErrorAction SilentlyContinue
  if ($held) { $mutex.ReleaseMutex() }
  if ($mutex) { $mutex.Dispose() }
}
exit 0
