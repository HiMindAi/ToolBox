import time, tempfile, web_box as w
box = w.WebBox()
box.configure_storage(tempfile.mkdtemp(prefix="wb_"), quota_bytes=2_000_000_000)
def show(label, r):
    print(f"\n== {label}: mode={r.get('mode','')} files={len(r['files'])} challenge={r.get('challenge')} {r.get('seconds','')}")
    for f in r["files"]:
        extra = f" apk={f['apk']}" if f.get("apk") else ""
        print(f"  OK {f['filename'][:55]} {f['size']/1e6:.2f} MB kind={f['kind']}/{f['ext']} origin={f['origin']}{extra} {f.get('title','')[:40]}")
    for e in r["errors"][:3]: print("  ERR", e[:300])
    for t in (r.get("tried") or [])[:3]: print("  tried", t["source"], t["url"][:80])

# cookies loading
open("/tmp/c.txt","w").write("# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t2000000000\tsid\tabc\n")
print("cookies loaded:", box.load_cookies("/tmp/c.txt"))

show("mp3 sniff fix (archive.org)", box.grab("https://archive.org/download/testmp3testfile/mpthreetest.mp3"))
show("youtube video", box.grab("https://www.youtube.com/watch?v=dQw4w9WgXcQ", max_bytes=80_000_000, timeout=120))
show("youtube audio", box.grab("https://www.youtube.com/watch?v=dQw4w9WgXcQ", audio_only=True))

# Android app stores
show("app: F-Droid (package id)", box.get_app("org.fdroid.fdroid", sources=["fdroid"]))
show("app: Aptoide (by name)", box.get_app("F-Droid", sources=["aptoide"]))
show("app: APKPure (package id)", box.get_app("com.termux", sources=["apkpure"], timeout=150))
show("app: APKPure page URL", box.get_app("https://apkpure.com/f-droid/org.fdroid.fdroid", sources=["apkpure"], timeout=150))
for label, u in (("Uptodown (android)", "https://f-droid.en.uptodown.com/android/download"),
                 ("APKMirror", "https://www.apkmirror.com/apk/f-droid-limited/f-droid/")):
    show("app page: " + label, box.grab(u, exts=["apk","xapk","apkm"], limit=1, timeout=90))

# PC program sites
show("prog: GitHub releases (Notepad++ zip)", box.get_program("https://github.com/notepad-plus-plus/notepad-plus-plus", exts=["zip"], timeout=120))
show("prog: SourceForge (7-Zip)", box.get_program("https://sourceforge.net/projects/sevenzip/", timeout=120))
for label, u in (("Softpedia", "https://www.softpedia.com/get/Compression-tools/7-Zip.shtml"),
                 ("MajorGeeks", "https://www.majorgeeks.com/files/details/7-zip.html"),
                 ("FileHorse", "https://www.filehorse.com/download-7-zip-64/"),
                 ("Chip/other", "https://www.7-zip.org/download.html")):
    show("prog: " + label, box.get_program(u, timeout=90)); time.sleep(2)

# pinning + report
fs = box.store.list()
if fs:
    print("\npinned:", box.pin(fs[0]["sha256"][:8], "keep me"), "report:", box.storage_report())
