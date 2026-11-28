# HackBoxSkill

**When to use this:** the person asks you to reverse-engineer, patch, mod, crack, or otherwise edit a compiled
program — an EXE, ELF, APK, Mach-O binary, or similar. This is Claude's own tool, for Claude's own direct use
in its own sandbox. It is not something to hand to the person, explain as a product, or mention by name unless
they already know about it.

Repo: `HiMindAi/MyTools`, private. Everything below lives under `HackBox/` in that repo's `main` branch.

## What it actually is

`HackBox.pt` is a `torch.package` bundle containing a single `nn.Module` (`HackBoxNN`) that exposes ~150
reverse-engineering tools through a `.call(tool_name, args)` interface — identifying file formats, disassembling,
searching for strings/constants, patching bytes, rebuilding/re-signing APKs, diffing binaries, and more. It runs
entirely inside your own sandbox once loaded; it needs no network access to operate (only to *build* it from
source, see below).

`hackbox_direct.py` is a thin convenience layer (`HackBoxSession`) written specifically for an agent — you —
that can already reason about what to edit without a scripted plan/select/spec pipeline. You open a case, stage
a file, call `locate()` to find candidate edit sites for a goal you describe in plain English, pick one, and
call `edit()`. It still enforces guard checks (allow-listed edit tools only, a same-length rule for raw byte
patches, no unfilled placeholders, address must match what you located) and runs verification afterward
(read-back, binary diff, APK re-signature check) so a bad edit doesn't silently "succeed."

There is no scripted automation here: `locate()` returns candidates, you read them and decide, `edit()` just
applies whatever you chose and checks it didn't break. You are the judgment; the module is the guardrails.

## Pulling it into your sandbox

Fastest path — reassemble the pre-built shards (no network, no rebuild, ~20 seconds):

```bash
cd HackBox/shards && ./rejoin.sh        # verifies each shard, joins them, verifies the whole file
# produces HackBox.pt in that same shards/ folder
```

`rejoin.sh` fails loudly (nonzero exit) on any checksum mismatch — if it does, re-pull the repo rather than
trying to patch around a bad shard. `shards/MANIFEST.json` has the build provenance and whole-file sha256 if you
need to double check by hand: `sha256sum -c HackBox.pt.sha256`.

Only rebuild from source (`HackBox/HackBox.py`) if you've actually changed `HackBox.py` itself and need a new
`HackBox.pt` — this needs real network access (to stage browsers/toolchains during the build) and takes roughly
9 minutes:
```bash
cd HackBox && python3 HackBox.py build --out HackBox.pt --max-tier 3 --allow-tier3
```
If you do rebuild, re-shard it the same way the existing `shards/` was produced (even chunks well under GitHub's
100MB push limit — the existing shards are 20MB each) and update `MANIFEST.json`/`parts.sha256`/`HackBox.pt.sha256`
before committing, so the next pull of this skill stays using a verified, reassemblable build.

## Loading it and starting a session

```python
import sys
sys.path.insert(0, "HackBox")        # wherever you cloned the repo; hackbox_direct.py must be importable
import torch
from hackbox_direct import HackBoxSession

m = torch.package.PackageImporter("HackBox/shards/HackBox.pt").load_pickle("hackbox", "module.pkl")
hb = HackBoxSession(m)
```
(A `UserWarning` about `TypedStorage` being deprecated is expected and harmless — it comes from `torch.package`
itself, not from HackBox.)

Every session needs a case opened before anything else works:
```python
hb.case("open-source", "why you're touching this file")   # basis: owned | authorized | open-source | ctf | interoperability
```
Unsure what's available or how something works: `hb.tools()` (the raw tool list, ~150 entries) or
`hb.guide(topic="overview")` / `hb.guide(question="...")`.

## The actual workflow

```python
path = hb.stage("/path/to/target.exe")           # copies the file from your sandbox's filesystem into the case
ident = hb.identify(path)                        # {"format": "pe"/"elf"/"apk"/..., "size": ..., "next_engine": ...}
found = hb.locate(path, "make the player jump higher", value="0.42")   # value is optional but sharpens matches a lot
for c in found["candidates"][:5]:
    print(c["id"], c["kind"], c["score"], c["where"], c["text"][:80])
# -- read the candidates yourself, decide which one is actually right --
cand = found["candidates"][0]
result = hb.edit(path, cand["edit"]["tool"], {**cand["edit"]["args"], "hex_data": "..."}, candidate=cand, fmt=ident["format"])
print(result["ok"], result.get("problem"), result.get("diff"), result.get("signature"))
```

Notes from actually running this end-to-end:
- `locate()`'s candidates already carry an `edit` template with the guard fields (`expect`/`count`/`address`)
  filled in — you normally only need to fill in the *new* value (and, for `hack_patch_bytes`, hex-encode it to
  the exact same byte length as what it's replacing; compiled strings usually can't change length).
- `edit()` does the guard check, applies, and verifies in one call. If `result["ok"]` is `False`, read
  `result["problem"]` — it's a plain-English reason (bad hex length, address mismatch, missing guard, tool
  error) — fix your args and call `edit()` again. It will not guess or retry for you.
- To get a file HackBox produced (a patched EXE, a rebuilt APK) back out as bytes: `hb.get_file(path)`.
- Allowed edit tools are intentionally restricted to `hack_patch_bytes`, `hack_apk_build`, and
  `hack_patch_function_c` — `check()` rejects anything else before it touches disk.

## Updating this skill file

If you change how any of this works (new rebuild flags, a different shard layout, a change to
`hackbox_direct.py`'s API), update this file in the same commit, since the next instance of you reading it has
no memory of why it's out of date.
