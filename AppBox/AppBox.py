"""AppBox.py: build JavaScript-frontend + Python-backend apps inside a native C++ container (Windows, Linux, macOS, Android).
Run `python AppBox.py` with no arguments to download every tool and write AppBox.pt.
Contains CodeBox, extracted from MAGICBox.py as a standalone module (no torch, no LM needed).

Model-driven methods (generate_and_run, act, expert) and the GGUI helpers need the rest of MAGICBox
and are left in place but will raise NameError/AttributeError if called here.
"""
from __future__ import annotations
import base64, contextlib, hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, time, uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

try:
    import psutil
except Exception:
    psutil = None


class _Module:                       # stand-in for torch.nn.Module
    def __init__(self, *a, **k):
        pass


class nn:
    Module = _Module


def magic_hook(*a, **k):             # stand-in: the original wires calls into MAGICBox's event bus
    return lambda fn: fn


def top_is_open() -> bool:
    return False


def top_emit(**k) -> None:
    pass


def _json_default(obj: Any):
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode("ascii")
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


def _mprompt(models, name: str, fallback: str) -> str:
    return fallback


# ---- verbatim from MAGICBox.py (FileManager .. CodeBox.summary) ----
class FileManager:
    def __init__(self, base_dir: str):
        self.base_dir = os.path.abspath(base_dir)
        self.global_dir = os.path.join(self.base_dir, "global_data")
        os.makedirs(self.global_dir, exist_ok=True)

    def abs_path(self, path: str) -> str:
        return os.path.abspath(path)

    def copy_to_global(self, src: str, dest_name: Optional[str] = None) -> str:
        dest_name = dest_name or os.path.basename(src)
        dest = os.path.join(self.global_dir, dest_name)
        if os.path.abspath(src) == os.path.abspath(dest):
            return dest
        if not os.path.exists(dest):
            shutil.copy2(src, dest)
        return dest

    def write_bytes_to_global(self, data: bytes, dest_name: str) -> str:
        dest = os.path.join(self.global_dir, dest_name)
        with open(dest, "wb") as f:
            f.write(data)
        return dest

    def hardlink_or_copy(self, src: str, dst: str):
        try:
            os.link(src, dst)
        except Exception:
            shutil.copy2(src, dst)

    def atomic_replace(self, src_tmp: str, dest: str):
        os.replace(src_tmp, dest)

    def compute_sha256(self, path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()



# ===========================================================================
# CodeBox — isolated, supervised execution of (model-written) Python
# ===========================================================================

class CodeBoxError(Exception):
    pass


class AssetNotFoundError(CodeBoxError):
    pass


class RunnerCacheError(CodeBoxError):
    pass


class LRUCache:
    def __init__(self, capacity: int = 2):
        self.capacity = max(1, int(capacity))
        self._d: OrderedDict = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key):
        with self._lock:
            if key not in self._d:
                return None
            self._d.move_to_end(key)
            return self._d[key]

    def put(self, key, value):
        with self._lock:
            self._d[key] = value
            self._d.move_to_end(key)
            while len(self._d) > self.capacity:
                self._d.popitem(last=False)

    def keys(self):
        with self._lock:
            return list(self._d.keys())

    def clear(self):
        with self._lock:
            self._d.clear()


_IDENT_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ID_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_ENV_PASS = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "TEMP", "TMP", "LANG", "LC_ALL", "LD_LIBRARY_PATH")


