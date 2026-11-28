# WebBoxSkill

**When to use this:** the person asks you to fetch something from the live web that your own sandbox can't
reach directly — download a YouTube video/audio, pull files from a Hugging Face repo, grab an Android APK or a
PC program from a project page, or analyze an arbitrary web page (its outline, links, forms, embedded JSON,
detected tech, feeds, API endpoints) — especially anything your sandbox's `WebFetch`/`WebSearch` tools can't do
(they can't download files or run `analyze_page`'s full logic) or that their network restrictions block
entirely. This is Claude's own tool, for Claude's own direct use. It is not something to hand to the person or
explain as a product.

Repo: `HiMindAi/MyTools`, private. Everything below lives under `WebBox/` on `main`.

## Why this can't just run in your sandbox

Your sandbox's outbound network goes through a proxy allowlist that only permits package registries (pypi,
npm) and GitHub. Every other host — YouTube, Hugging Face, arbitrary websites — gets refused (403, "agent
proxy: no rule or network setting allows this host"). This is a hard environment limitation, not something a
code change or a different library fixes. **Do not try to work around it** (no disabling TLS verification, no
alternate proxies, no raw sockets around the allowlist) — it's there on purpose.

GitHub Actions runners have normal, unrestricted internet access. So the actual job runs there, not in your
sandbox: you trigger a workflow, it does the real fetching/downloading with real internet, commits whatever it
produced back into the repo (auto-sharding anything too big to push in one piece), and you pull the repo
afterward to get the results and reassemble any shards. Sharding exists for GitHub's 100MB push limit and so the
result can be pulled into your sandbox in pieces — it is not related to any upload limit of your own.

## The one-command trigger

```bash
gh workflow run webbox-run.yml --ref main \
  -f command=get_hf \
  -f args='{"repo": "org/name", "files": "config.json"}' \
  -f run_name=my-run-name          # optional; defaults to run-<id>-<attempt>
```

`command` is one of `webbox_cli.py`'s dispatch table: `grab`, `get_app`, `get_program`, `get_hf`, `find_files`,
`search`, `fetch_text`, `analyze_page`, `sharded_download`. `args` is a JSON object of keyword arguments for that
call — it's passed through as a shell env var, not interpolated into the YAML directly, so embedded quotes in
`args` are safe (this used to be a real bug; don't reintroduce it by editing the workflow's `run:` step to
interpolate `${{ inputs.* }}` straight into a quoted shell string — always go through `env:` first).

Always pass `--ref main` explicitly to `gh workflow run` — `gh` can't determine this repo's default branch via
GraphQL from a Claude Code session (a known, unrelated `gh` limitation here), so without `--ref` the command
fails outright.

**Important — pass sequences as lists, not bare strings.** `"files": "config.json"` and `"files": ["config.json"]`
look interchangeable but aren't: `files`/`exts`/`kinds`/`sources` parameters expect a list. A bare string is
still technically a valid sequence of characters in Python, so it used to be silently iterated one character at
a time and match nothing (`web_box.py` now guards against this with an internal `_as_list()` helper, so a bare
string is accepted safely today — but prefer writing `["config.json"]` explicitly anyway, since this class of
mistake is easy to reintroduce in your own `args` JSON and the guard is a safety net, not a style license).

## Watching it run and knowing if it actually worked

```bash
gh run list --workflow=webbox-run.yml -L 5
gh run view <run-id> --json status,conclusion -q '.status + " " + (.conclusion // "null")'   # poll until "completed ..."
gh run view <run-id> --log-failed     # if it failed, read the actual failure, don't just re-run and hope
```

The job's own exit code reflects whether the command actually succeeded, not just whether it ran without
crashing: `webbox_cli.py` inspects the result for any nested, non-empty `"errors"` list (several WebBox calls
report their own failures this way — e.g. `get_hf` matching zero files, or `get_app` logging a skipped
near-miss search candidate) and always surfaces it as `result["internal_errors"]`. It only marks
`result["ok"] = False` / `"partial": true` when that happens *and* no files were actually produced either — an
`errors` entry sitting next to a real successful download (get_app's "skipped a bad candidate, then found the
right one" case) stays `ok: true`, because the run genuinely succeeded; only "errors and nothing to show for
it" counts as a real failure. The workflow turns a real failure into a failed Actions run (not a
silently-green one). So: a green run means the command got you something real; a red one means check
`result.json`'s `error`/`traceback` (if it raised) or `internal_errors` (if it ran but produced nothing).
Either way, a green run can still carry a non-empty `internal_errors` worth a glance — it's informational, not
necessarily a problem.

## Pulling results into your sandbox

```bash
git pull origin main
cat runs/<run_name>/result.json | python3 -m json.tool
```

Small files the command produced land as-is under `runs/<run_name>/files/`. Anything over the shard threshold
(20MB by default, see `webbox_cli.py --shard-bytes`) was split with `split_file()` into `<name>.partNNNN` pieces
plus a `<name>.shards.json` manifest — reassemble with:
```python
import web_box as w
joined = w.join_shards("runs/<run_name>/files/<name>.shards.json")   # verifies the sha256 as it rejoins
```

`result.json`'s top level always has: `command`, `args`, `ok`, `result` (the command's actual return value —
shape depends on the command), `files` (what got collected/sharded, with `sha256`/`sharded`/`shard_count`), and
on failure, `error`/`traceback` or `partial`/`internal_errors` as described above.

