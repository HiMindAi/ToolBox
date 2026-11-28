"""webbox_cli.py — drive WebBox from the command line. Meant to run in GitHub Actions, which has normal internet
access, unlike Claude's own sandbox (its network proxy only allows package registries/GitHub, so it can't reach
arbitrary sites directly). The job runs here, writes everything it produced under --out-dir, shards anything
bigger than --shard-bytes with split_file() (GitHub's own push limit is 100MB; this stays well under it), and
writes result.json describing what happened. Claude pulls the repo afterward and calls join_shards() to put
any sharded file back together -- see webbox-run.yml and WebBox/README.md.

Usage: python3 webbox_cli.py <command> --args '{"...": "..."}' --out-dir runs/<name> [--cookies-file path]

--cookies-file points at a Netscape-format cookies.txt exported from your own signed-in browser. It's the
legitimate way to authenticate as yourself for sites that need a login or that flag anonymous/datacenter
traffic (e.g. yt-dlp's YouTube bot-check). In webbox-run.yml this comes from the WEBBOX_COOKIES repo secret,
written to a runner-temp file that's never committed or logged -- see WebBox/README.md and WebBoxSkill.md.
It is not a general bypass: a Cloudflare clearance cookie earned on one IP usually won't validate requests
from a different one (like a GitHub Actions runner), so this won't help with Cloudflare-gated pages.
"""
import argparse
import json
import os
import shutil
import sys
import traceback

import web_box as w

COMMANDS = {
    "grab": lambda web, **a: web.grab(**a),
    "get_app": lambda web, **a: web.get_app(**a),
    "get_program": lambda web, **a: web.get_program(**a),
    "get_hf": lambda web, **a: web.get_hf(**a),
    "find_files": lambda web, **a: web.find_files(**a),
    "search": lambda web, **a: {"results": web.fetcher.search(**a)},
    "fetch_text": lambda web, **a: dict(zip(("title", "text"), web.fetcher.fetch_text(**a))),
    "analyze_page": lambda web, **a: web.analyze_page(**a),
    "sharded_download": lambda web, **a: web.sharded_download(**a),
}


def _find_errors(obj, out):
    """Walk a result dict/list for every non-empty "errors" list it contains, however deeply nested --
    several WebBox calls (get_hf, grab, get_app, ...) report their own failures this way without raising."""
    if isinstance(obj, dict):
        errs = obj.get("errors")
        if isinstance(errs, list) and errs:
            out.extend(str(e) for e in errs)
        for v in obj.values():
            _find_errors(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _find_errors(v, out)


def _collect_paths(obj, out):
    """Walk a result dict/list for every {"path": "..."} it contains, however deeply nested (grab/get_hf/
    sharded_download all put real on-disk paths under this key; see web_box.py's FileGrabber/HFRepo)."""
    if isinstance(obj, dict):
        p = obj.get("path")
        if isinstance(p, str) and os.path.isfile(p):
            out.append(p)
        for v in obj.values():
            _collect_paths(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_paths(v, out)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("--args", default="{}", help="JSON object of keyword args for the command")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--shard-bytes", type=int, default=20_000_000)
    ap.add_argument("--cookies-file", default=None,
                     help="Netscape cookies.txt exported from your own signed-in browser (your own authenticated session)")
    ns = ap.parse_args()

    try:
        args = json.loads(ns.args)
    except Exception as e:
        print(f"--args is not valid JSON: {e}", file=sys.stderr)
        sys.exit(2)

    if ns.cookies_file and not os.path.isfile(ns.cookies_file):
        print(f"--cookies-file given but not found: {ns.cookies_file}", file=sys.stderr)
        sys.exit(2)

    os.makedirs(ns.out_dir, exist_ok=True)
    web = w.WebBox()
    web.configure_storage(root=os.path.join(ns.out_dir, "_store"), cookies_file=ns.cookies_file)
    result = {"command": ns.command, "args": args, "ok": False}
    try:
        result["result"] = COMMANDS[ns.command](web, **args)
        result["ok"] = True
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["traceback"] = traceback.format_exc()[-4000:]
        print(result["traceback"], file=sys.stderr)
    finally:
        web.close()

    # The command may not have raised but still reported its own failure in a nested "errors" list (e.g.
    # get_hf's "no file matches ..."). That's not by itself proof the whole run failed, though: get_app can
    # log a perfectly healthy "skipped near-miss candidate" note on its way to a real download (observed live:
    # a bad first search hit correctly skipped, a good second one downloaded fine -- errors non-empty, result
    # still genuinely successful). So: errors + nothing actually produced = real failure; errors + files
    # produced anyway = note the errors but don't flip a working result to "failed".
    internal_errors = []
    _find_errors(result.get("result"), internal_errors)

    produced, seen = [], set()
    _collect_paths(result.get("result"), produced)
    files_dir = os.path.join(ns.out_dir, "files")
    final = []
    for p in produced:
        if p in seen:
            continue
        seen.add(p)
        os.makedirs(files_dir, exist_ok=True)
        dest = os.path.join(files_dir, os.path.basename(p))
        if os.path.abspath(p) != os.path.abspath(dest):
            shutil.copy2(p, dest)
        final.append(dest)

    result["files"] = []
    for p in final:
        size = os.path.getsize(p)
        entry = {"name": os.path.basename(p), "size": size}
        if size > ns.shard_bytes:
            man = w.split_file(p, ns.shard_bytes)
            os.remove(p)
            entry.update(sharded=True, manifest=os.path.basename(man["manifest"]), sha256=man["sha256"], shard_count=len(man["shards"]))
        else:
            entry.update(sharded=False, sha256=w._sha256_file(p))
        result["files"].append(entry)

    if internal_errors:
        result["internal_errors"] = internal_errors
        if result["ok"] and not result["files"]:
            result["ok"] = False
            result["partial"] = True

    shutil.rmtree(os.path.join(ns.out_dir, "_store"), ignore_errors=True)   # the FileStore's own index db, not part of the handoff

    with open(os.path.join(ns.out_dir, "result.json"), "w") as fh:
        json.dump(result, fh, indent=1, default=str)
    print(json.dumps({k: v for k, v in result.items() if k != "traceback"}, indent=1, default=str)[:4000])
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