def scrubbed_env(working_dir: str, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Child processes get a minimal environment: no API keys, tokens or cloud credentials from the parent."""
    env = {k: os.environ[k] for k in _ENV_PASS if k in os.environ}
    env.update({"PYTHONPATH": working_dir, "CODEBOX_ASSETS_DIR": working_dir, "HOME": working_dir,
                "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
                "NO_PROXY": "*"})
    env.update(extra or {})
    return env


def _kill_tree(proc: "subprocess.Popen") -> None:
    try:
        if psutil is not None:
            parent = psutil.Process(proc.pid)
            kids = parent.children(recursive=True)
            for k in kids:
                try:
                    k.kill()
                except Exception:
                    pass
            parent.kill()
        elif os.name != "nt":
            os.killpg(os.getpgid(proc.pid), 9)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


_LOADER_CODE = r'''
import os, json

def load_asset(alias):
    """Return the asset registered under `alias`: parsed JSON for 'json', a tensor dict for 'safetensors'/'pt'
    (needs torch/safetensors in the environment), otherwise the file path."""
    d = os.environ.get("CODEBOX_ASSETS_DIR")
    if not d:
        raise RuntimeError("CODEBOX_ASSETS_DIR not set")
    with open(os.path.join(d, "assets.json"), "r", encoding="utf-8") as f:
        reg = json.load(f)
    e = reg.get(alias)
    if not e:
        raise KeyError("asset %r not found" % alias)
    path = os.path.join(d, os.path.basename(e["source_path"]))
    if not os.path.exists(path):
        path = e["source_path"]
    t = e.get("type", "bin")
    if t == "json":
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    if t == "safetensors":
        from safetensors.torch import load_file
        return load_file(path)
    if t == "pt":
        import torch
        return torch.load(path, map_location="cpu", weights_only=True)
    return path
'''


class CodeBox(nn.Module):
    """
    Runs Python in a child process (or a container) with a scrubbed environment, hard timeout, memory cap, process-tree
    kill and capped output.  Registries are plain JSON (no pickles).  `generate_and_run` lets the code model write,
    execute and repair a program from a task description.

    sandbox: "none"   - child process in a venv (resource-supervised, scrubbed env; NOT a security boundary)
             "docker" - container with --network none, memory/cpu/pids limits, read-only root (needs docker)
             "auto"   - docker when the CLI is available, otherwise "none"
    Model-written code should run with sandbox="docker"; "none" is for code you wrote or reviewed.
    """

    ASSET_SCHEMA_VERSION = 2
    RUNTIME_SCHEMA_VERSION = 2

    def __init__(self, base_dir: str = "./codebox_storage", runner_cache_capacity: int = 2, self_persist: bool = True,
                 sandbox: str = "auto", docker_image: str = "python:3.11-slim", max_output_chars: int = 20000,
                 default_timeout: int = 30, default_ram_mb: int = 2048):
        super().__init__()
        self.self_persist, self._dirty = self_persist, False
        self.base_dir = os.path.abspath(base_dir)
        self.envs_dir = os.path.join(self.base_dir, "envs")
        self.file_manager = FileManager(self.base_dir)
        os.makedirs(self.envs_dir, exist_ok=True)
        self.max_output_chars, self.default_timeout, self.default_ram_mb = max_output_chars, default_timeout, default_ram_mb
        self.docker_image = docker_image
        have_docker = self._docker_ready()
        if sandbox == "docker" and not have_docker:
            raise CodeBoxError("sandbox='docker' requested but docker is not usable (CLI missing or the daemon is not running)")
        self.sandbox = ("docker" if have_docker else "none") if sandbox == "auto" else sandbox
        if self.sandbox not in ("none", "docker"):
            raise ValueError("sandbox must be 'none', 'docker' or 'auto'")
        self.env_dic: Dict[str, Dict[str, Any]] = {}
        self.code_bank: Dict[str, Dict[str, Any]] = {}
        self.asset_registry: Dict[str, Dict[str, Any]] = {}
        self.last_action: Optional[str] = None
        self.actions: Dict[str, Dict[str, Any]] = {}          # built programs (ActionExpert), runnable by name
        self.gui_python = sys.executable
        self.expert_kwargs: Dict[str, Any] = {}
        self._experts: Dict[int, Any] = {}
        self._gui_procs: List[Any] = []
        self._lock = threading.RLock()
        self._load_registry()
        self._load_runtime_state()
        self._runner_cache = LRUCache(runner_cache_capacity)
        self._ensure_loader_template()

    @staticmethod
    def _docker_ready() -> bool:
        """True only if the docker CLI exists AND the daemon answers (Docker Desktop installed but not running is common)."""
        if shutil.which("docker") is None:
            return False
        try:
            return subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, timeout=8).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    # ── registries (JSON, atomic) ────────────────────────────────────────
    def _registry_path(self) -> str:
        return os.path.join(self.file_manager.global_dir, "assets.json")

    def _runtime_path(self) -> str:
        return os.path.join(self.file_manager.global_dir, "runtime.json")

    def _write_json(self, path: str, obj: Any) -> None:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, default=_json_default)
        self.file_manager.atomic_replace(tmp, path)

    def _read_json(self, path: str) -> Any:
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            shutil.move(path, path + f".corrupt.{int(time.time())}")
            return None

    def _persist_registry(self) -> None:
        if not self.self_persist:
            self._dirty = True
            return
        self._write_json(self._registry_path(), self.asset_registry)

    def _persist_runtime_state(self) -> None:
        if not self.self_persist:
            self._dirty = True
            return
        self._write_json(self._runtime_path(), {"schema_version": self.RUNTIME_SCHEMA_VERSION,
                                                "env_dic": self.env_dic, "code_bank": self.code_bank,
                                                "actions": self.actions})

    def _load_registry(self) -> None:
        reg = self._read_json(self._registry_path())
        self.asset_registry = reg if isinstance(reg, dict) else {}

    def _load_runtime_state(self) -> None:
        p = self._read_json(self._runtime_path()) or {}
        self._adopt(p.get("env_dic"), p.get("code_bank"), p.get("actions"))

    def _adopt(self, envs, bank, actions=None) -> None:
        self.actions = {k: v for k, v in (actions or {}).items() if isinstance(v, dict) and os.path.exists(v.get("path", ""))}
        self.env_dic = {k: v for k, v in (envs or {}).items() if isinstance(v, dict) and os.path.isdir(v.get("path", ""))}
        self.code_bank = {k: v for k, v in (bank or {}).items()
                          if v.get("venv_id") in self.env_dic and os.path.exists(v.get("filepath", ""))}

    def export_state(self) -> Dict[str, Any]:
        return {"version": 2, "assets": self.asset_registry, "env_dic": self.env_dic, "code_bank": self.code_bank,
                "actions": self.actions, "sandbox": self.sandbox}

    def import_state(self, payload: Mapping[str, Any]) -> None:
        self.asset_registry = dict(payload.get("assets", {}) or {})
        self._adopt(payload.get("env_dic"), payload.get("code_bank"), payload.get("actions"))
        self._dirty = False

    # ── assets ───────────────────────────────────────────────────────────
    @staticmethod
    def _check_id(name: str, what: str = "id") -> str:
        if not isinstance(name, str) or not _ID_RX.match(name):
            raise ValueError(f"invalid {what} {name!r}: use letters, digits, '_', '-', '.' (max 64)")
        return name

    @magic_hook("compile_box", kind="asset_op")
    def register_asset(self, alias: str, file_path: Optional[str] = None, asset_type: str = "bin",
                       metadata: Optional[Dict] = None, embed_bytes: Optional[bytes] = None, force: bool = False) -> Dict[str, Any]:
        self._check_id(alias, "alias")
        metadata = metadata or {}
        with self._lock:
            if embed_bytes is not None:
                name = f"{alias}.embedded"
                dest = self.file_manager.write_bytes_to_global(embed_bytes, name)
                entry = {"source_path": dest, "type": asset_type, "metadata": metadata, "embedded": True, "bytes_name": name,
                         "sha256": self.file_manager.compute_sha256(dest), "registered_at": time.time()}
            else:
                if not file_path:
                    raise ValueError("Provide either file_path or embed_bytes")
                dest = self.file_manager.copy_to_global(os.path.abspath(file_path), dest_name=os.path.basename(file_path))
                sha = self.file_manager.compute_sha256(dest)
                old = self.asset_registry.get(alias)
                if old and old.get("sha256") == sha and not force:
                    return old
                entry = {"source_path": dest, "type": asset_type, "metadata": metadata, "embedded": False,
                         "sha256": sha, "registered_at": time.time()}
            self.asset_registry[alias] = entry
            self._persist_registry()
        if top_is_open():
            top_emit(source="compile_box", kind="asset_op", function="CodeBox.register_asset",
                     payload={"op": "register", "alias": alias, "asset_type": asset_type, "total_assets": len(self.asset_registry)})
        return entry

    @magic_hook("compile_box", kind="asset_op")
    def unregister_asset(self, alias: str) -> None:
        with self._lock:
            if self.asset_registry.pop(alias, None) is not None:
                self._persist_registry()

    def resolve_asset_path(self, alias: str) -> str:
        e = self.asset_registry.get(alias)
        if not e:
            raise AssetNotFoundError(alias)
        return e["source_path"]

    def _ensure_loader_template(self) -> None:
        p = os.path.join(self.file_manager.global_dir, "_codebox_loader.py")
        if not os.path.exists(p) or open(p, encoding="utf-8").read() != _LOADER_CODE:
            with open(p, "w", encoding="utf-8") as f:
                f.write(_LOADER_CODE)

    def _sync_required_assets(self, working_dir: str, required: Optional[Sequence[str]] = None) -> None:
        """Mount only the requested assets (all, if none are named) next to the script, plus the JSON registry."""
        aliases = list(required) if required is not None else list(self.asset_registry)
        sub = {a: self.asset_registry[a] for a in aliases if a in self.asset_registry}
        fd, tmp = tempfile.mkstemp(dir=working_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(sub, f)
        os.replace(tmp, os.path.join(working_dir, "assets.json"))
        for e in sub.values():
            src = e["source_path"]
            tgt = os.path.join(working_dir, os.path.basename(src))
            if not os.path.exists(tgt):
                try:
                    self.file_manager.hardlink_or_copy(src, tgt)
                except Exception:
                    shutil.copy2(src, tgt)

    def _inject_loader_into_env(self, src_dir: str) -> None:
        shutil.copy2(os.path.join(self.file_manager.global_dir, "_codebox_loader.py"), os.path.join(src_dir, "_codebox_loader.py"))

    # ── venvs ────────────────────────────────────────────────────────────
    def _get_python_bin(self, venv_path: str) -> str:
        return os.path.join(venv_path, "Scripts", "python.exe") if os.name == "nt" else os.path.join(venv_path, "bin", "python")

    @magic_hook("compile_box", kind="venv_op")
    def create_venv(self, venv_id: str, requirements: Optional[List[str]] = None) -> str:
        self._check_id(venv_id, "venv_id")
        with self._lock:
            path = os.path.join(self.envs_dir, venv_id)
            if venv_id not in self.env_dic:
                subprocess.run([sys.executable, "-m", "venv", path], check=True, capture_output=True)
                os.makedirs(os.path.join(path, "src"), exist_ok=True)
                self.env_dic[venv_id] = {"path": path, "packages": []}
            self._inject_loader_into_env(os.path.join(path, "src"))
            if requirements:
                self.install_packages(venv_id, requirements)
            self._persist_runtime_state()
        return path

    @staticmethod
    def _check_requirement(pkg: str) -> str:
        if not isinstance(pkg, str) or pkg.startswith("-") or any(c in pkg for c in " \t\n;&|`$<>\"'\\"):
            raise ValueError(f"refusing requirement {pkg!r} (options, URLs-with-spaces and shell characters are not allowed)")
        return pkg

    def install_packages(self, venv_id: str, packages: List[str]) -> None:
        pkgs = [self._check_requirement(p) for p in packages]
        if venv_id not in self.env_dic:
            self.create_venv(venv_id)
        py = self._get_python_bin(self.env_dic[venv_id]["path"])
        r = subprocess.run([py, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *pkgs],
                           capture_output=True, text=True, timeout=900)
        if r.returncode != 0:
            raise CodeBoxError(f"pip install failed: {(r.stderr or r.stdout)[-800:]}")
        with self._lock:
            have = set(self.env_dic[venv_id]["packages"])
            self.env_dic[venv_id]["packages"] += [p for p in pkgs if p not in have]
            self._persist_runtime_state()

    def export_venv(self, venv_id: str) -> str:
        if venv_id not in self.env_dic:
            raise ValueError(f"Environment '{venv_id}' does not exist.")
        py = self._get_python_bin(self.env_dic[venv_id]["path"])
        res = subprocess.run([py, "-m", "pip", "freeze"], capture_output=True, text=True)
        return json.dumps({"venv_id": venv_id, "pip_freeze": res.stdout.splitlines(),
                           "metadata": {k: v for k, v in self.env_dic[venv_id].items() if k != "path"}}, indent=2)

    def import_venv(self, manifest_json: str) -> None:
        m = json.loads(manifest_json)
        self.create_venv(m["venv_id"], requirements=m.get("pip_freeze") or None)

    # ── supervised execution ─────────────────────────────────────────────
    def _cap(self, s: str) -> str:
        if len(s) <= self.max_output_chars:
            return s
        h = self.max_output_chars // 2
        return s[:h] + f"\n...[{len(s) - self.max_output_chars} chars truncated]...\n" + s[-h:]

    def _execute_supervised(self, python_bin: str, script_path: str, working_dir: str, timeout: Optional[int] = None,
                            max_ram_mb: Optional[int] = None, required_assets: Union[List[str], None, bool] = None,
                            sandbox: Optional[str] = None, env_extra: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
        timeout = timeout or self.default_timeout
        max_ram_mb = max_ram_mb or self.default_ram_mb
        sandbox = sandbox or self.sandbox
        if required_assets is not False:               # False = this directory is not an asset mount (ActionExpert work dirs)
            self._sync_required_assets(working_dir, required_assets)
        script_name = os.path.basename(script_path)
        cname = None
        if sandbox == "docker":
            cname = f"codebox_{uuid.uuid4().hex[:12]}"
            cmd = ["docker", "run", "--rm", "--name", cname, "--network", "none", "--memory", f"{max_ram_mb}m",
                   "--memory-swap", f"{max_ram_mb}m", "--cpus", "1", "--pids-limit", "256", "--read-only",
                   "--tmpfs", "/tmp:rw,size=256m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "-v", f"{working_dir}:/work:rw", "-w", "/work", "-e", "PYTHONPATH=/work",
                   "-e", "CODEBOX_ASSETS_DIR=/work", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
                   *[x for k, v in (env_extra or {}).items() for x in ("-e", f"{k}={v}")],
                   self.docker_image, "python", f"/work/{script_name}"]
            env = None
        else:
            cmd = [python_bin, script_path]
            env = scrubbed_env(working_dir, env_extra)
        kw: Dict[str, Any] = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kw["start_new_session"] = True
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                cwd=working_dir, env=env, **kw)
        alarms: List[str] = []
        bufs: Dict[str, bytearray] = {"out": bytearray(), "err": bytearray()}
        cap_bytes = self.max_output_chars * 4

        def pump(stream, key):
            for chunk in iter(lambda: stream.read(8192), b""):
                if len(bufs[key]) < cap_bytes:
                    bufs[key] += chunk[: cap_bytes - len(bufs[key])]

        readers = [threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True)]
        for t in readers:
            t.start()
        stop = threading.Event()

        def monitor():
            if psutil is None or sandbox == "docker":
                return
            try:
                p = psutil.Process(proc.pid)
                while not stop.is_set() and proc.poll() is None:
                    try:
                        rss = p.memory_info().rss + sum(c.memory_info().rss for c in p.children(recursive=True))
                    except psutil.NoSuchProcess:
                        break
                    if rss / 1048576 > max_ram_mb:
                        alarms.append(f"RESOURCE KILL: memory exceeded ({rss / 1048576:.0f}MB > {max_ram_mb}MB)")
                        _kill_tree(proc)
                        break
                    stop.wait(0.2)
            except Exception:
                pass

        mt = threading.Thread(target=monitor, daemon=True)
        mt.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            alarms.append(f"RESOURCE KILL: timed out after {timeout}s")
            _kill_tree(proc)
            if cname:
                subprocess.run(["docker", "kill", cname], capture_output=True)
            proc.wait()
        finally:
            stop.set()
        for t in readers:
            t.join(timeout=2)
        out = self._cap(bytes(bufs["out"]).decode("utf-8", "replace").strip())
        err = self._cap(bytes(bufs["err"]).decode("utf-8", "replace").strip())
        killed = any("KILL" in a for a in alarms)
        return {"stdout": out, "stderr": err, "success": proc.returncode == 0 and not killed, "exit_code": proc.returncode,
                "technical_alarms": alarms, "sandbox": sandbox}

    def _emit(self, kind: str, fn: str, result: Dict[str, Any], **extra) -> None:
        if top_is_open():
            top_emit(source="compile_box", kind=kind, function=fn,
                     payload={"success": result.get("success", False), "exit_code": result.get("exit_code"),
                              "stdout_chars": len(result.get("stdout") or ""), "stderr_chars": len(result.get("stderr") or ""),
                              "alarms": result.get("technical_alarms") or [], "sandbox": result.get("sandbox"), **extra})

    @magic_hook("compile_box", kind="code_exec")
    def run_code(self, code_block: str, venv_id: str = "default", requirements: Optional[List[str]] = None,
                 timeout: Optional[int] = None, max_ram_mb: Optional[int] = None,
                 required_assets: Optional[List[str]] = None, sandbox: Optional[str] = None) -> Dict[str, Any]:
        sandbox = sandbox or self.sandbox
        is_temp = False
        if requirements:
            venv_id = f"temp_{uuid.uuid4().hex[:12]}"
            self.create_venv(venv_id, requirements)
            is_temp = True
        else:
            self._check_id(venv_id, "venv_id")
            if sandbox == "none" and venv_id not in self.env_dic:
                self.create_venv(venv_id)
        if sandbox == "docker" and venv_id not in self.env_dic:
            # a container run only needs a scratch directory, not a venv
            work = os.path.join(self.base_dir, "scratch", venv_id)
            os.makedirs(work, exist_ok=True)
            src_dir, py = work, sys.executable
        else:
            meta = self.env_dic[venv_id]
            src_dir, py = os.path.join(meta["path"], "src"), self._get_python_bin(meta["path"])
        script = os.path.join(src_dir, f"_run_{uuid.uuid4().hex}.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(code_block)
        try:
            result = self._execute_supervised(py, script, src_dir, timeout, max_ram_mb, required_assets, sandbox)
        finally:
            with contextlib.suppress(OSError):
                os.remove(script)
            if is_temp:
                shutil.rmtree(self.env_dic[venv_id]["path"], ignore_errors=True)
                with self._lock:
                    self.env_dic.pop(venv_id, None)
                    self._persist_runtime_state()
        self._emit("code_exec", "CodeBox.run_code", result, venv_id=venv_id, code_chars=len(code_block))
        return result

    # ── saved scripts and DAG calls ──────────────────────────────────────
    def save_script(self, code_id: str, venv_id: str, source_code: str) -> None:
        self._check_id(code_id, "code_id")
        if not _IDENT_RX.match(code_id):
            raise ValueError("code_id must be a valid Python module name (it is imported by call_function)")
        if venv_id not in self.env_dic:
            self.create_venv(venv_id)
        src_dir = os.path.join(self.env_dic[venv_id]["path"], "src")
        path = os.path.join(src_dir, f"{code_id}.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(source_code)
        with self._lock:
            self.code_bank[code_id] = {"venv_id": venv_id, "filepath": path}
            self._inject_loader_into_env(src_dir)
            self._persist_runtime_state()

    @staticmethod
    def _parse_call(function_call: str) -> Tuple[str, Dict[str, Any]]:
        import ast
        try:
            expr = ast.parse(function_call.strip(), mode="eval").body
            if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Name) or expr.args:
                raise ValueError("use keyword arguments only, e.g. fn(a=1, b='x')")
            return expr.func.id, {k.arg: ast.literal_eval(k.value) for k in expr.keywords if k.arg}
        except Exception as e:
            raise ValueError(f"cannot parse function call: {e}")

    @magic_hook("compile_box", kind="dag_step")
    def call_function(self, code_id: Optional[str] = None, function_call: Optional[str] = None,
                      function_map: Optional[Dict[str, Any]] = None, timeout: Optional[int] = None,
                      max_ram_mb: Optional[int] = None, required_assets: Optional[List[str]] = None) -> Dict[str, Any]:
        if function_map is None:
            if not (code_id and function_call):
                raise ValueError("Provide either code_id + function_call, or function_map")
            fname, args = self._parse_call(function_call)
            function_map = {"step_1": {"code_id": code_id, "function": fname, "args": args, "output_var": "result"}}
        venv_ids = set()
        steps = []
        for step, d in function_map.items():
            c_id, f_name = d["code_id"], d["function"]
            out_var = d.get("output_var", f"out_{step}")
            for what, v in (("code_id", c_id), ("function", f_name), ("output_var", out_var)):
                if not isinstance(v, str) or not _IDENT_RX.match(v):
                    raise ValueError(f"invalid {what} {v!r} in step {step!r}: must be a Python identifier")
            if c_id not in self.code_bank:
                raise CodeBoxError(f"unknown code_id {c_id!r}")
            venv_ids.add(self.code_bank[c_id]["venv_id"])
            steps.append((str(step), c_id, f_name, d.get("args") or {}, out_var))
        if len(venv_ids) != 1:
            raise CodeBoxError("all steps of one pipeline must live in the same venv")
        meta = self.env_dic[venv_ids.pop()]
        src_dir, py = os.path.join(meta["path"], "src"), self._get_python_bin(meta["path"])
        spec = json.dumps([{"step": s, "mod": m, "fn": f, "args": a, "out": o} for s, m, f, a, o in steps], default=_json_default)
        wrapper = (
            "import json, sys, importlib\n"
            f"STEPS = json.loads({spec!r})\n"
            "ctx = {}\n"
            "def _res(v):\n"
            "    if isinstance(v, str) and v.startswith('$'):\n"
            "        return ctx[v[1:]]\n"
            "    if isinstance(v, dict): return {k: _res(x) for k, x in v.items()}\n"
            "    if isinstance(v, list): return [_res(x) for x in v]\n"
            "    return v\n"
            "for s in STEPS:\n"
            "    try:\n"
            "        ctx[s['out']] = getattr(importlib.import_module(s['mod']), s['fn'])(**{k: _res(v) for k, v in s['args'].items()})\n"
            "    except Exception as e:\n"
            "        print('Pipeline failed at %s: %s: %s' % (s['step'], type(e).__name__, e), file=sys.stderr); sys.exit(1)\n"
            "print(json.dumps(ctx, default=str))\n")
        wpath = os.path.join(src_dir, f"_dag_{uuid.uuid4().hex}.py")
        with open(wpath, "w", encoding="utf-8") as f:
            f.write(wrapper)
        try:
            result = self._execute_supervised(py, wpath, src_dir, timeout, max_ram_mb, required_assets, "none")
        finally:
            with contextlib.suppress(OSError):
                os.remove(wpath)
        self._emit("dag_step", "CodeBox.call_function", result, n_steps=len(steps))
        return result

    # ── runner cache / housekeeping ──────────────────────────────────────
    def get_runner(self, key: str):
        return self._runner_cache.get(key)

    def put_runner(self, key: str, runner_obj) -> None:
        self._runner_cache.put(key, runner_obj)

    def prune_cache(self, days_unused: int = 7, logger=None) -> int:
        cutoff, removed = time.time() - days_unused * 86400, 0
        keep = {"assets.json", "runtime.json", "_codebox_loader.py"} | {os.path.basename(e["source_path"]) for e in self.asset_registry.values()}
        try:
            with os.scandir(self.file_manager.global_dir) as it:
                for e in it:
                    try:
                        if e.is_file() and e.name not in keep and e.stat().st_mtime < cutoff:
                            os.remove(e.path); removed += 1
                    except OSError as ex:
                        if logger:
                            logger.warning("prune %s: %s", e.path, ex)
        except OSError:
            pass
        return removed

    # ── model-driven: write -> run -> repair ─────────────────────────────
    _CODE_SYSTEM = ("You write complete, self-contained Python 3 programs. Use only the standard library unless told "
                    "otherwise. The program must print its final answer to stdout. Reply with ONE ```python code block "
                    "and no prose.")

    @staticmethod
    def extract_code(text: str) -> str:
        text = _strip_think(text or "")
        blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text, flags=re.S | re.I)
        if blocks:
            return max(blocks, key=len).strip()
        m = re.search(r"```(?:python|py)?\s*\n(.*)$", text, flags=re.S | re.I)   # unterminated fence
        return (m.group(1) if m else text).strip()

    @staticmethod
    def _syntax_error(code: str) -> Optional[str]:
        import ast
        try:
            ast.parse(code)
            return None
        except SyntaxError as e:
            return f"SyntaxError: {e.msg} (line {e.lineno})"

    def generate_and_run(self, task: str, models: "MagicModels", max_rounds: int = 3, timeout: Optional[int] = None,
                         requirements: Optional[List[str]] = None, sandbox: Optional[str] = None,
                         venv_id: str = "default") -> Dict[str, Any]:
        """coder writes a program, it is run, and failures (syntax errors, tracebacks, empty output) are fed back
        for repair, up to `max_rounds` attempts. Returns the last attempt plus the whole history."""
        attempts: List[Dict[str, Any]] = []
        prompt = f"Task: {task}"
        result: Dict[str, Any] = {"stdout": "", "stderr": "", "success": False, "exit_code": None, "technical_alarms": []}
        code = ""
        for rnd in range(1, max(1, max_rounds) + 1):
            try:
                code = self.extract_code(models.code(prompt, system=_mprompt(models, "code.system", self._CODE_SYSTEM)))
            except Exception as e:
                result = {**result, "stderr": f"code model unavailable: {type(e).__name__}: {e}"}
                attempts.append({"round": rnd, "code": "", "error": result["stderr"]})
                break
            err = self._syntax_error(code) if code else "empty program"
            if err:
                result = {**result, "stderr": err, "success": False}
                attempts.append({"round": rnd, "code": code, "error": err})
                prompt = f"Task: {task}\n\nYour previous program:\n```python\n{code}\n```\nIt is invalid: {err}\nWrite the corrected full program."
                continue
            result = self.run_code(code, venv_id=venv_id, requirements=requirements, timeout=timeout, sandbox=sandbox)
            attempts.append({"round": rnd, "code": code, "success": result["success"], "stdout": result["stdout"][:500],
                             "stderr": result["stderr"][:500]})
            if result["success"] and result["stdout"].strip():
                break
            why = result["stderr"][-1200:] or ("the program printed nothing; it must print its answer" if result["success"] else "failed")
            prompt = (f"Task: {task}\n\nYour previous program:\n```python\n{code}\n```\nRunning it gave:\n{why}\n"
                      f"Write the corrected full program.")
        return {**result, "task": task, "code": code, "rounds": len(attempts), "attempts": attempts,
                "success": bool(result.get("success") and (result.get("stdout") or "").strip())}


    # ── environments for generated programs ──────────────────────────────
    def ensure_env(self, requirements: Sequence[str]) -> str:
        """A venv holding exactly these packages (created once, reused by name)."""
        reqs = sorted({self._check_requirement(r) for r in requirements}, key=str.lower)
        vid = "act_" + hashlib.sha1("|".join(r.lower() for r in reqs).encode()).hexdigest()[:10]
        if vid not in self.env_dic:
            self.create_venv(vid, reqs)
        return vid

    def run_in_dir(self, code: str, work_dir: str, *, python_bin: Optional[str] = None, sandbox: Optional[str] = None,
                   timeout: Optional[int] = None, max_ram_mb: Optional[int] = None, env_extra: Optional[Mapping[str, str]] = None,
                   filename: Optional[str] = None) -> Dict[str, Any]:
        """Run `code` as a file inside `work_dir` (not an asset mount) with any interpreter; same supervision as run_code."""
        os.makedirs(work_dir, exist_ok=True)
        path = os.path.join(work_dir, filename or f"_run_{uuid.uuid4().hex}.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        try:
            return self._execute_supervised(python_bin or sys.executable, path, work_dir, timeout, max_ram_mb, False,
                                            sandbox, env_extra)
        finally:
            if filename is None:
                with contextlib.suppress(OSError):
                    os.remove(path)

    # ── GGUI (native GUI runtime, merged into this file) ────────────────
    def gui_guide(self, compact: bool = False) -> str:
        """System-prompt text that teaches a model to write apps GGUI can show."""
        return guide(compact=compact)

    def gui_lint(self, source: str) -> str:
        return lint_report(source)

    def gui_check(self, source: str, **kw) -> str:
        """Headless check (no display needed): "Working and Running" or a detailed report."""
        kw.setdefault("python", self.gui_python); kw.setdefault("scrub_env", True)
        return check(source, **kw)

    def gui_verify(self, source: str, **kw):
        kw.setdefault("python", self.gui_python); kw.setdefault("scrub_env", True)
        return verify_gui(source, **kw)

    def gui_run(self, source: str, **kw):
        kw.setdefault("python", self.gui_python); kw.setdefault("scrub_env", True)
        return run_gui(source, **kw)

    def gui_launch(self, app: str, **kw):
        """Start a GUI in its own detached process (scrubbed environment) and track it so close() can end it."""
        kw.setdefault("python", self.gui_python); kw.setdefault("scrub_env", True)
        p = launch(app, **kw)
        with self._lock:
            self._gui_procs = [q for q in self._gui_procs if getattr(q, "alive", False)] + [p]
        return p

    def close_gui(self) -> int:
        n = 0
        with self._lock:
            procs, self._gui_procs = self._gui_procs, []
        for p in procs:
            try:
                if p.alive:
                    p.close(); n += 1
            except Exception:
                pass
        return n

    # ── actions: programs built by the ActionExpert ─────────────────────
    def expert(self, models: "MagicModels", **kw) -> "ActionExpert":
        key = id(models)
        if key not in self._experts or kw:
            self._experts[key] = ActionExpert(self, models, **{"gui_python": self.gui_python, **self.expert_kwargs, **kw})
        return self._experts[key]

    def save_action(self, res: "BuildResult", explicit_name: bool = False) -> Dict[str, Any]:
        """Persist a verified build. Same name + same request (or an explicit name) replaces it and keeps its promotion;
        a different request that slugs to an existing name gets a unique name instead of overwriting."""
        with self._lock:
            old = self.actions.get(res.name)
            if old and not explicit_name and old.get("request") and old["request"] != res.request:
                i = 2
                while f"{res.name}_{i}" in self.actions:
                    i += 1
                res.name = f"{res.name}_{i}"
                old = None
        d = os.path.join(self.base_dir, "actions", res.name)
        os.makedirs(d, exist_ok=True)
        main = os.path.join(d, "main.py")
        if os.path.exists(main):
            shutil.copy2(main, main + ".bak")
        with open(main, "w", encoding="utf-8", newline="\n") as f:
            f.write(res.source)
        meta = res.to_dict()
        meta.pop("source", None)
        self._write_json(os.path.join(d, "build.json"), meta)
        params = list(res.parameters or [])
        entry = {"name": res.name, "kind": res.kind, "summary": res.summary, "title": res.spec.get("title", res.name),
                 "request": res.request, "path": main, "status": res.status,
                 "dependencies": list(res.spec.get("dependencies") or []), "inputs": list(res.spec.get("inputs") or []),
                 "parameters": params, "sha256": _sha256_bytes(res.source.encode("utf-8")), "created": time.time(),
                 "risky_calls": list(res.risky_calls), "promoted": False, "tool": None, "runs": 0, "fails": 0,
                 "last_ok": None, "last_run": None}
        if old:                                                  # rebuilt: keep the promotion and the history
            for k in ("promoted", "tool", "runs", "fails", "last_ok", "last_run"):
                entry[k] = old.get(k, entry[k])
        with self._lock:
            self.actions[res.name] = entry
            self.last_action = res.name
            self._persist_runtime_state()
        return entry

    def remove_action(self, name: str) -> bool:
        with self._lock:
            e = self.actions.pop(name, None)
            if self.last_action == name:
                self.last_action = None
            self._persist_runtime_state()
        if e:
            shutil.rmtree(os.path.dirname(e["path"]), ignore_errors=True)
        return e is not None

    @staticmethod
    def action_args(entry: Mapping[str, Any], args: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Coerce caller args to the action's declared parameters: unknown names dropped, types converted, defaults filled."""
        out: Dict[str, Any] = {}
        args = dict(args or {})
        for p in entry.get("parameters") or []:
            n, t = p["name"], p["type"]
            if n in args and args[n] not in (None, ""):
                v = args[n]
                try:
                    v = {"string": str, "integer": lambda x: int(float(x)), "number": float,
                         "boolean": lambda x: x if isinstance(x, bool) else str(x).strip().lower() in ("1", "true", "yes", "y", "on")}[t](v)
                except (TypeError, ValueError):
                    raise CodeBoxError(f"parameter {n!r} must be {t}, got {args[n]!r}")
                out[n] = v
            elif p.get("default") is not None:
                out[n] = p["default"]
        if not entry.get("parameters"):                           # legacy / undeclared: pass through unchanged
            return args
        return out

    save_handler = None

    def _watch_save_requests(self, proc, action: str, save_dir: str) -> None:
        """Poll for save requests written by the window's Save... dialog (the window is a separate process)."""
        req_p, resp_p = os.path.join(save_dir, "request.json"), os.path.join(save_dir, "response.json")

        def loop():
            while True:
                alive = bool(getattr(proc, "alive", False))
                if os.path.exists(req_p):
                    try:
                        with open(req_p, encoding="utf-8") as f:
                            req = json.load(f)
                        os.remove(req_p)
                        try:
                            resp = self.save_handler(action, req) if self.save_handler else {"ok": False, "message": "saving is not available"}
                        except Exception as ex:
                            resp = {"ok": False, "message": f"{type(ex).__name__}: {ex}"}
                        tmp = resp_p + ".tmp"
                        with open(tmp, "w", encoding="utf-8") as f:
                            json.dump({"id": req.get("id"), **resp}, f)
                        os.replace(tmp, resp_p)
                    except (OSError, ValueError):
                        pass
                if not alive:
                    break
                time.sleep(0.25)
            shutil.rmtree(save_dir, ignore_errors=True)
        threading.Thread(target=loop, daemon=True).start()

    def run_action(self, name: str, args: Optional[Mapping[str, Any]] = None, timeout: Optional[int] = None):
        """Run a saved action. Script -> result dict (like run_code). GUI -> the AppProcess of the opened window."""
        e = self.actions.get(name)
        if e is None:
            raise CodeBoxError(f"unknown action {name!r}")
        d = os.path.dirname(e["path"])
        if not os.path.exists(e["path"]):
            raise CodeBoxError(f"action {name!r} has no file on disk; rebuild it")
        if hashlib.sha256(open(e["path"], "rb").read().replace(b"\r\n", b"\n")).hexdigest() != e["sha256"]:   # Windows text mode writes CRLF
            raise CodeBoxError(f"action {name!r} was modified on disk since it was verified; rebuild it")
        a = self.action_args(e, args)
        ok = False
        try:
            if e["kind"] == "gui":
                env, save_dir = {}, None
                if self.save_handler is not None:                 # lets the window's Save... button talk back to the box
                    save_dir = tempfile.mkdtemp(prefix="ggui_save_")
                    env = {"GGUI_SAVE_DIR": save_dir, "GGUI_SAVE_NAME": e.get("title") or name}
                r = self.gui_launch(e["path"], args=a, cwd=d, title=e["summary"][:60], env=env)
                if save_dir:
                    self._watch_save_requests(r, name, save_dir)
                ok = True
                return r
            deps = [x for x in e.get("dependencies") or [] if x.lower() != "gradio"]
            py, sb = (self._get_python_bin(self.env_dic[self.ensure_env(deps)]["path"]), "none") if deps else (sys.executable, self.sandbox)
            r = self.run_in_dir(open(e["path"], encoding="utf-8").read(), d, python_bin=py, sandbox=sb, timeout=timeout,
                                filename="main.py", env_extra={"ACTION_ARGS": json.dumps(a, default=_json_default)})
            ok = bool(r.get("success"))
            return r
        finally:
            with self._lock:
                e["runs"] = int(e.get("runs", 0)) + 1
                e["fails"] = int(e.get("fails", 0)) + (0 if ok else 1)
                e["last_ok"], e["last_run"] = ok, time.time()
                self._persist_runtime_state()

    _BUILD_WORDS = re.compile(r"\b(app|application|gui|window|interface|dashboard|tool|program|script|utility|widget|form|"
                              r"build|create|make|write)\b.*\b(that|which|to|for|with)\b|\b(gui|window|desktop app)\b", re.I)

    def act(self, request: str, models: "MagicModels", mode: str = "auto", **build_kw) -> Dict[str, Any]:
        """mode 'quick' = one write/run/repair loop (calculations, one-off snippets); 'build' = the full ActionExpert
        pipeline (an app or script worth keeping); 'auto' picks from the wording. Result keys match generate_and_run."""
        if mode not in ("auto", "quick", "build"):
            raise ValueError("mode must be 'auto', 'quick' or 'build'")
        if mode == "quick" or (mode == "auto" and not self._BUILD_WORDS.search(request)):
            r = self.generate_and_run(request, models)
            r["mode"] = "quick"
            return r
        res = self.expert(models).build(request, **build_kw)
        head = f"Built {res.kind} action '{res.name}': {res.status} after {res.rounds} repair round(s)."
        how = (f" Open it with run_action('{res.name}')." if res.ok and res.kind == "gui" else
               f" Run it again with run_action('{res.name}')." if res.ok else "")
        detail = "" if res.ok else "\n" + res.verification.get("report", "")[:1200]
        return {"success": res.ok, "mode": "build", "stdout": (res.stdout or "").strip() or head + how, "stderr": res.stderr,
                "summary": head + how + detail, "exit_code": 0 if res.ok else 1, "technical_alarms": [], "action": res.name,
                "build": res, "code": res.source, "attempts": [], "rounds": res.rounds, "task": request}

    def summary(self) -> str:
        return (f"CodeBox: sandbox={self.sandbox}{' (NO container: code runs on the host, scrubbed env)' if self.sandbox == 'none' else ''}, {len(self.env_dic)} venvs, {len(self.code_bank)} scripts, "
                f"{len(self.asset_registry)} assets; limits {self.default_timeout}s / {self.default_ram_mb}MB / "
                f"{self.max_output_chars} chars output")



# ===========================================================================
# AppBox
# ===========================================================================
import argparse, base64, hashlib, io, json, os, platform, re, shutil, stat, subprocess, sys, tarfile, time, urllib.request, zipfile, zlib
from typing import Any, Dict, List, Optional

if "CodeBox" not in globals():                      # split-file mode; the single-file AppBox.py already contains CodeBox
    from codebox import CodeBox, CodeBoxError

HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
_CONTAINER_B64 = "".join("""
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
/wdMaK72
""".split())                                  # filled in when AppBox.py is assembled (container.cpp, zlib+base64)

# Pinned toolchain versions (all overridable on the command line)
ANDROID_CMDLINE_TOOLS = "11076708"
ANDROID_PACKAGES = ["platform-tools", "platforms;android-34", "build-tools;34.0.0", "ndk;26.1.10909125", "cmake;3.22.1"]
NDK_VERSION = "26.1.10909125"
GRADLE_VERSION = "8.9"
JDK_MAJOR = 17
LLVM_MINGW = "20240619"
SDK_INDEX_URL = "https://dl.google.com/android/repository/repository2-3.xml"
SDK_REPO_BASE = "https://dl.google.com/android/repository/"
SDK_LICENSE_HASHES = ["24333f8a63b6825ea9c5514f83c2829b004d1fee", "8933bad161af4178b1185d1a37fbf41ea5269c55",
                      "d56f5187479451eabf01fb78af6dfcb131a6481e", "e9acab5b5fbb560a72cfaecce8946896ff6aab9d"]
PY_WIN_EMBED_VERSIONS = ["3.12.8", "3.12.7", "3.12.6"]   # embeddable CPython shipped inside Windows apps (so the PC needs no Python)
PY_ANDROID_VERSIONS = ["3.14.2", "3.14.1", "3.14.0"]  # python.org ships official Android builds from 3.14
WEBVIEW_H_URL = "https://raw.githubusercontent.com/webview/webview/0.10.0/webview.h"
WEBVIEW2_NUPKG = "https://www.nuget.org/api/v2/package/Microsoft.Web.WebView2/1.0.1150.38"

_INDEX = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{name}</title><body style="font-family:system-ui;margin:2rem"><h1>{name}</h1>
<p id=out>loading…</p><button id=b>Ask the Python backend</button><script src="app.js"></script>"""
_JS = """const out = document.getElementById('out');
async function hello(){ const r = await fetch('/api/hello'); out.textContent = (await r.json()).message; }
document.getElementById('b').onclick = hello; hello();"""
_BACKEND = '''import json, os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
PORT = int(os.environ["APPBOX_PORT"])

class H(BaseHTTPRequestHandler):
    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith("/api/hello"):
            self._send({"message": "Hello from Python %s" % os.sys.version.split()[0]})
        else:
            self._send({"error": "not found"}, 404)
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self._send({"echo": json.loads(self.rfile.read(n) or b"null")})
    def log_message(self, *a): pass

ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
'''


class AppBox(CodeBox):
    def __init__(self, base_dir: str = "./appbox_storage", **kw):
        kw.setdefault("sandbox", "none")
        super().__init__(base_dir=base_dir, **kw)
        self.projects_dir = os.path.join(self.base_dir, "projects")
        self.dist_dir = os.path.join(self.base_dir, "dist")
        os.makedirs(self.projects_dir, exist_ok=True)
        self.toolchain = os.path.join(self.base_dir, "toolchain")
        os.makedirs(self.toolchain, exist_ok=True)
        self.native_dir = os.path.join(self.base_dir, "native")
        os.makedirs(self.native_dir, exist_ok=True)
        cpp = os.path.join(self.native_dir, "container.cpp")
        if _CONTAINER_B64:
            open(cpp, "wb").write(zlib.decompress(base64.b64decode(_CONTAINER_B64)))
        elif os.path.exists(os.path.join(HERE, "appbox_native", "container.cpp")):
            shutil.copy2(os.path.join(HERE, "appbox_native", "container.cpp"), cpp)
        elif not os.path.exists(cpp):
            raise CodeBoxError("container.cpp not found (use the assembled AppBox.py)")

    # ── trusted build tooling (inherits the proxy settings; NOT for running app code) ──
    def _run(self, cmd: List[str], cwd: str, timeout: int = 900, env_extra: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        env = {**os.environ, **self.toolchain_env(), **(env_extra or {})}
        if os.name == "nt":                     # CreateProcess cannot start gradle.bat / npm.cmd by bare name; resolve through PATHEXT
            exe = shutil.which(cmd[0], path=env.get("PATH"))
            if exe:
                cmd = [exe] + list(cmd[1:])
        try:
            r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            return {"success": r.returncode == 0, "exit_code": r.returncode, "stdout": self._cap(r.stdout), "stderr": self._cap(r.stderr), "cmd": cmd}
        except FileNotFoundError:
            return {"success": False, "exit_code": 127, "stdout": "", "stderr": f"{cmd[0]}: not found", "cmd": cmd}
        except subprocess.TimeoutExpired:
            return {"success": False, "exit_code": None, "stdout": "", "stderr": f"timed out after {timeout}s", "cmd": cmd}

    def project_path(self, name: str) -> str:
        return os.path.join(self.projects_dir, self._check_id(name, "app name"))

    # ── projects ─────────────────────────────────────────────────────────
    def new_project(self, name: str, requirements: Optional[List[str]] = None, with_template: bool = True) -> str:
        p = self.project_path(name)
        for d in ("frontend", "backend"):
            os.makedirs(os.path.join(p, d), exist_ok=True)
        with open(os.path.join(p, "app.json"), "w") as f:
            json.dump({"name": name, "frontend": "frontend", "backend": "backend/main.py", "python": "python3"}, f, indent=2)
        with open(os.path.join(p, "requirements.txt"), "w") as f:
            f.write("\n".join(requirements or []) + "\n")
        if with_template:
            self.write_file(name, "frontend/index.html", _INDEX.format(name=name))
            self.write_file(name, "frontend/app.js", _JS)
            self.write_file(name, "backend/main.py", _BACKEND)
        return p

    def write_file(self, name: str, rel: str, content: str) -> str:
        p = os.path.join(self.project_path(name), rel)
        if os.path.commonpath([os.path.abspath(p), self.project_path(name)]) != self.project_path(name):
            raise ValueError("path escapes the project")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p

    # ── dependencies ─────────────────────────────────────────────────────
    def install_python_packages(self, name: str, target: Optional[str] = None, extra_args: Optional[List[str]] = None) -> Dict[str, Any]:
        """pip install -r requirements.txt --target <app>/pylib (this is what ships with the app)."""
        p = self.project_path(name)
        req = os.path.join(p, "requirements.txt")
        target = target or os.path.join(p, "pylib")
        if not os.path.exists(req) or not open(req).read().strip():
            os.makedirs(target, exist_ok=True)
            return {"success": True, "stdout": "no python requirements", "stderr": "", "exit_code": 0}
        for line in open(req).read().split():
            self._check_requirement(line)
        return self._run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade",
                          "--target", target, "-r", req, *self._wheelhouse_args(), *(extra_args or [])], p)

    def build_frontend(self, name: str) -> Dict[str, Any]:
        """If frontend/ (or the project root) has a package.json: npm install, then `npm run build` if defined.
        A build script is expected to write into frontend/ (or set dist=... in app.json via set_frontend_dir)."""
        p = self.project_path(name)
        for d in (os.path.join(p, "frontend"), p):
            if os.path.exists(os.path.join(d, "package.json")):
                r = self._run(["npm", "install", "--no-audit", "--no-fund"], d)
                if not r["success"]:
                    return r
                pk = json.load(open(os.path.join(d, "package.json")))
                if "build" in (pk.get("scripts") or {}):
                    return self._run(["npm", "run", "build"], d)
                return r
        return {"success": True, "stdout": "no package.json; frontend used as-is", "stderr": "", "exit_code": 0}

    def set_frontend_dir(self, name: str, rel: str) -> None:
        f = os.path.join(self.project_path(name), "app.json")
        cfg = json.load(open(f)); cfg["frontend"] = rel; json.dump(cfg, open(f, "w"), indent=2)

    # ── desktop build ────────────────────────────────────────────────────
    # ── hosts / compilers ────────────────────────────────────────────────
    @staticmethod
    def host_name() -> str:
        return {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}.get(platform.system(), platform.system().lower())

    def _os_tag(self) -> str:
        return self.host_name()

    def _exe(self, name: str, target: Optional[str] = None) -> str:
        return name + (".exe" if (target or self.host_name()) == "windows" else "")

    def _cxx(self, target: str) -> Dict[str, Any]:
        """Compiler + flags for `target` ('windows', 'linux', 'macos'), from the toolchain or PATH."""
        host = self.host_name()
        env = self.toolchain_env()
        path = env.get("PATH", os.environ.get("PATH", ""))
        if target == "windows":
            for exe in ("x86_64-w64-mingw32-clang++", "x86_64-w64-mingw32-g++"):
                c = shutil.which(exe, path=path)
                if c:
                    return {"cmd": [c], "flags": ["-std=c++17", "-O2", "-Wall", "-static"], "libs": ["-lws2_32"]}
            if host == "windows":
                c = shutil.which("g++", path=path) or shutil.which("clang++", path=path)
                if c:
                    return {"cmd": [c], "flags": ["-std=c++17", "-O2", "-Wall", "-static"], "libs": ["-lws2_32"]}
            return {"error": "no Windows C++ compiler: run bootstrap (installs llvm-mingw) or install MinGW"}
        if target != host:
            return {"error": f"cannot build a {target} executable on {host}"}
        c = shutil.which("g++", path=path) or shutil.which("clang++", path=path)
        if not c:
            return {"error": "no C++ compiler on PATH (install build-essential / Xcode command line tools)"}
        return {"cmd": [c], "flags": ["-std=c++17", "-O2", "-Wall", "-pthread"], "libs": []}

    def _find_webview(self, target: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """webview.h (downloaded by bootstrap) plus the platform's web-engine flags, or None when either is missing."""
        target = target or self.host_name()
        h = None
        for d in (os.path.join(self.toolchain, "third_party"), os.path.join(HERE, "appbox_native", "third_party")):
            if os.path.exists(os.path.join(d, "webview.h")):
                h = d
        if not h:
            return None
        if target == "linux" and self.host_name() == "linux":
            for mod in ("webkit2gtk-4.1", "webkit2gtk-4.0"):
                r = subprocess.run(["pkg-config", "--cflags", "--libs", mod], capture_output=True, text=True)
                if r.returncode == 0:
                    return {"include": h, "flags": r.stdout.split()}
            return None
        if target == "macos" and self.host_name() == "macos":
            return {"include": h, "flags": ["-framework", "WebKit"]}
        if target == "windows":
            w2 = os.path.join(h, "webview2", "build", "native")
            if os.path.isdir(os.path.join(w2, "include")):
                stub = os.path.join(h, "winstub")      # mingw-w64 lacks the WinRT header EventToken.h that WebView2.h includes
                os.makedirs(stub, exist_ok=True)
                with open(os.path.join(stub, "EventToken.h"), "w") as f:
                    f.write("#ifndef __eventtoken_h__\n#define __eventtoken_h__\n#ifdef __cplusplus\nextern \"C\" {\n#endif\n"
                            "typedef struct EventRegistrationToken { __int64 value; } EventRegistrationToken;\n"
                            "#ifdef __cplusplus\n}\n#endif\n#endif\n")
                return {"include": h, "flags": [f"-I{os.path.join(w2, 'include')}", f"-I{stub}", "-lole32", "-lcomctl32", "-loleaut32", "-luuid", "-lgdi32", "-lversion", "-lshlwapi", "-lshell32", "-ladvapi32", "-luser32", "-mwindows"],
                        "dll": os.path.join(w2, "x64", "WebView2Loader.dll")}
        return None

    # ── desktop build ────────────────────────────────────────────────────
    def build_desktop(self, name: str, install: bool = True, python_bin: Optional[str] = None, target: Optional[str] = None) -> Dict[str, Any]:
        """Bundle frontend + backend + packages and compile the C++ container for `target` (default: this machine).
        target='windows' also works from Linux (cross-compiled with the bundled llvm-mingw)."""
        t0 = time.time()
        target = target or self.host_name()
        p = self.project_path(name)
        steps: Dict[str, Any] = {}
        embed = self._pywin_dir() if target == "windows" else None      # bundle CPython so the PC needs no Python
        if install:
            steps["frontend"] = self.build_frontend(name)
            steps["python"] = ({"success": True, "stdout": "windows wheels are installed into the bundle below", "stderr": "", "exit_code": 0}
                               if embed else self.install_python_packages(name))
            for k, v in steps.items():
                if not v["success"]:
                    return {"success": False, "failed_step": k, "steps": steps}
        out = os.path.join(self.dist_dir, f"{name}-{target}")
        shutil.rmtree(out, ignore_errors=True)
        app = os.path.join(out, "app")
        os.makedirs(app)
        for item in ("app.json", "frontend", "backend", "pylib"):
            src = os.path.join(p, item)
            if item == "pylib" and embed:
                continue                                  # host wheels would be the wrong platform/version
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(app, item), ignore=shutil.ignore_patterns("node_modules", "__pycache__", ".git"))
            elif os.path.exists(src):
                shutil.copy2(src, app)
        if embed and not python_bin:
            shutil.copytree(embed, os.path.join(app, "python"), ignore=shutil.ignore_patterns("VERSION"))
            ver = open(os.path.join(embed, "VERSION")).read().strip() if os.path.exists(os.path.join(embed, "VERSION")) else "3.12.8"
            tag = "".join(ver.split(".")[:2])                                   # 3.12.8 -> 312
            # an embeddable CPython ignores PYTHONPATH when a ._pth file exists, so the app's folders go in the ._pth
            for f in os.listdir(os.path.join(app, "python")):
                if f.endswith("._pth"):
                    os.remove(os.path.join(app, "python", f))
            open(os.path.join(app, "python", f"python{tag}._pth"), "w").write(f"python{tag}.zip\n.\n../pylib\n../backend\n..\nimport site\n")
            os.makedirs(os.path.join(app, "pylib"), exist_ok=True)
            if install:
                rq = os.path.join(p, "requirements.txt")
                if os.path.exists(rq) and open(rq).read().strip():
                    steps["python"] = self.install_python_packages(name, target=os.path.join(app, "pylib"), extra_args=[
                        "--platform", "win_amd64", "--python-version", tag[0] + "." + tag[1:], "--implementation", "cp", "--abi", f"cp{tag}",
                        "--only-binary=:all:"])
                    if not steps["python"]["success"]:
                        return {"success": False, "failed_step": "python", "steps": steps}
        cfg = json.load(open(os.path.join(app, "app.json")))
        cfg["python"] = python_bin or ("python/python.exe" if embed else ("python" if target == "windows" else "python3"))
        json.dump(cfg, open(os.path.join(app, "app.json"), "w"), indent=2)
        exe = os.path.join(out, self._exe(name, target))
        cc = self._cxx(target)
        if "error" in cc:
            steps["compile"] = {"success": False, "stderr": cc["error"], "stdout": "", "exit_code": None}
            return {"success": False, "bundle": out, "target": target, "executable": None, "steps": steps}
        cmd = cc["cmd"] + cc["flags"] + [os.path.join(self.native_dir, "container.cpp"), "-o", exe]
        wv = self._find_webview(target)
        if wv:
            cmd += ["-DAPPBOX_WEBVIEW", f"-I{wv['include']}"] + wv["flags"]
            if wv.get("dll") and os.path.exists(wv["dll"]):
                shutil.copy2(wv["dll"], out)
        cmd += cc["libs"]
        steps["compile"] = self._run(cmd, self.native_dir)
        ok = steps["compile"]["success"]
        return {"success": ok, "bundle": out, "target": target, "executable": exe if ok else None, "window": bool(wv),
                "note": None if wv else "built without a window (web engine headers/libs not found): the container prints a URL you can open in a browser",
                "seconds": round(time.time() - t0, 1), "steps": steps}

    def test_desktop(self, name: str, paths: Optional[List[str]] = None, wait: float = 20.0, window: bool = False) -> Dict[str, Any]:
        """Start the built container headless, fetch the frontend and API routes over HTTP, then stop it (native target only)."""
        out = os.path.join(self.dist_dir, f"{name}-{self.host_name()}")
        exe = os.path.join(out, self._exe(name))
        if not os.path.exists(exe):
            return {"success": False, "error": f"{exe} not built"}
        # window=True starts the real native window (webview) instead of --headless; the HTTP checks are the same and the
        # process must still be alive afterwards (a crash while creating the window shows up as window_alive=False).
        proc = subprocess.Popen([exe, "--app-dir", os.path.join(out, "app")] + ([] if window else ["--headless"]),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        res: Dict[str, Any] = {"success": False, "requests": {}}
        try:
            line = proc.stdout.readline()
            m = re.search(r"APPBOX_READY (\S+)", line)
            if not m:
                res["error"] = "container did not report ready: " + (proc.stderr.read() if proc.poll() is not None else line)
                return res
            url = m.group(1)
            for path in (paths or ["/", "/api/hello"]):
                try:
                    with urllib.request.urlopen(url.rstrip("/") + path, timeout=5) as r:
                        res["requests"][path] = {"status": r.status, "body": r.read(300).decode("utf-8", "replace")}
                except Exception as e:
                    res["requests"][path] = {"error": f"{type(e).__name__}: {e}"}
            res["success"] = all(v.get("status") == 200 for v in res["requests"].values())
            res["url"] = url
            if window:
                time.sleep(3)
                res["window_alive"] = proc.poll() is None
                res["success"] = res["success"] and res["window_alive"]
        finally:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
            blog = os.path.join(out, "app", "data", "backend.log")
            if os.path.exists(blog):
                res["backend_log"] = open(blog, errors="replace").read()[-3000:]
        return res

    # ── Android: run the APK on an emulator/device through adb and check the real app ───────────────
    def _adb(self) -> Optional[str]:
        on_path = shutil.which("adb")          # prefer the adb already on PATH (it matches an emulator started by Android Studio / CI)
        if on_path:
            return on_path
        sdk = self.toolchain_env().get("ANDROID_HOME")
        c = os.path.join(sdk, "platform-tools", self._exe("adb")) if sdk else ""
        return c if c and os.path.exists(c) else None

    def test_android(self, name: str, abi: str = "x86_64", paths: Optional[List[str]] = None, timeout: int = 150) -> Dict[str, Any]:
        """Install the APK on the running emulator/device, start it, wait for the container's APPBOX_READY line in logcat, forward the
        port and fetch the frontend + API over HTTP. On failure the result carries logcat and the app's backend.log."""
        adb = self._adb()
        out = os.path.join(self.dist_dir, f"{name}-android" + ("" if abi == "arm64-v8a" else f"-{abi}"))
        apk = os.path.join(out, "app", "build", "outputs", "apk", "debug", "app-debug.apk")
        pkg = f"com.appbox.{re.sub(r'[^a-z0-9]', '', name.lower()) or 'app'}"
        res: Dict[str, Any] = {"success": False, "package": pkg, "abi": abi, "requests": {}}
        if not adb:
            res["error"] = "adb not found (run bootstrap, or put platform-tools on PATH)"; return res
        if not os.path.exists(apk):
            res["error"] = f"{apk} not built (build --target android --abi {abi})"; return res
        sh = lambda *a, t=120: subprocess.run([adb, *a], capture_output=True, text=True, timeout=t)
        res["devices"] = sh("devices").stdout.strip()
        r = sh("install", "-r", "-t", apk, t=300)
        res["install"] = (r.stdout + r.stderr).strip()[-600:]
        if r.returncode != 0 or "Success" not in r.stdout:
            res["error"] = "adb install failed"; return res
        sh("logcat", "-c")
        r = sh("shell", "am", "start", "-W", "-n", f"{pkg}/.MainActivity")
        res["start"] = (r.stdout + r.stderr).strip()[-400:]
        url, t0 = None, time.time()
        while time.time() - t0 < timeout:
            lc = sh("logcat", "-d", "-s", "AppBox:I").stdout
            m = re.search(r"APPBOX_READY (http://127\.0\.0\.1:(\d+)/)", lc)
            if m:
                url = m.group(1); port = m.group(2); break
            if "FATAL EXCEPTION" in sh("logcat", "-d", "-s", "AndroidRuntime:E").stdout:
                break
            time.sleep(2)
        if url:
            sh("forward", f"tcp:{port}", f"tcp:{port}")
            time.sleep(2)                                   # adb's port forward needs a moment before the first connection works
            for path in (paths or ["/", "/api/hello"]):
                for attempt in range(8):
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as rr:
                            res["requests"][path] = {"status": rr.status, "body": rr.read(300).decode("utf-8", "replace"), "attempts": attempt + 1}
                        break
                    except Exception as e:
                        res["requests"][path] = {"error": f"{type(e).__name__}: {e}", "attempts": attempt + 1}
                        time.sleep(3)
            res["success"] = all(v.get("status") == 200 for v in res["requests"].values())
            res["url"] = url
            if res["success"]:
                # a configuration change (rotation) recreates activities; the app must survive it with the same process and server
                pid0 = sh("shell", "pidof", pkg).stdout.strip()
                sh("shell", "settings", "put", "system", "accelerometer_rotation", "0")
                sh("shell", "settings", "put", "system", "user_rotation", "1")
                time.sleep(4)
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/hello", timeout=10) as rr:
                        after = rr.status
                except Exception as e:
                    after = f"{type(e).__name__}: {e}"
                pid1 = sh("shell", "pidof", pkg).stdout.strip()
                res["rotation"] = {"api_after": after, "pid_before": pid0, "pid_after": pid1}
                res["success"] = after == 200 and bool(pid1) and pid0 == pid1
                sh("shell", "settings", "put", "system", "user_rotation", "0")
        else:
            res["error"] = "the app never reported APPBOX_READY (crash or backend failure; see logcat / backend_log)"
        shot = os.path.join(out, "screenshot.png")
        try:
            png = subprocess.run([adb, "exec-out", "screencap", "-p"], capture_output=True, timeout=60).stdout
            if png[:4] == b"\x89PNG":
                open(shot, "wb").write(png); res["screenshot"] = shot
        except Exception:
            pass
        if not res["success"]:
            pid = sh("shell", "pidof", pkg).stdout.strip()
            res["pid"] = pid
            full = sh("logcat", "-d", "-b", "all", "-v", "threadtime", t=180).stdout.splitlines()
            keep = re.compile(r"AppBox|appbox|AndroidRuntime|FATAL|SIGSEGV|SIGABRT|Fatal signal|tombstone|backtrace|libpython|Process .* has died|"
                              r"Killing |am_kill|am_proc_died|lowmemorykiller|chromium.*(crash|FATAL)|WebView.*(crash|FATAL)|python", re.I)
            res["logcat_app"] = "\n".join(ln for ln in full if keep.search(ln))[-6000:]
            res["logcat_crash_buffer"] = sh("logcat", "-d", "-b", "crash").stdout[-3000:]
            res["logcat_last"] = "\n".join(l for l in full if "Access denied finding property" not in l)[-2500:]
            res["backend_log"] = sh("shell", "run-as", pkg, "cat", "files/app/data/backend.log").stdout[-3000:]
            res["app_files"] = sh("shell", "run-as", pkg, "ls", "-la", "files/app", "files/app/frontend", "files/app/data").stdout[-1500:]
            if url:
                res["device_probe"] = sh("shell", f"printf 'GET /api/hello HTTP/1.0\\r\\n\\r\\n' | nc -w 5 127.0.0.1 {port}").stdout[-600:]
        sh("shell", "am", "force-stop", pkg)
        return res

    def build_android(self, name: str, package: Optional[str] = None, python_android_dir: Optional[str] = None, install: bool = True,
                      build: bool = True, abi: str = "arm64-v8a") -> Dict[str, Any]:
        """Generate the Android Studio/Gradle project (the same C++ container, built with the NDK) and assemble the APK
        when the toolchain (see bootstrap) or ANDROID_HOME + an Android CPython are available."""
        p = self.project_path(name)
        pkg = package or f"com.appbox.{re.sub(r'[^a-z0-9]', '', name.lower()) or 'app'}"
        info = self._pyandroid_info(python_android_dir, abi)
        out = os.path.join(self.dist_dir, f"{name}-android" + ("" if abi == "arm64-v8a" else f"-{abi}"))
        shutil.rmtree(out, ignore_errors=True)
        assets = os.path.join(out, "app", "src", "main", "assets", "app")
        os.makedirs(assets)
        steps: Dict[str, Any] = {}
        if install:
            steps["frontend"] = self.build_frontend(name)
            ver = info["version"] if info else "3.14"
            steps["python"] = self.install_python_packages(name, extra_args=[
                "--platform", "android_24_" + abi.replace("-", "_"), "--python-version", ver, "--implementation", "cp",
                "--only-binary=:all:"] if info and os.path.getsize(os.path.join(p, "requirements.txt")) > 1 else None)
        for item in ("app.json", "frontend", "backend", "pylib"):
            src = os.path.join(p, item)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(assets, item), ignore=shutil.ignore_patterns("node_modules", "__pycache__", ".git"))
            elif os.path.exists(src):
                shutil.copy2(src, assets)
        if info:                                        # the Python standard library travels with the app (PYTHONHOME)
            shutil.copytree(info["stdlib"], os.path.join(assets, "pyhome", "lib", os.path.basename(info["stdlib"])),
                            ignore=shutil.ignore_patterns("__pycache__", "test", "tests", "idlelib", "tkinter", "turtledemo", "*.pyc"))
        native = os.path.join(out, "app", "src", "main", "cpp")
        os.makedirs(native)
        shutil.copy2(os.path.join(self.native_dir, "container.cpp"), native)
        inc = info["include"].replace("\\", "/") if info else ""      # Groovy/CMake treat backslashes as escapes: use / on Windows hosts
        so = info["so"].replace("\\", "/") if info else ""
        jni = os.path.join(out, "app", "src", "main", "jniLibs", abi)
        os.makedirs(jni)
        if so:
            shutil.copy2(so, jni)
        soname = re.sub(r"^lib|\.so$", "", os.path.basename(so)) if so else "python3.14"
        ndk = NDK_VERSION
        files = {
            "settings.gradle": "pluginManagement { repositories { google(); mavenCentral(); gradlePluginPortal() } }\n"
                               "dependencyResolutionManagement { repositories { google(); mavenCentral() } }\n"
                               f"rootProject.name = '{name}'\ninclude ':app'\n",
            "build.gradle": "plugins { id 'com.android.application' version '8.5.2' apply false }\n",
            "gradle.properties": "android.useAndroidX=true\norg.gradle.jvmargs=-Xmx2g\n",
            "app/build.gradle": f"""plugins {{ id 'com.android.application' }}
android {{
  namespace '{pkg}'
  compileSdk 34
  // aapt's default asset filter silently drops every directory whose name starts with '_' (anyio/_core, httpx/_transports, ...): keep them
  androidResources {{ ignoreAssetsPattern '!.svn:!.git:!.ds_store:!*.scc:!CVS:!thumbs.db:!picasa.ini:!*~' }}
  ndkVersion '{ndk}'
  defaultConfig {{
    applicationId '{pkg}'; minSdk 24; targetSdk 34; versionCode 1; versionName '1.0'
    ndk {{ abiFilters '{abi}' }}
    externalNativeBuild {{ cmake {{ arguments '-DPY_INCLUDE={inc}', '-DPY_SO={so}' }} }}
  }}
  externalNativeBuild {{ cmake {{ path 'src/main/cpp/CMakeLists.txt' }} }}
  packagingOptions {{ jniLibs {{ useLegacyPackaging true }} }}
}}
""",
            "app/src/main/AndroidManifest.xml": f"""<manifest xmlns:android="http://schemas.android.com/apk/res/android">
  <uses-permission android:name="android.permission.INTERNET"/>
  <application android:label="{name}" android:usesCleartextTraffic="true">
    <activity android:name=".MainActivity" android:exported="true" android:configChanges="orientation|screenSize|smallestScreenSize|screenLayout|keyboard|keyboardHidden|navigation|locale|layoutDirection|density|uiMode|fontScale|colorMode|mcc|mnc">
      <intent-filter><action android:name="android.intent.action.MAIN"/><category android:name="android.intent.category.LAUNCHER"/></intent-filter>
    </activity>
  </application>
</manifest>
""",
            "app/src/main/cpp/CMakeLists.txt": """cmake_minimum_required(VERSION 3.22)
project(appbox CXX)
set(CMAKE_CXX_STANDARD 17)
add_library(appbox SHARED container.cpp jni.cpp)
target_compile_definitions(appbox PRIVATE APPBOX_LIBRARY APPBOX_EMBED_PYTHON)
target_include_directories(appbox PRIVATE ${PY_INCLUDE})
target_link_libraries(appbox ${PY_SO} log)
""",
            "app/src/main/cpp/jni.cpp": f"""#include <jni.h>
extern "C" int appbox_start(const char*, int);
extern "C" void appbox_stop();
extern "C" JNIEXPORT jint JNICALL Java_{pkg.replace('_', '_1').replace('.', '_')}_MainActivity_start(JNIEnv* e, jobject, jstring dir) {{
    const char* d = e->GetStringUTFChars(dir, nullptr); int p = appbox_start(d, 0); e->ReleaseStringUTFChars(dir, d); return p; }}
extern "C" JNIEXPORT void JNICALL Java_{pkg.replace('_', '_1').replace('.', '_')}_MainActivity_stop(JNIEnv*, jobject) {{ appbox_stop(); }}
""",
            f"app/src/main/java/{pkg.replace('.', '/')}/MainActivity.java": f"""package {pkg};
import android.app.Activity; import android.os.Bundle; import android.webkit.WebView;
import java.io.*;
public class MainActivity extends Activity {{
  static {{ System.loadLibrary("{soname}"); System.loadLibrary("appbox"); }}
  native int start(String dir); native void stop();
  void copy(String from, File to) throws IOException {{
    String[] kids = getAssets().list(from);
    if (kids != null && kids.length > 0) {{ to.mkdirs(); for (String k : kids) copy(from + "/" + k, new File(to, k)); return; }}
    try (InputStream in = getAssets().open(from); OutputStream o = new FileOutputStream(to)) {{ byte[] b = new byte[65536]; int n; while ((n = in.read(b)) > 0) o.write(b, 0, n); }}
  }}
  @Override protected void onCreate(Bundle s) {{
    super.onCreate(s);
    try {{
      File dir = new File(getFilesDir(), "app");
      File mark = new File(dir, ".ready{int(time.time())}");
      if (!mark.exists()) {{ copy("app", dir); mark.createNewFile(); }}
      int port = start(dir.getAbsolutePath());
      WebView w = new WebView(this); w.getSettings().setJavaScriptEnabled(true); w.getSettings().setDomStorageEnabled(true);
      setContentView(w); w.loadUrl("http://127.0.0.1:" + port + "/");
      android.util.Log.i("AppBox", "WebView loading http://127.0.0.1:" + port + "/");
    }} catch (Throwable e) {{ android.util.Log.e("AppBox", "startup failed", e); throw new RuntimeException(e); }}
  }}
  @Override protected void onStart() {{ super.onStart(); android.util.Log.i("AppBox", "lifecycle onStart"); }}
  @Override protected void onStop() {{ android.util.Log.i("AppBox", "lifecycle onStop"); super.onStop(); }}
  @Override protected void onDestroy() {{ android.util.Log.i("AppBox", "lifecycle onDestroy (isFinishing=" + isFinishing() + ", changingConfig=" + isChangingConfigurations() + ")"); stop(); super.onDestroy(); }}
}}
""",
        }
        aopts = self._android_options(p)
        if aopts:
            self._android_extend(files, out, p, pkg, abi, soname, aopts, steps)
        for rel, txt in files.items():
            fp = os.path.join(out, rel)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            open(fp, "w").write(txt)
        env = self.toolchain_env()
        sdk = env.get("ANDROID_HOME") or os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
        bt = os.path.join(sdk, "build-tools", "34.0.0", self._exe("aapt2")) if sdk else ""
        gradle = shutil.which("gradle", path=env.get("PATH"))
        missing = [m for m, ok in (("Android SDK (run `AppBox.py` to bootstrap, or set ANDROID_HOME)", bool(sdk and os.path.isdir(sdk))),
                                   ("Android build of CPython (run bootstrap, or pass python_android_dir)", bool(info)),
                                   ("gradle", gradle is not None)) if not ok]
        res: Dict[str, Any] = {"project": out, "package": pkg, "steps": steps, "built": False, "missing": missing, "success": True}
        if build and not missing:
            open(os.path.join(out, "local.properties"), "w").write("sdk.dir=" + sdk.replace("\\", "/") + "\n")
            # aapt2 comes from the SDK build-tools of THIS host, so the Gradle cache stays valid across Windows/Linux
            base = ["gradle", "--no-daemon", "assembleDebug", f"-Pandroid.aapt2FromMavenOverride={bt}"]
            warm = os.path.exists(os.path.join(self.toolchain, "gradle_warm"))
            res["steps"]["gradle"] = self._run(base + (["--offline"] if warm else []), out, timeout=3600)
            if warm and not res["steps"]["gradle"]["success"]:        # cache incomplete for this host: fall back to the network
                res["steps"]["gradle_offline_failed"] = res["steps"]["gradle"]
                res["steps"]["gradle"] = self._run(base, out, timeout=3600)
            res["built"] = res["steps"]["gradle"]["success"]
            res["success"] = res["built"]
            if res["built"]:
                apk = os.path.join(out, "app/build/outputs/apk/debug/app-debug.apk")
                res["apk"] = apk
                res["apk_ok"] = os.path.exists(apk)
        elif missing:
            res["success"] = False
            res["note"] = "Project generated but not built; missing: " + "; ".join(missing)
        return res

    # ══ optional Android settings (app.json → "android"); without them the generated app is exactly the minimal AppBox container ══
    #   {"android": {"label": "My App", "icon": "icon.png",
    #                "permissions": ["WAKE_LOCK", ...],            short names (android.permission.*) or full names
    #                "native_libs": {"dir": "native", "load": ["mylib"]},   <dir>/<abi>/lib<name>.so are packed and System.loadLibrary'd;
    #                                                              the path is exported to Python as APPBOX_LIB_<NAME>
    #                "fullscreen_video": true,                     WebChromeClient custom view (HTML5 fullscreen) + autoplay without a tap
    #                "back_js": "window.App && App.back()",        JS expression run on Back; truthy = handled, otherwise the app goes to the background
    #                "all_files_access": true,                     exposes window.AppBoxNative.hasAllFiles()/requestAllFiles()
    #                "keep_alive": true,                           foreground service (media playback) so audio keeps playing with the screen off
    #                "background": "#0a0900",                      window/WebView colour behind the page
    #                "no_action_bar": true,                        hide the system title strip — the app draws its own UI
    #                "java_src": "android/java",                   *.java copied into the app package (@PKG@ is replaced by the package name)
    #                "manifest_application": "<service .../>",     raw XML added inside <application>
    #                "bridge_class": "HavenBridge"}}               class with static attach(Activity, FrameLayout root, WebView), onStart(), onStop(), keepAlive(), onDestroy(boolean finishing)
    #                                                              — lets a project add its own JS interface / native views; keepAlive()=true keeps the Python server running after the Activity is gone
    def _android_options(self, project_dir: str) -> Dict[str, Any]:
        try:
            with open(os.path.join(project_dir, "app.json"), encoding="utf-8") as fh:
                a = json.load(fh).get("android")
            return a if isinstance(a, dict) and a else {}
        except (OSError, ValueError):
            return {}

    def _android_extend(self, files: Dict[str, str], out: str, project_dir: str, pkg: str, abi: str, soname: str, o: Dict[str, Any],
                        steps: Dict[str, Any]) -> None:
        perms = []
        for x in ["INTERNET"] + list(o.get("permissions") or []):
            x = str(x)
            x = x if "." in x else "android.permission." + x
            if x not in perms:
                perms.append(x)
        keep = bool(o.get("keep_alive"))
        allfiles = bool(o.get("all_files_access"))
        if keep:
            for x in ("FOREGROUND_SERVICE", "FOREGROUND_SERVICE_MEDIA_PLAYBACK", "WAKE_LOCK", "POST_NOTIFICATIONS"):
                x = "android.permission." + x
                if x not in perms:
                    perms.append(x)
        if allfiles:
            for x in ("MANAGE_EXTERNAL_STORAGE", "READ_EXTERNAL_STORAGE", "WRITE_EXTERNAL_STORAGE"):
                x = "android.permission." + x
                if x not in perms:
                    perms.append(x)
        # native libraries
        libs: List[str] = []
        nl = o.get("native_libs") or {}
        if nl:
            src = os.path.join(project_dir, str(nl.get("dir") or "native"), abi)
            jni = os.path.join(out, "app", "src", "main", "jniLibs", abi)
            os.makedirs(jni, exist_ok=True)
            found = sorted(f for f in os.listdir(src) if f.endswith(".so")) if os.path.isdir(src) else []
            for f in found:
                shutil.copy2(os.path.join(src, f), jni)
            steps["native_libs"] = {"success": bool(found), "abi": abi, "copied": found, "from": src}
            libs = [str(n) for n in (nl.get("load") or [])]
        # icon + label
        icon_attr = ""
        if o.get("icon"):
            ic = os.path.join(project_dir, str(o["icon"]))
            if os.path.isfile(ic):
                dst = os.path.join(out, "app", "src", "main", "res", "mipmap-xxxhdpi")
                os.makedirs(dst, exist_ok=True)
                shutil.copy2(ic, os.path.join(dst, "ic_launcher.png"))
                icon_attr = ' android:icon="@mipmap/ic_launcher"'
        label = str(o.get("label") or os.path.basename(out).split("-android")[0])
        theme_attr = ' android:theme="@android:style/Theme.DeviceDefault.NoActionBar"' if o.get("no_action_bar") else ""
        bg = str(o.get("background") or "#000000")
        bgint = "0xFF" + bg.lstrip("#").upper()[:6]
        service_decl = (f'    <service android:name=".KeepAliveService" android:exported="false" android:foregroundServiceType="mediaPlayback"/>\n' if keep else "")
        uses = "".join(f'  <uses-permission android:name="{x}"/>\n' for x in perms)
        files["app/src/main/AndroidManifest.xml"] = f"""<manifest xmlns:android="http://schemas.android.com/apk/res/android">
{uses}  <application android:label="{label}"{icon_attr}{theme_attr} android:usesCleartextTraffic="true" android:requestLegacyExternalStorage="true" android:largeHeap="true">
    <activity android:name=".MainActivity" android:exported="true" android:launchMode="singleTask" android:configChanges="orientation|screenSize|smallestScreenSize|screenLayout|keyboard|keyboardHidden|navigation|locale|layoutDirection|density|uiMode|fontScale|colorMode|mcc|mnc">
      <intent-filter><action android:name="android.intent.action.MAIN"/><category android:name="android.intent.category.LAUNCHER"/></intent-filter>
    </activity>
{service_decl}{str(o.get("manifest_application") or "")}
  </application>
</manifest>
"""
        loads = "".join(f'System.loadLibrary("{n}"); ' for n in libs)
        setenv = 'Os.setenv("TMPDIR", getCacheDir().getAbsolutePath(), true); Os.setenv("SQLITE_TMPDIR", getCacheDir().getAbsolutePath(), true); Os.setenv("HOME", getFilesDir().getAbsolutePath(), true); ' + "".join(f'Os.setenv("APPBOX_LIB_{n.upper()}", getApplicationInfo().nativeLibraryDir + "/lib{n}.so", true); ' for n in libs)
        back_js = str(o.get("back_js") or "false").replace("\\", "\\\\").replace('"', '\\"')
        fullscreen = bool(o.get("fullscreen_video", True))
        br = str(o.get("bridge_class") or "")
        java = r"""package @PKG@;
import android.app.Activity; import android.content.Intent; import android.net.Uri; import android.os.*; import android.provider.Settings; import android.system.Os;
import android.view.*; import android.webkit.*; import android.widget.FrameLayout; import android.Manifest; import android.content.pm.PackageManager;
import java.io.*; import android.widget.*;
public class MainActivity extends Activity {
  static { System.loadLibrary("@PYSO@"); System.loadLibrary("appbox"); @LOADS@ }
  native int start(String dir); native void stop();
  WebView w; FrameLayout root; View custom; WebChromeClient.CustomViewCallback customCb;
  static int PORT = -1; static MainActivity LAST;
  static synchronized void releaseServerIfOrphaned() { MainActivity m = LAST; if (m != null && m.isDestroyed()) { try { m.stop(); } catch (Throwable t) { } PORT = -1; LAST = null; } }
  void copy(String from, File to) throws IOException {
    String[] kids = getAssets().list(from);
    if (kids != null && kids.length > 0) { to.mkdirs(); for (String k : kids) copy(from + "/" + k, new File(to, k)); return; }
    try (InputStream in = getAssets().open(from); OutputStream o = new FileOutputStream(to)) { byte[] b = new byte[65536]; int n; while ((n = in.read(b)) > 0) o.write(b, 0, n); }
  }
  public class Native {
    @JavascriptInterface public boolean hasAllFiles() { return Build.VERSION.SDK_INT >= 30 ? Environment.isExternalStorageManager() : checkSelfPermission(Manifest.permission.READ_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED; }
    @JavascriptInterface public void requestAllFiles() { runOnUiThread(() -> {
      if (Build.VERSION.SDK_INT >= 30) {
        try { startActivity(new Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION, Uri.parse("package:" + getPackageName()))); }
        catch (Exception e) { startActivity(new Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION)); }
      } else requestPermissions(new String[]{Manifest.permission.READ_EXTERNAL_STORAGE, Manifest.permission.WRITE_EXTERNAL_STORAGE}, 1);
    }); }
  }
  // ── startup: the window appears at once with a splash; unpacking the app and starting Python happen off the UI thread ──
  LinearLayout splash; TextView splashStatus, splashTitle; ProgressBar splashBar; Button splashBtn; boolean pageFailed; volatile boolean starting;
  int dp(int v) { return (int) (v * getResources().getDisplayMetrics().density + 0.5f); }
  void buildSplash(String label) {
    splash = new LinearLayout(this); splash.setOrientation(LinearLayout.VERTICAL); splash.setGravity(Gravity.CENTER); splash.setBackgroundColor(@BG@); splash.setPadding(dp(24), dp(24), dp(24), dp(24));
    splash.setClickable(true);
    int ic = getResources().getIdentifier("ic_launcher", "mipmap", getPackageName());
    if (ic != 0) { ImageView iv = new ImageView(this); iv.setImageResource(ic); splash.addView(iv, new LinearLayout.LayoutParams(dp(96), dp(96))); }
    splashTitle = new TextView(this); splashTitle.setText(label); splashTitle.setTextColor(0xFFF0E6C8); splashTitle.setTextSize(22); splashTitle.setGravity(Gravity.CENTER); splashTitle.setPadding(0, dp(12), 0, dp(8));
    splash.addView(splashTitle);
    splashBar = new ProgressBar(this); splash.addView(splashBar, new LinearLayout.LayoutParams(dp(40), dp(40)));
    splashStatus = new TextView(this); splashStatus.setTextColor(0xFFB8AF98); splashStatus.setTextSize(14); splashStatus.setGravity(Gravity.CENTER); splashStatus.setPadding(0, dp(12), 0, 0);
    ScrollView sc = new ScrollView(this); sc.addView(splashStatus); splash.addView(sc, new LinearLayout.LayoutParams(-1, -2));
    splashBtn = new Button(this); splashBtn.setText("Try again"); splashBtn.setVisibility(View.GONE); splashBtn.setOnClickListener(v -> begin()); splash.addView(splashBtn);
    root.addView(splash, new FrameLayout.LayoutParams(-1, -1));
  }
  void status(String t) { runOnUiThread(() -> { if (splashStatus != null) splashStatus.setText(t); }); }
  void failed(String why, Throwable e) {
    StringBuilder sb = new StringBuilder(why);
    if (e != null) { StringWriter sw = new StringWriter(); e.printStackTrace(new PrintWriter(sw)); sb.append("\n\n").append(sw.toString().length() > 1500 ? sw.toString().substring(0, 1500) : sw.toString()); }
    try { File lf = new File(getFilesDir(), "app/data/backend.log"); if (lf.exists()) { byte[] b = new byte[(int) Math.min(lf.length(), 3000)]; try (RandomAccessFile r = new RandomAccessFile(lf, "r")) { r.seek(Math.max(0, lf.length() - b.length)); r.readFully(b); } sb.append("\n\n--- app log ---\n").append(new String(b, "UTF-8")); } } catch (Throwable t) { }
    android.util.Log.e("AppBox", sb.toString());
    runOnUiThread(() -> { starting = false; splash.setVisibility(View.VISIBLE); splashBar.setVisibility(View.GONE); splashBtn.setVisibility(View.VISIBLE); splashTitle.setText("Couldn't start"); splashStatus.setTextSize(11); splashStatus.setTypeface(android.graphics.Typeface.MONOSPACE); splashStatus.setText(sb.toString()); });
  }
  void begin() {
    if (starting) return; starting = true; pageFailed = false;
    splashBar.setVisibility(View.VISIBLE); splashBtn.setVisibility(View.GONE); splashTitle.setText("@LABEL@"); splashStatus.setTextSize(14); splashStatus.setTypeface(android.graphics.Typeface.DEFAULT);
    new Thread(() -> {
      try {
        @SETENV@
        File dir = new File(getFilesDir(), "app");
        File mark = new File(dir, ".ready@STAMP@");
        if (PORT <= 0 && !mark.exists()) { status("Unpacking (first launch only)…"); copy("app", dir); mark.createNewFile(); }
        int port = PORT;
        if (port <= 0) { status("Starting…"); port = start(dir.getAbsolutePath()); }
        if (port <= 0) { failed("The app's engine did not start.", null); return; }
        PORT = port; final int fp = port;
        runOnUiThread(() -> { w.loadUrl("http://127.0.0.1:" + fp + "/"); @KEEPALIVE@ });
      } catch (Throwable e) { failed("Startup failed.", e); }
    }).start();
  }
  @Override protected void onCreate(Bundle s) {
    super.onCreate(s);
    try {
      getWindow().setStatusBarColor(@BG@); getWindow().setNavigationBarColor(@BG@);
      LAST = this;
      root = new FrameLayout(this); root.setBackgroundColor(@BG@);
      w = new WebView(this); w.setBackgroundColor(@BG@); root.addView(w, new FrameLayout.LayoutParams(-1, -1)); setContentView(root);
      buildSplash("@LABEL@");
      WebSettings ws = w.getSettings(); ws.setJavaScriptEnabled(true); ws.setDomStorageEnabled(true); ws.setMediaPlaybackRequiresUserGesture(false);
      w.addJavascriptInterface(new Native(), "AppBoxNative");
      @BRIDGE_ATTACH@
      w.setWebViewClient(new WebViewClient() {
        @Override public void onPageFinished(WebView v, String url) { if (!pageFailed && splash != null) { splash.setVisibility(View.GONE); starting = false; } }
        @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
          if (r.isForMainFrame()) { pageFailed = true; failed("The page could not be loaded: " + e.getDescription(), null); }
        }
      });
      w.setWebChromeClient(new WebChromeClient() {
        @Override public void onShowCustomView(View v, CustomViewCallback cb) {
          if (!@FULLSCREEN@) { cb.onCustomViewHidden(); return; }
          if (custom != null) { cb.onCustomViewHidden(); return; }
          custom = v; customCb = cb; root.addView(v, new FrameLayout.LayoutParams(-1, -1)); w.setVisibility(View.GONE);
          getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
        }
        @Override public void onHideCustomView() { hideCustom(); }
      });
      begin();
    } catch (Throwable e) { android.util.Log.e("AppBox", "startup failed", e); throw new RuntimeException(e); }
  }
  void hideCustom() {
    if (custom == null) return;
    root.removeView(custom); custom = null; w.setVisibility(View.VISIBLE);
    getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_VISIBLE);
    if (customCb != null) { try { customCb.onCustomViewHidden(); } catch (Throwable t) { } customCb = null; }
  }
  @Override public void onBackPressed() {
    if (custom != null) { hideCustom(); return; }
    if (w == null) { super.onBackPressed(); return; }
    w.evaluateJavascript("(function(){try{return !!(@BACKJS@)}catch(e){return false}})()", v -> { if (!"true".equals(v)) moveTaskToBack(true); });
  }
  @Override protected void onStart() { super.onStart(); android.util.Log.i("AppBox", "lifecycle onStart"); @BRIDGE_START@ }
  @Override protected void onStop() { android.util.Log.i("AppBox", "lifecycle onStop"); @BRIDGE_STOP@ super.onStop(); }
  @Override protected void onDestroy() {
    android.util.Log.i("AppBox", "lifecycle onDestroy (isFinishing=" + isFinishing() + ", changingConfig=" + isChangingConfigurations() + ")");
    if (isFinishing()) { @STOPSVC@ }
    @BRIDGE_DESTROY@
    if (!(@KEEPSERVER@)) { stop(); PORT = -1; LAST = null; }
    super.onDestroy();
  }
}
"""
        keepalive = ('if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED) requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 2);\n'
                     '      Intent svc = new Intent(this, KeepAliveService.class); if (Build.VERSION.SDK_INT >= 26) startForegroundService(svc); else startService(svc);') if keep else ""
        for k, v in {"@PKG@": pkg, "@PYSO@": soname, "@LOADS@": loads, "@SETENV@": setenv, "@BG@": bgint, "@STAMP@": str(int(time.time())), "@FULLSCREEN@": "true" if fullscreen else "false",
                     "@KEEPALIVE@": keepalive, "@LABEL@": label.replace('"', ''), "@BRIDGE_ATTACH@": ("try { " + br + ".attach(this, root, w); } catch (Throwable t) { android.util.Log.e(\"AppBox\", \"bridge hook failed\", t); }") if br else "", "@BRIDGE_START@": ("try { " + br + ".onStart(); } catch (Throwable t) { android.util.Log.e(\"AppBox\", \"bridge hook failed\", t); }") if br else "",
                     "@BRIDGE_STOP@": ("try { " + br + ".onStop(); } catch (Throwable t) { android.util.Log.e(\"AppBox\", \"bridge hook failed\", t); }") if br else "", "@BRIDGE_DESTROY@": ("try { " + br + ".onDestroy(isFinishing()); } catch (Throwable t) { android.util.Log.e(\"AppBox\", \"bridge hook failed\", t); }") if br else "",
                     "@KEEPSERVER@": ("isFinishing() && " + br + ".keepAlive()") if br else "false", "@BACKJS@": back_js, "@STOPSVC@": "stopService(new Intent(this, KeepAliveService.class));" if keep else ""}.items():
            java = java.replace(k, v)
        files[f"app/src/main/java/{pkg.replace('.', '/')}/MainActivity.java"] = java
        if o.get("java_src"):
            jd = os.path.join(project_dir, str(o["java_src"]))
            copied = []
            for f in sorted(os.listdir(jd)) if os.path.isdir(jd) else []:
                if f.endswith(".java"):
                    with open(os.path.join(jd, f), encoding="utf-8") as fh:
                        files[f"app/src/main/java/{pkg.replace('.', '/')}/{f}"] = fh.read().replace("@PKG@", pkg)
                    copied.append(f)
            steps["java_src"] = {"success": bool(copied), "copied": copied, "from": jd}
        if keep:
            files[f"app/src/main/java/{pkg.replace('.', '/')}/KeepAliveService.java"] = r"""package @PKG@;
import android.app.*; import android.content.Intent; import android.content.pm.ServiceInfo; import android.os.*;
public class KeepAliveService extends Service {
  PowerManager.WakeLock lock;
  @Override public IBinder onBind(Intent i) { return null; }
  @Override public int onStartCommand(Intent i, int flags, int id) {
    NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
    if (Build.VERSION.SDK_INT >= 26) nm.createNotificationChannel(new NotificationChannel("keepalive", "Playback", NotificationManager.IMPORTANCE_LOW));
    PendingIntent pi = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), PendingIntent.FLAG_IMMUTABLE);
    Notification.Builder b = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, "keepalive") : new Notification.Builder(this);
    Notification n = b.setContentTitle("@LABEL@").setContentText("Keeps playing in the background").setSmallIcon(android.R.drawable.ic_media_play).setContentIntent(pi).setOngoing(true).build();
    if (Build.VERSION.SDK_INT >= 29) startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK); else startForeground(1, n);
    if (lock == null) { lock = ((PowerManager) getSystemService(POWER_SERVICE)).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "@PKG@:keepalive"); lock.acquire(); }
    return START_STICKY;
  }
  @Override public void onDestroy() { if (lock != null && lock.isHeld()) lock.release(); super.onDestroy(); }
}
""".replace("@PKG@", pkg).replace("@LABEL@", label.replace('"', ''))

    # ══ toolchain: everything needed to build desktop + Android apps, fetched into <home>/toolchain ══
    #   toolchain/<host>/{jdk, android-sdk, llvm-mingw}   host-specific binaries, one folder per host OS (windows, linux, macos)
    #   toolchain/{gradle, python-android, third_party, wheelhouse, gradle_home}   shared by all hosts
    def _tdir(self, host: Optional[str] = None) -> str:
        return os.path.join(self.toolchain, host or self.host_name())

    def _single_subdir(self, d: str) -> Optional[str]:
        if os.path.isdir(d):
            for e in sorted(os.listdir(d)):
                full = os.path.join(d, e)
                if os.path.isdir(full):
                    if os.path.isdir(os.path.join(full, "Contents", "Home")):
                        return os.path.join(full, "Contents", "Home")
                    return full
        return None

    def toolchain_env(self, host: Optional[str] = None) -> Dict[str, str]:
        """Environment pointing builds at the bundled JDK / Android SDK / Gradle / compilers of `host` (only what exists)."""
        host = host or self.host_name()
        td, env, paths = self._tdir(host), {}, []
        jdk = self._single_subdir(os.path.join(td, "jdk"))
        if jdk:
            env["JAVA_HOME"] = jdk
            paths.append(os.path.join(jdk, "bin"))
        gr = self._single_subdir(os.path.join(self.toolchain, "gradle"))
        if gr:
            paths.append(os.path.join(gr, "bin"))
        sdk = os.path.join(td, "android-sdk")
        if os.path.isdir(os.path.join(sdk, "platforms")) or os.path.isdir(os.path.join(sdk, "ndk")):
            env["ANDROID_HOME"] = env["ANDROID_SDK_ROOT"] = sdk
            paths.append(os.path.join(sdk, "platform-tools"))
        lm = self._single_subdir(os.path.join(td, "llvm-mingw"))
        if lm:
            paths.append(os.path.join(lm, "bin"))
        # Gradle's dependency cache lives INSIDE the toolchain, so the bootstrap's demo Android build fills it and it travels in AppBox.pt
        # (offline builds then work, e.g. in a sandbox without Google/Maven access).
        gh = os.path.join(self.toolchain, "gradle_home")
        os.makedirs(gh, exist_ok=True)
        env["GRADLE_USER_HOME"] = gh
        if paths:
            env["PATH"] = os.pathsep.join(paths + [os.environ.get("PATH", "")])
        return env

    def _wheelhouse_args(self) -> List[str]:
        w = os.path.join(self.toolchain, "wheelhouse")
        return ["--find-links", w] if os.path.isdir(w) and os.listdir(w) else []

    def _download(self, url: str, dest: str, retries: int = 3, sha1: Optional[str] = None) -> str:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            return dest
        last: Optional[Exception] = None
        for i in range(retries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "AppBox/1.0"})
                h = hashlib.sha1()
                with urllib.request.urlopen(req, timeout=60) as r, open(dest + ".part", "wb") as f:
                    total, got, shown = int(r.headers.get("Content-Length") or 0), 0, 0
                    while True:
                        b = r.read(1 << 20)
                        if not b:
                            break
                        f.write(b); h.update(b); got += len(b)
                        if got - shown > (100 << 20):
                            shown = got
                            print(f"    {os.path.basename(dest)}: {got >> 20} MB" + (f" / {total >> 20} MB" if total else ""), flush=True)
                if sha1 and h.hexdigest() != sha1:
                    raise CodeBoxError(f"checksum mismatch for {url}")
                os.replace(dest + ".part", dest)
                return dest
            except Exception as e:
                last = e
                time.sleep(2 * (i + 1))
        # Python's own HTTPS stack is sometimes reset by antivirus/VPN/proxies; curl and PowerShell use the OS network settings
        tools = [["curl.exe" if os.name == "nt" else "curl", "-L", "--fail", "--retry", "3", "-sS", "-o", dest + ".part", url]]
        if os.name == "nt":
            tools.append(["powershell", "-NoProfile", "-Command",
                          f"[Net.ServicePointManager]::SecurityProtocol='Tls12,Tls13'; $ProgressPreference='SilentlyContinue'; "
                          f"Invoke-WebRequest -UseBasicParsing -Uri '{url}' -OutFile '{dest}.part'"])
        for cmd in tools:
            try:
                if shutil.which(cmd[0]) and subprocess.run(cmd, timeout=3600).returncode == 0 and os.path.getsize(dest + ".part") > 0:
                    if sha1:
                        hh = hashlib.sha1()
                        with open(dest + ".part", "rb") as fh:
                            for chunk in iter(lambda: fh.read(1 << 20), b""):
                                hh.update(chunk)
                        if hh.hexdigest() != sha1:
                            continue
                    os.replace(dest + ".part", dest)
                    return dest
            except Exception as e:
                last = e
        raise CodeBoxError(f"download failed: {url}: {type(last).__name__}: {last} (tried Python, curl and PowerShell)")

    @staticmethod
    def _extract(archive: str, dest: str) -> None:
        """zip / tar(.gz/.xz); keeps the executable bit; symlinks that cannot be created (Windows) are skipped or copied."""
        os.makedirs(dest, exist_ok=True)
        if archive.endswith((".zip", ".nupkg")):
            with zipfile.ZipFile(archive) as z:
                links = []
                for info in z.infolist():
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        # zip stores a symlink as a tiny file holding the target path. Extracting it as a plain file breaks
                        # e.g. the NDK's bin/clang++ -> clang (cmake then runs a text file: "clang: error: no input files").
                        links.append((os.path.join(dest, *info.filename.rstrip("/").split("/")), z.read(info).decode("utf-8", "replace")))
                        continue
                    z.extract(info, dest)
                    if mode & 0o111:
                        os.chmod(os.path.join(dest, info.filename), mode & 0o777)
                for path, target in links:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    if os.path.lexists(path):
                        os.remove(path)
                    if os.name != "nt":
                        os.symlink(target, path)
                    else:                       # no symlinks without privileges: copy what they point to
                        src = os.path.normpath(os.path.join(os.path.dirname(path), target))
                        if os.path.isfile(src):
                            shutil.copy2(src, path)
                        elif os.path.isdir(src):
                            shutil.copytree(src, path, dirs_exist_ok=True)
        else:
            with tarfile.open(archive) as t:
                for m in t:
                    try:
                        t.extract(m, dest, filter="fully_trusted") if hasattr(tarfile, "fully_trusted_filter") else t.extract(m, dest)
                    except (OSError, tarfile.TarError):
                        if m.issym() or m.islnk():
                            continue
                        raise

    @staticmethod
    def _fix_exec(root: str) -> None:
        if os.name == "nt":
            return
        for dp, _, fs in os.walk(root):
            if os.path.basename(dp) == "bin":
                for f in fs:
                    p = os.path.join(dp, f)
                    os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    @staticmethod
    def _host_arch() -> str:
        return "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"

    # ---- JDK (per host)
    def tc_jdk(self, host: str) -> Dict[str, Any]:
        d = os.path.join(self._tdir(host), "jdk")
        j = self._single_subdir(d)
        if j and os.path.exists(os.path.join(j, "bin", "javac" + (".exe" if host == "windows" else ""))):
            return {"ok": True, "detail": f"JDK present ({host})"}
        shutil.rmtree(d, ignore_errors=True)
        osn = {"windows": "windows", "linux": "linux", "macos": "mac"}[host]
        arch = self._host_arch() if host == self.host_name() else "x64"
        ext = "zip" if host == "windows" else "tar.gz"
        url = f"https://api.adoptium.net/v3/binary/latest/{JDK_MAJOR}/ga/{osn}/{arch}/jdk/hotspot/normal/eclipse"
        try:
            arc = self._download(url, os.path.join(self.toolchain, "downloads", f"jdk{JDK_MAJOR}-{host}.{ext}"))
            self._extract(arc, d)
            self._fix_exec(d)
            return {"ok": self._single_subdir(d) is not None, "detail": f"Temurin JDK {JDK_MAJOR} ({host})"}
        except Exception as e:
            sj = shutil.which("java")
            if host == self.host_name() and sj:                 # offline fallback: copy the installed JDK
                home = os.path.dirname(os.path.dirname(os.path.realpath(sj)))
                if os.path.exists(os.path.join(home, "bin", "javac" + (".exe" if host == "windows" else ""))):
                    shutil.copytree(home, os.path.join(d, os.path.basename(home)), symlinks=(host != "windows"))
                    return {"ok": True, "detail": f"copied installed JDK {home} ({e})"}
            raise

    # ---- Gradle (shared)
    def tc_gradle(self) -> Dict[str, Any]:
        if self._single_subdir(os.path.join(self.toolchain, "gradle")):
            return {"ok": True, "detail": "gradle present"}
        arc = self._download(f"https://services.gradle.org/distributions/gradle-{GRADLE_VERSION}-bin.zip",
                             os.path.join(self.toolchain, "downloads", f"gradle-{GRADLE_VERSION}-bin.zip"))
        self._extract(arc, os.path.join(self.toolchain, "gradle"))
        self._fix_exec(os.path.join(self.toolchain, "gradle"))
        return {"ok": True, "detail": f"gradle {GRADLE_VERSION}"}

    # ---- Android SDK for ANY host OS, straight from Google's package index (no sdkmanager, so a Windows PC can fetch the Linux SDK too)
    @staticmethod
    def _parse_sdk_index(xml_text: str, host: str, wanted: List[str]) -> Dict[str, Dict[str, str]]:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml_text)
        hos = {"windows": "windows", "linux": "linux", "macos": "macosx"}[host]
        out: Dict[str, Dict[str, str]] = {}
        for pkg in root.iter():
            if pkg.tag.split("}")[-1] != "remotePackage" or pkg.get("path") not in wanted:
                continue
            path = pkg.get("path")
            best = None
            for ar in pkg.iter():
                if ar.tag.split("}")[-1] != "archive":
                    continue
                h = next((c.text for c in ar if c.tag.split("}")[-1] == "host-os"), None)
                if h not in (None, hos):
                    continue
                comp = next((c for c in ar if c.tag.split("}")[-1] == "complete"), None)
                if comp is None:
                    continue
                url = next((c.text for c in comp if c.tag.split("}")[-1] == "url"), None)
                sha = next((c.text for c in comp if c.tag.split("}")[-1] == "checksum"), None)
                cand = {"url": url, "sha1": sha}
                if h == hos or best is None:                    # host-specific archive beats the generic one
                    best = cand
            if best:
                out[path] = best
        return out

    def tc_android_sdk(self, host: str) -> Dict[str, Any]:
        sdk = os.path.join(self._tdir(host), "android-sdk")
        if all(os.path.isdir(os.path.join(sdk, *pkg.split(";"))) for pkg in ANDROID_PACKAGES):
            return {"ok": True, "detail": f"SDK + NDK present ({host})"}
        idx = self._download(SDK_INDEX_URL, os.path.join(self.toolchain, "downloads", "repository2-3.xml"))
        found = self._parse_sdk_index(open(idx, encoding="utf-8").read(), host, ANDROID_PACKAGES)
        missing = [p for p in ANDROID_PACKAGES if p not in found]
        if missing:
            return {"ok": False, "detail": f"not in Google's package index for {host}: {missing} (versions may have moved; edit ANDROID_PACKAGES)"}
        for pkg, a in found.items():
            dest = os.path.join(sdk, *pkg.split(";"))
            if os.path.isdir(dest):
                continue
            arc = self._download(SDK_REPO_BASE + a["url"], os.path.join(self.toolchain, "downloads", os.path.basename(a["url"])), sha1=a["sha1"])
            tmp = os.path.join(self.toolchain, "downloads", "x_" + re.sub(r"\W", "_", pkg) + "_" + host)
            shutil.rmtree(tmp, ignore_errors=True)
            self._extract(arc, tmp)
            kids = os.listdir(tmp)
            top = os.path.join(tmp, kids[0]) if len(kids) == 1 and os.path.isdir(os.path.join(tmp, kids[0])) else tmp
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(top, dest)
            shutil.rmtree(tmp, ignore_errors=True)
            if host != "windows":
                for sub in ("bin", "toolchains", "prebuilt"):
                    for dp, _, fs in os.walk(os.path.join(dest, sub)):
                        pass
                for dp, _, fs in os.walk(dest):                 # zip extraction keeps modes via _extract; belt and braces for tools
                    if os.path.basename(dp) in ("bin", "toolchains") or "/prebuilt/" in dp.replace("\\", "/") or dp.endswith("platform-tools"):
                        for f in fs:
                            fp = os.path.join(dp, f)
                            if not f.endswith((".so", ".a", ".h", ".txt", ".xml", ".json", ".properties", ".jar", ".py")):
                                try:
                                    os.chmod(fp, os.stat(fp).st_mode | 0o111)
                                except OSError:
                                    pass
        lic = os.path.join(sdk, "licenses")                     # accepting Google's SDK licenses = running bootstrap (stated in --help)
        os.makedirs(lic, exist_ok=True)
        open(os.path.join(lic, "android-sdk-license"), "w").write("\n".join(SDK_LICENSE_HASHES) + "\n")
        open(os.path.join(lic, "android-sdk-preview-license"), "w").write("84831b9409646a918e30573bab4c9c91346d8abd\n")
        return {"ok": True, "detail": f"installed {', '.join(ANDROID_PACKAGES)} ({host})"}

    # ---- llvm-mingw: C++ compiler for Windows (runs on Windows, and on Linux/macOS to cross-compile .exe files)
    def tc_llvm_mingw(self, host: str) -> Dict[str, Any]:
        d = os.path.join(self._tdir(host), "llvm-mingw")
        if self._single_subdir(d):
            return {"ok": True, "detail": f"llvm-mingw present ({host})"}
        name = {"windows": "ucrt-x86_64.zip", "linux": "ucrt-ubuntu-20.04-x86_64.tar.xz", "macos": "ucrt-macos-universal.tar.xz"}[host]
        fn = f"llvm-mingw-{LLVM_MINGW}-{name}"
        arc = self._download(f"https://github.com/mstorsjo/llvm-mingw/releases/download/{LLVM_MINGW}/{fn}", os.path.join(self.toolchain, "downloads", fn))
        self._extract(arc, d)
        self._fix_exec(d)
        return {"ok": self._single_subdir(d) is not None, "detail": f"llvm-mingw {LLVM_MINGW} ({host})"}

    # ---- Android CPython (shared)
    @staticmethod
    def _abi_dir(abi: str) -> str:
        return "python-android" if abi == "arm64-v8a" else f"python-android-{abi}"

    def _pyandroid_info(self, override: Optional[str] = None, abi: str = "arm64-v8a") -> Optional[Dict[str, str]]:
        root = override or os.path.join(self.toolchain, self._abi_dir(abi))
        if not os.path.isdir(root):
            return None
        for dp, dns, fs in os.walk(root):
            sos = [f for f in fs if re.fullmatch(r"libpython3\.\d+\.so", f)]
            if sos:
                prefix = os.path.dirname(dp)
                ver = re.search(r"3\.\d+", sos[0]).group(0)
                inc = os.path.join(prefix, "include", f"python{ver}")
                std = os.path.join(prefix, "lib", f"python{ver}")
                if os.path.isdir(inc) and os.path.isdir(std):
                    return {"version": ver, "so": os.path.join(dp, sos[0]), "include": inc, "stdlib": std, "prefix": prefix}
        return None

    def tc_python_android(self, url: Optional[str] = None, abi: str = "arm64-v8a") -> Dict[str, Any]:
        if self._pyandroid_info(abi=abi):
            return {"ok": True, "detail": f"Android CPython present ({abi})"}
        arch = {"arm64-v8a": "aarch64", "x86_64": "x86_64"}[abi]
        urls = [url] if url else [f"https://www.python.org/ftp/python/{v}/python-{v}-{arch}-linux-android.tar.gz" for v in PY_ANDROID_VERSIONS]
        errs = []
        for u in urls:
            try:
                arc = self._download(u, os.path.join(self.toolchain, "downloads", os.path.basename(u)))
                self._extract(arc, os.path.join(self.toolchain, self._abi_dir(abi)))
                if self._pyandroid_info(abi=abi):
                    return {"ok": True, "detail": u}
                errs.append(f"{u}: unexpected archive layout")
            except Exception as e:
                errs.append(str(e))
        return {"ok": False, "detail": "no Android CPython build found; pass --python-android-url or --python-android-dir. " + " | ".join(errs)[-500:]}

    # ---- desktop window libraries (shared)
    def tc_webview(self) -> Dict[str, Any]:
        d = os.path.join(self.toolchain, "third_party")
        self._download(WEBVIEW_H_URL, os.path.join(d, "webview.h"))
        arc = self._download(WEBVIEW2_NUPKG, os.path.join(self.toolchain, "downloads", "webview2.nupkg"))
        if not os.path.isdir(os.path.join(d, "webview2")):
            self._extract(arc, os.path.join(d, "webview2"))
        return {"ok": True, "detail": "webview.h + WebView2 SDK (Windows windows need the Edge WebView2 runtime, preinstalled on Windows 10/11; "
                                      "Linux windows need libwebkit2gtk-4.1-dev)"}

    def _pywin_dir(self) -> Optional[str]:
        d = os.path.join(self.toolchain, "python-windows")
        return d if os.path.exists(os.path.join(d, "python.exe")) else None

    def tc_python_windows(self) -> Dict[str, Any]:
        """Embeddable CPython for Windows: copied into every Windows app as <app>/python, so the app runs on a PC without Python."""
        if self._pywin_dir():
            return {"ok": True, "detail": "Windows embeddable CPython present"}
        errs = []
        for v in PY_WIN_EMBED_VERSIONS:
            u = f"https://www.python.org/ftp/python/{v}/python-{v}-embed-amd64.zip"
            try:
                arc = self._download(u, os.path.join(self.toolchain, "downloads", os.path.basename(u)))
                d = os.path.join(self.toolchain, "python-windows")
                shutil.rmtree(d, ignore_errors=True)
                self._extract(arc, d)
                open(os.path.join(d, "VERSION"), "w").write(v)
                if self._pywin_dir():
                    return {"ok": True, "detail": u}
                errs.append(f"{u}: unexpected archive layout")
            except Exception as e:
                errs.append(str(e))
        return {"ok": False, "detail": "no Windows embeddable CPython: " + " | ".join(errs)[-500:]}

    def tc_prefetch(self, requirements: Optional[List[str]] = None) -> Dict[str, Any]:
        """Wheels for desktop and Android into toolchain/wheelhouse, so later builds work offline."""
        reqs = [self._check_requirement(r) for r in (requirements or [])]
        if not reqs:
            return {"ok": True, "detail": "nothing to prefetch"}
        w = os.path.join(self.toolchain, "wheelhouse")
        os.makedirs(w, exist_ok=True)
        r1 = self._run([sys.executable, "-m", "pip", "download", "--quiet", "-d", w, *reqs], self.toolchain)
        info = self._pyandroid_info()
        r2 = {"success": True}
        if info:
            r2 = self._run([sys.executable, "-m", "pip", "download", "--quiet", "-d", w, "--platform", "android_24_arm64_v8a",
                            "--python-version", info["version"], "--implementation", "cp", "--only-binary=:all:", *reqs], self.toolchain)
        return {"ok": r1["success"], "detail": f"desktop wheels {'ok' if r1['success'] else 'FAILED'}, android wheels "
                                               f"{'ok' if r2['success'] else 'unavailable for some packages'}"}

    def bootstrap(self, hosts: Optional[List[str]] = None, android: bool = True, desktop_ui: bool = True, python_android_url: Optional[str] = None,
                  python_android_dir: Optional[str] = None, prefetch: Optional[List[str]] = None, selftest: bool = True) -> Dict[str, Any]:
        """Fetch every tool a build can need for each host OS in `hosts` (default: this machine + linux), then build a demo
        app (desktop, Windows cross-build when possible, Android) to prove it and to warm the Gradle cache."""
        me = self.host_name()
        hosts = hosts or sorted({me, "linux"}, key=lambda h: (h != me, h))
        report: Dict[str, Any] = {"host": platform.platform(), "python": sys.version.split()[0], "hosts": hosts, "steps": {}}

        def step(name, fn, *a, **k):
            print(f"[bootstrap] {name} ...", flush=True)
            t0 = time.time()
            try:
                r = fn(*a, **k)
            except Exception as e:
                r = {"ok": False, "detail": f"{type(e).__name__}: {e}"}
            r["seconds"] = round(time.time() - t0, 1)
            report["steps"][name] = r
            print(f"[bootstrap]   {'ok' if r['ok'] else 'FAILED'}: {r['detail'][:300]}", flush=True)
            return r

        step("node", lambda: {"ok": shutil.which("node") is not None and shutil.which("npm") is not None,
                              "detail": "node+npm found" if shutil.which("npm") else "node/npm missing: install Node.js from nodejs.org (only needed for frontends with a package.json)"})
        for h in hosts:
            step(f"llvm-mingw[{h}]", self.tc_llvm_mingw, h)
        if desktop_ui:
            step("webview", self.tc_webview)
        if android:
            for h in hosts:
                step(f"jdk[{h}]", self.tc_jdk, h)
            step("gradle", self.tc_gradle)
            for h in hosts:
                step(f"android-sdk+ndk[{h}]", self.tc_android_sdk, h)
            if python_android_dir:
                ok = bool(self._pyandroid_info(python_android_dir))
                if ok:
                    shutil.copytree(python_android_dir, os.path.join(self.toolchain, "python-android"), dirs_exist_ok=True)
                report["steps"]["python-android"] = {"ok": ok, "detail": f"using {python_android_dir}", "seconds": 0}
            else:
                step("python-android", self.tc_python_android, python_android_url)
            step("python-android[x86_64]", self.tc_python_android, None, "x86_64")      # for emulator tests on x86_64 machines
        step("python-windows", self.tc_python_windows)
        if prefetch:
            step("prefetch", self.tc_prefetch, prefetch)
        if selftest:
            name = "selftest"
            logdir = os.path.join(self.base_dir, "logs")
            shutil.rmtree(self.project_path(name), ignore_errors=True)
            self.new_project(name, requirements=["six"])
            d = self.build_desktop(name)
            c = (d.get("steps", {}).get("compile") or {})
            report["steps"][f"selftest-desktop-build[{me}]"] = {"ok": d["success"], "detail": ("built" if d["success"] else (_diag(c, logdir, f"desktop-build-{me}") if c else (d.get("note") or "failed"))), "seconds": d.get("seconds", 0)}
            t = self.test_desktop(name) if d["success"] else {"success": False}
            report["steps"][f"selftest-desktop-run[{me}]"] = {"ok": bool(t.get("success")), "detail": json.dumps(t.get("requests", t))[:300], "seconds": 0}
            if me != "windows":
                w = self.build_desktop(name, install=False, target="windows")
                wc = w.get("steps", {}).get("compile") or {}
                report["steps"]["selftest-windows-crossbuild"] = {"ok": w["success"], "detail": ("built" if w["success"] else (_diag(wc, logdir, "windows-crossbuild") if wc else (w.get("note") or "failed"))), "seconds": w.get("seconds", 0)}
            if android:
                a = self.build_android(name)
                gs = a.get("steps", {}).get("gradle") or {}
                why = a.get("apk") or a.get("note") or (_diag(gs, logdir, "android-gradle") if gs else "failed")
                if a.get("steps", {}).get("gradle_offline_failed"):
                    _diag(a["steps"]["gradle_offline_failed"], logdir, "android-gradle-offline")
                report["steps"]["selftest-android-build"] = {"ok": bool(a.get("built")), "detail": why, "seconds": 0}
                if a.get("built"):
                    open(os.path.join(self.toolchain, "gradle_warm"), "w").write(str(time.time()))
                if self._pyandroid_info(abi="x86_64"):        # also warm the x86_64 (emulator) build
                    ax = self.build_android(name, abi="x86_64")
                    gx = ax.get("steps", {}).get("gradle") or {}
                    report["steps"]["selftest-android-build[x86_64]"] = {"ok": bool(ax.get("built")), "detail": ax.get("apk") or ax.get("note") or (_diag(gx, logdir, "android-gradle-x86_64") if gx else "failed"), "seconds": 0}
        report["ok"] = all(v["ok"] for v in report["steps"].values())
        with open(os.path.join(self.base_dir, "bootstrap_report.json"), "w") as f:
            json.dump(report, f, indent=2)
        return report

    def doctor(self) -> Dict[str, Any]:
        env = self.toolchain_env()
        w = lambda c: shutil.which(c, path=env.get("PATH", os.environ.get("PATH")))
        info = self._pyandroid_info()
        hosts = [h for h in ("windows", "linux", "macos") if os.path.isdir(self._tdir(h))]
        return {"this_host": self.host_name(), "toolchain_hosts": hosts, "c++": w("g++") or w("clang++") or w("x86_64-w64-mingw32-clang++"),
                "node": w("node"), "npm": w("npm"), "java": w("java"), "gradle": w("gradle"), "android_sdk": env.get("ANDROID_HOME"),
                "python_android": info["version"] if info else None,
                "window_support": {t: bool(self._find_webview(t)) for t in ("windows", "linux", "macos")},
                "gradle_cache_warm": os.path.exists(os.path.join(self.toolchain, "gradle_warm")),
                "wheelhouse_files": len(os.listdir(os.path.join(self.toolchain, "wheelhouse"))) if os.path.isdir(os.path.join(self.toolchain, "wheelhouse")) else 0}

    # ══ AppBox.pt: one file holding this script and the whole toolchain ═══════════════════════════
    # AppBox.pt is a zip archive with a __main__.py, so `python AppBox.pt <command>` runs it directly; on first use it
    # unpacks its toolchain next to itself. In the Linux sandbox: `python AppBox.pt doctor`, `python AppBox.pt build myapp --target android`.
    def build_pt(self, out: Optional[str] = None, script_source: Optional[str] = None) -> str:
        out = os.path.abspath(out or "AppBox.pt")
        src = script_source if script_source is not None else _self_source()
        print(f"[pt] writing {out} (large; several minutes) ...", flush=True)
        n = 0
        with zipfile.ZipFile(out + ".tmp", "w", zipfile.ZIP_DEFLATED, compresslevel=3, allowZip64=True) as z:
            zi = zipfile.ZipInfo("__main__.py", time.localtime()[:6]); zi.external_attr = 0o644 << 16
            z.writestr(zi, src)
            for root_dir, arc_root in ((self.toolchain, "appbox_home/toolchain"),):
                for dp, dns, fs in os.walk(root_dir, followlinks=True):
                    dns[:] = [d for d in dns if not (dp == root_dir and d == "downloads")]
                    for f in fs:
                        fp = os.path.join(dp, f)
                        if not os.path.isfile(fp):
                            continue
                        arc = arc_root + "/" + os.path.relpath(fp, root_dir).replace(os.sep, "/")
                        try:
                            info = zipfile.ZipInfo.from_file(fp, arc)
                            info.compress_type = zipfile.ZIP_STORED if f.endswith((".jar", ".zip", ".gz", ".xz", ".nupkg", ".apk")) else zipfile.ZIP_DEFLATED
                            with open(fp, "rb") as fh, z.open(info, "w", force_zip64=True) as dst:
                                shutil.copyfileobj(fh, dst, 1 << 20)
                            n += 1
                        except OSError:
                            pass
            rep = os.path.join(self.base_dir, "bootstrap_report.json")
            if os.path.exists(rep):
                z.write(rep, "appbox_home/bootstrap_report.json")
        os.replace(out + ".tmp", out)
        print(f"[pt] {n} files, {os.path.getsize(out) >> 20} MB", flush=True)
        return out


