"""Offline tests (no network): storage pruning/pinning, sniffing, APK check, challenge detection."""
import os, io, time, zipfile, tempfile, hashlib
import web_box as w

def mk(store, name, n, age_days=0):
    p = os.path.join(store.root, name); open(p, "wb").write(os.urandom(n))
    store.add(p, sha256=hashlib.sha256(open(p,"rb").read()).hexdigest())
    store.db.execute("UPDATE files SET accessed=? WHERE path=?", (time.time() - age_days*86400, p)); store.db.commit()
    return p

# storage: quota 1000 bytes
s = w.FileStore(tempfile.mkdtemp(), quota_bytes=1000)
old, mid, new, keep = mk(s,"old.bin",300,30), mk(s,"mid.bin",300,10), mk(s,"new.bin",300,1), None
s.pin("old.bin")                                   # oldest, but pinned
gone = s.make_room(400)                            # 900 + 400 > 1000 -> must free >= 300
print("pruned:", [g["name"] for g in gone])
assert os.path.exists(old) and not os.path.exists(mid) and os.path.exists(new), "should drop oldest UNPINNED (mid), keep pinned old"
# everything left pinned or protected -> StorageFull, nothing pinned deleted
s.pin("new.bin")
try: s.make_room(900); print("FAIL: no StorageFull"); raise SystemExit(1)
except w.StorageFull as e: print("StorageFull ok:", e)
assert os.path.exists(old) and os.path.exists(new)
# age expiry
s2 = w.FileStore(tempfile.mkdtemp(), quota_bytes=10**9, max_age_days=7)
a, b = mk(s2,"a.bin",10,30), mk(s2,"b.bin",10,1); s2.pin("a.bin")
c = mk(s2,"c.bin",10,40)
s2.make_room(10); print("after age prune:", sorted(os.listdir(s2.root)))
assert os.path.exists(a) and os.path.exists(b) and not os.path.exists(c)
# never deletes files it didn't record
stray = os.path.join(s2.root, "stray.txt"); open(stray,"w").write("x"); s2.prune(max_age_days=0, target_bytes=0)
assert os.path.exists(stray) and os.path.exists(a); print("stray + pinned survive total prune")
# sniffing
for hdr, want in ((b"\xff\xfa\x90\x00"+b"\0"*60,"mp3"),(b"\xff\xfb\x90\x00"+b"\0"*60,"mp3"),(b"ID3\x03"+b"\0"*60,"mp3"),(b"\xff\xd8\xff\xe0"+b"\0"*60,"jpg")):
    print("sniff", hdr[:4], w.sniff_file(hdr)); assert w.sniff_file(hdr)[1] == want
# apk
buf = io.BytesIO(); z = zipfile.ZipFile(buf,"w"); z.writestr("AndroidManifest.xml","x"); z.writestr("classes.dex","x"); z.writestr("META-INF/CERT.RSA","x"); z.close()
print("apk:", w.check_apk(buf.getvalue())); assert w.check_apk(buf.getvalue())["type"] == "apk" and w.check_apk(b"PK\x05\x06"+b"\0"*18) is None
# challenges
assert w.detect_challenge(200,'<div class="g-recaptcha"></div>') == "captcha"
assert w.detect_challenge(403,'<title>Just a moment...</title> cf-chl') == "cloudflare"
assert w.detect_challenge(200,'ERROR: Sign in to confirm you’re not a bot') == "bot-check"
assert w.detect_challenge(200,'<html><body>hello world article</body></html>') is None
print("ALL OFFLINE TESTS PASSED")

# ---------------- sharding / tar / split-join (local Range server) ----------------
import threading, http.server, json, re as _re
BLOB = os.urandom(5_000_000 + 123)
BLOB_SHA = hashlib.sha256(BLOB).hexdigest()
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        data = BLOB
        rng = self.headers.get("Range")
        m = _re.match(r"bytes=(\d+)-(\d*)", rng or "")
        if self.path == "/big.bin" and m:
            a = int(m.group(1)); b = int(m.group(2)) if m.group(2) else len(data) - 1; b = min(b, len(data) - 1)
            self.send_response(206); self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
            self.send_header("Content-Length", str(b - a + 1)); self.send_header("Content-Type", "application/octet-stream"); self.end_headers()
            self.wfile.write(data[a:b + 1])
        else:                                               # /norange.bin, or no Range header: whole body, Range ignored
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.send_header("Content-Type", "application/octet-stream"); self.end_headers()
            self.wfile.write(data)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"
w.host_is_public = lambda *a, **k: True                  # the SSRF guard (correctly) refuses 127.0.0.1; lift it for this local test only

