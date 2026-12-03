---
name: setup
description: First-time setup of xo on this machine — bootstrap pointer, available as soon as the repo is cloned. Use when the operator asks to set up or install xo, or when any xo command fails in a way that smells like missing tooling.
---

# setup — bootstrap pointer

This project-level skill exists to solve the chicken-and-egg of a fresh
machine: the real setup procedure installs the user-level skills, but
nothing has installed IT yet. This pointer travels with the clone, so it
is available the moment Claude Code opens in this repo.

The canonical procedure is [`skill/xo-setup/SKILL.md`](../../../skill/xo-setup/SKILL.md)
at the repo root. Read that file and follow it exactly. Its step 4 copies
`skill/*` into `~/.claude/skills/`, after which the `xo` and `xo-setup`
skills are available in every project on the machine — this pointer is
only ever needed once.
