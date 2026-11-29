#!/usr/bin/env python3
"""
MyTools.py — repo access tools for Claude's sandbox, using a GitHub PAT.

This replaces the session-injected mcp__claude-code-remote__* tools for sessions
that don't have them. It reads a GitHub Personal Access Token from api.txt once,
then exposes the same operations (clone, push, list, branch) as a simple class.

Usage inside a Claude sandbox session:
    import sys; sys.path.insert(0, "/home/claude/mytools")
    from MyTools import MyTools
    mt = MyTools()           # reads api.txt, verifies token, checks for existing clone
    mt.status()              # print current state
    mt.ensure_clone()        # clone if not already on disk
    mt.branch("work/my-task")  # create + push a work branch
    mt.pull()                # git pull on current branch
    mt.push("commit message")  # git add -A, commit, push
    mt.run_workflow("webbox-run.yml", ref="work/my-task", inputs={"command":"fetch","args":"..."})
"""

import os, sys, subprocess, json, re, textwrap
from pathlib import Path

# ---------------------------------------------------------------------------
# Config — update these if the public repo URL changes
# ---------------------------------------------------------------------------
PUBLIC_REPO   = "HiMindAi/MyTools"          # owner/repo of the PUBLIC source
PUBLIC_URL    = "https://github.com/HiMindAi/MyTools.git"
DEFAULT_CLONE = "/home/claude/mytools"       # where to clone in the sandbox
API_FILE      = "api.txt"                    # file containing the PAT, relative to this script

# ---------------------------------------------------------------------------

class MyToolsError(RuntimeError): pass

