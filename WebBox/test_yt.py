import tempfile, shutil, subprocess, web_box as w, yt_dlp
print("yt-dlp", yt_dlp.version.__version__, "| node:", shutil.which("node"), subprocess.run(["node","-v"],capture_output=True,text=True).stdout.strip(), "| ffmpeg:", bool(shutil.which("ffmpeg")))
box = w.WebBox(); box.configure_storage(tempfile.mkdtemp(prefix="wb_"))
r = box.grab("https://www.youtube.com/watch?v=dQw4w9WgXcQ", max_bytes=120_000_000, timeout=180)
print("files:", [(f["filename"], f["size"], f["kind"]) for f in r["files"]], "challenge:", r["challenge"])
for e in r["errors"]: print("ERR", e[:300])
print("attempts:"); [print("  ", a) for a in box._grabber.last_ytdlp_attempts]
