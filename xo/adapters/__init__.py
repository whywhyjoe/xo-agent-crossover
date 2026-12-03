"""Agent adapters. One module per CLI; `REGISTRY` is the roster.

codex since Phase 2, antigravity since Phase 5, claude since Phase 6.
"""

from __future__ import annotations

from . import antigravity, claude, codex

REGISTRY = {
    codex.NAME: codex,
    antigravity.NAME: antigravity,
    claude.NAME: claude,
}
