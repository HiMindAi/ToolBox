# RepoAccessSkill

**When to use this:** the very first thing to read in any fresh session before touching `HiMindAi/MyTools` at
all — before HackBoxSkill.md, WebBoxSkill.md, or AppBoxSkill.md. This is Claude's own tool, for Claude's own
direct use. It explains the plugin/tool that gets this repo onto disk in the first place, and a branching rule
that must be followed every time, not just when convenient.

This file exists because past instances of Claude running under other accounts have reliably failed to use
this correctly — either not attaching the repo at all, or attaching it and then working straight on `main`,
letting diagnostic run output pile up there. Read this whole file before doing anything else.

## What "the plugin" actually is

It's not a GitHub App, OAuth flow, or anything the person has to configure. It's three Claude Code tools,
always named with the `mcp__claude-code-remote__` prefix:

- `mcp__claude-code-remote__list_repos` — lists every repo this account can reach (owner/repo, URL,
  visibility, last-push time). Takes an optional `query` to substring-filter.
- `mcp__claude-code-remote__add_repo` — attaches one specific repo to *this* session so it can be cloned.
  Takes `owner`, `repo`, and `access` (`"read"` or `"push"`). It does the real reachability/authorization
  check server-side and mints credentials; its result includes the actual `git clone` command to run.
- `mcp__claude-code-remote__register_repo_root` — tells the session "I cloned that repo to this path," so its
  `CLAUDE.md` and skill files (this one included) get picked up on the *next* turn. Calling `add_repo` without
  ever calling this afterward means the clone sits on disk but none of its skills actually load as skills.

## Exactly how to do it, in order

1. **Check first whether it's already here.** A session can persist across turns, so before attaching
   anything, check whether a working clone already exists (e.g. `ls /home/claude/mytools` and `git -C
   /home/claude/mytools remote -v` to confirm it's this repo with the right remote). If it's already a clean
   clone of this repo, skip straight to step 5 — just `cd` into it and `git fetch`.
2. Call `add_repo(owner="HiMindAi", repo="MyTools", access="push")`. Use `access: "push"` — this repo gets
   committed to constantly (skill files, library fixes, and `webbox-run` results), so `"read"` isn't enough.
   Do **not** pre-check with `curl`/`gh repo view`/`git ls-remote` first — an unauthenticated check can 404 on
   a real, reachable private repo and wrongly convince you to skip the tool. Just call it.
3. If it returns an authorization/policy error (GitHub not connected for this org, or this repo not in the
   allowed set), that's a real wall, not a bug to work around — relay the tool's exact reason and the remedy
   it names; don't keep retrying the same repo.
4. If it succeeds, run the **exact** clone command the result gives you via Bash. Don't construct your own
   `git clone` URL from memory — the one in the result carries the credentials that make it work.
5. Immediately call `register_repo_root(owner="HiMindAi", repo="MyTools", directory="<wherever you cloned
   it>")`. This step is easy to forget because nothing fails loudly if you skip it — the clone just silently
   never becomes skill-aware. Always call it right after a clone that `add_repo` told you to make.
6. One more real wrinkle, hit live: the remote used to be `https://github.com/HiMindAi/mytools` (lowercase) and
   now redirects — `git push`/`fetch` still work through the redirect, but it's cleaner to fix it once per
   clone: `git remote set-url origin https://github.com/HiMindAi/MyTools.git`.

After that, this is an ordinary git repo: `git status`, `git log`, `git add`/`commit`/`push`, `gh workflow
run`, etc. all work normally against it.

## The branching rule — always branch before using the repo

**Never work directly on `main`.** Before doing anything in this repo in a session — before triggering
`webbox-run.yml`, before editing `WebBox/web_box.py`, before anything — create and check out a fresh branch:

```bash
cd /home/claude/mytools   # or wherever you cloned it
git checkout main -q && git pull -q origin main
git checkout -b work/<short-task-slug>   # e.g. work/pull-monbots-apk
git push -u origin work/<short-task-slug>
```

**Why this matters, concretely:** `webbox-run.yml` commits whatever a run produced into `runs/<name>/` on
whatever ref it was triggered against (`--ref`). Every WebBox job triggered with `--ref main` lands a commit on
`main`, whether the run succeeded, partially failed, or was pure throwaway verification (the "pull something,
check it, then `git rm -r` it" pattern this project uses constantly). If cleanup is ever forgotten, skipped
because the session ended mid-task, or a run raises an exception, `main`'s history fills up with diagnostic
noise permanently. **This is confirmed, not theoretical**: triggering `webbox-run.yml --ref main` always
commits a `runs/<name>/` folder to `main` *even when the command itself fails/raises* (`webbox_cli.py` still
writes and commits `result.json` with the traceback — see WebBoxSkill.md). Branching first is what actually
stops this, because the one thing that decides which ref gets the commit is the `--ref` flag:

```bash
# wrong -- lands on main even for a disposable check
gh workflow run webbox-run.yml --ref main -f command=... -f args='...'

# right -- lands on your branch instead
gh workflow run webbox-run.yml --ref work/<short-task-slug> -f command=... -f args='...'
```

This was verified live (2026-11-28): a `search` run triggered with `--ref verify-branch-policy` committed
`runs/branch-policy-check/` only to that branch — `main`'s tree never contained it, confirmed by diffing
`origin/main` against `origin/verify-branch-policy` after the run completed. Same mechanism, so trust it.

**When something is actually worth keeping on `main`** (a real fix to `web_box.py`/`webbox_cli.py`, a new/
updated skill file, anything meant to persist) — commit that specific, deliberate change directly to `main`
once it's done and tested, same as always. The branch is only to keep throwaway/diagnostic `webbox-run` output
off `main`; it isn't a ban on ever touching `main` again.

**Cleaning up a branch when its purpose is served — a real, tested limitation:** you cannot delete a remote
branch from this session. Both of these fail with the same cause, confirmed live:
```
git push origin --delete work/<slug>                              # -> HTTP 403
gh api -X DELETE repos/HiMindAi/MyTools/git/refs/heads/work/<slug> # -> "Write access to this GitHub API path
                                                                    #     is not permitted through this proxy."
```
This is a deliberate restriction on destructive ref operations through the environment's proxy, not a bug, and
not something to retry or work around. So: don't bother trying to delete a remote branch. Leave throwaway
branches in place once you're done with them (they cost nothing — they don't touch `main`, and a stray branch
is a non-issue compared to a cluttered `main` history) or, if it actually matters to have them gone, tell the
person which branch name(s) are safe to delete and let them delete it from GitHub themselves. Deleting a
**local** branch is fine and unrestricted (`git branch -D work/<slug>`) — it's only the remote ref deletion
that's blocked.

There was already a long-lived `webbox` branch in this repo before this rule was written; its purpose/history
wasn't re-verified when this was written, so don't assume it's "the" scratch branch to reuse — making a fresh
`work/<slug>` branch per task is simpler and avoids any doubt about what's safely disposable.

## Updating this skill file

If the clone/attach flow changes, if `add_repo`/`register_repo_root` behave differently, or if the remote
branch deletion restriction above ever turns out to be wrong, update this file in the same commit — the next
instance of you reading it has no memory of why it's out of date, and is exactly the audience this file is
for.
