"""Live media test: search for and download an image, audio clip and video; verify the bytes."""
import time, tempfile, web_box as w
out = tempfile.mkdtemp(prefix="wb_")
web = w.WebBox(out_dir=out)
for q in ["get 2 photos of the Eiffel Tower",
          "find me an mp3 audio recording of birdsong",
          "find me a short video clip of ocean waves",
          "find me a pdf of the Raspberry Pi 5 datasheet"]:
    t = time.time()
    try:
        r = web.find_files(q, timeout=100)
    except Exception as e:
        print(f"\nQUERY {q!r}: CRASH {type(e).__name__}: {e}"); continue
    print(f"\nQUERY {q!r}  ({time.time()-t:.1f}s) request={r['request']}")
    print("  stats:", r["stats"])
    for f in r["files"]:
        print(f"  OK  {f['filename']}  {f['size']/1e3:.0f} KB  kind={f['kind']}/{f['ext']}  via={f['via']}  {f['url'][:90]}")
    for x in r["rejected"][:5]:
        print("  REJ", x["url"][:80], "->", x["reason"][:110])
    if not r["files"]: print("  NO FILES")
