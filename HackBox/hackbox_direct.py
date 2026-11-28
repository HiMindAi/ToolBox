"""hackbox_direct: a thin, direct-use layer over HackBox for an agent that can already reason about what to edit
(this copy is set up for Claude's own direct use, in its own sandbox).

There is no plan/select/spec staging and no separate model to drive it. The agent calls hack_locate, reads the
candidates itself, decides what to edit, and calls edit(...) with the tool+args it chose. What this module
still does for you, in code rather than in judgment:
  - guard checks before anything is applied (allow-listed edit tools only, expect/count required, the
    same-length rule for hack_patch_bytes, no unfilled <placeholder> text, the address must match the located
    candidate)
  - applying the edit (including the hack_apk_build src_id plumbing, and the {file,replace,count} <-> edits=[...] shape)
  - verification: re-run hack_diff_binaries / hack_apk_signature and check the tool's own read-back/parse facts
  - a case: open_case/put_bytes wrapper around the loaded HackBox module

Typical session:
    hb = HackBoxSession(hack)                    # hack = loaded HackBox.pt module, or a HackBoxModule instance
    hb.case("open-source", "editing a game for testing")
    path = hb.stage("/path/to/file.exe")
    ident = hb.identify(path)
    found = hb.locate(path, "make the player jump higher", value="0.42")
    for c in found["candidates"][:5]: print(c["id"], c["kind"], c["score"], c["where"], c["text"][:80])
    # pick one, build an edit from its template, fill in the real value
    result = hb.edit(path, "hack_patch_bytes", {"address": "...", "expect": "...", "hex_data": "..."}, candidate=found["candidates"][0])
    print(result["ok"], result.get("output"), result.get("problem"))

Everything the toolbox itself knows how to do is listed by hb.tools() and hb.guide(topic=...); start there
when unsure which tool to use for a given format.
"""
import json
import os
import re

ALLOWED_EDIT = {"hack_patch_bytes", "hack_apk_build", "hack_patch_function_c"}
NATIVE_FMT = {"pe", "elf", "macho", "dex", "raw"}


def _facts(res):
    """HackBox tool results come back as either a bare dict of fields or {"digest": {"facts": [{"key","value"}, ...]}}; normalize to a flat dict."""
    d = (res or {}).get("digest") or res or {}
    return {f["key"]: f["value"] for f in d.get("facts", []) if isinstance(f, dict) and "key" in f} if isinstance(d, dict) and "facts" in d else dict(d) if isinstance(d, dict) else {}


def _clip(s, n=600):
    s = str(s)
    return s if len(s) <= n else s[:n - 1] + "…"


