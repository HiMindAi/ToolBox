# RepoAccessSkill

**When to use this:** read this first in any fresh session before touching `HiMindAi/MyTools` — before
HackBoxSkill.md, WebBoxSkill.md, or AppBoxSkill.md. It explains the two paths to get this repo onto disk,
the right one to use in each situation, and the branching rule that applies afterward regardless of path.

Past Claude instances have failed this reliably — not attaching the repo, or attaching and working straight
on `main`. Read this whole file before doing anything else.

---

## Two paths to repo access

### Path A — MyTools.py + api.txt (the standard path, available in any session)

`MyTools.py` is a Python class in the repo root that wraps all GitHub operations using a fine-grained
Personal Access Token stored in `api.txt`. It doesn't require any special MCP tools, any plugin, or any
session-specific credentials. Use this path whenever the user has provided an `api.txt` file.

**When to use Path A:**
- `api.txt` is present in the repo root or the user has just handed you a token
- The session does **not** have `mcp__claude-code-remote__*` tools (most sessions on claude.ai/chat)
- The session has those tools but you want reproducible operations the user can verify

**How to use it:**

```python
import sys; sys.path.insert(0, "/home/claude/mytools")
from MyTools import MyTools

mt = MyTools()           # reads api.txt, verifies token, detects existing clone
mt.status()              # show current state
mt.ensure_clone()        # clone if not already on disk (safe to call repeatedly)
mt.branch("work/my-task")  # create + push a work branch
mt.pull()                # git pull on current branch
mt.push("commit message")  # git add -A, commit, push
mt.run_workflow("webbox-run.yml", ref="work/my-task", inputs={"command":"fetch","args":"..."})
```

By default `api.txt` is read from beside `MyTools.py` (i.e., the repo root). If the user placed it
elsewhere, pass `api_file="/path/to/api.txt"` to the constructor.

**If `api.txt` is missing:** the user hasn't set up their private repo yet. Call
`MyTools.print_setup_instructions()` to show them exactly what to do (create private repo, copy public
repo into it, generate a fine-grained PAT scoped to that repo, write the token to `api.txt`). Then wait
for their confirmation before proceeding.

```python
from MyTools import MyTools
MyTools.print_setup_instructions()   # prints the 4-step setup guide
```

The setup guide directs them to:
1. Create an empty private GitHub repo (github.com/new)
2. Clone `https://github.com/HiMindAi/MyTools.git` and push it to their private repo
3. Generate a fine-grained PAT: github.com/settings/tokens?type=beta — scope to their private repo only,
   Contents read+write, Metadata read-only
4. Write the token to `api.txt` in the repo root (one line, never commit it — it's in `.gitignore`)
5. Tell you: "api.txt is ready, the repo is <user>/MyTools"

Then: `mt = MyTools(owner_repo="<user>/MyTools")` and `mt.ensure_clone()`.

---

### Path B — mcp__claude-code-remote__* tools (available only in special sessions)

Three injected tools that some sessions get from Anthropic's backend:

- `mcp__claude-code-remote__list_repos` — lists repos this account can reach
- `mcp__claude-code-remote__add_repo` — attaches a repo (mints auth credentials), returns the exact
  `git clone` command to run
- `mcp__claude-code-remote__register_repo_root` — tells the session "I cloned to this path" so skill
  files load on the next turn

**When to use Path B:**
- These tools are actually present in the session (check with ToolSearch or look for them in your tool list)
- Path A is not available (no `api.txt` and user hasn't set up a private repo)

**How to use it, in order:**

1. Check if a clone already exists: `ls /home/claude/mytools` and `git -C /home/claude/mytools remote -v`.
   If it's already a clean clone of this repo, skip to step 5 — just `git fetch`.
2. Call `add_repo(owner="HiMindAi", repo="MyTools", access="push")`. Always `access: "push"` — this repo
   is committed to constantly. Do **not** pre-check with curl/gh/ls-remote; unauthenticated checks can
   404 on a real, reachable private repo.
3. If add_repo returns an authorization/policy error, relay the tool's exact reason. Don't retry.
4. Run the **exact** clone command the result gives you. Don't construct your own URL — the one in the
   result carries the credentials.
5. Call `register_repo_root(owner="HiMindAi", repo="MyTools", directory="<where you cloned it>")`.
   This step is easy to forget and nothing fails loudly if you skip it — but the clone never becomes
   skill-aware without it. Always do it right after the clone.
6. Fix the remote URL once per clone: `git remote set-url origin https://github.com/HiMindAi/MyTools.git`

---

## Which path in which session?

| Situation | Path |
|---|---|
| `api.txt` is present | A — MyTools.py |
| Session has `mcp__claude-code-remote__*` tools, no `api.txt` | B — repo tools |
| Neither | Print setup instructions (Path A setup), wait for user |
| Both available | A (more portable, doesn't depend on special session) |

---

## The branching rule — always branch before using the repo

**Never work directly on `main`.** Before doing anything — before triggering `webbox-run.yml`, before
editing any file, before anything — create and check out a fresh branch:

```bash
cd /home/claude/mytools
git checkout main -q && git pull -q origin main
git checkout -b work/<short-task-slug>   # e.g. work/pull-monbots-apk
git push -u origin work/<short-task-slug>
```

Or using MyTools.py:
```python
mt.ensure_clone()
mt.branch("work/<short-task-slug>")
```

**Why:** `webbox-run.yml` commits whatever a run produced into `runs/<name>/` on whatever ref it was
triggered against (`--ref`). Every job triggered with `--ref main` permanently lands a commit on `main`,
even if the run fails (the CLI still writes and commits `result.json` with the traceback). Branching is
what stops this — the `--ref` flag decides which ref gets the commit:

```bash
# wrong — lands on main even for throwaway checks
gh workflow run webbox-run.yml --ref main -f command=... -f args='...'

# right — lands on your branch
gh workflow run webbox-run.yml --ref work/<short-task-slug> -f command=... -f args='...'
```

Verified live (2026-11-28): a `search` run triggered with `--ref verify-branch-policy` committed
`runs/branch-policy-check/` only to that branch. `main`'s tree never contained it.

**When something is worth keeping on `main`** (a real fix to a tool, a new skill file, anything that
should persist) — commit that specific change to `main` once it's done and tested.

---

## Remote branch deletion is blocked

You cannot delete remote branches from this sandbox:

```
git push origin --delete work/<slug>                              # -> HTTP 403
gh api -X DELETE repos/HiMindAi/MyTools/git/refs/heads/work/<slug> # -> "Write access ... not permitted"
```

This is a deliberate proxy restriction, not a bug. Don't retry it. Leave throwaway branches in place
(they cost nothing), or tell the user which branches are safe to delete via GitHub's UI.
Deleting a **local** branch is fine: `git branch -D work/<slug>`.

---

## api.txt safety

`api.txt` is in `.gitignore` and must never be committed. If it's accidentally committed, the user should
rotate the token immediately at https://github.com/settings/tokens. Claude should never log, print, or
include the token value in any output, commit message, or file other than `api.txt` itself.

---

## Updating this skill file

If the clone/attach flow changes, if MyTools.py gains or loses methods, if the branching rule turns out
wrong, or if the remote-branch-delete restriction is ever lifted — update this file in the same commit.
The next Claude reading it has no memory of what changed and no way to know it's stale.
