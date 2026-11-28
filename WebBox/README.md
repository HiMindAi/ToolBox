# WebBox

Search, fetch, article extraction, file finding/grabbing (YouTube via yt-dlp, Hugging Face repos, arbitrary files), sharded/resumable downloads, tar bundling, and whole-page analysis (`analyze_page`).

## Where this actually runs

**This is meant to be driven through GitHub Actions, not Claude's own sandbox.** Claude's sandbox goes through a network proxy that only allows package registries and GitHub — it cannot reach arbitrary websites, YouTube, Hugging Face, etc. directly. GitHub Actions runners have normal internet access, so that's where a WebBox job actually executes.

The flow:
1. Trigger the **`webbox-run`** workflow (Actions tab → `webbox-run` → "Run workflow", or `gh workflow run webbox-run.yml -f command=... -f args='{...}'`) with a `command` (one of `webbox_cli.py`'s `COMMANDS`) and `args` (a JSON object of keyword args for that call).
2. The runner executes it with real internet access, via `webbox_cli.py`.
3. Any file the command produced over 20MB (GitHub's push limit is 100MB; this stays well under it) is auto-sharded with `split_file()` into `<name>.partNNNN` pieces plus a `<name>.shards.json` manifest.
4. Everything — `result.json`, small files as-is, big files as shards — is committed to `runs/<run_name>/` on the branch the workflow ran on, and pushed.
5. Claude pulls the repo afterward and reassembles any sharded file with `join_shards("runs/<run_name>/files/<name>.shards.json")`.

```bash
# trigger a run
gh workflow run webbox-run.yml -f command=get_hf -f args='{"repo": "org/name", "files": "*.json"}'
# after it finishes, from a clone of this repo:
python3 -c "import web_box as w; print(w.join_shards('runs/<run_name>/files/<name>.shards.json'))"
```

## Files

- `web_box.py` — the library: `WebFetcher` (search, safe fetch, article extraction, `analyze_page`) and `WebBox` (file finding/grabbing, Hugging Face, sharded downloads, tar bundling).
- `webbox_cli.py` — command-line driver used by the workflow. Dispatches to one of: `grab`, `get_app`, `get_program`, `get_hf`, `find_files`, `search`, `fetch_text`, `analyze_page`, `sharded_download`. Collects every file the result produced (however deeply nested), shards anything big, writes `result.json`. If the command's own return value carries a nested, non-empty `"errors"` list, that's always surfaced as `result["internal_errors"]`; it only flips `result["ok"]` to `False` (with `"partial": true`) when no files were actually produced either — an `errors` entry alongside a real successful download (e.g. `get_app` logging a skipped near-miss candidate on its way to the right one) stays `ok: true`, since the run genuinely succeeded. So a pulled `result.json` can't look falsely successful when nothing was produced, but also isn't falsely marked failed when something good came out alongside a benign log entry.
- `.github/workflows/webbox-run.yml` — `workflow_dispatch` job: installs deps + Chromium, runs `webbox_cli.py`, commits `runs/<name>/` back to the repo.
- `.github/workflows/webbox-test.yml` — CI: runs the test suite on every push to `main`/`webbox` that touches `WebBox/**`.
- `test_offline.py`, `test_page.py`, `test_cli.py`, `test_as_list.py`, `test_app_match.py` — fully offline, no live network needed; run in Claude's sandbox too. `test_hf*.py`, `test_yt.py`, `test_video.py`, `test_web.py`, `test_live.py`, `test_grab.py`, `test_media.py` need real internet and only run in Actions.

## Authenticating as yourself (cookies)

Some sites don't block WebBox on purpose — they just require a login, or (like YouTube) flag anonymous
datacenter traffic as a bot regardless of what the request looks like otherwise. The fix for both is the
same, legitimate one: your own cookies, from your own signed-in browser session, so the request is you.

1. Sign in normally in your own browser, then export cookies as a Netscape-format `cookies.txt` (a browser
   extension like "Get cookies.txt LOCALLY" does this; yt-dlp's own docs list others).
2. Add it as a **repo secret**, not a workflow input (inputs are visible in the Actions UI/logs; secrets
   aren't): `gh secret set WEBBOX_COOKIES < cookies.txt`, or Settings → Secrets and variables → Actions in
   the GitHub web UI. Don't paste cookie contents into chat with Claude — set the secret yourself so the
   cookie values never pass through the conversation.
3. Every `webbox-run` run picks it up automatically if the secret is set: the workflow writes it to a
   runner-temp file (outside the checkout, so it's never committed or diffed) and passes
   `--cookies-file` to `webbox_cli.py`, which forwards it to `WebBox.configure_storage(cookies_file=...)`.
   Nothing to change per-run; just set the secret once.

**What this does and doesn't fix:** it's real auth, not a bot-detection workaround, so it reliably fixes
login-walled content and YouTube's "bot-check" (`yt-dlp` genuinely accepts valid cookies as proof you're a
real signed-in user). It does **not** reliably fix Cloudflare's JS challenge (seen on sites like Mediafire,
FileHippo's download pages, or moddb.com) — a Cloudflare clearance cookie is usually tied to the IP/fingerprint
that earned it, so one exported from your home browser typically won't validate from a GitHub Actions IP.
WebBox does not and will not include Cloudflare-challenge-solving or anti-bot-detection-evasion machinery
(stealth browser patches, residential proxy rotation, TLS fingerprint spoofing, etc.) — that's deliberately
defeating a site's bot defenses, not authenticating as a user, and it's out of scope on purpose, however
useful it would be. If a target is Cloudflare-gated, the real options are: find the direct file/CDN URL your
browser lands on after passing the check, or download it yourself and host it somewhere not gated.

## Safety

`analyze_page`, `_get`, and file downloads all go through `host_is_public()` — a literal/DNS check that refuses private, loopback, and link-local hosts (SSRF guard). Don't weaken or bypass it; a fallback path exists only to read a status code after a blocked/non-2xx response, and it re-checks the host itself before connecting.