## What each command actually does (the `webbox_cli.py` dispatch table)

- `grab(url, kinds=[...], exts=[...], ...)` — fetch whatever a URL points at: a direct file, or a page followed
  for matching files/media (YouTube via yt-dlp is handled here too).
- `get_hf(repo, files=[...], revision=..., ...)` — pull specific files (or everything) from a Hugging Face repo.
- `get_app(query, sources=[...])` — an Android APK by name/package id, tried across f-droid/aptoide/apkpure.
- `get_program(url, exts=[...])` — a PC program from a project page (GitHub releases, SourceForge, or a generic
  vendor page with download interstitials followed).
- `find_files(...)` / `search(...)` / `fetch_text(url)` — lighter-weight lookups: search engines, article
  text extraction.
- `analyze_page(url, render=False)` — the whole-page analyzer: outline, internal/external links, forms,
  embedded JSON (`__NEXT_DATA__`, JSON-LD, meta), detected API endpoints, RSS/sitemap discovery, basic tech
  detection, and a `recipes` list of suggested next WebBox calls. Pass `render=True` to render with headless
  Chromium first (slower; needed for JS-heavy pages) — it falls back to the raw HTML fetch if rendering fails.
- `sharded_download(url, ...)` — resumable, Range-request-based download for a single large file.

All fetching inside WebBox — `analyze_page`, the generic page fetch, every file download — goes through
`host_is_public()`, an SSRF guard that rejects loopback/private/link-local hosts. Don't weaken or route around
it; if you need to change fetch behavior, change it in a way that still calls this guard first.

## Sites that need a login, or flag anonymous traffic as a bot

Some sites don't block WebBox out of malice toward automation generally — they require a login, or (like
YouTube) flag anonymous datacenter IPs regardless of what else about the request looks normal. `yt-dlp`'s own
error for this is explicit: `"bot-check challenge... Cookies from a signed-in browser (cookies_file=...) ...
usually help."` The fix is real authentication, not a workaround: the person's own cookies, from their own
signed-in browser session.

This is already wired through end to end — you don't need to build anything for it:
- The person exports a Netscape `cookies.txt` from their own browser and sets it as the **`WEBBOX_COOKIES`
  repo secret** (`gh secret set WEBBOX_COOKIES < cookies.txt`, or via the GitHub web UI) — not a workflow
  input, so it never shows up in the Actions UI or logs. **Tell them to set it themselves; don't ask them to
  paste cookie file contents into chat with you** — that's session-auth material and shouldn't pass through
  the conversation if it doesn't have to.
- `webbox-run.yml` reads that secret, writes it to a runner-temp file (outside the checkout — never
  committed, never diffed), and passes `--cookies-file <path>` to `webbox_cli.py`, which forwards it to
  `WebBox.configure_storage(cookies_file=...)`. Nothing to pass per-run; if the secret exists, every run uses
  it automatically.

**Where this does and doesn't help.** It reliably fixes login-walled content and YouTube's bot-check, because
that's genuine proof of a real signed-in user — `yt-dlp` and most sites accept it as exactly that. It does
**not** reliably fix a Cloudflare JS challenge (seen on things like Mediafire, FileHippo's download pages, or
moddb.com): Cloudflare's clearance cookie is usually tied to the IP/fingerprint that earned it, so a cookie
from the person's home browser typically won't validate from a GitHub Actions IP. Don't go looking for a way
around that by building Cloudflare-challenge-solving or anti-bot-detection-evasion machinery into WebBox
(stealth browser patches, residential-proxy rotation, TLS fingerprint spoofing) — that's deliberately
defeating a site's bot defenses rather than authenticating as a user, and it's out of scope here on purpose,
regardless of how much friction the wall causes. If a target turns out to be Cloudflare-gated, the practical
options are: find the direct file/CDN URL a real browser lands on after passing the check (often a different,
ungated host — e.g. Mediafire's actual file host vs. its gated info page) and `grab()` that URL directly, or
have the person download it themselves and point you at wherever they then host it.

## Testing changes before trusting them

Before pushing a change to `WebBox/web_box.py` or `webbox_cli.py`, run the offline suite locally (no network
needed, these run fine in your own sandbox):
```bash
cd WebBox && python3 test_offline.py && python3 test_page.py && python3 test_cli.py && python3 test_as_list.py
```
These are also CI (`.github/workflows/webbox-test.yml`), which runs on every push to `main`/`webbox` touching
`WebBox/**`. The live-network test files (`test_hf*.py`, `test_yt.py`, `test_grab.py`, `test_media.py`,
`test_web.py`, `test_video.py`, `test_live.py`) only run in Actions, for the same proxy-restriction reason as
everything else here — don't expect them to pass in your sandbox.

For anything that actually dispatches a real job, verify with a real `webbox-run.yml` trigger (as above) rather
than trusting offline tests alone — the offline tests use fake/local data and won't catch, say, a YAML-quoting
bug in the workflow file itself or a real site's actual response shape.

If you add a diagnostic `runs/<name>/` folder to `main` while verifying something live, clean it up once it's
served its purpose (`git rm -r runs/<name>` and commit) rather than leaving throwaway verification output
checked into the repo permanently.

## Updating this skill file

If you change `webbox_cli.py`'s dispatch table, its `ok`/`partial` semantics, the workflow's trigger inputs, or
anything else described above, update this file in the same commit — the next instance of you reading it has no
memory of why it's out of date.
