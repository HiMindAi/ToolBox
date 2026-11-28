"""webbox_cli.py offline tests: argument handling, nested-path collection, auto-sharding, error path.
No network -- the real COMMANDS dispatch table is swapped for a fake one that writes local files."""
import json
import os
import sys
import tempfile

import webbox_cli as cli


def run(command, args, out_dir, shard_bytes=20_000_000, cookies_file=None):
    argv = sys.argv
    sys.argv = ["webbox_cli.py", command, "--args", json.dumps(args), "--out-dir", out_dir, "--shard-bytes", str(shard_bytes)]
    if cookies_file is not None:
        sys.argv += ["--cookies-file", cookies_file]
    try:
        cli.main()
    except SystemExit as e:
        return e.code
    finally:
        sys.argv = argv


# --- a successful command that "produces" one small and one big file, nested like a real result ---
d = tempfile.mkdtemp()
small, big = os.path.join(d, "small.bin"), os.path.join(d, "big.bin")
open(small, "wb").write(os.urandom(1000))
open(big, "wb").write(os.urandom(50_000))
cli.COMMANDS["fake_ok"] = lambda web, **a: {"files": [{"path": small, "size": 1000}, {"nested": {"path": big, "size": 50_000}}], "errors": []}

out = tempfile.mkdtemp()
code = run("fake_ok", {}, out, shard_bytes=10_000)
assert code == 0, code
res = json.load(open(os.path.join(out, "result.json")))
assert res["ok"] is True
by_name = {f["name"]: f for f in res["files"]}
assert by_name["small.bin"]["sharded"] is False
assert by_name["big.bin"]["sharded"] is True and by_name["big.bin"]["shard_count"] == 5
assert os.path.exists(os.path.join(out, "files", "small.bin"))
assert not os.path.exists(os.path.join(out, "files", "big.bin")), "the pre-shard whole file should be removed"
assert os.path.exists(os.path.join(out, "files", "big.bin.shards.json"))
# rejoin round-trips correctly
import web_box as w
joined = w.join_shards(os.path.join(out, "files", "big.bin.shards.json"), out_path=os.path.join(out, "rejoined.bin"))
assert joined["sha256"] == by_name["big.bin"]["sha256"]
assert not os.path.exists(os.path.join(out, "_store")), "the scratch FileStore index should be cleaned up"
print("fake_ok: ALL ASSERTIONS PASSED")

# --- a command that raises: should not crash the CLI, should record the error, should exit nonzero ---
cli.COMMANDS["fake_fail"] = lambda web, **a: (_ for _ in ()).throw(ValueError("boom"))
out2 = tempfile.mkdtemp()
code2 = run("fake_fail", {}, out2)
assert code2 == 1, code2
res2 = json.load(open(os.path.join(out2, "result.json")))
assert res2["ok"] is False and "boom" in res2["error"]
print("fake_fail: ALL ASSERTIONS PASSED")

# --- a command that doesn't raise but reports its own failure via a nested "errors" list:
# ok must NOT be left True just because nothing raised (this was the smoke-test-3 bug: get_hf
# silently matched zero files and the CLI still reported ok=True). ---
cli.COMMANDS["fake_partial"] = lambda web, **a: {
    "files": [],
    "errors": ["no file in the repo matches ['c', 'o', 'n', 'f', 'i', 'g']"],
}
out4 = tempfile.mkdtemp()
code4 = run("fake_partial", {}, out4)
assert code4 == 1, code4
res4 = json.load(open(os.path.join(out4, "result.json")))
assert res4["ok"] is False, res4
assert res4.get("partial") is True, res4
assert res4["internal_errors"] == ["no file in the repo matches ['c', 'o', 'n', 'f', 'i', 'g']"], res4
print("fake_partial: ALL ASSERTIONS PASSED")

# --- a command with its own empty "errors" list (the normal, successful case) must stay ok=True ---
cli.COMMANDS["fake_clean"] = lambda web, **a: {"files": [{"path": small, "size": 1000}], "errors": []}
out5 = tempfile.mkdtemp()
code5 = run("fake_clean", {}, out5)
assert code5 == 0, code5
res5 = json.load(open(os.path.join(out5, "result.json")))
assert res5["ok"] is True and "internal_errors" not in res5, res5
print("fake_clean: ALL ASSERTIONS PASSED")

# --- a command with a non-empty "errors" list that STILL produced real files must NOT be flipped to
# ok=False: this is get_app's actual live behavior (a bad first search candidate correctly skipped and
# logged, then a real second candidate downloaded fine -- "errors" here is a benign log entry, not a sign
# the overall run failed). Only "errors present AND nothing was produced" should count as a real failure. ---
cli.COMMANDS["fake_partial_success"] = lambda web, **a: {
    "files": [{"path": small, "size": 1000}],
    "errors": ["aptoide: skipped 'Clash of Kings' -- doesn't look like a match for 'com.monbots'"],
}
out_ps = tempfile.mkdtemp()
code_ps = run("fake_partial_success", {}, out_ps)
assert code_ps == 0, code_ps
res_ps = json.load(open(os.path.join(out_ps, "result.json")))
assert res_ps["ok"] is True, res_ps
assert "partial" not in res_ps, res_ps
assert res_ps["internal_errors"] == ["aptoide: skipped 'Clash of Kings' -- doesn't look like a match for 'com.monbots'"], res_ps
print("fake_partial_success: ALL ASSERTIONS PASSED")

# --- --cookies-file is threaded through to WebBox.configure_storage() as the cookies_file kwarg,
# and a missing path is rejected up front rather than failing deep inside some fetch call later ---
seen_cookies_file = []
real_configure_storage = cli.w.WebBox.configure_storage
def _spy_configure_storage(self, **kw):
    seen_cookies_file.append(kw.get("cookies_file"))
    return real_configure_storage(self, **kw)
cli.w.WebBox.configure_storage = _spy_configure_storage
try:
    cookies_path = os.path.join(tempfile.mkdtemp(), "cookies.txt")
    open(cookies_path, "w").write("# Netscape HTTP Cookie File\n")
    cli.COMMANDS["fake_cookie_check"] = lambda web, **a: {"files": [], "errors": []}
    out6 = tempfile.mkdtemp()
    code6 = run("fake_cookie_check", {}, out6, cookies_file=cookies_path)
    assert code6 == 0, code6
    assert seen_cookies_file[-1] == cookies_path, seen_cookies_file
    print("cookies-file plumbing: ALL ASSERTIONS PASSED")

    # a --cookies-file that doesn't exist is rejected (exit 2) before any command runs
    out7 = tempfile.mkdtemp()
    code7 = run("fake_cookie_check", {}, out7, cookies_file="/no/such/cookies.txt")
    assert code7 == 2, code7
    assert not os.path.exists(os.path.join(out7, "result.json")), "should fail before writing anything"
    print("missing cookies-file: ALL ASSERTIONS PASSED")
finally:
    cli.w.WebBox.configure_storage = real_configure_storage

# --- bad --args JSON exits 2 without writing anything crazy ---
code3 = run("fake_ok", None, tempfile.mkdtemp())   # json.dumps(None) == "null" -> json.loads("null") -> None, args is None
assert code3 != 0, "None args should fail when the command unpacks **args"
print("bad-args path: exit code", code3, "(nonzero, as expected)")

print("ALL CLI TESTS PASSED")
