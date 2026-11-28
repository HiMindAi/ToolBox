# AppBoxSkill

**When to use this:** the person asks you to build, package, run, test or debug an app (JavaScript frontend + Python
backend) as a Windows `.exe`, an Android `.apk` or a Linux desktop app, or mentions AppBox / `AppBox.pt`. This is
Claude's own build tool, for Claude's own use in its sandbox.

Repo: `HiMindAi/MyTools`, private. Everything below lives under `AppBox/` in that repo's `main` branch.
Written for a future Claude session that has **no memory** of how AppBox was made — read all of it before acting.

## 0. Quick start (details in the sections below)

1. Make sure the repo **HiMindAi/MyTools** is attached and cloned (§2), disk has ≥ 18 GB free.
2. Run the setup script in §3 once (about 1½–2 min; if your tool call times out, run it as a file in the background and poll). It leaves the toolchain in `/home/claude/appbox_home`.
3. `AB="python3 /home/claude/mytools/AppBox/AppBox.py --home /home/claude/appbox_home"`
4. `$AB new myapp --requirements ...` → write `frontend/` and `backend/main.py` under `/home/claude/appbox_home/projects/myapp/` → `$AB build myapp --target windows|android|desktop` → `$AB test myapp --paths / /api/yourroute`.
5. Zip / copy the result from `/home/claude/appbox_home/dist/` and send it with `SendUserFile` (or leave it in the folder the user named).
6. Tell the user honestly what you could and could not run (§6): you cannot run `.exe`/`.apk` files in the sandbox.

## 1. What it is

