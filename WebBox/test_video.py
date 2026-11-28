import time, tempfile, web_box as w
time.sleep(45)   # let Wikimedia's rate limit reset
web = w.WebBox(out_dir=tempfile.mkdtemp(prefix="wb_"))
for q in ["find me a webm video of ocean waves", "find me an mp4 video of a waterfall"]:
    r = web.find_files(q, timeout=100)
    print(f"\nQUERY {q!r} request={r['request']} stats={r['stats']}")
    for f in r["files"]: print(f"  OK  {f['filename']} {f['size']/1e3:.0f} KB kind={f['kind']}/{f['ext']} via={f['via']} {f['url'][:90]}")
    for x in r["rejected"][:4]: print("  REJ", x["url"][:80], "->", x["reason"][:100])
    time.sleep(20)
