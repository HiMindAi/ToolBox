import time, web_box as w
box = w.WebBox()
def show(label, r):
    print(f"\n== {label}: mode={r['mode']} files={len(r['files'])} {r.get('seconds')}s")
    for f in r["files"]: print(f"  OK {f['filename'][:60]} {f['size']/1e3:.0f} KB kind={f['kind']}/{f['ext']} origin={f['origin']} {f.get('title','')[:50]}")
    for e in r["errors"][:3]: print("  ERR", e[:260])
show("direct image (commons thumb)", box.grab("https://commons.wikimedia.org/wiki/Special:FilePath/Tour_Eiffel_Wikimedia_Commons.jpg?width=640"))
show("direct pdf (arxiv)", box.grab("https://arxiv.org/pdf/1706.03762"))
show("direct mp3 (archive.org)", box.grab("https://archive.org/download/testmp3testfile/mpthreetest.mp3"))
show("page -> images (britannica)", box.grab("https://www.britannica.com/topic/Eiffel-Tower-Paris-France", kinds=["image"], limit=3))
r = box.find_files("find me an mp4 video", kinds=["video"], exts=["mp4","ogv","webm"], topic="nasa", count=1, timeout=100)
print("\n== find video via archive/commons:", r["stats"]); [print("  OK", f["filename"], f["size"]//1000, "KB", f["kind"], f["via"]) for f in r["files"]]; [print("  REJ", x["reason"][:120]) for x in r["rejected"][:3]]
for vid in ("dQw4w9WgXcQ", "9bZkp7q19f0"):
    show(f"youtube {vid}", box.grab(f"https://www.youtube.com/watch?v={vid}", max_bytes=80_000_000)); time.sleep(3)
show("youtube audio", box.grab("https://www.youtube.com/watch?v=dQw4w9WgXcQ", audio_only=True))
show("private host", box.grab("http://169.254.169.254/latest/meta-data/"))