def _diag(res: Dict[str, Any], logdir: str, name: str, limit: int = 6000) -> str:
    """Save the FULL output of a failed command to <logdir>/<name>.log and return the part that explains the failure:
    compiler 'error:' lines, Gradle's 'What went wrong' block and 'Caused by' lines, then the tail. (Warnings are skipped.)"""
    out = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
    try:
        os.makedirs(logdir, exist_ok=True)
        with open(os.path.join(logdir, name + ".log"), "w", encoding="utf-8", errors="replace") as f:
            f.write(out)
    except OSError:
        pass
    lines = out.splitlines()
    keep: List[str] = []
    for i, ln in enumerate(lines):
        low = ln.lower()
        if (" error:" in low or "fatal error" in low or "undefined reference" in low or "caused by:" in low
                or low.startswith(("* what went wrong", "execution failed", "> ", "failure:"))):
            keep.extend(lines[max(0, i - 1):i + 4] if " error:" in low or "fatal error" in low else lines[i:i + 3])
    seen, uniq = set(), []
    for ln in keep:
        if ln not in seen:
            seen.add(ln); uniq.append(ln)
    text = "\n".join(uniq)[:limit // 2] + "\n---- tail ----\n" + "\n".join(lines[-40:])
    return text[-limit:] if len(text) > limit else text


SHARD_MB = 50


def shard_file(path: str, outdir: str, shard_mb: int = SHARD_MB) -> str:
    """Split `path` into <outdir>/<name>.NNNN pieces of `shard_mb` MB plus <name>.manifest.json (sha256 of every piece and of
    the whole file), so small pieces can be moved one at a time (retry-friendly) and reassembled with join_shards()."""
    os.makedirs(outdir, exist_ok=True)
    name, size, whole = os.path.basename(path), shard_mb << 20, hashlib.sha256()
    parts = []
    with open(path, "rb") as src:
        i = 0
        while True:
            chunk = src.read(size)
            if not chunk:
                break
            whole.update(chunk)
            pn = f"{name}.{i:04d}"
            with open(os.path.join(outdir, pn), "wb") as d:
                d.write(chunk)
            parts.append({"name": pn, "size": len(chunk), "sha256": hashlib.sha256(chunk).hexdigest()})
            i += 1
    man = {"file": name, "size": os.path.getsize(path), "sha256": whole.hexdigest(), "shard_mb": shard_mb, "parts": parts}
    mp = os.path.join(outdir, name + ".manifest.json")
    with open(mp, "w") as f:
        json.dump(man, f, indent=1)
    print(f"[shard] {name}: {len(parts)} pieces of <= {shard_mb} MB in {outdir}", flush=True)
    return mp


def join_shards(shard_dir: str, out: Optional[str] = None) -> str:
    """Reassemble the file described by the manifest in `shard_dir`; verifies every piece's and the whole file's sha256."""
    mans = [f for f in os.listdir(shard_dir) if f.endswith(".manifest.json")]
    if len(mans) != 1:
        raise CodeBoxError(f"expected exactly one *.manifest.json in {shard_dir}, found {mans}")
    man = json.load(open(os.path.join(shard_dir, mans[0])))
    out = os.path.abspath(out or os.path.join(os.getcwd(), man["file"]))
    whole = hashlib.sha256()
    with open(out + ".tmp", "wb") as dst:
        for p in man["parts"]:
            fp = os.path.join(shard_dir, p["name"])
            if not os.path.isfile(fp):
                raise CodeBoxError(f"missing piece {p['name']}")
            data = open(fp, "rb").read()
            if hashlib.sha256(data).hexdigest() != p["sha256"]:
                raise CodeBoxError(f"piece {p['name']} is corrupt (sha256 mismatch); download it again")
            whole.update(data)
            dst.write(data)
    if whole.hexdigest() != man["sha256"]:
        raise CodeBoxError("reassembled file does not match the manifest sha256")
    os.replace(out + ".tmp", out)
    print(f"[join] {out} ({os.path.getsize(out) >> 20} MB) verified", flush=True)
    return out


def _self_source() -> str:
    """This program's own source text (works when run as a script or from inside AppBox.pt)."""
    try:
        if "__loader__" in globals() and hasattr(__loader__, "get_data") and "__file__" in globals():
            return __loader__.get_data(__file__).decode("utf-8")
    except Exception:
        pass
    with open(os.path.abspath(sys.argv[0]), encoding="utf-8") as f:
        return f.read()


def _running_from_pt() -> Optional[str]:
    a = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    return a if a and os.path.isfile(a) and zipfile.is_zipfile(a) else None


def unpack_pt(pt: str, home: str) -> None:
    """Extract the toolchain from AppBox.pt into <home> (first run only)."""
    if any(os.path.isdir(os.path.join(home, "toolchain", h)) for h in ("linux", "windows", "macos")):
        return                                                  # already unpacked (a bare empty toolchain/ dir, e.g. made by `doctor`, does not count)
    print(f"[pt] first run: unpacking toolchain from {os.path.basename(pt)} into {home} ...", flush=True)
    with zipfile.ZipFile(pt) as z:
        for info in z.infolist():
            if not info.filename.startswith("appbox_home/"):
                continue
            rel = info.filename[len("appbox_home/"):]
            if not rel:
                continue
            dest = os.path.join(home, *rel.split("/"))
            if info.is_dir():
                os.makedirs(dest, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as s, open(dest, "wb") as d:
                shutil.copyfileobj(s, d, 1 << 20)
            mode = info.external_attr >> 16
            if mode & 0o111 and os.name != "nt":
                os.chmod(dest, mode & 0o777)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="AppBox", description=(
        "Build JavaScript + Python apps inside a native C++ container for Windows, Linux, macOS and Android.\n"
        "Run with no arguments to build AppBox.pt: it downloads every tool (JDK, Gradle, Android SDK+NDK, Android Python, C++ compilers,\n"
        "webview) for this PC and for Linux, self-tests, and packs it all into one file. Running it accepts Google's Android SDK license\n"
        "and the licenses of the other downloaded tools."), formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pt", default=None, help="path of AppBox.pt to take the toolchain from (needed with Python < 3.13, which cannot run a >4 GB zip "
                                               "directly as `python AppBox.pt`): python AppBox.py --pt AppBox.pt build myapp --target android")
    ap.add_argument("--home", default=None, help="storage, projects and toolchain directory (default ./appbox_home; on Windows keep the path SHORT, e.g. C:\\ab)")
    sp = ap.add_subparsers(dest="cmd")
    b = sp.add_parser("bootstrap", help="(default) download every tool, self-test, and write AppBox.pt")
    b.add_argument("--hosts", nargs="*", choices=["windows", "linux", "macos"], help="host OSes to fetch toolchains for (default: this PC + linux)")
    b.add_argument("--no-android", action="store_true"); b.add_argument("--no-ui", action="store_true"); b.add_argument("--no-selftest", action="store_true")
    b.add_argument("--no-pt", action="store_true"); b.add_argument("--out", default="AppBox.pt")
    b.add_argument("--shard-mb", type=int, default=SHARD_MB, help="after writing AppBox.pt also split it into pieces of this many MB in <out>.shards/ (0 = don't)")
    b.add_argument("--python-android-url"); b.add_argument("--python-android-dir")
    b.add_argument("--prefetch", nargs="*", default=[], help="python packages to pre-download as wheels (desktop + android)")
    sp.add_parser("doctor", help="show which tools are available")
    n = sp.add_parser("new"); n.add_argument("name"); n.add_argument("--requirements", nargs="*", default=[])
    bd = sp.add_parser("build"); bd.add_argument("name"); bd.add_argument("--target", choices=["desktop", "windows", "linux", "macos", "android", "all"], default="desktop")
    bd.add_argument("--no-install", action="store_true"); bd.add_argument("--abi", default="arm64-v8a", choices=["arm64-v8a", "x86_64"], help="Android ABI (x86_64 is for emulators)")
    t = sp.add_parser("test", help="run the built desktop app for this OS and check frontend + API"); t.add_argument("name")
    t.add_argument("--window", action="store_true", help="start the real native window instead of --headless")
    t.add_argument("--paths", nargs="*", help="URL paths to GET and expect 200 (default: / and /api/hello, the template's routes)")
    ta = sp.add_parser("test-android", help="install + run the APK on a running emulator/device (adb) and check frontend + API"); ta.add_argument("name")
    ta.add_argument("--abi", default="x86_64", choices=["arm64-v8a", "x86_64"])
    pk = sp.add_parser("pack", help="rewrite AppBox.pt from the current toolchain"); pk.add_argument("--out", default="AppBox.pt")
    pk.add_argument("--shard-mb", type=int, default=SHARD_MB)
    sh = sp.add_parser("shard", help="split a file (default AppBox.pt) into small verified pieces"); sh.add_argument("file", nargs="?", default="AppBox.pt")
    sh.add_argument("--outdir"); sh.add_argument("--shard-mb", type=int, default=SHARD_MB)
    jn = sp.add_parser("join", help="reassemble a file from a folder of pieces + manifest and verify it"); jn.add_argument("shard_dir"); jn.add_argument("--out")
    a = ap.parse_args(argv)
    if a.cmd == "shard":
        shard_file(a.file, a.outdir or os.path.abspath(a.file) + ".shards", a.shard_mb); return 0
    if a.cmd == "join":
        join_shards(a.shard_dir, a.out); return 0
    pt = os.path.abspath(a.pt) if a.pt else _running_from_pt()
    home = os.path.abspath(a.home or os.path.join(os.path.dirname(pt) if pt else os.getcwd(), "appbox_home"))
    if pt and a.cmd not in (None, "bootstrap", "pack"):
        unpack_pt(pt, home)
    elif pt and a.cmd == "pack":
        unpack_pt(pt, home)
    if len(home) > 40 and os.name == "nt":
        print(f"warning: home path is long ({len(home)} chars); Gradle/NDK can hit Windows' 260-character path limit. Use --home C:\\ab", file=sys.stderr)
    ab = AppBox(base_dir=home)
    cmd = a.cmd or "bootstrap"
    if cmd == "bootstrap":
        o = a if a.cmd else ap.parse_args(["bootstrap"])
        rep = ab.bootstrap(hosts=o.hosts, android=not o.no_android, desktop_ui=not o.no_ui, python_android_url=o.python_android_url,
                           python_android_dir=o.python_android_dir, prefetch=o.prefetch, selftest=not o.no_selftest)
        for k, v in rep["steps"].items():
            print(f"[{'ok' if v['ok'] else 'FAILED'}] {k}", flush=True)
            if not v["ok"]:
                print(v["detail"], flush=True)
        if not o.no_pt:
            ptp = ab.build_pt(o.out)
            print("AppBox.pt:", ptp)
            if o.shard_mb:
                shard_file(ptp, os.path.abspath(ptp) + ".shards", o.shard_mb)
            lg = os.path.join(ab.base_dir, "logs")
            if os.path.isdir(lg):
                shutil.make_archive(os.path.join(os.path.dirname(os.path.abspath(ptp)), "bootstrap_logs"), "zip", lg)
        print("report:", os.path.join(ab.base_dir, "bootstrap_report.json"))
        if not rep["ok"]:
            print("Some steps failed (see report). AppBox.pt was still written with everything that did download; send me the report.")
        return 0 if rep["ok"] else 2
    if cmd == "doctor":
        print(json.dumps(ab.doctor(), indent=2)); return 0
    if cmd == "new":
        print(ab.new_project(a.name, a.requirements)); return 0
    if cmd == "build":
        out = {}
        if a.target in ("desktop", "windows", "linux", "macos", "all"):
            out["desktop"] = ab.build_desktop(a.name, install=not a.no_install, target=None if a.target in ("desktop", "all") else a.target)
        if a.target in ("android", "all"):
            out["android"] = ab.build_android(a.name, install=not a.no_install, abi=a.abi)
        print(json.dumps(out, indent=2, default=str)); return 0 if all(v.get("success") for v in out.values()) else 1
    if cmd == "test":
        r = ab.test_desktop(a.name, paths=a.paths, window=a.window); print(json.dumps(r, indent=2)); return 0 if r["success"] else 1
    if cmd == "test-android":
        r = ab.test_android(a.name, abi=a.abi); print(json.dumps(r, indent=2)); return 0 if r["success"] else 1
    if cmd == "pack":
        ptp = ab.build_pt(a.out)
        print(ptp)
        if a.shard_mb:
            shard_file(ptp, os.path.abspath(ptp) + ".shards", a.shard_mb)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