class MyTools:
    """
    Repo access tools using a GitHub PAT from api.txt.

    On first instantiation:
      - Reads api.txt (one line: the PAT, optionally prefixed with "GITHUB_TOKEN=")
      - Verifies the token can reach the target repo
      - Detects whether a clone already exists at clone_dir

    All git and gh operations use the token inline; nothing is written to
    ~/.gitconfig or the shell environment beyond this process.
    """

    def __init__(self, clone_dir: str = DEFAULT_CLONE, api_file: str = None,
                 owner_repo: str = None, verbose: bool = True):
        self.clone_dir = Path(clone_dir)
        self.verbose   = verbose
        self._token    = self._read_token(api_file)
        self._owner_repo = owner_repo or self._detect_owner_repo()
        self._remote_url = f"https://x-access-token:{self._token}@github.com/{self._owner_repo}.git"
        self._verify_token()
        if self.verbose:
            cloned = "already cloned" if self._is_clone() else "not yet cloned"
            print(f"MyTools ready — repo: {self._owner_repo}  clone: {self.clone_dir}  ({cloned})")

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------

    def _read_token(self, api_file):
        """Read PAT from api_file (default: api.txt beside this script)."""
        if api_file is None:
            api_file = Path(__file__).parent / API_FILE
        p = Path(api_file)
        if not p.exists():
            raise MyToolsError(
                f"api.txt not found at {p}\n"
                "Create it with one line containing your GitHub Personal Access Token.\n"
                "Fine-grained PAT scoped to your private repo, Contents read+write, Metadata read.\n"
                "Generate one at: https://github.com/settings/tokens?type=beta"
            )
        raw = p.read_text().strip()
        # Allow "GITHUB_TOKEN=ghp_..." or just "ghp_..."
        if "=" in raw.splitlines()[0]:
            raw = raw.splitlines()[0].split("=", 1)[1].strip()
        else:
            raw = raw.splitlines()[0].strip()
        if not raw:
            raise MyToolsError(f"api.txt at {p} is empty.")
        return raw

    def _detect_owner_repo(self):
        """
        If a clone already exists, read owner/repo from its remote URL.
        Otherwise fall back to PUBLIC_REPO — the user's private repo should be
        a copy of it, so the structure is identical; just the remote differs.
        """
        if self._is_clone():
            r = self._git(["remote", "get-url", "origin"], check=False)
            if r.returncode == 0:
                url = r.stdout.strip()
                # strip token if present
                url = re.sub(r"https://[^@]+@", "https://", url)
                m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
                if m:
                    return m.group(1)
        return PUBLIC_REPO

    def _is_clone(self):
        return (self.clone_dir / ".git").is_dir()

    def _verify_token(self):
        """Quick API check — does the token reach the repo?"""
        import urllib.request, urllib.error
        owner, repo = self._owner_repo.split("/", 1)
        req = urllib.request.Request(
            f"https://api.github.com/repos/{owner}/{repo}",
            headers={"Authorization": f"token {self._token}",
                     "User-Agent": "MyTools/1.0",
                     "Accept": "application/vnd.github+json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
                self._repo_private = data.get("private", True)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise MyToolsError(
                    f"Token cannot reach {self._owner_repo} (404).\n"
                    "Check the repo name and that the PAT has access to it."
                )
            elif e.code == 401:
                raise MyToolsError("Token is invalid or expired (401).")
            else:
                raise MyToolsError(f"GitHub API error {e.code}: {e.read().decode()[:200]}")

    # ------------------------------------------------------------------
    # Core operations
    # ------------------------------------------------------------------

    def status(self):
        """Print current state: clone location, remote, branch, dirty files."""
        print(f"repo        : {self._owner_repo}")
        print(f"clone_dir   : {self.clone_dir}")
        print(f"cloned      : {self._is_clone()}")
        if self._is_clone():
            branch = self._git(["branch", "--show-current"]).stdout.strip()
            dirty  = self._git(["status", "--short"]).stdout.strip()
            ahead  = self._git(["rev-list", "--count", "@{u}..HEAD"], check=False).stdout.strip()
            print(f"branch      : {branch}")
            print(f"ahead       : {ahead or '0'} unpushed commits")
            print(f"dirty files : {len(dirty.splitlines()) if dirty else 0}")

    def ensure_clone(self, branch: str = "main"):
        """Clone the repo if not already on disk. Safe to call repeatedly."""
        if self._is_clone():
            self._log("Clone already exists — running git fetch instead.")
            self._git(["fetch", "--prune", "origin"], cwd=self.clone_dir)
            return
        self.clone_dir.parent.mkdir(parents=True, exist_ok=True)
        self._log(f"Cloning {self._owner_repo} → {self.clone_dir} ...")
        r = self._run(["git", "clone", "--branch", branch,
                       self._remote_url, str(self.clone_dir)], check=True)
        # Fix remote URL to canonical form (no token in stored URL)
        canonical = f"https://github.com/{self._owner_repo}.git"
        self._git(["remote", "set-url", "origin", canonical])
        self._log("Clone complete.")

    def pull(self):
        """git pull on the current branch."""
        self._require_clone()
        self._git(["pull", "--ff-only", self._remote_url,
                   self._current_branch()], check=True)

    def branch(self, name: str):
        """Create a local branch and push it to origin."""
        self._require_clone()
        existing = self._git(["branch", "--list", name]).stdout.strip()
        if existing:
            self._log(f"Branch {name} already exists locally — checking out.")
            self._git(["checkout", name], check=True)
        else:
            self._log(f"Creating branch {name} ...")
            self._git(["checkout", "-b", name], check=True)
        self._git(["push", "-u", self._remote_url, name], check=True)
        self._log(f"Branch {name} pushed.")

    def push(self, message: str, add_all: bool = True):
        """Stage all changes, commit with message, and push."""
        self._require_clone()
        if add_all:
            self._git(["add", "-A"], check=True)
        status = self._git(["status", "--short"]).stdout.strip()
        if not status:
            self._log("Nothing to commit.")
            return
        self._git(["commit", "-m", message,
                   "--author", "Claude <noreply@anthropic.com>"], check=True)
        self._git(["push", self._remote_url,
                   f"HEAD:{self._current_branch()}"], check=True)
        self._log("Pushed.")

    def run_workflow(self, workflow: str, ref: str, inputs: dict = None):
        """
        Trigger a GitHub Actions workflow via gh CLI.
        Requires gh to be in PATH (it is in the standard sandbox).
        """
        self._require_clone()
        cmd = ["gh", "workflow", "run", workflow, "--ref", ref]
        for k, v in (inputs or {}).items():
            cmd += ["-f", f"{k}={v}"]
        env = {**os.environ, "GH_TOKEN": self._token}
        r = subprocess.run(cmd, cwd=str(self.clone_dir), env=env,
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise MyToolsError(f"gh workflow run failed:\n{r.stderr}")
        self._log(f"Workflow {workflow} triggered on {ref}.")

    def list_branches(self, remote: bool = True):
        """List local or remote branches."""
        self._require_clone()
        if remote:
            r = self._git(["branch", "-r"])
            return [b.strip().replace("origin/", "") for b in r.stdout.splitlines() if "->" not in b]
        else:
            r = self._git(["branch"])
            return [b.strip().lstrip("* ") for b in r.stdout.splitlines()]

    # ------------------------------------------------------------------
    # Setup wizard — called by the skill when no private repo exists yet
    # ------------------------------------------------------------------

    @staticmethod
    def print_setup_instructions(public_repo: str = PUBLIC_REPO,
                                 public_url: str = PUBLIC_URL):
        """
        Print the step-by-step instructions Claude gives the user when they
        haven't yet created a private copy and api.txt.
        Call this before instantiating MyTools if api.txt is missing.
        """
        print(textwrap.dedent(f"""
        ┌─────────────────────────────────────────────────────────────────┐
        │  One-time setup: private repo + GitHub token                    │
        └─────────────────────────────────────────────────────────────────┘

        These tools need a PRIVATE copy of the repo and a GitHub token to
        access it. Here's exactly what to do — takes about 3 minutes:

        STEP 1 — Create a new EMPTY private repo on GitHub
          • Go to https://github.com/new
          • Name it anything (e.g. "MyTools")
          • Set it to Private
          • Do NOT add a README, .gitignore or license
          • Click "Create repository"
          • Note the URL: https://github.com/<you>/MyTools

        STEP 2 — Copy the public repo into your private one
          Run these commands in a terminal on your own machine
          (not inside this chat):

            git clone {public_url} MyTools
            cd MyTools
            git remote set-url origin https://github.com/<you>/MyTools.git
            git push -u origin main

          Replace <you> with your GitHub username.
          GitHub will ask for your password — use a PAT (see Step 3).

        STEP 3 — Create a Personal Access Token (PAT)
          • Go to https://github.com/settings/tokens?type=beta
          • Click "Generate new token (beta)" (fine-grained)
          • Name: "MyTools Claude access"
          • Repository access: select your private MyTools repo only
          • Permissions:  Contents → Read and write
                          Metadata → Read-only
          • Click "Generate token"
          • Copy the token (starts with github_pat_ or ghp_)

        STEP 4 — Give the token to this session
          Create a file called api.txt in the repo root containing ONLY
          the token on one line, then tell me:
            "api.txt is ready, the repo is <you>/MyTools"

          I will then clone your private repo and start working.

        NOTE: api.txt must NEVER be committed. It is already in .gitignore.
        If you accidentally commit it, rotate the token immediately at
        https://github.com/settings/tokens
        """))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _require_clone(self):
        if not self._is_clone():
            raise MyToolsError(
                f"No clone found at {self.clone_dir}. Call ensure_clone() first."
            )

    def _current_branch(self):
        return self._git(["branch", "--show-current"]).stdout.strip()

    def _git(self, args, cwd=None, check=False, capture=True):
        env = {**os.environ, "GIT_ASKPASS": "echo", "GIT_TERMINAL_PROMPT": "0"}
        return subprocess.run(
            ["git"] + args,
            cwd=str(cwd or self.clone_dir),
            env=env,
            capture_output=capture,
            text=True,
            **({"check": True} if check else {})
        )

    def _run(self, cmd, check=False, cwd=None, env=None):
        return subprocess.run(
            cmd,
            cwd=str(cwd or self.clone_dir),
            env=env or {**os.environ, "GIT_ASKPASS": "echo", "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            **({"check": True} if check else {})
        )

    def _log(self, msg):
        if self.verbose:
            print(f"[MyTools] {msg}")


# ---------------------------------------------------------------------------
# CLI — run directly to test setup
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="MyTools — test repo access with api.txt")
    ap.add_argument("--clone-dir", default=DEFAULT_CLONE)
    ap.add_argument("--api-file",  default=None)
    ap.add_argument("--repo",      default=None, help="owner/repo override")
    ap.add_argument("--setup",     action="store_true", help="Print user setup instructions")
    args = ap.parse_args()

    if args.setup:
        MyTools.print_setup_instructions()
        sys.exit(0)

    api = Path(args.api_file or (Path(__file__).parent / API_FILE))
    if not api.exists():
        print("api.txt not found — printing setup instructions:\n")
        MyTools.print_setup_instructions()
        sys.exit(1)

    mt = MyTools(clone_dir=args.clone_dir, api_file=str(api),
                 owner_repo=args.repo)
    mt.status()
