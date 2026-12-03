
# The suite dispatches through `xo ask` constantly (against a fake agent).
# When a reviewer runs the suite from INSIDE an xo dispatch -- "have codex
# review this branch and run the tests" -- the waiter has stamped
# XO_DISPATCHED_TURN into that environment, and every such test would be
# refused as recursion. That guard is right for a recipient; it is wrong for
# the test process, which dispatches nothing real. Scrub it once, here,
# where every test module is imported.
import os as _os  # noqa: E402

_os.environ.pop("XO_DISPATCHED_TURN", None)