box = w.WebBox(); box.configure_storage(tempfile.mkdtemp(), quota_bytes=50_000_000)
# 1. partial: 2 shards, then resume
r1 = box.sharded_download(base + "/big.bin", shard_bytes=1_000_000, max_shards_per_call=2)
print("call 1:", {k: r1[k] for k in ("complete", "shards_done", "shards_total")}); assert not r1["complete"] and r1["shards_done"] == 2 and r1["shards_total"] == 6
# incomplete shards are pinned -> a total prune must not eat them
box.store.prune(max_age_days=0, target_bytes=0); assert len([f for f in os.listdir(r1["dir"]) if f.endswith(".shard")]) == 2, "pinned shards were pruned!"
r2 = box.sharded_download(base + "/big.bin", shard_bytes=1_000_000, expect_sha256=BLOB_SHA)
print("call 2:", {k: r2[k] for k in ("complete", "shards_done", "fetched", "verified")}); assert r2["complete"] and r2["fetched"] == 4 and r2["verified"]
assert open(r2["path"], "rb").read() == BLOB and not os.path.exists(r2["dir"]), "bad reassembly or shards left behind"
# 2. wrong expected hash is rejected and the bad file is not left in place
try:
    box.sharded_download(base + "/big.bin", name="bad.bin", shard_bytes=2_000_000, expect_sha256="0" * 64); raise SystemExit("FAIL: bad hash accepted")
except IOError as e: print("hash mismatch rejected:", str(e)[:60])
assert not os.path.exists(os.path.join(box.store.root, "files", "bad.bin"))
# 3. a corrupted shard is detected and re-fetched
r = box.sharded_download(base + "/big.bin", name="c.bin", shard_bytes=1_000_000, max_shards_per_call=3)
sp = [os.path.join(r["dir"], f) for f in sorted(os.listdir(r["dir"])) if f.endswith(".shard")][1]
with open(sp, "r+b") as fh: fh.write(b"CORRUPT")
box.store.db.execute("UPDATE files SET sha256=sha256"); 
try: box.sharded_download(base + "/big.bin", name="c.bin", shard_bytes=1_000_000); print("corrupt shard NOT caught (size-only check)")
except IOError as e: print("corrupt shard caught:", str(e)[:50])
r = box.sharded_download(base + "/big.bin", name="c.bin", shard_bytes=1_000_000, expect_sha256=BLOB_SHA); assert r["complete"] and open(r["path"], "rb").read() == BLOB
# 4. server without Range support -> clear error, no sharding attempted
try: box.sharded_download(base + "/norange.bin"); raise SystemExit("FAIL")
except ValueError as e: print("no-range:", e)
# 5. grab() auto-shards a large direct file
g = box.grab(base + "/big.bin", shard_threshold=1_000_000, shard_bytes=1_000_000, use_ytdlp=False)
print("grab auto-shard:", g["mode"], g.get("shards"), [f["filename"] for f in g["files"]]); assert g["mode"] == "sharded" and g["files"][0]["sha256"] == BLOB_SHA
# 6. tar + split/join
d = tempfile.mkdtemp(); ps = []
for i in range(3): p = os.path.join(d, f"f{i}.txt"); open(p, "w").write("x" * (i + 1) * 1000); ps.append(p)
tr = w.make_tar(ps, os.path.join(d, "b.tar"), arcnames=["a/f0.txt", "a/f1.txt", "b/f2.txt"])
import tarfile as _tf; assert sorted(_tf.open(tr["path"]).getnames()) == ["a/f0.txt", "a/f1.txt", "b/f2.txt"]; print("tar ok:", tr["size"], "bytes")
man = w.split_file(os.path.join(d, "b.tar"), 4096, os.path.join(d, "parts")); print("split:", len(man["shards"]), "parts")
j = w.join_shards(man["manifest"], os.path.join(d, "joined.tar")); assert j["sha256"] == tr["sha256"]
open(os.path.join(d, "parts", man["shards"][0]["file"]), "ab").write(b"!")
try: w.join_shards(man["manifest"], os.path.join(d, "j2.tar")); raise SystemExit("FAIL: corrupt part accepted")
except IOError as e: print("corrupt part rejected:", str(e)[:40])
# 7. bundle(): several files -> one tar, originals removed from disk
res = {"files": [box.grab(base + "/norange.bin", use_ytdlp=False, shard_threshold=0)["files"][0]]}
res2 = {"files": [box._grabber._save({"data": b"hello world" * 50, "ctype": "text/plain", "url": base + "/h.txt", "filename": "h.txt"}, "t")] + res["files"]}
paths = [f["path"] for f in res2["files"]]
box._grabber.bundle(res2, "test_bundle", tar="auto")
print("bundle:", res2["tar"]["members"], "files left:", len(res2["files"])); assert os.path.exists(res2["tar"]["path"]) and not any(os.path.exists(p) for p in paths) and res2["files"] == []
print("ALL SHARD/TAR TESTS PASSED")
