# ToolBox

Three self-contained toolboxes that are built to be driven by **Claude** working in its own sandbox, plus the skill files that teach Claude how to use them:

[![License: CC BY-NC-ND 4.0](https://img.shields.io/badge/License-CC%20BY--NC--ND%204.0-lightgrey.svg)](https://creativecommons.org/licenses/by-nc-nd/4.0/)

| Tool | What it does |
|---|---|
| **AppBox** | Builds apps (JavaScript frontend + Python backend) into a Windows `.exe`, an Android `.apk` or a Linux desktop app. |
| **WebBox** | Gets things from the live web that Claude's sandbox can't reach: searches, pages, YouTube, Hugging Face repos, files and apps. |
| **HackBox** | A reverse-engineering toolbox for inspecting and patching compiled programs (EXE / ELF / APK and similar). |

> **Read the [disclaimer](#disclaimer--your-responsibility) before using any of this.** You are responsible for what you do with these tools.

---

## 1. Give Claude access to your GitHub repo

These tools are written for a Claude that can run commands in its own sandbox **and** can clone and push to your repo. There are two levels of GitHub access, and it matters which one you have:

**Read-only (documented by Anthropic, available in the regular chat on every plan).** The GitHub integration lets you add a repository to a conversation so Claude can read its files. Per [Anthropic's docs](https://claude.com/docs/connectors/github):
1. Go to *Customize → Connectors*, select **GitHub Integration**, then **Connect**.
2. In a chat, click **+** (lower left of the message box) → **Add from GitHub**, then pick or paste the repo.
3. For a private repo Claude can't see yet, use the **here** link in the dialog to open the Claude GitHub App page on GitHub and grant access (all repos or specific ones; for an organization you don't administer, request access).

This only gives Claude file names and contents. It does not give it commit history, pull requests, or the ability to commit or push. Anthropic's docs point to Claude Code for editing code, running commands and opening pull requests.

**Clone and push (what the skill files assume).** The author's own sessions have three extra built-in tools: `list_repos`, `add_repo` (attaches a repo and returns a `git clone` command) and `register_repo_root` (loads the repo's skill files). **These come with the session and are not something you install from this repo, and the author has not been able to document how they were enabled.** If your chat doesn't have them, you'll have read-only access at best: WebBox's GitHub Actions flow, AppBox's release download and committing results all need clone/push access, so those workflows won't work end to end. Anthropic's support or documentation is the place to ask how to get repo clone/push access in your setup.

## 2. Make your own **private** copy first

**Do not run these tools from the public repo. Make a private copy and work out of that.** Reasons:

- WebBox's workflow **commits everything it downloads into the repo** (`runs/<name>/`). In a public repo, that output is public.
- AppBox's workflow builds a ~3.3 GB toolchain bundle that contains Google's Android SDK/NDK and publishes it as a release. Google's license doesn't allow redistributing those, so that release must stay private.
- You may add secrets (e.g. a cookies file for WebBox) and results you don't want anyone else to see.

GitHub doesn't let you make a fork of a public repo private, so copy it instead:

```bash
# 1. On github.com, create a NEW EMPTY PRIVATE repo (no README), e.g. "MyTools".
# 2. Then, on your machine:
git clone https://github.com/<this-repo-owner>/<this-repo>.git MyTools
cd MyTools
git remote set-url origin https://github.com/<you>/MyTools.git
git push -u origin main
```

Check on GitHub that your copy says **Private** before going any further.

**Update the skill files.** They name the original private repo (`HiMindAi/MyTools`) in places. After you copy, tell Claude: *"Replace `HiMindAi/MyTools` in every skill file with `<you>/MyTools`, then commit."*

## 3. Start working with it

1. Open a new chat at claude.ai.
2. Say: *"Attach my repo `<you>/MyTools`, then read `RepoAccessSkill.md` first, and then the skill file for the tool I want to use."*
3. Ask for what you want. For example: *"Use AppBox to build a small notes app for Windows and Android."*

The skill files (`RepoAccessSkill.md`, `AppBoxSkill.md`, `WebBoxSkill.md`, `HackBoxSkill.md`) are written **for Claude**, not for you. They tell it how to attach the repo, set up the tool and avoid known pitfalls. `RepoAccessSkill.md` also tells it to work on a branch rather than directly on `main`, which keeps run output off `main`.

---

## 4. The tools

### AppBox — `AppBox/`

Turns a project with a JavaScript/HTML frontend and a Python backend into native apps. A small C++ container serves the frontend, forwards `/api/*` calls to the Python backend and shows everything in a window.

| Target | You get | Python |
|---|---|---|
| Windows | `app.exe` + folder, WebView2 window, no console | bundled (embeddable CPython 3.12), so the PC needs no Python |
| Android | debug-signed `.apk` (arm64 for phones, x86_64 for emulators) | CPython 3.14 embedded in the app |
| Linux desktop | native binary | system `python3` |

- Everything is one script, `AppBox/AppBox.py`, plus a toolchain bundle (`AppBox.pt`: JDK, Gradle, Android SDK/NDK, a Windows cross-compiler, Python for Windows/Android). **The bundle is not in this repo.** The `build-appbox.yml` workflow builds it on GitHub (about 10 minutes) and publishes it as a release in 50 MB pieces. Run it from the Actions tab of **your private copy**.
- The workflow also tests the result for real: a native Windows build with a real window on a Windows runner, and the Android app on an emulator.
- Android apps can only use Python packages that are pure-Python or have an Android wheel. The Android APK is debug-signed, so it's for sideloading; the Windows exe is unsigned, so SmartScreen may warn.
- Full usage, commands and debugging: `AppBoxSkill.md`.

### WebBox — `WebBox/`

Search, page fetch and article extraction, whole-page analysis, file finding and grabbing (YouTube via yt-dlp, Hugging Face repos, arbitrary files and apps), resumable sharded downloads and tar bundling.

- Claude's sandbox can only reach package registries and GitHub, so WebBox jobs **run on GitHub Actions** (`webbox-run.yml`), which has normal internet access. Results are committed to `runs/<name>/` (big files are sharded) and Claude pulls them back from the repo.
- Some sites need you to be signed in, or flag anonymous datacenter traffic. For those you can add your own cookies as the repo secret `WEBBOX_COOKIES` (set it yourself in GitHub; don't paste cookies into chat). This is ordinary authentication. WebBox deliberately has no CAPTCHA solving or bot-detection evasion.
- A built-in guard refuses private, loopback and link-local addresses.
- Details: `WebBox/README.md`, `WebBoxSkill.md`.

### HackBox — `HackBox/`

A reverse-engineering toolbox, `HackBox.pt` (a `torch.package` module with roughly 150 tools). It can identify file formats, disassemble, search for strings and constants, locate edit sites from a plain-English goal, patch bytes, rebuild and re-sign APKs, and diff binaries. Edits go through guard checks (allow-listed edit tools, a same-length rule for raw patches) and are verified afterwards (read-back, binary diff, APK signature check).

- The built bundle is stored in `HackBox/shards/` as ~20 MB pieces. `cd HackBox/shards && ./rejoin.sh` verifies and reassembles `HackBox.pt`. You can also rebuild it from `HackBox/HackBox.py`; that takes about 9 minutes and needs network access.
- `HackBox/hackbox_direct.py` is a thin layer meant for an AI agent that reasons about what to edit.
- It is meant for software you own or are allowed to analyze (your own programs, security research with permission, interoperability, learning). See the disclaimer below.
- Details: `HackBox/README.md`, `HackBoxSkill.md`.

---

## Repository layout

```
AppBox/            AppBox.py, native container source, embed tool
WebBox/            web_box.py, webbox_cli.py, tests, README
HackBox/           HackBox.py, hackbox_direct.py, shards/ (the built bundle), README
.github/workflows/ build-appbox.yml, webbox-run.yml, webbox-test.yml
*Skill.md          instructions written for Claude
```

---

## Disclaimer — your responsibility

These tools are provided **"as is", without warranty of any kind**, express or implied, including fitness for a particular purpose, accuracy, reliability or non-infringement. They are experimental, partly written and tested by an AI, and may contain bugs.

**What you do with them is entirely your responsibility.** That includes, without limitation:

- complying with all laws and regulations that apply to you (for example copyright and anti-circumvention law, computer-misuse and unauthorized-access law, and export controls);
- complying with the licenses, terms of service and robots/usage rules of every program, website, service and file you analyze, modify, download or build with these tools;
- making sure you have the right to inspect, modify, repackage or download whatever you point them at;
- the security and privacy of your own accounts, cookies, secrets and repositories;
- any app, file or modification you create with them and anything you do with it.

Do **not** use these tools to harm others, to violate someone's rights, to bypass protections on software or content you have no right to use, or for any unlawful purpose.

**The repository owner and contributors are not liable** for any misuse of these tools, or for any damage, loss, legal claim or other consequence arising from their use, whether or not it was foreseeable. If you don't accept this, don't use them.

This is a plain-language notice, not legal advice. If you are unsure whether something you plan to do is legal, ask a qualified lawyer.
