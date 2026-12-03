"""`xo show` must not die on a character the console cannot encode.

Found live 2026-09-03: a codex review containing a bare U+2205 made `xo show`
raise UnicodeEncodeError through a cp1252 pipe. Responses are UTF-8 on disk;
the CLI's output has to be able to carry them.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo.__main__ import tolerant_stdio  # noqa: E402


def cp1252_pipe() -> io.TextIOWrapper:
    """What a Windows pipe looks like to Python under a Western locale."""
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


class TolerantStdio(unittest.TestCase):
    def test_a_pipe_carries_utf8(self) -> None:
        out = cp1252_pipe()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", cp1252_pipe()):
            tolerant_stdio()
            print("empty set: ∅ and a dash —", end="")
            sys.stdout.flush()
        self.assertEqual(
            out.buffer.getvalue().decode("utf-8"), "empty set: ∅ and a dash —"
        )

    def test_the_pipe_would_have_crashed_otherwise(self) -> None:
        out = cp1252_pipe()
        with self.assertRaises(UnicodeEncodeError):
            out.write("∅")
            out.flush()

    def test_a_stream_without_reconfigure_is_left_alone(self) -> None:
        plain = io.StringIO()
        with mock.patch.object(sys, "stdout", plain), mock.patch.object(sys, "stderr", io.StringIO()):
            tolerant_stdio()  # must not raise
            print("∅", end="")
        self.assertEqual(plain.getvalue(), "∅")
