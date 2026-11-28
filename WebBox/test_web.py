"""Live smoke test: run `python test_web.py` from the WebBox folder."""
import time, web_box as w
f = w.WebFetcher()
for q in ["python programming language", "Eiffel Tower height"]:
    t = time.time(); r = f.search(q, 8)
    print(f"\nSEARCH {q!r}: {len(r)} results in {time.time()-t:.1f}s")
    for x in r[:4]: print("  ", x[0][:60], x[1][:80])
    print("  errors:", f.last_search_errors); print("  diag:", f.last_search_diag)
for u in ["https://en.wikipedia.org/wiki/Eiffel_Tower", "https://example.com", "https://www.bbc.com/news"]:
    try:
        t = time.time(); title, text = f.fetch_text(u)
        print(f"\nFETCH {u}: {len(text)} chars, title={title[:60]!r}, {time.time()-t:.1f}s\n  {text[:150]!r}")
    except Exception as e:
        print(f"\nFETCH {u}: FAIL {type(e).__name__}: {str(e)[:150]}")
