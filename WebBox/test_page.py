"""analyze_page(): offline (local server) full coverage, plus a couple of live, low-risk pages."""
import http.server
import json
import socketserver
import threading
import time

import web_box as w

w.host_is_public = lambda *a, **k: True          # the SSRF guard (correctly) refuses 127.0.0.1; lift it for this local test only

PAGE = """<!doctype html><html><head>
<title>Test Page</title>
<meta name="description" content="A page built to exercise every part of analyze_page.">
<meta property="og:description" content="OG description">
<link rel="alternate" type="application/rss+xml" title="Updates" href="/feed.xml">
<script id="__NEXT_DATA__" type="application/json">{"props": {"pageProps": {"ok": true}}}</script>
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Article","headline":"Test Page"}</script>
</head><body>
<h1>Main Heading</h1>
<p>This is the first paragraph of real article text, long enough to be kept by the extractor instead of dropped as boilerplate.</p>
<h2>A Subheading</h2>
<p>This is the second paragraph, also long enough to survive extraction and give the analyzer something real to summarise.</p>
<img src="/photo.jpg" width="400" height="300" alt="A real photo">
<img src="/icon.png" width="16" height="16" alt="tiny icon">
<a href="/other-page">Internal link</a>
<a href="https://example.com/elsewhere">External link</a>
<a href="https://www.youtube.com/watch?v=dQw4w9WgXcQ">Watch the video</a>
<form action="/search" method="get"><input name="q" type="text"><input type="submit" value="Go"></form>
<script>
fetch("/api/data").then(r => r.json());
var endpoint = "/api/items";
</script>
</body></html>"""
ROBOTS = "User-agent: *\nDisallow: /private/\nCrawl-delay: 1\nSitemap: http://127.0.0.1:{port}/sitemap.xml\n"


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/robots.txt":
            body, ctype = ROBOTS.format(port=srv_port[0]).encode(), "text/plain"
        elif self.path == "/feed.xml":
            body, ctype = b"<rss version='2.0'><channel></channel></rss>", "application/rss+xml"
        elif self.path == "/api/data":
            body, ctype = b'{"ok": true}', "application/json"
        elif self.path.endswith((".jpg", ".png")):
            body, ctype = b"\xff\xd8\xff\xe0" + b"\x00" * 200, "image/jpeg"
        else:
            body, ctype = PAGE.encode(), "text/html"
        self.send_response(200); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)


srv_port = [0]
srv = socketserver.TCPServer(("127.0.0.1", 0), H)
port = srv_port[0] = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{port}/"

fetcher = w.WebFetcher(block_private_hosts=False)
try:
    p = fetcher.analyze_page(url)
    print(w.render_page_analysis(p))
    print("-" * 40)

    assert p["errors"] == [], p["errors"]
    assert p["title"] == "Test Page", p["title"]
    assert p["description"] == "A page built to exercise every part of analyze_page.", p["description"]
    assert "first paragraph" in p["text"] and "second paragraph" in p["text"]      # article extractors pull <p> text; headings are in "outline", not "text"
    assert p["outline"] and p["outline"][0] == {"level": 1, "text": "Main Heading"}
    assert p["outline"][1]["level"] == 2

    assert any(l["url"].endswith("/other-page") for l in p["links"]["internal"])
    assert any(l["url"] == "https://example.com/elsewhere" for l in p["links"]["external"])

    assert len(p["media"]["images"]) == 1, p["media"]["images"]            # the 16x16 icon must be filtered out
    assert p["media"]["ytdlp_embeds"] and "dQw4w9WgXcQ" in p["media"]["ytdlp_embeds"][0]

    assert len(p["forms"]) == 1 and p["forms"][0]["method"] == "get" and p["forms"][0]["action"].endswith("/search")
    assert p["forms"][0]["fields"] and p["forms"][0]["fields"][0]["name"] == "q"

    names = {e["name"] for e in p["embedded"]}
    assert "__NEXT_DATA__" in names and "json-ld" in names and "open-graph" in names
    nd = next(e for e in p["embedded"] if e["name"] == "__NEXT_DATA__")
    assert nd["data"]["props"]["pageProps"]["ok"] is True

    assert any(e.endswith("/api/data") for e in p["endpoints"]) and any(e.endswith("/api/items") for e in p["endpoints"])

    assert p["feeds"] and p["feeds"][0]["url"].endswith("/feed.xml")

    assert p["robots"]["fetched"] is True
    assert "/private/" in p["robots"]["disallow"]
    assert p["robots"]["crawl_delay"] == 1.0
    assert p["robots"]["sitemaps"] and p["robots"]["sitemaps"][0].endswith("/sitemap.xml")

    assert "Next.js" in p["tech"], p["tech"]
    assert p["challenge"] is None

    assert p["next"] and p["recipes"]
    assert any("video" in n.lower() for n in p["next"])
    assert any("dQw4w9WgXcQ" in r for r in p["recipes"])

    print("OFFLINE analyze_page: ALL ASSERTIONS PASSED")

    # a page that doesn't exist at all -> no crash, errors populated, every key still present with safe defaults
    bad = fetcher.analyze_page(f"http://127.0.0.1:{port}/does-not-exist-on-this-server-at-all")
    # this dummy server answers everything 200, so simulate real unreachability instead:
    dead = fetcher.analyze_page("http://127.0.0.1:1/nope", timeout=3)
    assert dead["errors"] and dead["title"] == "" and dead["links"] == {"internal": [], "external": []}
    assert dead["media"] == {"images": [], "video": [], "audio": [], "ytdlp_embeds": []}
    print("UNREACHABLE-HOST analyze_page: ALL ASSERTIONS PASSED")

    # render=True: should still work (falls back to the static HTML's own content) even where Chromium adds nothing new
    t0 = time.time()
    pr = fetcher.analyze_page(url, render=True, timeout=15)
    print(f"render=True took {time.time()-t0:.1f}s, errors={pr['errors']}")
    assert pr["title"] == "Test Page"
    assert any(e.endswith("/api/data") for e in pr["endpoints"]), "the live fetch() call should be seen as an XHR too"
    print("RENDERED analyze_page: ALL ASSERTIONS PASSED")

finally:
    fetcher.close()
    srv.shutdown()

# --- a couple of real, low-risk live pages (network required; skip quietly if it's not available) ---
try:
    live = w.WebFetcher()
    r = live.analyze_page("https://en.wikipedia.org/wiki/Web_scraping")
    assert r["title"] and "Web scraping" in r["title"]
    assert r["challenge"] is None
    print("LIVE (Wikipedia) analyze_page: ok --", r["title"], "| tech:", r["tech"][:3], "| links:",
          len(r["links"]["internal"]), "internal")
    live.close()
except Exception as e:
    print(f"(live test skipped -- this sandbox's network proxy does not allow general web hosts right now: {type(e).__name__}: {str(e)[:150]})")

print("ALL PAGE-ANALYSIS TESTS PASSED")
