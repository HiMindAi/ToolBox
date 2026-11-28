# HackBox

A reverse-engineering toolbox (`HackBox.pt`, a torch.package `nn.Module`) for analysing and patching compiled programs — EXE/ELF/APK and similar — with guided tools for staging a file, identifying its format, finding where something lives (`hack_locate`), editing it with guard checks, and verifying the result.

**Use responsibly.** This tool can patch, repack and re-sign arbitrary compiled programs. It's set up for direct use by an AI agent working in its own sandbox, on software you own or are allowed to analyze. Work from your own **private** copy of this repo, and read the disclaimer in the top-level [README](../README.md): what you do with it is your responsibility.

## Contents

- `HackBox.py` — single-file source. Rebuilds the full `HackBox.pt` from scratch:
  `python3 HackBox.py build --out HackBox.pt --max-tier 3 --allow-tier3` (~9 minutes, needs network access to stage browsers/toolchains during build).
- `hackbox_direct.py` — `HackBoxSession`: a thin, direct-use layer for an agent that can already reason about what to edit. No scripted staging — you call `locate()`, read the candidates yourself, decide, and call `edit()`. It still runs the deterministic guard checks, the same-length rule, applying, and verification in code.
- `shards/` — the already-built `HackBox.pt`, split into 24 pieces (~20MB each) to fit GitHub's push limits, plus:
  - `MANIFEST.json` — build info and checksums
  - `parts.sha256` / `HackBox.pt.sha256` — per-shard and whole-file checksums
  - `rejoin.sh` — verifies shards, concatenates them, verifies the result:
    `cd shards && ./rejoin.sh` → produces `HackBox.pt` in that folder.

## Using it again later

Fastest: `cd HackBox/shards && ./rejoin.sh` to get `HackBox.pt` without rebuilding.
From source: `python3 HackBox.py build ...` as above.

Then, for direct use:
```python
import torch
from hackbox_direct import HackBoxSession
m = torch.package.PackageImporter("HackBox.pt").load_pickle("hackbox", "module.pkl")
hb = HackBoxSession(m)
hb.case("open-source", "why you're touching this file")
path = hb.stage("/path/to/target.exe")
found = hb.locate(path, "goal in plain English", value="0.42")   # value optional, sharpens constant/string matches
# read found["candidates"], pick one, fill in the real new value
result = hb.edit(path, "hack_patch_bytes", {...}, candidate=found["candidates"][0], fmt="pe")
```

Start with `hb.guide(topic="overview")` or `hb.tools()` if you're unsure what's available.

Built: 2026-11-23. Full sha256 of HackBox.pt: see `shards/HackBox.pt.sha256`.