class HackBoxSession:
    def __init__(self, hack):
        """`hack` is the loaded HackBox module: import HackBox.pt with torch.package and call .load_pickle("hackbox", "module.pkl")
        to get it. Exposes call/open_case/put_bytes/tools/info/guide/out_dir/get_file."""
        self.hack = hack

    # ---- low-level plumbing -------------------------------------------------
    def call(self, tool, **args):
        r = self.hack.call(tool, args)
        r = r["result"] if isinstance(r, dict) and "result" in r else r
        return json.loads(r) if isinstance(r, str) else r

    def tools(self):
        return self.hack.tools() if hasattr(self.hack, "tools") else self.call("hack_capabilities")

    def info(self):
        return self.hack.info() if hasattr(self.hack, "info") else _facts(self.call("hack_info"))

    def guide(self, question=None, topic=None, tool=None, detail=None):
        return self.hack.guide(question, topic, tool, detail)

    # ---- case / staging -------------------------------------------------------
    def case(self, basis, statement):
        """basis: owned | authorized | open-source | ctf | interoperability. Must be set before anything else."""
        return self.hack.open_case(basis, statement)

    def stage(self, local_path):
        """Copy a file from the agent's own filesystem into the current case so HackBox tools can see it. Returns the in-case path."""
        if os.path.isfile(local_path):
            return self.hack.put_bytes(os.path.basename(local_path), open(local_path, "rb").read())
        return local_path

    def get_file(self, path):
        """Pull a file HackBox produced (e.g. a rebuilt APK) back out of the case, as bytes."""
        return self.hack.get_file(path)

    def identify(self, path):
        return _facts(self.call("hack_identify", path=path))

    def locate(self, path, goal, value=None, limit=10):
        """The goal->location helper. goal is a plain-English description ("rename the warrior class", "make jumps higher");
        value, if you already know the existing number/text to find, sharpens constant/string matches a lot. Returns
        {"candidates": [...], "format": ..., "notes": [...]}, each candidate with an "edit" template that already carries
        the required guard (expect/count) -- fill in only the new value and, for hack_patch_bytes, the replacement hex."""
        args = {"path": path, "goal": goal, "limit": limit}
        if value is not None:
            args["value"] = str(value)
        return _facts(self.call("hack_locate", **args))

    # ---- editing ---------------------------------------------------------------
    @staticmethod
    def normalize(tool, args):
        """hack_locate's APK template is {file, replace, count}; hack_apk_build wants edits=[{...}]. Accept either."""
        args = dict(args)
        if tool == "hack_apk_build" and "edits" not in args and args.get("file"):
            args["edits"] = [{k: args.pop(k) for k in ("file", "replace", "count") if k in args}]
        if isinstance(args.get("edits"), str):
            try:
                args["edits"] = json.loads(args["edits"])
            except Exception:
                pass
        return args

    def check(self, tool, args, candidate=None):
        """Deterministic guard, run before anything touches disk. Returns '' when acceptable, else the problem."""
        args = self.normalize(tool, args)
        if tool not in ALLOWED_EDIT:
            return "tool %r is not an allowed edit tool %s" % (tool, sorted(ALLOWED_EDIT))
        t = (candidate or {}).get("edit") or {}
        if t.get("tool") and t["tool"] != tool:
            return "candidate template uses %s, not %s" % (t["tool"], tool)
        if re.search(r"<(new[^>]*|\d+ bytes)>", json.dumps(args)):
            return "unfilled <placeholder> in args"
        if tool == "hack_patch_bytes":
            hx = re.sub(r"\s+", "", str(args.get("hex_data", "")))
            if not args.get("expect"):
                return "missing expect guard"
            if not hx or len(hx) % 2 or not re.fullmatch(r"[0-9a-fA-F]+", hx):
                return "hex_data must be even-length hex"
            exp_len = len(re.sub(r"\s+", "", str(args["expect"])))
            if len(hx) != exp_len:                                        # always enforced, candidate or not
                return "hex_data length must equal expect length (same-length rule)"
            if t.get("args", {}).get("address") and args.get("address") != t["args"]["address"]:
                return "address differs from the located candidate"
        if tool == "hack_apk_build":
            try:
                edits = json.loads(args["edits"]) if isinstance(args.get("edits"), str) else args.get("edits")
            except Exception:
                return "edits is not valid JSON"
            if not isinstance(edits, list) or not edits:
                return "edits must be a non-empty list"
            for e in edits:
                if not e.get("file") or not isinstance(e.get("replace"), list) or len(e["replace"]) != 2 or not e.get("count"):
                    return "each edit needs file, replace [old,new], count"
        return ""

    def apply(self, path, tool, args):
        a = self.normalize(tool, dict(args))
        if tool == "hack_apk_build":
            dec = _facts(self.call("hack_apk_decode", path=path))
            a["src_id"] = (dec.get("decoded") or {}).get("src_id") or a.get("src_id")
            a.pop("path", None)
        else:
            a.setdefault("path", path)
        if isinstance(a.get("edits"), list):
            a["edits"] = json.dumps(a["edits"])
        return self.call(tool, **a)

    @staticmethod
    def _saved(facts):
        for k in ["signed"] + [k for k in facts if k not in ("signed", "built")]:
            v = facts.get(k)
            if isinstance(v, dict) and v.get("saved_as"):
                return v["saved_as"]
        return ""

    def verify(self, result, original_path, fmt=None):
        f = _facts(result)
        saved = self._saved(f)
        v = {"saved_as": saved, "facts": {k: _clip(x, 200) for k, x in f.items()}}
        if not saved:
            v["ok"] = False
            v["problem"] = "edit tool returned no output file"
            return v
        vf = f.get("verification")
        if isinstance(vf, dict) and (vf.get("read_back_matches") is False or vf.get("still_parses") is False):
            v["ok"] = False
            v["problem"] = "read-back/parse check failed: %s" % json.dumps(vf)
            return v
        if fmt in NATIVE_FMT and original_path != saved:
            v["diff"] = _facts(self.call("hack_diff_binaries", path_a=original_path, path_b=saved))
        if fmt == "apk":
            v["signature"] = _facts(self.call("hack_apk_signature", path=saved))
        v["ok"] = True
        return v

    def edit(self, path, tool, args, candidate=None, fmt=None):
        """The one call to make once you've decided what to do: guard-check, apply, verify. Does not retry or
        guess on your behalf -- if `problem` comes back non-empty, fix the args yourself and call again."""
        problem = self.check(tool, args, candidate)
        if problem:
            return {"ok": False, "problem": problem}
        try:
            result = self.apply(path, tool, args)
        except Exception as e:
            return {"ok": False, "problem": "tool error: %s" % _clip(e, 300)}
        return self.verify(result, path, fmt)