`AppBox/AppBox.py` (in the user's private GitHub repo **HiMindAi/MyTools**, branch `main`) is one Python file that turns a project with

- a **JavaScript/HTML frontend** (`frontend/`, optionally built by npm), and
- a **Python backend** (`backend/main.py`, a small HTTP server)

into a native app. Both are wrapped by a small C++ "container" (`AppBox/appbox_native/container.cpp`, embedded in `AppBox.py`) that serves the frontend, proxies `/api/*` to the Python backend, and shows it in a window:

| Target | Output | How Python is provided | Window |
|---|---|---|---|
| `windows` | `NAME.exe` + `app/` folder | **bundled** embeddable CPython 3.12 in `app/python/` (the PC needs no Python) | WebView2 (preinstalled on Windows 10/11); GUI-subsystem exe, no console window |
| `desktop` (= this machine, Linux here) | `NAME` binary | system `python3` | none in the sandbox (prints a URL) |
| `android` | `app-debug.apk` (debug-signed) | CPython 3.14 embedded in the app (`arm64-v8a` default, `x86_64` for emulators) | Android WebView |

**AppBox.pt** is the toolchain bundle, ~3.3 GB: JDK 17, Gradle 8.9 + a warmed Gradle cache, Android SDK/NDK 26 + CMake, llvm-mingw (Windows cross compiler), Python for Windows and Android (both ABIs), webview headers/WebView2 SDK, for **both Windows and Linux hosts**. It is a zip. It lives on GitHub as **50 MB shards** attached to the release **`appbox-latest`** of HiMindAi/MyTools (about 70 files: `AppBox.pt.0000 … .00NN`, `AppBox.pt.manifest.json` with sha256 of every piece, `bootstrap_report.json`).

It exists because the sandbox cannot reach python.org, Google, Gradle, Adoptium or nuget, so nothing can be downloaded here; everything is pulled from GitHub instead. **Never run `AppBox.py bootstrap` in the sandbox** — it will just fail on blocked hosts.

## 2. Sandbox facts that matter

- GitHub is reachable only through `gh api` (REST) and `git` over the proxy. **GraphQL is blocked**: `gh release view` and similar fail with 403 — use `gh api repos/HiMindAi/MyTools/...` (and `gh run list/view --json ...`, which work). The Actions artifact-zip host is blocked too, so CI results must be read from job logs, not artifacts.
- The repo is private. If it is not attached to the session, call the `add_repo` tool (`owner=HiMindAi`, `repo=MyTools`, access `read`; `push` if you must commit), then clone exactly as its result says (`git clone --depth 1 https://github.com/HiMindAi/mytools /home/claude/mytools`, generous timeout, one clone at a time), then call `register_repo_root`.
- **Disk is limited.** Setup peaks at about **+14 GB** over what is used now (shards 3.3 + joined file 3.3 + unpacked ~9); after cleanup ~10 GB stay used by `appbox_home`. Require **18 GB free** as a safety margin; check `df -h /home/claude /tmp` first and delete old scratch dirs. The setup script deletes the shards and `AppBox.pt` once unpacked.
- Not installed in the sandbox: `/usr/bin/time`, `bc` (use `date +%s.%N` and python for timing), Wine, an Android emulator/adb device: you can build APKs and Windows .exe files here but **cannot run them**. See §6.
- Python here is 3.13; `python3 AppBox.py ...` is always the way to run it.

## 3. One-time setup per session (about 2 minutes)

Do this once; `/home/claude/appbox_home` then persists for the session. Skip it if `python3 /home/claude/mytools/AppBox/AppBox.py --home /home/claude/appbox_home doctor` already prints `"toolchain_hosts": ["windows", "linux"]`. (If it prints `[]`, a stale empty home exists: `rm -rf /home/claude/appbox_home` and run the setup.)

```bash
set -e
REPO=/home/claude/mytools            # the clone (see §2)
W=/home/claude/appbox_work           # temporary download area
export AB_HOME=/home/claude/appbox_home
df -h /home/claude | tail -1         # need >= 18 GB free
rm -rf $W && mkdir -p $W/shards && cd $W/shards

# 1. list the release assets and download them 4 at a time (~1 min)
gh api repos/HiMindAi/MyTools/releases/tags/appbox-latest -q '.assets[]|"\(.id) \(.name)"' > ../assets.txt
dl(){ for t in 1 2 3; do gh api repos/HiMindAi/MyTools/releases/assets/$1 -H "Accept: application/octet-stream" > $2.tmp 2>/dev/null && mv $2.tmp $2 && return 0; sleep 3; done; echo "FAILED $2"; }
export -f dl
xargs -P 4 -L 1 bash -c 'dl $0 $1' < ../assets.txt
test "$(ls | wc -l)" = "$(wc -l < ../assets.txt)" && echo "all $(ls | wc -l) files downloaded"

# 2. reassemble (verifies every piece + the whole file by sha256; refuses if anything is missing/corrupt)
python3 $REPO/AppBox/AppBox.py join . --out $W/AppBox.pt

# 3. unpack the toolchain into $AB_HOME (first run only), then free the disk
python3 $REPO/AppBox/AppBox.py --pt $W/AppBox.pt --home $AB_HOME doctor
rm -rf $W
```

If a piece prints `FAILED`, rerun the whole script (it starts clean). If `gh api` answers 404 for the release, the bundle has not been built — go to §8.

`doctor` should show `java`, `gradle`, `android_sdk`, `python_android` (3.14), `window_support.windows: true`, `gradle_cache_warm: true`.

Use this alias for everything below:

```bash
AB="python3 /home/claude/mytools/AppBox/AppBox.py --home /home/claude/appbox_home"
```

Always run the script **from the repo clone** (`git -C /home/claude/mytools pull` first if it may be stale). The script and the toolchain bundle are separate: changing `AppBox.py` never requires rebuilding `AppBox.pt`.

## 4. Building an app

Project layout (created by `$AB new`; `$AB_HOME/projects/NAME/`):

```
app.json            {"name","frontend","backend","python"}  — AppBox sets "python" per target; leave it
requirements.txt    Python packages for the backend, one per line
frontend/           static files served at /  (index.html is the SPA fallback). If it has package.json, `npm install` + `npm run build` run
                    first and the build must output into frontend/ (or call set_frontend_dir)
backend/main.py     any Python script that serves HTTP on 127.0.0.1:$APPBOX_PORT
```

Backend contract (the template `backend/main.py` is a working example, but it **ignores the data dir** — see below): read the port from env **`APPBOX_PORT`**, listen on **127.0.0.1** only, answer under `/api/...` (the container forwards every `/api/*` request, GET and POST, with bodies). Persistent files go in the folder named by env **`APPBOX_DATA_DIR`** — never next to the code (Android's app folder is read-only/private, and a build overwrites the app folder):

```python
import os, json
DATA = os.environ["APPBOX_DATA_DIR"]; os.makedirs(DATA, exist_ok=True)
NOTES = os.path.join(DATA, "notes.json")
```

**Where data lives:** desktop `dist/NAME-linux/app/data/`, Windows `NAME-windows/app/data/` next to the exe (on the PC, next to wherever the user unzipped it), Android `files/app/data/` inside the app. Data survives container restarts but **a rebuild recreates `dist/NAME-*/` and deletes it** — copy it out first if you need it.

Frontend code calls the backend with relative URLs (`fetch('/api/notes')`). Python packages must be pure-Python or have wheels for the target (see §7).

```bash
$AB new myapp --requirements six requests        # creates the template project (--requirements is optional; the template's index.html/app.js/main.py are just a hello-world to overwrite); then edit files with Write/Edit under $AB_HOME/projects/myapp/
$AB build myapp --target desktop                 # Linux binary (this sandbox)
$AB build myapp --target windows                 # cross-compiles myapp.exe + bundles Python 3.12 and win_amd64 wheels
$AB build myapp --target android                 # arm64-v8a APK (real phones)
$AB build myapp --target android --abi x86_64    # APK for emulators
```

Notes:
- `--target all` = desktop + android(arm64) only. **Windows must be asked for explicitly.**
- `build` installs npm/pip dependencies unless you pass `--no-install` (only use that for a project with no requirements and no package.json). pip and npm reach their registries through the sandbox proxy.
- The command prints JSON **nested under a target key**: `{"desktop": {"success": ..., "steps": {...}}}` (also for `--target windows`) or `{"android": {"built": ..., "success": ..., "steps": {...}}}`. Read `out["desktop"]["success"]`, not `out["success"]`. On failure read `stderr` of the failing step (`steps.compile`, `steps.gradle`, `steps.python`, `steps.frontend`).
- Outputs: `$AB_HOME/dist/myapp-windows/` (`myapp.exe`, `WebView2Loader.dll`, `app/` containing `python/`, `frontend/`, `backend/`, `pylib/`), `$AB_HOME/dist/myapp-linux/`, `$AB_HOME/dist/myapp-android/app/build/outputs/apk/debug/app-debug.apk` (`myapp-android-x86_64/...` for the x86_64 one).
- Typical times: desktop/Windows 3–10 s, first Android build ~20 s (offline Gradle cache).

## 5. Running and testing

```bash
$AB test myapp --paths / /api/notes   # starts the Linux build headless, GETs each path, expects 200 on all; prints bodies + backend_log
$AB test myapp                        # same with the template's routes only: / and /api/hello (reports success:false for a custom backend without /api/hello)
$AB test myapp --window               # real native window (only meaningful on a Windows PC; CI does it on a Windows runner)
$AB test-android myapp --abi x86_64   # installs on a running emulator/device via adb (NOT possible in the sandbox; used in CI)
$AB doctor                            # shows which tools were found
```

`test` only does GETs. To exercise POST routes, restarts or anything else, use these helpers (absolute paths; always stop the container afterwards):

```bash
D=/home/claude/appbox_home/dist/myapp-linux
ab_start(){ $D/myapp --app-dir $D/app --headless > /tmp/run.out 2>&1 & PID=$!
  for i in $(seq 40); do grep -q APPBOX_READY /tmp/run.out && break; kill -0 $PID 2>/dev/null || break; sleep 0.25; done
  URL=$(grep -o 'http://127.0.0.1:[0-9]*/' /tmp/run.out | head -1); echo "URL=$URL"; }
ab_stop(){ kill $PID 2>/dev/null; sleep 1; kill -9 $PID 2>/dev/null; }

ab_start
curl -s -X POST -H 'Content-Type: application/json' -d '{"text":"hi"}' ${URL}api/notes
curl -s ${URL}api/notes
ab_stop; cat $D/app/data/backend.log
```

**When the backend is broken** (exception at import, crash, wrong port) the container does not hang: it exits with **code 1 within a fraction of a second** (0.06 s measured) when the Python process dies, or after 30 s if the backend runs but never opens `APPBOX_PORT`. It prints `appbox: backend did not start ...` plus the last 4 KB of `backend.log` (with the Python traceback) to **stderr** (`/tmp/run.out` above; stdout stays empty and there is no `APPBOX_READY`). `backend.log` is recreated on every start, so it always holds the latest run only. To reproduce a failure deliberately, edit `projects/NAME/backend/main.py` and **rebuild** (the dist copy is a snapshot), then run the helpers.

## 6. What you can and cannot verify here — tell the user honestly

Verified in the sandbox: it compiles; the Linux desktop build runs and serves frontend + backend (`test`, plus your own curl calls); the Windows bundle contains `myapp.exe`, `app/python/python.exe` + `python312._pth`, and your `pylib`; the APK builds and contains the `.so` libraries, the Python stdlib and your packages.

**Not runnable in the sandbox:** the `.exe` and the `.apk`. When AppBox was created, CI (GitHub Actions workflow `build-appbox.yml`) proved the *demo* app runs for real: native Windows build + headless run + real WebView2 window on a Windows runner, and the x86_64 APK installed, launched four times and rotated on an Android emulator, serving the page and `/api/hello` from the bundled Python (3.12.8 on Windows, 3.14.2 on Android). The arm64 APK has not been run on a phone. Say so: "built and compiled; the same code path was verified on an emulator / Windows runner with the demo app; I could not run *your* build here". If the user's app is critical, offer to extend the CI tests to it (§8).

## 7. Debugging and known limits

- **Backend logs:** the backend's stdout/stderr go to `<app>/data/backend.log` (Windows: `app\data\` next to the exe; Android: `files/app/data/backend.log`, readable with `adb shell run-as PKG cat ...`). The container prints the last 4 KB of it when the backend fails to start (stderr; logcat tag `AppBox` on Android). `test` includes `backend_log` in its result. Your backend should `print(..., flush=True)` or log to stderr.
- **Windows backend** runs `app/python/python.exe` (bundled; its `._pth` file lists `../pylib`, `../backend`, `..`). `PYTHONPATH` is ignored by embeddable Python, so do not rely on it.
- **Android** runs Python inside the app process (`libpython3.14.so`), started once per process; activity recreation (rotation, locale change) does not restart it. Only pure-Python packages and packages with an Android wheel for `android_24_arm64_v8a` / `x86_64` work. `pip` runs with `--only-binary=:all:`; if it fails for a package, tell the user that package has no Android wheel instead of retrying.
- The APK is **debug-signed**: sideload only (user must allow unknown sources). Release signing / Play Store is not implemented. The Windows exe is **unsigned** (SmartScreen may warn).
- A desktop window exists only for the Windows target in this setup; the Linux sandbox build has none.
- `bootstrap_report.json` (inside the release) lists the bundle's self-test results; full command logs of failing steps would be in `$AB_HOME/logs/`.
- Do **not** commit toolchain files to git, and keep the repo/release private (Google's Android SDK license forbids redistributing the SDK/NDK).

## 8. Delivering results and rebuilding the bundle

Deliver with `SendUserFile` (the user cannot see the sandbox):

```bash
cd $AB_HOME/dist && zip -qr myapp-windows.zip myapp-windows          # ~12 MB for a small app; the user unzips and double-clicks myapp.exe
cp myapp-android/app/build/outputs/apk/debug/app-debug.apk myapp.apk # ~8.5 MB
```

Tell the user: Windows needs nothing installed (WebView2 ships with Windows 10/11); Android needs "install unknown apps". Never send the whole `dist` folder or the toolchain.

**CI workflow** `build-appbox-pt` (file `.github/workflows/build-appbox.yml`, run manually; it lives on `main`):

```bash
gh workflow run build-appbox.yml --ref main -R HiMindAi/MyTools                       # full: build + shard + publish release (~10 min) + tests
gh workflow run build-appbox.yml --ref <branch> -f tests_only=true -R HiMindAi/MyTools # only the Windows + Android tests, against the existing release (~8 min)
gh run list -R HiMindAi/MyTools --workflow build-appbox.yml --limit 1                  # poll until completed
gh run view <id> -R HiMindAi/MyTools --json status,conclusion,jobs -q '.status, (.jobs[]|"\(.name) \(.conclusion)")'
```

A full run needs rebuilding only if the release is missing or the toolchain must change (new NDK/Python/JDK version, new host). All jobs (`build`, `test-android`, `test-windows`) should end `success`. The Android job runs the demo app on an AOSP x86_64 emulator four times (each: install, launch, GET `/` and `/api/hello`, rotate) and prints diagnostics for any failure; the Windows job builds natively on Windows, runs headless and with a real window, and builds the Android APK on a Windows host. To read why a job failed: `gh api repos/HiMindAi/MyTools/actions/jobs/<jobid>/logs | sed 's/^[0-9T:.-]*Z //'` (job ids: `gh api repos/HiMindAi/MyTools/actions/runs/<id>/jobs -q '.jobs[]|"\(.id) \(.name)"'`). Do not download the release while a full build is running (it is deleted and recreated at the end). Test jobs use the `AppBox.py` from the ref you dispatch, so you can test script changes without rebuilding the bundle.

If the user wants to build on their own Windows PC instead: they download all release files into one folder, run `python AppBox.py join <folder> --out AppBox.pt`, then `python AppBox.py --pt AppBox.pt --home C:\ab build myapp --target windows` (keep the home path short; `python AppBox.pt <cmd>` directly only works on Python ≥ 3.13).

## 9. Editing AppBox itself

If you change the C++ container, edit `AppBox/appbox_native/container.cpp` and run `python3 AppBox/embed_container.py` (it re-embeds the source into `AppBox.py`; the script ships the embedded copy). Compile-check with `g++ -std=c++17 -Wall -pthread` (also `-DAPPBOX_LIBRARY` for the Android flavour). Test the Windows variant here by building a demo with `--target windows`, but real behaviour only shows in the CI jobs (§8). Work on a branch, push it, dispatch the workflow with `tests_only=true` on that branch, and change `main` only when the user asks.
