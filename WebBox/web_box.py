"""web_box.py — WebFetcher/WebBox: search engines, safe fetch, article extraction, file finding/grabbing
(YouTube, HuggingFace, arbitrary files), sharded/resumable downloads, tar bundling, and page analysis."""
from __future__ import annotations
import re, json, mimetypes, hashlib, tempfile, base64, concurrent.futures, ipaddress, socket, time, threading, io, os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode, urljoin, unquote, quote

def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _as_list(x):
    """Guard against the common mistake of passing a single string where a list of strings was meant -- a bare
    string is itself a Sequence[str], so foo="x" would otherwise be iterated character by character."""
    if x is None:
        return x
    return [x] if isinstance(x, str) else list(x)


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()




_STOPWORDS = frozenset(
    "a an and are as at be but by for from has have he her his i if in into is it its me my no not of on or our she so "
    "than that the their them then there these they this to up us was we were what when where which who why will with "
    "you your do does did how can could should would about after all also any been being both each more most other some "
    "such only own same too very just".split())
_TOKEN_RX = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


VALUE_LABELS = {"DATE", "TIME", "MONEY", "PERCENT", "QUANTITY", "CARDINAL", "ORDINAL"}
_MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
_VALUE_PATTERNS: List[Tuple[str, "re.Pattern"]] = [
    ("MONEY", re.compile(r"(?:[$€£¥]\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|m|bn|billion|million|thousand))?)|"
                         r"(?:\b\d[\d,]*(?:\.\d+)?\s?(?:dollars|usd|euros?|eur|pounds|gbp|yen|cents)\b)", re.I)),
    ("PERCENT", re.compile(r"\b\d[\d,]*(?:\.\d+)?\s?(?:%|percent|per cent)", re.I)),
    ("TIME", re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s?(?:am|pm|a\.m\.|p\.m\.)?|\b\d{1,2}\s?(?:am|pm)\b", re.I)),
    ("DATE", re.compile(rf"\b(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b|"
                        rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS})(?:,?\s+\d{{4}})?\b|"
                        rf"\b(?:{_MONTHS})\s+\d{{4}}\b|\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b(?:1[5-9]|20)\d{{2}}\b", re.I)),
    ("ORDINAL", re.compile(r"\b\d+(?:st|nd|rd|th)\b", re.I)),
    ("QUANTITY", re.compile(r"\b\d[\d,]*(?:\.\d+)?\s?(?:km|kg|mg|g|lb|lbs|mi|miles|m|cm|mm|ft|feet|inches|in|"
                            r"mph|kph|hz|khz|mhz|ghz|gb|mb|kb|tb|w|kw|v|a|°c|°f|c|f|l|ml|oz)\b", re.I)),
    ("CARDINAL", re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?(?![\w])")),
]


def extract_values(text: str) -> List[Tuple[str, str]]:
    """[(label, text)] for every number-like fact in `text` (longest-label-first, no overlaps)."""
    taken: List[Tuple[int, int]] = []
    out: List[Tuple[str, str]] = []
    for label, rx in _VALUE_PATTERNS:
        for m in rx.finditer(text or ""):
            a, b = m.span()
            if any(a < y and b > x for x, y in taken):
                continue
            taken.append((a, b))
            out.append((label, m.group().strip()))
    return out


class PageDoc:
    url: str
    title: str
    text: str
    media: List[Dict[str, Any]] = field(default_factory=list)     # images / audio / video found on the page (see _page_media)
    snippet_only: bool = False                                    # built from a search-result snippet because the page itself could not be read


@dataclass
class Evidence:
    sentence: str
    url: str
    title: str
    score: float
    cluster: int = 0
    context: str = ""
    n: int = 0                       # 1-based number used in [n] citations
    verified: bool = True


    plan: Dict[str, Any] = field(default_factory=dict)
    from_memory: bool = False


_BOILER_RX = re.compile(
    r"(cookie|accept all|subscribe|newsletter|sign in|log in|log out|privacy policy|terms of use|terms & conditions|"
    r"all rights reserved|skip to (main )?content|share on|follow us|advertisement|related articles?|read more|"
    r"click here|sponsored|you may also like)", re.I)


def is_boilerplate(sentence: str, min_words: int = 4) -> bool:
    words = sentence.split()
    if len(words) < min_words:
        return True
    if _BOILER_RX.search(sentence) and len(words) < 18:
        return True
    if sentence.count("|") >= 2 or sentence.count("»") >= 2 or sentence.count("•") >= 2:
        return True
    return sum(c.isalpha() for c in sentence) / max(1, len(sentence)) < 0.5


def value_signature(text: str, values: Optional[Sequence[Tuple[str, str]]] = None) -> frozenset:
    """The facts a sentence commits to: numbers, dates, money, percentages..."""
    vals = extract_values(text) if values is None else values
    return frozenset(re.sub(r"[\s,]+", "", t.lower()) for _, t in vals)


def _norm_match(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"[\s\W_]+", " ", s).strip()


def quote_supported(quote: str, texts: Sequence[str], min_chars: int = 12) -> bool:
    """A quote is supported iff (after whitespace/quote/punctuation normalisation) it occurs verbatim in a source
    text. Quotes with '...' are checked piece by piece. Deterministic — no model judges its own work."""
    pieces = [p for p in re.split(r"\.\.\.|…", quote or "") if len(_norm_match(p)) >= 1]
    if not pieces:
        return False
    hay = [_norm_match(t) for t in texts]
    ok_any = False
    for p in pieces:
        np_ = _norm_match(p)
        if len(np_) < min_chars and len(pieces) == 1:
            return False
        if not np_:
            continue
        if not any(np_ in h for h in hay):
            return False
        ok_any = True
    return ok_any


def verify_text(text: str, evidence_texts: Sequence[str]) -> Dict[str, Any]:
    """Every number / date / amount the prose states must appear in the evidence."""
    src: Set[str] = set()
    for t in evidence_texts:
        src |= value_signature(t)
    claimed = value_signature(text)
    unsupported = sorted(claimed - src)
    return {"ok": not unsupported, "unsupported": unsupported, "checked": len(claimed)}


# ── safe fetching ─────────────────────────────────────────────────────────
_TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|ref_)", re.I)
_AD_HOSTS = ("doubleclick.", "googleadservices.", "googlesyndication.", "adservice.", "adsrvr.", "taboola.", "outbrain.")


def is_ad_link(url: str) -> bool:
    try:
        u = urlparse(url)
    except Exception:
        return True
    host = (u.hostname or "").lower()
    return any(h in host for h in _AD_HOSTS) or u.path.startswith(("/aclk", "/pagead", "/adclick")) or "adurl=" in (u.query or "")


def normalize_url(url: str) -> str:
    if not url:
        return ""
    if "duckduckgo.com/l/" in url:
        qs = parse_qs(urlparse(url).query)
        if qs.get("uddg"):
            url = unquote(qs["uddg"][0])
    if "resulthunter.com" in url:
        qs = parse_qs(urlparse(url).query)
        if qs.get("url"):
            url = unquote(qs["url"][0])
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith(("http://", "https://")):
        return ""
    u = urlparse(url)
    q = "&".join(p for p in (u.query or "").split("&") if p and not _TRACKING.match(p.split("=")[0]))
    return u._replace(query=q, fragment="").geturl()


def host_is_public(host: str, resolve: bool = True) -> bool:
    """True only when EVERY address the name resolves to is a public one (blocks localhost, LAN, link-local,
    cloud metadata endpoints). Resolution and connection are separate steps, so this narrows — not eliminates —
    DNS-rebinding risk; the response-size and redirect limits bound the rest.
    resolve=False only judges the host as written (a literal IP, `localhost`, `*.local` / `*.internal`) and never touches DNS,
    so a proxy / VPN with fake-IP DNS or a resolver that is briefly down cannot make every page look blocked."""
    if not host:
        return False
    if not resolve:
        h = host.lower().strip("[]").split("%")[0]
        if h == "localhost" or h.endswith((".localhost", ".local", ".internal", ".lan")):
            return False
        try:
            return ipaddress.ip_address(h).is_global
        except ValueError:
            return True                                     # a hostname: left to the network
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
                return False
        except ValueError:
            return False
    return bool(infos)


class WebFetcher:
    """search -> candidates -> parallel, size-capped, SSRF-safe page fetch -> paragraph-structured text."""

    def __init__(self, max_workers: int = 8, max_bytes: int = 15_000_000, page_timeout: float = 20.0,
                 user_agent: Optional[str] = None, engines: Sequence[str] = ("duckduckgo", "resulthunter", "google", "bing", "ddg_lite", "wikipedia"),
                 block_private_hosts: bool = False):
        import requests
        self.requests = requests
        self.max_bytes, self.page_timeout, self.engines = max_bytes, page_timeout, tuple(engines)
        self.block_private_hosts = block_private_hosts     # True: resolve every host and refuse non-public addresses (page fetches)
        self.last_search_errors: Dict[str, str] = {}
        self.last_search_diag: Dict[str, str] = {}
        self.fetch_errors: Dict[str, int] = {}
        self.last_failed: List[Tuple[str, str, str]] = []
        self.page_media: Dict[str, List[Dict[str, Any]]] = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="web")
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                                        "Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5"})

    def close(self) -> None:
        try:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.session.close()
        except Exception:
            pass

    # search engines (each returns [(title, url, snippet)]; failures give [])
    def _soup(self, html):
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "html.parser")

    def _http(self, name, method, url, **kw):
        """GET/POST that remembers what came back, so "0 results" can be told apart (blocked / consent page / changed markup)."""
        r = self.session.request(method, url, **kw)
        try:
            m = re.search(r"<title[^>]*>(.*?)</title>", r.text[:20000], re.I | re.S)
            self.last_search_diag[name] = f"HTTP {r.status_code}, {len(r.content)} bytes, title={(m.group(1).strip()[:60] if m else None)!r}"
        except Exception:
            pass
        r.raise_for_status()
        return r

    def _ddg(self, query, n):
        r = self._http("duckduckgo", "POST", "https://html.duckduckgo.com/html/", data={"q": query}, timeout=(8, 20))
        out = []
        for res in self._soup(r.text).select("div.result"):
            a = res.select_one("a.result__a") or res.select_one("a.result__url")
            if not a:
                continue
            sn = res.select_one("a.result__snippet") or res.select_one("div.result__snippet")
            out.append((a.get_text(strip=True), a.get("href", ""), sn.get_text(strip=True) if sn else ""))
            if len(out) >= n:
                break
        return out

    def _resulthunter(self, query, n):
        r = self._http("resulthunter", "GET", f"https://www.resulthunter.com/search?q={quote(query)}", timeout=(8, 15))
        soup = self._soup(r.text)
        divs = soup.find_all("div", class_="web-result") or soup.find_all("div", class_=lambda c: c and "result" in c.lower())
        out = []
        for d in divs:
            a = d.find("a", href=True)
            if not a or not a["href"].startswith("http"):
                continue
            p = d.find("p", class_="web-result-desc") or d.find("p")
            out.append((a.get_text(strip=True), a["href"], p.get_text(strip=True) if p else ""))
            if len(out) >= n:
                break
        return out

    def _google(self, query, n):
        r = self._http("google", "GET", f"https://www.google.com/search?q={quote(query)}&num={n + 5}", timeout=(8, 15))
        out = []
        for g in self._soup(r.text).select("div.g"):
            h3, a = g.select_one("h3"), g.select_one("a[href]")
            if not (h3 and a):
                continue
            sn = g.select_one("div.VwiC3b")
            out.append((h3.get_text(strip=True), a["href"], sn.get_text(strip=True) if sn else ""))
            if len(out) >= n:
                break
        return out

    def _ddg_lite(self, query, n):
        r = self._http("ddg_lite", "POST", "https://lite.duckduckgo.com/lite/", data={"q": query}, timeout=(8, 20))
        soup, out = self._soup(r.text), []
        for a in soup.select("a.result-link"):
            tr = a.find_parent("tr")
            sn = tr.find_next_sibling("tr") if tr else None
            snip = sn.select_one("td.result-snippet") if sn else None
            out.append((a.get_text(strip=True), a.get("href", ""), snip.get_text(strip=True) if snip else ""))
            if len(out) >= n:
                break
        return out

    def _bing(self, query, n):
        import base64
        from urllib.parse import parse_qs
        r = self._http("bing", "GET", f"https://www.bing.com/search?q={quote(query)}&setlang=en", timeout=(8, 15))
        out = []
        for li in self._soup(r.text).select("li.b_algo"):
            a = li.select_one("h2 a[href]")
            if not a:
                continue
            href = a["href"]
            if "bing.com/ck/a" in href:                          # redirect wrapper: real URL is base64 in u=a1<...>
                u = (parse_qs(urlparse(href).query).get("u") or [""])[0]
                if u.startswith("a1"):
                    try:
                        b = u[2:]; href = base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).decode("utf-8", "replace")
                    except Exception:
                        pass
            sn = li.select_one("div.b_caption p") or li.select_one("p")
            out.append((a.get_text(strip=True), href, sn.get_text(strip=True) if sn else ""))
            if len(out) >= n:
                break
        return out

    def _wikipedia(self, query, n):
        """Wikipedia's search API: plain JSON, no scraping - a dependable source for factual questions."""
        r = self._http("wikipedia", "GET", "https://en.wikipedia.org/w/api.php",
                       params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": min(n, 5)}, timeout=(8, 15),
                       headers={"User-Agent": "WebBox/1.0 (research assistant; respects robots policy)"})
        out = []
        for it in (r.json().get("query") or {}).get("search", []):
            t = it.get("title", "")
            out.append((t + " - Wikipedia", "https://en.wikipedia.org/wiki/" + quote(t.replace(" ", "_")),
                        re.sub(r"<[^>]+>", "", it.get("snippet", "")).replace("&quot;", '"').replace("&#039;", "'")))
        return out

    def search(self, query: str, num_results: int = 10) -> List[Tuple[str, str, str]]:
        """All engines in parallel; merged, normalised, de-duplicated, ad links dropped."""
        fns = {"duckduckgo": self._ddg, "resulthunter": self._resulthunter, "google": self._google,
               "bing": self._bing, "ddg_lite": self._ddg_lite, "wikipedia": self._wikipedia}
        self.last_search_diag = {}
        futs = {self.pool.submit(fns[e], query, num_results): e for e in self.engines if e in fns}
        raw: List[Tuple[str, str, str]] = []
        errs: Dict[str, str] = {}
        try:
            for f in concurrent.futures.as_completed(futs, timeout=25):
                try:
                    got = f.result() or []
                    raw += got
                    if not got:
                        errs[futs[f]] = "0 results (blocked, changed markup, or no matches): " + self.last_search_diag.get(futs[f], "no response recorded")
                except Exception as e:
                    errs[futs[f]] = f"{type(e).__name__}: {str(e)[:120]} {self.last_search_diag.get(futs[f], '')}".strip()
        except concurrent.futures.TimeoutError:
            errs["timeout"] = "search engines did not answer within 25 s"
        self.last_search_errors = errs
        out, seen = [], set()
        for title, url, snip in raw:
            u = normalize_url(url)
            if not u or u in seen or is_ad_link(u):
                continue
            seen.add(u)
            out.append((title or u, u, snip or ""))
        return out

    # fetching
    def _get(self, url: str, allow: Sequence[str] = (), max_bytes: Optional[int] = None):
        """GET with manual redirects (each hop checked), size cap and content-type filter. -> (bytes, content_type, final_url).
        `allow`: extra content-type prefixes accepted (e.g. ('image/',)) for media downloads."""
        cap = int(max_bytes or self.max_bytes)
        for _ in range(10):
            u = urlparse(url)
            # media downloads (URLs taken from page markup) always resolve the host; page fetches only when block_private_hosts is set
            if u.scheme not in ("http", "https") or not host_is_public(u.hostname or "", resolve=bool(allow) or self.block_private_hosts):
                raise PermissionError(f"blocked url: {url}")
            hdr = {"User-Agent": "WebBox/1.0 (research assistant; respects robots policy)"} \
                if (u.hostname or "").endswith(("wikipedia.org", "wikimedia.org")) else None   # Wikimedia answers 429 to browser-like bots
            r = self.session.get(url, timeout=(8, 15), allow_redirects=False, stream=True, headers=hdr)
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                url = self.requests.compat.urljoin(url, r.headers.get("Location", ""))
                r.close(); continue
            r.raise_for_status()
            ctype = (r.headers.get("Content-Type") or "").lower()
            if allow:
                if ctype and not any(t in ctype for t in ("text/", "html", "xml", "json", "pdf", *allow)):
                    r.close(); raise ValueError(f"unsupported content type {ctype}")
            elif ctype.startswith(("image/", "video/", "audio/", "font/")):          # pages are parsed whatever they claim to be, except media
                r.close(); raise ValueError(f"not a page: {ctype}")
            data = bytearray()
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > cap:
                    break
            enc = r.encoding or "utf-8"
            r.close()
            if allow and len(data) > cap:
                raise ValueError(f"media larger than {cap} bytes")
            return bytes(data[:cap]), ctype, url, enc
        raise ValueError("too many redirects")

    def fetch_text(self, url: str) -> Tuple[str, str]:
        """-> (title, text) with paragraphs separated by blank lines; ('', '') on any failure."""
        try:
            data, ctype, final, enc = self._get(url)
        except Exception as e:
            k = f"{type(e).__name__}: {str(e)[:60]}"
            self.fetch_errors[k] = self.fetch_errors.get(k, 0) + 1
            return "", ""
        try:
            if "pdf" in ctype or final.lower().endswith(".pdf"):
                return "", _pdf_text(data)
            html = data.decode(enc, errors="replace")
            try:
                self.page_media[url] = _page_media(final, html)
                while len(self.page_media) > 200:
                    self.page_media.pop(next(iter(self.page_media)))
            except Exception:
                pass
            return _extract_article(final, html)
        except Exception:
            return "", ""

    def fetch_media(self, url: str, kind: str = "image", max_bytes: int = 6_000_000) -> Tuple[bytes, str]:
        """Download one image / audio / video file (public hosts only, size capped) -> (bytes, content type)."""
        data, ctype, _final, _enc = self._get(url, allow=(f"{kind}/", "application/octet-stream", "binary/", "application/ogg", "application/mp4"), max_bytes=max_bytes)
        return data, ctype

    @staticmethod
    def _content_disposition_name(value: str) -> str:
        if not value:
            return ""
        m = re.search(r"filename\*\s*=\s*[A-Za-z0-9_-]*'[^']*'([^;]+)", value, re.I)
        if m:
            return unquote(m.group(1).strip().strip('"'))
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', value, re.I)
        return m.group(1).strip() if m else ""

    def fetch_file(self, url: str, max_bytes: int = 50_000_000, timeout: float = 90.0) -> Dict[str, Any]:
        """Download ANY file: public hosts only (the host is always resolved), every redirect hop checked, refuses early when
        Content-Length is over the limit, stops at the limit, and gives up after `timeout` seconds in total.
        -> {"data", "ctype", "url" (final), "filename" (from Content-Disposition, '' if none), "size"}"""
        deadline = time.time() + float(timeout)
        for _ in range(10):
            u = urlparse(url)
            if u.scheme not in ("http", "https") or not host_is_public(u.hostname or "", resolve=True):
                raise PermissionError(f"blocked url: {url}")
            hdr = {"User-Agent": "WebBox/1.0 (research assistant; respects robots policy)"} \
                if (u.hostname or "").endswith(("wikipedia.org", "wikimedia.org")) else {"Accept": "*/*"}
            r = self.session.get(url, timeout=(8, 15), allow_redirects=False, stream=True, headers=hdr)
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                url = self.requests.compat.urljoin(url, r.headers.get("Location", ""))
                r.close(); continue
            r.raise_for_status()
            clen = int(r.headers.get("Content-Length") or 0) if str(r.headers.get("Content-Length") or "").isdigit() else 0
            if clen and clen > max_bytes:
                r.close(); raise ValueError(f"file is {clen / 1e6:.1f} MB, over the {max_bytes / 1e6:.0f} MB limit")
            data = bytearray()
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > max_bytes:
                    r.close(); raise ValueError(f"file is larger than the {max_bytes / 1e6:.0f} MB limit")
                if time.time() > deadline:
                    r.close(); raise TimeoutError(f"download took longer than {timeout:.0f}s")
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            name = self._content_disposition_name(r.headers.get("Content-Disposition") or "")
            r.close()
            return {"data": bytes(data), "ctype": ctype, "url": url, "filename": name, "size": len(data)}
        raise ValueError("too many redirects")

    def fetch_pages(self, cands: Sequence[Tuple[str, str, str]], max_pages: int = 5, timeout: float = 120.0,
                    min_chars: int = 80, skip: Optional[Set[str]] = None) -> List[PageDoc]:
        """Sequential, in rank order, exactly like the original crawler: each page gets its own `page_timeout` (a timeout only skips
        that page) and a failed or too-short page is replaced by the next candidate until `max_pages` usable pages are in hand or
        the list (3 x max_pages) runs out. Candidates that failed are kept in `last_failed` for the snippet fallback."""
        skip = skip or set()
        pool = [c for c in cands if c[1] not in skip][: max_pages * 3]
        deadline = time.time() + timeout
        got: List[PageDoc] = []
        self.last_failed = []
        for c in pool:
            if len(got) >= max_pages or time.time() > deadline:
                break
            fut = self.pool.submit(self.fetch_text, c[1])
            try:
                title, text = fut.result(timeout=max(1.0, min(self.page_timeout, deadline - time.time())))
            except Exception as e:                                # timeout (or anything unexpected) only skips this page
                fut.cancel()
                k = f"{type(e).__name__}: page took longer than {self.page_timeout:.0f}s" if isinstance(e, concurrent.futures.TimeoutError) \
                    else f"{type(e).__name__}: {str(e)[:60]}"
                self.fetch_errors[k] = self.fetch_errors.get(k, 0) + 1
                title = text = ""
            if text and len(text.strip()) >= min_chars:
                got.append(PageDoc(c[1], title or c[0], text.strip(), media=self.page_media.pop(c[1], [])))
            else:
                self.last_failed.append(c)
        return got


_MEDIA_JUNK = re.compile(r"(logo|icon|sprite|avatar|banner|\bads?\b|advert|pixel|tracking|spacer|badge|button|emoji|thumb_small|1x1)", re.I)


_AUDIO_EXTS = {"mp3", "wav", "flac", "ogg", "oga", "m4a", "aac", "opus", "wma"}
_MEDIA_AV_EXT = re.compile(r"\.(mp3|wav|flac|ogg|oga|m4a|aac|opus|wma|mp4|webm|mkv|mov|m4v|avi|ogv)$", re.I)


def _page_media(url: str, html: str, max_items: int = 16) -> List[Dict[str, Any]]:
    """Images / audio / video of a page worth looking at: {kind, url, alt, caption, context}. Icons, logos, ads and
    tracking pixels are dropped; the alt text, figure caption and the paragraph before the image come along as context."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original") or ""
        if not src and img.get("srcset"):
            src = img["srcset"].split(",")[0].strip().split(" ")[0]
        if not src or src.startswith("data:"):
            continue
        full = urljoin(url, src)
        path = full.split("?")[0]
        try:
            w, h = int(str(img.get("width") or "0").rstrip("px") or 0), int(str(img.get("height") or "0").rstrip("px") or 0)
        except ValueError:
            w = h = 0
        if (w and w < 120) or (h and h < 120) or _MEDIA_JUNK.search(path) or path.lower().endswith((".svg", ".ico")) or full in seen:
            continue
        seen.add(full)
        fig = img.find_parent("figure")
        fc = fig.find("figcaption") if fig else None
        prev = img.find_previous("p")
        out.append({"kind": "image", "url": full, "alt": (img.get("alt") or img.get("title") or "").strip()[:200],
                    "caption": fc.get_text(" ", strip=True)[:300] if fc else "", "context": prev.get_text(" ", strip=True)[:240] if prev else ""})
    def add_av(kind, href, alt="", context=""):
        if not href or not str(href).strip():
            return
        full = urljoin(url, str(href).strip())
        if full and not full.startswith(("data:", "blob:")) and full not in seen:
            seen.add(full)
            out.append({"kind": kind, "url": full, "alt": (alt or "").strip()[:200], "caption": "", "context": (context or "")[:240]})

    for tag in soup.find_all(["audio", "video"]):
        title = tag.get("title") or tag.get("aria-label") or ""
        prev = tag.find_previous("p")
        ctx = prev.get_text(" ", strip=True) if prev else ""
        add_av(tag.name, tag.get("src"), title, ctx)
        for srcel in tag.find_all("source"):
            add_av(tag.name, srcel.get("src"), title, ctx)
    for meta in soup.find_all("meta"):                                      # Open Graph: the page's own main video / audio
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream") and meta.get("content"):
            if _MEDIA_AV_EXT.search(urlparse(meta["content"]).path):
                add_av("video", meta["content"], (soup.title.get_text(strip=True) if soup.title else ""))
        elif prop in ("og:audio", "og:audio:url", "og:audio:secure_url") and meta.get("content"):
            add_av("audio", meta["content"], (soup.title.get_text(strip=True) if soup.title else ""))
    for a in soup.find_all("a", href=True):                                 # plain download links to sound / video files
        m = _MEDIA_AV_EXT.search(urlparse(a["href"]).path)
        if m:
            add_av("audio" if m.group(1).lower() in _AUDIO_EXTS else "video", a["href"], a.get_text(" ", strip=True) or a.get("title") or "",
                   (a.find_previous("p").get_text(" ", strip=True) if a.find_previous("p") else ""))
    return out[:max_items]


def _pdf_text(data: bytes) -> str:
    try:
        import fitz  # type: ignore
        doc = fitz.open(stream=data, filetype="pdf")
        try:
            return "\n\n".join(p.get_text() for p in doc)
        finally:
            doc.close()
    except Exception:
        return ""


_STRIP_TAGS = ["script", "style", "noscript", "header", "footer", "nav", "aside", "form", "input", "button",
               "svg", "canvas", "iframe", "object", "embed", "img", "video", "audio"]


def _youtube_id(url: str) -> Optional[str]:
    for pat in (r"(?:v=)([A-Za-z0-9_-]{11})", r"youtu\.be/([A-Za-z0-9_-]{11})", r"youtube\.com/shorts/([A-Za-z0-9_-]{11})",
                r"youtube\.com/embed/([A-Za-z0-9_-]{11})"):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def _paras(t: str) -> str:
    """Line-oriented extractor output -> paragraph-structured text (one block per line), so sentence context stays inside a paragraph."""
    return "\n\n".join(x.strip() for x in re.split(r"\n+", t or "") if x.strip())


def _extract_article(url: str, html: str) -> Tuple[str, str]:
    """Main text of a page, paragraph-structured. The original crawler's ten extractors, in its order, each used only if it is
    installed and only when it yields more than 80 characters:
    YouTube transcript -> trafilatura -> boilerpy3 -> readability-lxml -> newspaper3k -> goose3 -> inscriptis -> lxml <p> text ->
    BeautifulSoup over the common content tags -> visible text."""
    title = ""
    try:
        from bs4 import BeautifulSoup
        soup0 = BeautifulSoup(html, "html.parser")
        title = (soup0.title.get_text(strip=True) if soup0.title else "")
    except Exception:
        BeautifulSoup, soup0 = None, None

    def ok(t, n=80):
        return bool(t) and len(t.strip()) > n

    # 1) YouTube transcript
    if "youtu" in (url or "").lower():
        vid = _youtube_id(url)
        if vid:
            try:
                from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
                try:
                    tr = YouTubeTranscriptApi.get_transcript(vid)
                    parts = [e["text"] for e in tr]
                except AttributeError:                           # youtube-transcript-api >= 1.0
                    parts = [e.text for e in YouTubeTranscriptApi().fetch(vid)]
                t = " ".join(parts).strip()
                if t:
                    return title, t
            except Exception:
                pass
    # 2) trafilatura
    try:
        import trafilatura  # type: ignore
        t = trafilatura.extract(html, include_comments=False, include_tables=True)
        if ok(t):
            return title, re.sub(r"[ \t\u00a0]+", " ", t).strip()
    except Exception:
        pass
    # 3) boilerpy3
    try:
        from boilerpy3 import extractors  # type: ignore
        t = extractors.ArticleExtractor().get_content(html)
        if ok(t):
            return title, _paras(t)
    except Exception:
        pass
    # 4) readability-lxml
    try:
        from readability import Document  # type: ignore
        from bs4 import BeautifulSoup as _BS
        summ = Document(html).summary()
        t = _BS(summ, "html.parser").get_text(" ", strip=True)
        if ok(t):
            blocks = _blocks(_BS(summ, "html.parser"))                          # same text, paragraph breaks kept
            return title, blocks if ok(blocks) else t.strip()
    except Exception:
        pass
    # 5) newspaper3k
    try:
        from newspaper import Article  # type: ignore
        art = Article(url)
        art.set_html(html)
        art.parse()
        if ok(art.text):
            return title, _paras(art.text)
    except Exception:
        pass
    # 6) goose3
    try:
        from goose3 import Goose  # type: ignore
        t = Goose().extract(raw_html=html).cleaned_text
        if ok(t):
            return title, _paras(t)
    except Exception:
        pass
    # 7) inscriptis
    try:
        from inscriptis import get_text as inscriptis_text  # type: ignore
        t = inscriptis_text(html)
        if ok(t):
            return title, _paras(t)
    except Exception:
        pass
    # 8) lxml: all <p> text
    try:
        from lxml import html as lxml_html  # type: ignore
        paras = [re.sub(r"\s+", " ", " ".join(p.xpath(".//text()"))).strip() for p in lxml_html.fromstring(html).xpath("//p")]
        t = "\n\n".join(p for p in paras if p)
        if ok(t):
            return title, t
    except Exception:
        pass
    # 9) BeautifulSoup over the common content tags
    if BeautifulSoup is not None:
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(_STRIP_TAGS):
                tag.decompose()
            seen, out = set(), []
            for name in ("p", "li", "span", "div", "h1", "h2", "h3", "h4", "h5", "h6"):
                for el in soup.find_all(name):
                    t = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
                    if t and t not in seen:
                        seen.add(t); out.append(t)
            t = "\n\n".join(out)
            if ok(t):
                return title, t
        except Exception:
            pass
        # 10) visible text
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(_STRIP_TAGS):
                tag.decompose()
            t = soup.get_text("\n", strip=True)
            if ok(t, 50):
                return title, _paras(t)
        except Exception:
            pass
    return title, ""


def _blocks(soup) -> str:
    for tag in soup(_STRIP_TAGS):
        tag.decompose()
    seen, out = set(), []
    for el in soup.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "pre", "td"]):
        t = re.sub(r"[ \t \r\n]+", " ", el.get_text(" ", strip=True)).strip()
        if len(t) >= 20 and t not in seen:
            seen.add(t); out.append(t)
    return "\n\n".join(out)




def _tokens(text: str) -> List[str]:
    return [t for t in _TOKEN_RX.findall((text or "").lower()) if t not in _STOPWORDS]


# FileFinder — "find me <a file> on the internet and give it to me"
#
#   request  ->  what kind of file (pdf, csv, mp3, mp4, png, zip ... or a whole kind: image / audio / video / dataset ...)
#   search   ->  file-type searches on the engines (filetype:pdf ...), direct file links in the results, file links harvested from
#                the result pages, and two open file APIs (Wikimedia Commons, Internet Archive)
#   verify   ->  every download is sniffed by its first bytes: a login page or "download" interstitial dressed up as a .pdf is refused
#   keep     ->  the file goes into the StorageBox (the drive the answer hands back to the user); when Memory can index it too
#                (image / audio / video / PDF -> MediaBox, small text files -> knowledge) it is indexed, so it can be found later by meaning
# ===========================================================================

_FILE_EXTS: Dict[str, Tuple[str, ...]] = {
    "image": ("png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "svg", "ico", "heic", "avif"),
    "audio": ("mp3", "wav", "flac", "ogg", "oga", "m4a", "aac", "opus", "wma"),
    "video": ("mp4", "mkv", "avi", "mov", "webm", "m4v", "wmv", "flv", "mpeg", "mpg", "ogv"),
    "document": ("pdf", "docx", "doc", "odt", "rtf", "txt", "md", "epub", "mobi", "djvu", "tex"),
    "spreadsheet": ("xlsx", "xls", "ods", "csv", "tsv"),
    "presentation": ("pptx", "ppt", "odp", "key"),
    "data": ("json", "xml", "yaml", "yml", "sql", "parquet", "sqlite", "jsonl", "ndjson"),
    "archive": ("zip", "7z", "rar", "tar", "gz", "tgz", "bz2", "xz"),
    "code": ("py", "js", "ts", "java", "cpp", "rs", "go", "ipynb"),
    "font": ("ttf", "otf", "woff", "woff2"),
    "model3d": ("stl", "obj", "fbx", "glb", "gltf"),
    "executable": ("exe", "msi", "dmg", "apk", "deb", "rpm", "appimage"),
}
_EXT_KIND = {e: k for k, es in _FILE_EXTS.items() for e in es}
_TEXT_EXTS = {"txt", "md", "csv", "tsv", "json", "xml", "yaml", "yml", "sql", "jsonl", "ndjson", "tex", "py", "js", "ts", "java", "cpp", "rs", "go", "ipynb", "obj", "svg"}
_BARE_EXTS = ("pdf", "docx", "xlsx", "pptx", "csv", "tsv", "epub", "mp3", "mp4", "wav", "flac", "mkv", "webm", "zip", "png", "jpg", "jpeg", "gif",
              "webp", "svg", "json", "xml", "exe", "msi", "apk", "dmg", "deb", "ttf", "otf", "stl", "ipynb", "parquet", "7z", "rar", "m4a", "ogg")
_KIND_WORDS = (
    (r"images?|pictures?|photos?|pics?|wallpapers?|screenshots?|logos?|icons?", ("image",), ()),
    (r"videos?|clips?|footage|movies?|trailers?", ("video",), ()),
    (r"audio|songs?|music|podcasts?|sound effects?|sounds?|ringtones?|tracks?|recordings?|mp3s?", ("audio",), ()),
    (r"pdfs?", ("document",), ("pdf",)),
    (r"papers?|whitepapers?|datasheets?|manuals?|brochures?|handbooks?|ebooks?|e-books?|books?", ("document",), ("pdf", "epub")),   # soft: see _SOFT
    (r"spreadsheets?|excel|workbooks?", ("spreadsheet",), ("xlsx", "csv")),
    (r"datasets?|data ?sets?", ("spreadsheet", "data"), ("csv", "xlsx", "json")),
    (r"powerpoints?|presentations?|slides?|slide decks?|decks?", ("presentation",), ("pptx", "ppt")),
    (r"word (?:doc|document)s?|docx?", ("document",), ("docx", "doc")),
    (r"archives?|tarballs?", ("archive",), ("zip",)),
    (r"installers?|setup files?", ("executable",), ("exe", "msi")),
    (r"fonts?", ("font",), ("ttf", "otf")),
    (r"3d models?", ("model3d",), ("stl", "glb", "obj")),
)
_SOFT = {i for i, (w, _, _) in enumerate(_KIND_WORDS) if "manuals?" in w}        # indexes of _KIND_WORDS that are also ordinary content words (a "manual", a "paper"): used only when no extension was named
_ACQUIRE = re.compile(r"\b(find|get|download|fetch|grab|give|send|provide|retrieve|locate|pull up|share|obtain|hand|show|look(?:ing)? for|"
                      r"search for|source|attach|save|i need|i want|we need|need|want|bring)\b", re.I)
_EXISTING = re.compile(r"\b(?:this|that|attached|uploaded|these|those|my|our|above|previous)\s+(?:[\w-]+\s+){0,2}?(?:%s|%s)\b"
                       % ("|".join(w for w, _, _ in _KIND_WORDS), "|".join(_BARE_EXTS)), re.I)
_NUMWORDS = {"one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


def detect_file_request(query: str, max_count: int = 8) -> Optional[Dict[str, Any]]:
    """Is the user asking for a FILE to be found / fetched? -> {"kinds", "exts", "count", "topic", "urls"} or None.
    Needs an acquisition verb plus a file word or extension ("find me a pdf of ...", "download the mp3 ...", "get 3 photos of ...",
    "download https://x.org/a.zip"); "this pdf", "my image" or a question about a format do not count."""
    q = (query or "").strip()
    if not q:
        return None
    urls = [u.rstrip(".,;") for u in _URL_RE.findall(q)]
    verb = _ACQUIRE.search(q)
    if urls and re.search(r"\b(download|fetch|get|grab|save|retrieve|pull)\b", q, re.I):
        return {"kinds": [], "exts": [], "count": len(urls), "topic": "", "urls": urls[:max_count]}
    if not verb:
        return None
    ql = q.lower()
    kinds: List[str] = []
    exts: List[str] = []
    plural = False
    first = None
    explicit = bool(re.search(r"(?<![\w/])\.?(?:%s)\b" % "|".join(_BARE_EXTS), ql)) and not _EXISTING.search(ql)
    for idx, (pat, ks, es) in enumerate(_KIND_WORDS):
        if idx in _SOFT and explicit:
            continue
        for m in re.finditer(r"\b(?:%s)\b" % pat, ql):
            if _EXISTING.search(ql[max(0, m.start() - 24):m.end()]):
                continue
            kinds += [k for k in ks if k not in kinds]
            exts += [e for e in es if e not in exts]
            plural = plural or m.group(0).endswith("s") and not m.group(0).endswith(("ss", "us"))
            first = m.start() if first is None else min(first, m.start())
    for m in re.finditer(r"(?<![\w/])\.?(%s)\b" % "|".join(_BARE_EXTS), ql):
        pre = ql[max(0, m.start() - 24):m.end()]
        if _EXISTING.search(pre):
            continue
        e = m.group(1)
        if e not in exts:
            exts.append(e)
        k = _EXT_KIND.get(e)
        if k and k not in kinds:
            kinds.append(k)
    for m in re.finditer(r"(?<![\w/])\.([a-z0-9]{2,5})\b", ql):             # any dotted extension: ".doc", ".mov"
        e = m.group(1)
        if e in _EXT_KIND and e not in exts:
            exts.append(e); kinds += [_EXT_KIND[e]] if _EXT_KIND[e] not in kinds else []
    if not kinds and not exts:
        return None
    if "executable" in kinds and not any(k == "executable" for k in [_EXT_KIND.get(e) for e in exts]) and not re.search(r"\b(installer|setup)\b", ql):
        kinds = [k for k in kinds if k != "executable"]
    count = 3 if plural else 1
    m = re.search(r"\b(\d{1,2}|%s)\s+(?:[\w-]+\s+){0,2}?(?:%s|%s)\b" % ("|".join(_NUMWORDS), "|".join(p for p, _, _ in _KIND_WORDS), "|".join(_BARE_EXTS)), ql)
    if m:
        count = int(m.group(1)) if m.group(1).isdigit() else _NUMWORDS[m.group(1)]
    topic = ql
    for pat in (r"\b(?:can|could|would|will) you\b", r"\bplease\b", r"\bi(?:'d| would)? (?:like|need|want)\b", r"\b(?:i|we) (?:need|want)\b", _ACQUIRE.pattern,
                r"\b(?:%s)\b" % "|".join(p_ for i_, (p_, _, _) in enumerate(_KIND_WORDS) if i_ not in _SOFT), r"(?<![\w/])\.?(?:%s)\b" % "|".join(_BARE_EXTS),
                r"\b(?:me|us|for me|a|an|the|some|any|of|about|on|from|to|that|which|with|file|files|link|links|online|internet|web|copy|version)\b",
                r"\b\d{1,2}\b"):
        topic = re.sub(pat, " ", topic, flags=re.I)
    topic = re.sub(r"[^\w\s'-]+", " ", topic)
    topic = re.sub(r"\s+", " ", topic).strip() or ql
    return {"kinds": kinds, "exts": exts, "count": max(1, min(int(count), max_count)), "topic": topic, "urls": []}


def sniff_file(data: bytes, want_exts: Sequence[str] = ()) -> Tuple[str, str]:
    """What the bytes really are -> (kind, ext). kind: image audio video document spreadsheet presentation archive executable font
    text html binary; ext is the best guess for the extension ('' when unknown). Names, URLs and Content-Type are not trusted."""
    h = data[:64]
    if h.startswith(b"%PDF"):
        return "document", "pdf"
    if h.startswith(b"\x89PNG"):
        return "image", "png"
    if h.startswith(b"\xff\xd8\xff"):
        return "image", "jpg"
    if h[:4] in (b"GIF8",):
        return "image", "gif"
    if h[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image", "webp"
    if h[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio", "wav"
    if h[:4] == b"RIFF" and data[8:12] == b"AVI ":
        return "video", "avi"
    if h[:2] == b"BM" and len(data) > 14:
        return "image", "bmp"
    if h[:4] in (b"II*\x00", b"MM\x00*"):
        return "image", "tif"
    if h[:3] == b"ID3" or (len(h) >= 3 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0 and ((h[1] >> 1) & 3) != 0
                           and ((h[1] >> 3) & 3) != 1 and (h[2] >> 4) != 0xF and ((h[2] >> 2) & 3) != 3 and ((h[1] >> 1) & 3) != 0):
        return "audio", "mp3"                                  # ID3 tag, or a raw MPEG audio frame header (any 0xFFEx sync)
    if h[:4] == b"fLaC":
        return "audio", "flac"
    if h[:4] == b"OggS":
        return ("video", "ogv") if b"theora" in data[:200] else ("audio", "ogg")
    if h[:4] == b"\x1aE\xdf\xa3":
        return "video", ("webm" if b"webm" in data[:64] else "mkv")
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        return ("audio", "m4a") if brand in (b"M4A ", b"M4B ") else ("video", "mov" if brand == b"qt  " else "mp4")
    if h[:6] in (b"7z\xbc\xaf\x27\x1c",):
        return "archive", "7z"
    if h[:4] == b"Rar!":
        return "archive", "rar"
    if h[:2] == b"\x1f\x8b":
        return "archive", "gz"
    if h[:3] == b"BZh":
        return "archive", "bz2"
    if h[:6] == b"\xfd7zXZ\x00":
        return "archive", "xz"
    if h[:2] == b"MZ":
        return "executable", "exe"
    if h[:4] == b"\x7fELF":
        return "executable", "bin"
    if h[:4] in (b"wOFF", b"wOF2"):
        return "font", "woff" if h[:4] == b"wOFF" else "woff2"
    if h[:4] in (b"\x00\x01\x00\x00", b"OTTO"):
        return "font", "otf" if h[:4] == b"OTTO" else "ttf"
    if h[:16] == b"SQLite format 3\x00":
        return "data", "sqlite"
    if h[:4] == b"\xd0\xcf\x11\xe0":                                         # old OLE container: doc / xls / ppt / msi
        for e in want_exts:
            if e in ("doc", "xls", "ppt", "msi"):
                return _EXT_KIND[e], e
        return "document", "doc"
    if h[:4] == b"PK\x03\x04" or h[:4] == b"PK\x05\x06":
        try:
            import zipfile
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
            joined = " ".join(names[:400])
            if "word/" in joined:
                return "document", "docx"
            if "xl/" in joined:
                return "spreadsheet", "xlsx"
            if "ppt/" in joined:
                return "presentation", "pptx"
            if "mimetype" in names:
                mt = zipfile.ZipFile(io.BytesIO(data)).read("mimetype")[:80]
                if b"epub" in mt:
                    return "document", "epub"
                if b"text" in mt:
                    return "document", "odt"
                if b"spreadsheet" in mt:
                    return "spreadsheet", "ods"
                if b"presentation" in mt:
                    return "presentation", "odp"
            if "AndroidManifest.xml" in names:
                return "executable", "apk"
        except Exception:
            pass
        return "archive", "zip"
    if h[:5] == b"{\\rtf":
        return "document", "rtf"
    if h[:4] in (b"glTF",):
        return "model3d", "glb"
    head = data[:4096]
    try:
        txt = head.decode("utf-8")
    except UnicodeDecodeError:
        try:
            txt = head[: len(head) - 3].decode("utf-8")
        except UnicodeDecodeError:
            return "binary", ""
    if not txt:
        return "binary", ""
    printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in txt) / len(txt)
    if printable < 0.95:
        return "binary", ""
    low = txt.lstrip("﻿ \r\n\t").lower()
    if low.startswith(("<!doctype html", "<html", "<head", "<body")) or ("<html" in low[:600] and "</" in low):
        return "html", "html"
    if low.startswith("<svg") or ("<svg" in low[:400] and "xmlns" in low[:600]):
        return "image", "svg"
    if low.startswith("<?xml") or low.startswith("<rss") or low.startswith("<feed"):
        return "data", "xml"
    if low[:1] in ("{", "["):
        return "data", "json"
    lines = [ln for ln in txt.splitlines() if ln.strip()][:8]
    if len(lines) >= 2:
        for sep, ext in (("\t", "tsv"), (",", "csv")):
            counts = [ln.count(sep) for ln in lines]
            if counts[0] >= 1 and len(set(counts)) == 1:
                return "spreadsheet", ext
    return "text", "txt"


def _sniff_ok(sk: str, se: str, want_kinds: Sequence[str], want_exts: Sequence[str]) -> bool:
    """Do the downloaded bytes (sniffed kind/ext) fit what was asked for?"""
    if sk == "html":
        return "html" in want_exts
    if want_exts:
        if se in want_exts:
            return True
        fam = {"doc": {"doc", "xls", "ppt"}, "xls": {"doc", "xls", "ppt"}, "ppt": {"doc", "xls", "ppt"}, "jpg": {"jpg", "jpeg"}, "jpeg": {"jpg", "jpeg"},
               "tif": {"tif", "tiff"}, "tiff": {"tif", "tiff"}, "gz": {"gz", "tgz", "tar"}, "tgz": {"gz", "tgz", "tar"}, "tar": {"gz", "tgz", "tar", "bz2", "xz"},
               "oga": {"ogg", "oga"}, "ogg": {"ogg", "oga"}, "mpg": {"mpeg", "mpg"}, "mpeg": {"mpg", "mpeg"}}
        if any(se in fam.get(w, ()) for w in want_exts):
            return True
        if sk in ("text", "data", "spreadsheet") and any(w in _TEXT_EXTS for w in want_exts):      # text formats cannot be told apart by bytes
            return True
        if sk == "image" and se == "svg" and "svg" in want_exts:
            return True
        if sk == "archive" and se == "zip" and any(w in ("jar", "xpi", "whl") for w in want_exts):
            return True
        return False
    if not want_kinds:
        return True
    return sk in want_kinds or (sk in ("text", "data") and any(k in ("document", "data", "spreadsheet", "code") for k in want_kinds)) \
        or (sk == "spreadsheet" and "data" in want_kinds) or (sk == "data" and "spreadsheet" in want_kinds)


def safe_filename(name: str, fallback_ext: str = "", default: str = "download") -> str:
    """A file name that cannot escape a folder or confuse a shell: no path parts, no control characters, bounded length."""
    name = unquote(str(name or "")).replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]+", "_", name).strip(" .")
    stem, ext = os.path.splitext(name)
    stem = re.sub(r"\s+", " ", stem).strip()[:100] or default
    ext = ext.lower()[:12]
    if not ext and fallback_ext:
        ext = "." + fallback_ext.lstrip(".")
    return stem + ext


def _url_ext(url: str) -> str:
    return os.path.splitext(urlparse(url).path)[1].lower().lstrip(".")


def harvest_file_links(page_url: str, html: str, want_exts: Sequence[str], want_kinds: Sequence[str], max_items: int = 40) -> List[Dict[str, Any]]:
    """File links on a page whose extension is wanted: <a href>, <source>/<video>/<audio>/<embed>/<object>/<iframe>, Open Graph media,
    <img> for image requests. -> [{url, text, context, via}] with the link text / title / nearest paragraph as the matching text."""
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []
    allowed = set(want_exts) or {e for k in want_kinds for e in _FILE_EXTS.get(k, ())}
    if not allowed:
        allowed = set(_EXT_KIND) - {"js", "ts", "py", "go", "md", "txt", "xml", "json", "yml", "yaml", "obj", "sql"}
    out, seen = [], set()

    def add(href, text, via, node=None):
        if not href or href.startswith(("data:", "blob:", "javascript:", "mailto:", "#")):
            return
        full = urljoin(page_url, href.strip())
        if full in seen or _url_ext(full) not in allowed:
            return
        seen.add(full)
        prev = node.find_previous("p") if node is not None else None
        out.append({"url": full, "text": re.sub(r"\s+", " ", text or "").strip()[:200], "via": via,
                    "context": (prev.get_text(" ", strip=True)[:240] if prev else "")})

    for a in soup.find_all("a", href=True):
        add(a["href"], a.get_text(" ", strip=True) or a.get("title") or a.get("download") or "", "link", a)
    for tag in soup.find_all(["source", "video", "audio", "embed", "iframe", "track"]):
        add(tag.get("src"), tag.get("title") or "", tag.name, tag)
    for tag in soup.find_all("object"):
        add(tag.get("data"), tag.get("title") or "", "object", tag)
    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop.startswith(("og:video", "og:audio", "og:image")) and meta.get("content"):
            add(meta["content"], (soup.title.get_text(strip=True) if soup.title else ""), "meta")
    if "image" in want_kinds or any(e in _FILE_EXTS["image"] for e in want_exts):
        for im in soup.find_all("img"):
            src = im.get("src") or im.get("data-src") or ""
            if not src and im.get("srcset"):
                src = im["srcset"].split(",")[-1].strip().split(" ")[0]
            if not _MEDIA_JUNK.search(src):
                add(src, im.get("alt") or im.get("title") or "", "img", im)
    return out[:max_items]


def _jget(fetcher: "WebFetcher", url: str, params: Mapping[str, Any]) -> Any:
    r = fetcher.session.get(url, params=dict(params), timeout=(8, 20),
                            headers={"User-Agent": "WebBox/1.0 (research assistant; respects robots policy)"})
    r.raise_for_status()
    return r.json()


def commons_candidates(fetcher: "WebFetcher", topic: str, kinds: Sequence[str], n: int = 8) -> List[Dict[str, Any]]:
    """Wikimedia Commons file search: direct URLs with a verified MIME type and size, for images, audio and video."""
    ft = {"image": "bitmap|drawing", "audio": "audio", "video": "video"}
    want = [k for k in kinds if k in ft] or []
    if not want:
        return []
    out: List[Dict[str, Any]] = []
    for k in want:
        j = _jget(fetcher, "https://commons.wikimedia.org/w/api.php",
                  {"action": "query", "generator": "search", "gsrsearch": f"{topic} filetype:{ft[k]}", "gsrnamespace": 6, "gsrlimit": n,
                   "prop": "imageinfo", "iiprop": "url|mime|size|extmetadata", "format": "json"})
        for pg in ((j.get("query") or {}).get("pages") or {}).values():
            ii = (pg.get("imageinfo") or [{}])[0]
            if not ii.get("url"):
                continue
            desc = re.sub(r"<[^>]+>", "", ((ii.get("extmetadata") or {}).get("ImageDescription") or {}).get("value", ""))
            out.append({"url": ii["url"], "text": pg.get("title", "").replace("File:", "") + (". " + desc if desc else ""), "context": "",
                        "via": "commons", "size": int(ii.get("size") or 0), "mime": ii.get("mime", ""), "page": "https://commons.wikimedia.org/wiki/" + quote(pg.get("title", "").replace(" ", "_"))})
    return out


def archive_candidates(fetcher: "WebFetcher", topic: str, kinds: Sequence[str], want_exts: Sequence[str], max_bytes: int, n: int = 4) -> List[Dict[str, Any]]:
    """Internet Archive: audio, video and books/texts. Two calls per item (search, then its file list) so only files that fit are offered."""
    media = {"audio": ("audio", ("mp3", "ogg", "flac", "wav", "m4a")), "video": ("movies", ("mp4", "webm", "ogv", "mkv", "avi")),
             "document": ("texts", ("pdf", "epub", "txt", "djvu"))}
    out: List[Dict[str, Any]] = []
    for k in kinds:
        if k not in media:
            continue
        mt, exts = media[k]
        exts = tuple(e for e in exts if not want_exts or e in want_exts) or exts
        j = _jget(fetcher, "https://archive.org/advancedsearch.php",
                  {"q": f"({topic}) AND mediatype:({mt})", "fl[]": ["identifier", "title"], "rows": n, "output": "json", "sort[]": "downloads desc"})
        for d in ((j.get("response") or {}).get("docs") or [])[:n]:
            ident = d.get("identifier")
            if not ident:
                continue
            try:
                files = (_jget(fetcher, f"https://archive.org/metadata/{quote(ident)}", {}) or {}).get("files") or []
            except Exception:
                continue
            best = None
            for f in files:
                e = os.path.splitext(f.get("name", ""))[1].lower().lstrip(".")
                if e in exts and f.get("source") != "derivative" or e in exts and best is None:
                    sz = int(f.get("size") or 0)
                    if 0 < sz <= max_bytes and (best is None or exts.index(e) < exts.index(best[1])):
                        best = (f["name"], e, sz)
            if best:
                out.append({"url": f"https://archive.org/download/{quote(ident)}/{quote(best[0])}", "text": d.get("title", ident), "context": "",
                            "via": "archive", "size": best[2], "mime": "", "page": f"https://archive.org/details/{quote(ident)}"})
    return out


class FileFinder:
    """Search -> verify -> download -> optional storage/index. Owned by WebBox (`web.find_files(...)`)."""

    def __init__(self, web: "WebBox"):
        self.web = web
        self.last: Dict[str, Any] = {}

    # candidate collection -----------------------------------------------------------------
    def _queries(self, topic: str, kinds: Sequence[str], exts: Sequence[str]) -> List[str]:
        qs: List[str] = []
        for e in list(exts)[:3]:
            qs += [f"{topic} filetype:{e}", f"{topic} {e}"]
        if not exts:
            for k in kinds[:2]:
                qs.append(f"{topic} {k}")
        return list(dict.fromkeys(q.strip() for q in (qs or [topic]) if q.strip()))[:5]

    def _collect(self, topic: str, kinds: Sequence[str], exts: Sequence[str], max_bytes: int, deadline: float, st: Dict[str, Any]) -> List[Dict[str, Any]]:
        f = self.web.fetcher
        allowed = set(exts) or {e for k in kinds for e in _FILE_EXTS.get(k, ())}
        cands: List[Dict[str, Any]] = []
        seen: Set[str] = set()

        def push(c):
            u = normalize_url(c["url"]) or c["url"]
            if u not in seen:
                seen.add(u); c["url"] = u; cands.append(c)

        api = {}
        if any(k in kinds for k in ("image", "audio", "video")):
            api["commons"] = f.pool.submit(commons_candidates, f, topic, kinds)
        if any(k in kinds for k in ("audio", "video", "document")) and (not exts or any(e in ("pdf", "epub", "txt", "djvu", "mp3", "ogg", "flac", "wav", "m4a", "mp4", "webm", "ogv") for e in exts)):
            api["archive"] = f.pool.submit(archive_candidates, f, topic, kinds, exts, max_bytes)
        pages: List[Tuple[str, str, str]] = []
        for q in self._queries(topic, kinds, exts):                 # one after the other: each search already fans out over every engine
            if time.time() > deadline:
                break
            try:
                for title, url, snip in f.search(q, 10):
                    if _url_ext(url) in allowed:
                        push({"url": url, "text": f"{title}. {snip}", "context": "", "via": "search"})
                    else:
                        pages.append((title, url, snip))
            except Exception as e:
                st.setdefault("search_errors", {})[q[:40]] = f"{type(e).__name__}: {str(e)[:60]}"
        for name, fu in api.items():
            try:
                for c in fu.result(timeout=max(1.0, deadline - time.time())):
                    push(c)
            except Exception as e:
                st.setdefault("api_errors", {})[name] = f"{type(e).__name__}: {str(e)[:80]}"
        # result pages that are not files themselves: harvest their file links
        seen_pages: Set[str] = set()
        for title, url, snip in pages[:8]:
            if time.time() > deadline or len(seen_pages) >= 4 or url in seen_pages:
                continue
            seen_pages.add(url)
            try:
                data, ctype, final, enc = f._get(url)
                links = harvest_file_links(final, data.decode(enc or "utf-8", errors="replace"), exts, kinds)
            except Exception as e:
                st["page_errors"] = st.get("page_errors", 0) + 1
                continue
            for c in links:
                c["text"] = (c["text"] or title) + ((". " + title) if c["text"] and title else "")
                c["page"] = final
                push(c)
        st["candidates"] = len(cands)
        return cands

    def _rank(self, topic: str, cands: List[Dict[str, Any]], exts: Sequence[str]) -> List[Dict[str, Any]]:
        if not cands:
            return cands
        try:
            qv = self.web.models.embed([topic], "query", 256)[0]
            texts = [(c["text"] + " " + os.path.basename(urlparse(c["url"]).path).replace("_", " ").replace("-", " "))[:400] for c in cands]
            sims = [float(x) for x in (self.web.models.embed(texts, "document", 256) @ qv)]
        except Exception:
            qt = set(_tokens(topic))
            sims = []
            for c in cands:
                ct = set(_tokens(c["text"] + " " + os.path.basename(urlparse(c["url"]).path).replace("_", " ").replace("-", " ")))
                sims.append(len(qt & ct) / max(1, len(qt)))
        for c, s in zip(cands, sims):
            bonus = (0.10 if _url_ext(c["url"]) in exts else 0.0) + (0.05 if c.get("via") in ("commons", "archive") else 0.0)
            c["similarity"] = float(s)
            c["rank"] = float(s) + bonus
        return sorted(cands, key=lambda c: -c["rank"])

    # public ---------------------------------------------------------------------------------
    def find(self, query: str, *, kinds: Optional[Sequence[str]] = None, exts: Optional[Sequence[str]] = None, count: Optional[int] = None,
             urls: Optional[Sequence[str]] = None, max_bytes: int = 50_000_000, timeout: float = 120.0, store: bool = True,
             index: bool = True, min_similarity: float = 0.0, topic: Optional[str] = None) -> Dict[str, Any]:
        """Find and fetch file(s). Without kinds/exts/urls the request text decides (detect_file_request).
        -> {"files": [{ref, filename, mime, size, kind, url, page_url, sha256, ...}], "rejected": [...], "stats": {...}, "request": {...}}
        Executables are only returned when the request asked for one; nothing downloaded is ever run."""
        t0 = time.time()
        deadline = t0 + float(timeout)
        req = detect_file_request(query) or {"kinds": [], "exts": [], "count": 1, "topic": query, "urls": []}
        kinds = [k for k in (kinds if kinds is not None else req["kinds"])]
        exts = [e.lower().lstrip(".") for e in (exts if exts is not None else req["exts"])]
        for e in exts:
            if _EXT_KIND.get(e) and _EXT_KIND[e] not in kinds:
                kinds.append(_EXT_KIND[e])
        urls = list(urls if urls is not None else req["urls"])
        count = int(count or req["count"] or 1)
        topic = (topic if topic is not None else req["topic"]) or query
        wants_exe = "executable" in kinds or any(_EXT_KIND.get(e) == "executable" for e in exts)
        st: Dict[str, Any] = {}
        files: List[Dict[str, Any]] = []
        rejected: List[Dict[str, str]] = []
        f = self.web.fetcher
        if urls:                                                   # the user gave the address(es): no search
            cands = [{"url": u, "text": "", "context": "", "via": "given", "similarity": 1.0} for u in urls]
        else:
            cands = self._rank(topic, self._collect(topic, kinds, exts, max_bytes, deadline, st), exts)
            if min_similarity:
                cands = [c for c in cands if c["similarity"] >= min_similarity]
        tried = 0
        for c in cands:
            if len(files) >= count or time.time() > deadline or tried >= max(6, count * 4):
                break
            tried += 1
            try:
                got = f.fetch_file(c["url"], max_bytes=max_bytes, timeout=max(5.0, min(90.0, deadline - time.time())))
            except Exception as e:
                rejected.append({"url": c["url"], "reason": f"{type(e).__name__}: {str(e)[:100]}"}); continue
            data = got["data"]
            if not data:
                rejected.append({"url": c["url"], "reason": "empty response"}); continue
            sk, se = sniff_file(data, exts)
            if not urls and not _sniff_ok(sk, se, kinds, exts):
                rejected.append({"url": c["url"], "reason": f"not what was asked for: the bytes are {sk}/{se or '?'}"}); continue
            if sk == "executable" and not wants_exe and not urls:
                rejected.append({"url": c["url"], "reason": "an executable, and the request did not ask for one"}); continue
            name = safe_filename(got["filename"] or os.path.basename(urlparse(got["url"]).path) or c["text"][:60], fallback_ext=se or _url_ext(got["url"]))
            cur = os.path.splitext(name)[1].lower().lstrip(".")
            canon = {"jpeg": "jpg", "tiff": "tif", "oga": "ogg", "mpeg": "mpg", "tgz": "gz", "yml": "yaml"}
            if se and sk not in ("text", "binary", "html", "data") and canon.get(cur, cur) != canon.get(se, se) \
                    and not (sk == "spreadsheet" and cur in _TEXT_EXTS):
                name = safe_filename(os.path.splitext(name)[0] + "." + se)             # the bytes decide the extension, not the URL
            mime = mimetypes.guess_type(name)[0] or got["ctype"] or "application/octet-stream"
            rec: Dict[str, Any] = {"filename": name, "mime": mime, "size": len(data), "kind": sk, "ext": se, "url": got["url"], "page_url": c.get("page", ""),
                                   "via": c.get("via", ""), "similarity": round(float(c.get("similarity", 0.0)), 3), "title": c.get("text", "")[:160],
                                   "sha256": hashlib.sha256(data).hexdigest()}
            if sk == "executable":
                rec["warning"] = "executable file: it was not scanned or run"
            if any(x["sha256"] == rec["sha256"] for x in files):
                continue
            sbox = getattr(self.web, "storage", None)
            if store and sbox is not None:
                try:
                    rec["ref"] = sbox.store(data, name, mime=mime, tags={"source_url": got["url"], "page_url": c.get("page", ""), "sha256": rec["sha256"],
                                                                           "request": query[:200]})
                    rec["store"] = "storagebox"
                except Exception as e:
                    rejected.append({"url": c["url"], "reason": f"StorageBox refused it: {type(e).__name__}: {str(e)[:80]}"}); continue
            elif store:
                folder = os.path.join(tempfile.gettempdir(), "webbox_files")
                os.makedirs(folder, exist_ok=True)
                rec["path"] = os.path.join(folder, rec["sha256"][:12] + "_" + name)
                with open(rec["path"], "wb") as fh:
                    fh.write(data)
            if index:
                rec["memory"] = self._index(data, rec, got["ctype"])
            files.append(rec)
        st.update({"tried": tried, "found": len(files), "seconds": round(time.time() - t0, 2)})
        res = {"query": query, "request": {"kinds": kinds, "exts": exts, "count": count, "topic": topic, "urls": urls}, "files": files,
               "rejected": rejected, "stats": st}
        self.last = res
        return res

    def _index(self, data: bytes, rec: Mapping[str, Any], ctype: str) -> Dict[str, Any]:
        """Put what Memory can understand into Memory: image / audio / video / PDF -> MediaBox; small text-like files -> knowledge."""
        out: Dict[str, Any] = {}
        sk, se = rec["kind"], rec["ext"]
        media = getattr(self.web, "media", None)
        try:
            cap = {"image": "vqa", "audio": "aqa", "video": "vqa"}.get(sk)
            modal = getattr(media, "modal", None)
            if sk in ("image", "audio", "video", "document") and (sk != "document" or se == "pdf") and media is not None and getattr(media, "enabled", True) \
                    and (cap is None or modal is None or modal.available(cap)) and not (sk == "video" and len(data) > 80_000_000):
                item = media.ingest_bytes(data, rec["url"], sk, source_url=rec["url"], page_url=rec.get("page_url", ""), ctype=ctype, title=rec["filename"])
                out["media_id"] = item.get("media_id")
            elif sk in ("text", "data", "spreadsheet") and se in _TEXT_EXTS and len(data) <= 200_000 and getattr(self.web, "memory", None) is not None:
                text = data.decode("utf-8", errors="replace")
                chunks = [c.strip() for c in re.split(r"\n\s*\n", text) if c.strip()] or [text.strip()]
                merged, cur = [], ""
                for c in chunks:                                          # ~800-character passages
                    if len(cur) + len(c) > 800 and cur:
                        merged.append(cur); cur = ""
                    cur += ("\n\n" if cur else "") + c
                if cur:
                    merged.append(cur)
                ids = self.web.memory.store_knowledge([f"{rec['filename']}: {m}"[:1500] for m in merged[:40]], source=rec["url"])
                out["knowledge_items"] = len([i for i in ids if i])
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {str(e)[:100]}"
        return out

    def render(self, res: Mapping[str, Any]) -> str:
        """The plain-text summary handed to the writer: what was fetched, where it is kept, what was refused."""
        files = res.get("files") or []
        if not files:
            why = "; ".join(f"{r['url'][-50:]}: {r['reason']}" for r in (res.get("rejected") or [])[:3])
            return "No file could be retrieved." + (f" ({why})" if why else "")
        lines = [f"- {f['filename']} ({f['size'] / 1e6:.2f} MB, {f['kind']}) kept in the StorageBox as {f.get('ref', f.get('path', '?'))}; from {f['url']}"
                 + (f" [{f['warning']}]" if f.get("warning") else "") for f in files]
        return "Files retrieved for the user:\n" + "\n".join(lines)


# ===========================================================================
# Page analysis — fetch a whole page and map what's on it: text, structure, links, media, forms, embedded data,
# likely API endpoints, feeds, robots.txt/sitemaps, detected front-end tech, and a bot-challenge check. Suggests
# what to do next with the rest of WebBox. Static by default (one HTTP GET); render=True also loads the page in
# headless Chromium, for content that only appears after JavaScript runs.
# ===========================================================================
_FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/feed+json", "application/json+feed")
_YTDLP_EMBED_RX = re.compile(
    r"(?:youtube(?:-nocookie)?\.com/(?:embed/|watch\?v=)|youtu\.be/|player\.vimeo\.com/video/|"
    r"dailymotion\.com/(?:embed/)?video/|twitch\.tv/\w+/(?:clip|video)|soundcloud\.com/[\w-]+/[\w-]+)", re.I)
_ENDPOINT_HINT = re.compile(
    r"""(?:fetch\(|axios\.(?:get|post|put|delete)\(|\.open\(\s*["']\w+["']\s*,|XMLHttpRequest)\s*\(?\s*["']([^"']{3,300})["']|"""
    r"""["'](/(?:api|graphql|wp-json)(?:/[\w./-]*)?|https?://[^"'\s]{3,250}/(?:api|graphql)(?:/[\w./-]*)?)["']""", re.I)
_TECH_RULES: List[Tuple[str, "re.Pattern"]] = [
    ("Next.js", re.compile(r"__NEXT_DATA__|/_next/static/|\"buildId\"\s*:", re.I)),
    ("Nuxt.js", re.compile(r"__NUXT__|/_nuxt/", re.I)),
    ("React", re.compile(r"react-dom|data-reactroot|__REACT_DEVTOOLS", re.I)),
    ("Vue.js", re.compile(r"__VUE__|data-v-[0-9a-f]{6,}|vue\.(?:global|runtime)\.js", re.I)),
    ("Angular", re.compile(r"ng-version=|ng-app=", re.I)),
    ("Svelte/SvelteKit", re.compile(r"__sveltekit|svelte-[0-9a-z]+", re.I)),
    ("WordPress", re.compile(r"wp-content/|wp-includes/|wp-json", re.I)),
    ("Shopify", re.compile(r"cdn\.shopify\.com|Shopify\.theme", re.I)),
    ("Drupal", re.compile(r"Drupal\.settings|/sites/default/files/", re.I)),
    ("Wix", re.compile(r"static\.wixstatic\.com|wix-code", re.I)),
    ("Squarespace", re.compile(r"squarespace-cdn\.com|static1\.squarespace\.com", re.I)),
    ("Cloudflare", re.compile(r"cf-ray|__cf_bm", re.I)),
    ("Google Analytics", re.compile(r"google-analytics\.com/analytics\.js|gtag\(['\"]config['\"]|googletagmanager\.com/gtag", re.I)),
    ("Google Tag Manager", re.compile(r"googletagmanager\.com/gtm\.js", re.I)),
]


def _page_outline(soup, max_items: int = 40) -> List[Dict[str, Any]]:
    out = []
    for h in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        t = _norm_ws(h.get_text(" ", strip=True))
        if t:
            out.append({"level": int(h.name[1]), "text": t[:200]})
        if len(out) >= max_items:
            break
    return out


def _page_links(url: str, soup, max_items: int = 60) -> Dict[str, List[Dict[str, str]]]:
    host = urlparse(url).hostname or ""
    internal, external, seen = [], [], set()
    for a in soup.find_all("a", href=True):
        full = normalize_url(urljoin(url, a["href"]))
        if not full or full in seen or is_ad_link(full):
            continue
        seen.add(full)
        text = _norm_ws(a.get_text(" ", strip=True))[:120]
        row = {"url": full, "text": text}
        (internal if (urlparse(full).hostname or "") == host else external).append(row)
    return {"internal": internal[:max_items], "external": external[:max_items]}


def _page_forms(url: str, soup, max_items: int = 12) -> List[Dict[str, Any]]:
    out = []
    for f in soup.find_all("form"):
        fields = []
        for el in f.find_all(["input", "select", "textarea"]):
            name = el.get("name") or el.get("id") or ""
            if not name or (el.name == "input" and (el.get("type") or "text").lower() in ("submit", "button", "hidden", "image")):
                continue
            fields.append({"name": name, "type": (el.get("type") or el.name).lower(), "required": el.has_attr("required")})
        out.append({"action": urljoin(url, f.get("action") or url), "method": (f.get("method") or "get").lower(), "fields": fields})
        if len(out) >= max_items:
            break
    return out


def _page_embedded(soup, max_items: int = 20, max_chars: int = 2000) -> List[Dict[str, Any]]:
    """Structured data sitting in the page: JSON-LD, other inline application/json <script> blocks, and Open Graph /
    Twitter Card meta tags. -> [{"name", "kind", "size", "preview", "data" (parsed, if it is valid JSON)}]"""
    out = []
    for s in soup.find_all("script"):
        typ = (s.get("type") or "").lower()
        if typ not in ("application/ld+json", "application/json"):
            continue
        lit = _norm_ws(s.get_text())
        if not lit or len(lit) > 200_000:
            continue
        name = s.get("id") or ("json-ld" if "ld+json" in typ else typ)
        rec = {"name": name, "kind": "json-ld" if "ld+json" in typ else "json", "size": len(lit), "preview": lit[:max_chars]}
        try:
            rec["data"] = json.loads(lit)
        except Exception:
            pass
        out.append(rec)
        if len(out) >= max_items:
            break
    og = {m.get("property"): m.get("content") for m in soup.find_all("meta", property=re.compile(r"^og:"))}
    if og:
        out.append({"name": "open-graph", "kind": "meta", "size": len(og), "preview": json.dumps(og)[:max_chars], "data": og})
    return out


def _page_endpoints(html: str, soup, base_url: str, max_items: int = 30) -> List[str]:
    """Likely API endpoints: inline-script fetch/XHR/axios calls, WordPress's REST discovery link, and a handful of
    JSON/API-shaped <a href> links. Best-effort text scan, not a JS evaluator -- it will miss anything built only at runtime."""
    out, seen = [], set()

    def add(u):
        full = urljoin(base_url, u.strip())
        if full and full not in seen and full.startswith(("http://", "https://")):
            seen.add(full); out.append(full)

    for s in soup.find_all("script", src=False):
        for m in _ENDPOINT_HINT.finditer(s.get_text() or ""):
            add(m.group(1) or m.group(2))
            if len(out) >= max_items:
                return out[:max_items]
    link = soup.find("link", rel=lambda v: v and "https://api.w.org/" in (v if isinstance(v, str) else " ".join(v)))
    if link and link.get("href"):
        add(link["href"])
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if re.search(r"/(?:api|graphql|wp-json)(?:/|$)|\.json($|\?)", href, re.I):
            add(href)
        if len(out) >= max_items:
            break
    return out[:max_items]


def _discover_feeds(soup, base_url: str, max_items: int = 10) -> List[Dict[str, str]]:
    out, seen = [], set()
    for link in soup.find_all("link", rel=lambda v: v and "alternate" in (v if isinstance(v, str) else " ".join(v))):
        typ = (link.get("type") or "").lower()
        href = link.get("href") or ""
        if typ in _FEED_TYPES and href:
            full = urljoin(base_url, href)
            if full not in seen:
                seen.add(full); out.append({"url": full, "type": typ, "title": link.get("title") or ""})
    for a in soup.find_all("a", href=re.compile(r"/(?:feed|rss|atom)(?:\.xml)?/?$", re.I)):
        full = urljoin(base_url, a["href"])
        if full not in seen:
            seen.add(full); out.append({"url": full, "type": "guessed", "title": _norm_ws(a.get_text(" ", strip=True))[:80]})
        if len(out) >= max_items:
            break
    return out[:max_items]


def _detect_tech(html: str, headers: Mapping[str, str]) -> List[str]:
    found = [name for name, rx in _TECH_RULES if rx.search(html)]
    h = {k.lower(): v for k, v in (headers or {}).items()}
    server, powered = h.get("server", ""), h.get("x-powered-by", "")
    for extra in (server, powered):
        if extra and extra not in found:
            found.append(extra)
    return found


def _discover_robots(fetcher: "WebFetcher", url: str) -> Dict[str, Any]:
    """robots.txt for this host: disallow/allow rules (for the default user-agent and `*`), crawl-delay, and every
    Sitemap: line. Absent or unreadable robots.txt is not an error -- it just means nothing is declared."""
    root = urlunparse(urlparse(url)._replace(path="/robots.txt", params="", query="", fragment=""))
    out = {"url": root, "fetched": False, "allow": [], "disallow": [], "sitemaps": [], "crawl_delay": None}
    try:
        data, ctype, _final, enc = fetcher._get(root, allow=("text/",))
        text = data.decode(enc or "utf-8", errors="replace")
    except Exception:
        return out
    out["fetched"] = True
    active = False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            active = val in ("*", "webbox")
        elif key == "sitemap" and val:
            out["sitemaps"].append(val)
        elif active and key == "disallow" and val:
            out["disallow"].append(val)
        elif active and key == "allow" and val:
            out["allow"].append(val)
        elif active and key == "crawl-delay":
            try:
                out["crawl_delay"] = float(val)
            except ValueError:
                pass
    return out


def _render_with_chromium(url: str, timeout: float = 20.0) -> Tuple[str, List[str]]:
    """Load `url` in headless Chromium and return (rendered_html, xhr_urls_seen). Raises if Playwright/Chromium
    isn't available or the page doesn't settle in time -- callers fall back to the static fetch on any exception."""
    from playwright.sync_api import sync_playwright
    xhr: List[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.on("request", lambda r: xhr.append(r.url) if r.resource_type in ("xhr", "fetch") else None)
            page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout * 1000, 8000))
            except Exception:
                pass
            html = page.content()
        finally:
            browser.close()
    return html, xhr


def render_page_analysis(p: Dict[str, Any]) -> str:
    """A plain-text summary of analyze_page()'s result, for a quick look rather than walking the dict by hand."""
    lines = [f"URL: {p['url']}", f"Title: {p.get('title') or '(none)'}"]
    if p.get("description"):
        lines.append(f"Description: {p['description']}")
    if p.get("challenge"):
        lines.append(f"Challenge: {p['challenge']} -- {_CHALLENGE_HINT.get(p['challenge'], '')}")
    lines.append(f"Text: {len(p.get('text', ''))} chars extracted")
    if p.get("preview"):
        lines.append(f"Preview: {p['preview'][:300]}")
    if p.get("outline"):
        lines.append("Outline:")
        lines += [f"  {'  ' * (o['level'] - 1)}- {o['text']}" for o in p["outline"][:15]]
    links = p.get("links") or {}
    lines.append(f"Links: {len(links.get('internal', []))} internal, {len(links.get('external', []))} external")
    media = p.get("media") or {}
    lines.append(f"Media: {len(media.get('images', []))} images, {len(media.get('video', []))} video, "
                  f"{len(media.get('audio', []))} audio, {len(media.get('ytdlp_embeds', []))} embeds yt-dlp can pull")
    if p.get("forms"):
        lines.append(f"Forms: {len(p['forms'])}")
        for f in p["forms"][:5]:
            lines.append(f"  - {f['method'].upper()} {f['action']} ({len(f['fields'])} fields)")
    if p.get("embedded"):
        lines.append(f"Embedded: {len(p['embedded'])}")
        for e in p["embedded"][:5]:
            lines.append(f"  - {e['name']} ({e['kind']}, {e['size']} chars)")
    if p.get("endpoints"):
        lines.append(f"Endpoints: {len(p['endpoints'])}")
        lines += [f"  - {e}" for e in p["endpoints"][:10]]
    if p.get("feeds"):
        lines.append(f"Feeds: {', '.join(f['url'] for f in p['feeds'][:5])}")
    if (p.get("robots") or {}).get("sitemaps"):
        lines.append(f"Sitemaps: {', '.join(p['robots']['sitemaps'][:5])}")
    if p.get("tech"):
        lines.append(f"Tech: {', '.join(p['tech'])}")
    if p.get("next"):
        lines.append("Next:")
        lines += [f"  - {n}" for n in p["next"]]
    if p.get("recipes"):
        lines.append("Recipes:")
        lines += [f"  - {r}" for r in p["recipes"]]
    return "\n".join(lines)


def _page_recipes(p: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """(next, recipes): plain-English suggestions and the matching ready-to-call WebBox lines, from what was found."""
    nxt, rec = [], []
    media = p.get("media") or {}
    if media.get("ytdlp_embeds"):
        nxt.append("embedded video found; WebBox can download it with yt-dlp")
        rec.append(f'web.grab("{media["ytdlp_embeds"][0]}")')
    for kind in ("images", "video", "audio"):
        if media.get(kind):
            nxt.append(f"{len(media[kind])} {kind} file(s) linked on the page")
            rec.append(f'web.find_files("get the {kind} from {p["url"]}")')
            break
    if p.get("endpoints"):
        nxt.append("likely API endpoint(s) found; fetch them directly (hack_fetch/requests) rather than re-scraping the HTML")
    if (p.get("robots") or {}).get("sitemaps"):
        nxt.append("a sitemap is declared; it lists this site's URLs directly instead of crawling links by hand")
        rec.append(f'web.fetcher.fetch_text("{p["robots"]["sitemaps"][0]}")')
    if p.get("feeds"):
        nxt.append("an RSS/Atom feed is available; it's a cleaner source of updates than re-fetching the page")
    if "huggingface.co" in p["url"]:
        nxt.append("this is a Hugging Face page; web.get_hf(...) can pull the repo's files directly instead")
    if p.get("challenge"):
        nxt.append(f"blocked by a {p['challenge']} check: {_CHALLENGE_HINT.get(p['challenge'], '')}")
    if not nxt:
        nxt.append("ordinary content page; fetcher.fetch_text(url) for the article text, or find_files(...) for any downloadable files")
    return nxt, rec


def _wf_analyze_page(self: "WebFetcher", url: str, render: bool = False, timeout: float = 20.0) -> Dict[str, Any]:
    """Fetch `url` and map everything on it. render=True also loads it in headless Chromium first (slower; needed for
    content that only appears after JavaScript runs) -- robots.txt/sitemaps/feeds are always checked against the raw
    host either way. -> dict with url, title, description, text, outline, links, media, forms, embedded, endpoints,
    feeds, robots, tech, challenge, preview, next, recipes. Never raises for an ordinary fetch failure; see "errors"."""
    from bs4 import BeautifulSoup
    out: Dict[str, Any] = {"url": url, "errors": []}
    status, headers, final_url = 200, {}, url
    html, text = "", ""
    try:
        data, ctype, final_url, enc = self._get(url)
        html = data.decode(enc or "utf-8", errors="replace")
    except PermissionError as e:                              # the SSRF guard said no -- do not fall back to an unguarded fetch
        out["errors"].append(f"blocked: {e}")
    except Exception as e:
        try:                                                  # self._get() raises on non-2xx before we can see the status/headers
            if not host_is_public(urlparse(url).hostname or "", resolve=True):
                raise PermissionError(f"blocked url: {url}")
            r = self.session.get(url, timeout=(8, timeout))   # (needed for challenge detection on e.g. a 403); host checked above, first
            status, headers, html = r.status_code, dict(r.headers), r.text
        except Exception as e2:
            out["errors"].append(f"fetch failed: {type(e2).__name__}: {str(e2)[:200]}")
    xhr: List[str] = []
    if render and html:
        try:
            rendered, xhr = _render_with_chromium(final_url, timeout)
            if rendered:
                html = rendered
        except Exception as e:
            out["errors"].append(f"render skipped: {type(e).__name__}: {str(e)[:200]}")
    challenge = detect_challenge(status, html, headers)
    out["challenge"] = challenge
    if not html:
        out.update(title="", description="", text="", preview="", outline=[], links={"internal": [], "external": []},
                    media={"images": [], "video": [], "audio": [], "ytdlp_embeds": []}, forms=[], embedded=[],
                    endpoints=[], feeds=[], robots={"url": "", "fetched": False, "sitemaps": [], "allow": [], "disallow": [], "crawl_delay": None},
                    tech=[], next=["page could not be fetched; see errors"], recipes=[])
        return out
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    desc_tag = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", property="og:description")
    description = _norm_ws(desc_tag.get("content", "")) if desc_tag else ""
    try:
        _title2, body_text = _extract_article(final_url, html)
        title = title or _title2
    except Exception:
        body_text = _blocks(soup)
    media_list = _page_media(final_url, html)
    media = {"images": [m for m in media_list if m["kind"] == "image"],
             "video": [m for m in media_list if m["kind"] == "video"],
              "audio": [m for m in media_list if m["kind"] == "audio"]}
    embeds, seen_e = [], set()
    for src in re.findall(r'(?:src|href)=["\']([^"\']+)["\']', html):
        if _YTDLP_EMBED_RX.search(src):
            full = urljoin(final_url, src)
            if full not in seen_e:
                seen_e.add(full); embeds.append(full)
    for u in xhr:
        if _YTDLP_EMBED_RX.search(u) and u not in seen_e:
            seen_e.add(u); embeds.append(u)
    media["ytdlp_embeds"] = embeds[:16]
    endpoints = _page_endpoints(html, soup, final_url)
    for u in xhr:
        if u not in endpoints and re.search(r"/(?:api|graphql)(?:/|$)|\.json($|\?)", u, re.I):
            endpoints.append(u)
    out.update(
        title=title, description=description, text=body_text, preview=_norm_ws(body_text)[:500],
        outline=_page_outline(soup), links=_page_links(final_url, soup), media=media,
        forms=_page_forms(final_url, soup), embedded=_page_embedded(soup), endpoints=endpoints[:30],
        feeds=_discover_feeds(soup, final_url), robots=_discover_robots(self, final_url),
        tech=_detect_tech(html, headers))
    out["next"], out["recipes"] = _page_recipes(out)
    return out


WebFetcher.analyze_page = _wf_analyze_page


# ===========================================================================
# WebBox — host for FileFinder, the file grabber, HuggingFace/sharded downloads, and page analysis
# ===========================================================================
class WebBox:
    """web = WebBox(); web.fetcher.search(...); web.find_files("get 3 photos of the Eiffel Tower").
    Without a storage object, downloads are written to <tmp>/webbox_files (override with out_dir)."""

    def __init__(self, out_dir: Optional[str] = None, **fetcher_kw):
        self.fetcher = WebFetcher(**fetcher_kw)
        self.storage = None            # optional object with .store(data, name, mime=, tags=) -> ref
        self.models = None             # optional embedder with .embed(texts, kind, dim); lexical ranking is used without it
        self.media = None
        self.memory = None
        self._filefinder = None
        if out_dir:
            tempfile.tempdir = out_dir

    def find_files(self, query: str, **kw) -> Dict[str, Any]:
        if self._filefinder is None:
            self._filefinder = FileFinder(self)
        return self._filefinder.find(query, index=False, **kw)

    def render_files(self, res: Mapping[str, Any]) -> str:
        if self._filefinder is None:
            self._filefinder = FileFinder(self)
        return self._filefinder.render(res)

    def close(self) -> None:
        self.fetcher.close()



# ===========================================================================
# Challenge detection — recognise captcha / bot-check / login walls. Nothing here solves or bypasses them: the grabber stops,
# says what it hit, and the caller can supply cookies from their own signed-in browser (WebBox.load_cookies / cookies_file)
# or handle it themselves through the `on_challenge` callback.
# ===========================================================================
_CHALLENGE_RULES: List[Tuple[str, "re.Pattern"]] = [
    ("captcha", re.compile(r"g-recaptcha|h-captcha|hcaptcha\.com|recaptcha/api|captcha-delivery|geetest|funcaptcha|arkoselabs|"
                           r"(?:solve|complete) the captcha|verify you are (?:a )?human|are you a robot|i'?m not a robot", re.I)),
    ("cloudflare", re.compile(r"cf-chl|challenge-platform|__cf_chl|just a moment\.\.\.|checking your browser before accessing|"
                              r"attention required! \| cloudflare|enable javascript and cookies to continue", re.I)),
    ("bot-check", re.compile(r"sign in to confirm you.re not a bot|unusual traffic from your|automated queries|access denied.{0,40}bot|"
                             r"press (?:&amp; |and )?hold|px-captcha|datadome|perimeterx|incapsula incident|action required - ", re.I)),
    ("login", re.compile(r"(?:please )?(?:log ?in|sign ?in) to (?:continue|download|view)|requires? (?:a )?(?:log ?in|account)|logged-in", re.I)),
]


def detect_challenge(status: int = 200, text: str = "", headers: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """-> 'captcha' | 'cloudflare' | 'bot-check' | 'login' | None, judged from the status, a few headers and the page text."""
    h = {k.lower(): str(v) for k, v in (headers or {}).items()}
    if "cf-mitigated" in h and "challenge" in h["cf-mitigated"].lower():
        return "cloudflare"
    if status in (403, 429, 503, 200, 202) and text:
        sample = text[:60000]
        for name, rx in _CHALLENGE_RULES:
            if rx.search(sample) and (name != "login" or len(sample) < 30000):
                if name == "login" and status == 200 and len(sample) > 8000:
                    continue                                       # a long normal page that merely mentions signing in
                return name
    return None


class ChallengeError(Exception):
    def __init__(self, kind: str, url: str):
        super().__init__(f"{kind} challenge at {url}")
        self.kind, self.url = kind, url


_CHALLENGE_HINT = {
    "captcha": "A captcha is required. This tool does not solve captchas. Open the page in your own browser, then export your cookies "
               "(Netscape cookies.txt) and pass cookies_file=... or call WebBox.load_cookies(path).",
    "cloudflare": "Cloudflare's browser check is blocking automated access. Use cookies exported from your browser after it passes the check, "
                  "or download the file in the browser.",
    "bot-check": "The site flagged this connection as a bot (common for datacenter IPs). Cookies from a signed-in browser (cookies_file=...) "
                 "or running from your own network usually help.",
    "login": "The file is behind a login. Provide cookies from a signed-in session (cookies_file=...).",
}


# ===========================================================================
# FileStore — where grabbed files live, with age/size-based auto-pruning and a "keep" (pin) flag that pruning never touches.
#   * only files this store wrote (and recorded in its index) are ever deleted — never anything else in the folder
#   * pruning order: expired (older than max_age_days) first, then least-recently-used; pinned files are skipped always
#   * if room can't be made without touching pinned files, StorageFull is raised and nothing more is deleted
# ===========================================================================
class StorageFull(Exception):
    pass


class FileStore:
    def __init__(self, root: str, quota_bytes: Optional[int] = 5_000_000_000, min_free_bytes: int = 0, max_age_days: Optional[float] = None):
        import sqlite3
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.quota_bytes, self.min_free_bytes, self.max_age_days = quota_bytes, int(min_free_bytes), max_age_days
        self._lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(self.root, ".webbox_index.sqlite"), check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, name TEXT, size INTEGER, sha256 TEXT, url TEXT,
                           added REAL, accessed REAL, pinned INTEGER DEFAULT 0, note TEXT DEFAULT '')""")
        self.db.commit()
        self.last_pruned: List[Dict[str, Any]] = []

    # -- bookkeeping ---------------------------------------------------------------------------
    def _inside(self, path: str) -> bool:
        p = os.path.abspath(path)
        return os.path.commonpath([p, self.root]) == self.root and p != self.root

    def _sync(self) -> None:                                           # forget records of files that no longer exist
        for (p,) in self.db.execute("SELECT path FROM files").fetchall():
            if not os.path.exists(p):
                self.db.execute("DELETE FROM files WHERE path=?", (p,))
        self.db.commit()

    def total(self) -> int:
        with self._lock:
            self._sync()
            return int(self.db.execute("SELECT COALESCE(SUM(size),0) FROM files").fetchone()[0])

    def free_disk(self) -> int:
        import shutil
        return shutil.disk_usage(self.root).free

    def find_by_sha(self, sha: str) -> Optional[str]:
        with self._lock:
            r = self.db.execute("SELECT path FROM files WHERE sha256=?", (sha,)).fetchone()
            return r[0] if r and os.path.exists(r[0]) else None

    def add(self, path: str, url: str = "", sha256: str = "", pinned: bool = False, note: str = "") -> None:
        if not self._inside(path):
            raise ValueError(f"{path} is outside the store")
        now = time.time()
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO files(path,name,size,sha256,url,added,accessed,pinned,note) VALUES(?,?,?,?,?,?,?,?,?)",
                            (os.path.abspath(path), os.path.basename(path), os.path.getsize(path), sha256, url, now, now, int(pinned), note))
            self.db.commit()

    def remove(self, path: str) -> bool:
        """Delete one file this store recorded (pinned or not) and forget it. Only files inside the store root, only recorded ones."""
        p = os.path.abspath(path)
        with self._lock:
            if not self.db.execute("SELECT 1 FROM files WHERE path=?", (p,)).fetchone() or not self._inside(p):
                return False
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            self.db.execute("DELETE FROM files WHERE path=?", (p,)); self.db.commit()
        return True

    def touch(self, path: str) -> None:
        with self._lock:
            self.db.execute("UPDATE files SET accessed=? WHERE path=?", (time.time(), os.path.abspath(path)))
            self.db.commit()

    # -- pinning (safe from pruning) ---------------------------------------------------------------
    def _match(self, ref: str) -> List[str]:
        """ref = full path, file name, or sha256 prefix (>= 6 chars)."""
        with self._lock:
            rows = self.db.execute("SELECT path,name,sha256 FROM files").fetchall()
        ref_abs = os.path.abspath(ref)
        return [p for p, n, s in rows if p == ref_abs or n == ref or (len(ref) >= 6 and s.startswith(ref.lower()))]

    def pin(self, ref: str, note: str = "") -> int:
        paths = self._match(ref)
        with self._lock:
            for p in paths:
                self.db.execute("UPDATE files SET pinned=1, note=CASE WHEN ?<>'' THEN ? ELSE note END WHERE path=?", (note, note, p))
            self.db.commit()
        return len(paths)

    def unpin(self, ref: str) -> int:
        paths = self._match(ref)
        with self._lock:
            for p in paths:
                self.db.execute("UPDATE files SET pinned=0 WHERE path=?", (p,))
            self.db.commit()
        return len(paths)

    def list(self, pinned: Optional[bool] = None) -> List[Dict[str, Any]]:
        with self._lock:
            self._sync()
            q = "SELECT path,name,size,sha256,url,added,accessed,pinned,note FROM files" + ("" if pinned is None else f" WHERE pinned={int(pinned)}") + " ORDER BY accessed DESC"
            cols = ("path", "name", "size", "sha256", "url", "added", "accessed", "pinned", "note")
            return [dict(zip(cols, r)) for r in self.db.execute(q).fetchall()]

    # -- pruning -----------------------------------------------------------------------------------------
    def _delete(self, row: Tuple) -> None:
        path = row[0]
        if self._inside(path):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        self.db.execute("DELETE FROM files WHERE path=?", (path,))

    def prune(self, max_age_days: Optional[float] = None, target_bytes: Optional[int] = None, protect: Sequence[str] = ()) -> List[Dict[str, Any]]:
        """Delete unpinned files: first those not used for `max_age_days`, then (if target_bytes is given) least-recently-used ones until
        the store is at or under target_bytes. -> the list of deleted records."""
        gone: List[Dict[str, Any]] = []
        keep = {os.path.abspath(p) for p in protect}
        with self._lock:
            self._sync()
            cols = ("path", "name", "size", "sha256", "url", "added", "accessed", "pinned", "note")
            if max_age_days is not None:
                cutoff = time.time() - float(max_age_days) * 86400
                for r in self.db.execute("SELECT * FROM files WHERE pinned=0 AND accessed<? ORDER BY accessed", (cutoff,)).fetchall():
                    if r[0] not in keep:
                        gone.append(dict(zip(cols, r), reason="expired")); self._delete(r)
            if target_bytes is not None:
                total = int(self.db.execute("SELECT COALESCE(SUM(size),0) FROM files").fetchone()[0])
                for r in self.db.execute("SELECT * FROM files WHERE pinned=0 ORDER BY accessed").fetchall():
                    if total <= target_bytes:
                        break
                    if r[0] in keep:
                        continue
                    total -= r[2]
                    gone.append(dict(zip(cols, r), reason="space")); self._delete(r)
            self.db.commit()
        self.last_pruned = gone
        return gone

    def make_room(self, need: int, protect: Sequence[str] = ()) -> List[Dict[str, Any]]:
        """Before writing `need` bytes: age-expire, then free space (quota and minimum free disk) by pruning oldest-unused unpinned files."""
        gone = self.prune(max_age_days=self.max_age_days, protect=protect) if self.max_age_days is not None else []
        with self._lock:
            want_total = (self.quota_bytes - need) if self.quota_bytes else None
            over_quota = self.quota_bytes is not None and self.total() + need > self.quota_bytes
            low_disk = self.min_free_bytes and self.free_disk() - need < self.min_free_bytes
            if over_quota or low_disk:
                target = self.total()
                if over_quota:
                    target = min(target, max(0, want_total))
                if low_disk:                                              # free as many bytes as the disk is short
                    target = min(target, max(0, self.total() - (need + self.min_free_bytes - self.free_disk())))
                gone += self.prune(target_bytes=target, protect=protect)
            if self.quota_bytes is not None and self.total() + need > self.quota_bytes:
                raise StorageFull(f"need {need/1e6:.1f} MB but only pinned/protected files remain ({self.total()/1e6:.1f} MB of {self.quota_bytes/1e6:.0f} MB quota)")
            if self.min_free_bytes and self.free_disk() - need < self.min_free_bytes:
                raise StorageFull("disk is short on space and only pinned/protected files could be pruned")
        return gone

    def report(self) -> Dict[str, Any]:
        rows = self.list()
        return {"root": self.root, "files": len(rows), "bytes": sum(r["size"] for r in rows), "quota_bytes": self.quota_bytes,
                "pinned": sum(1 for r in rows if r["pinned"]), "pinned_bytes": sum(r["size"] for r in rows if r["pinned"]),
                "free_disk": self.free_disk(), "max_age_days": self.max_age_days}


# ===========================================================================
# App-store / program-site resolvers. Each returns candidates: {url, source, name, package, version}.
# Only public, documented endpoints are used (F-Droid API, Aptoide API, APKPure's public download URL, GitHub releases, SourceForge).
# ===========================================================================
_PKG_RX = re.compile(r"^[A-Za-z][\w]*(\.[A-Za-z_][\w]*)+$")


def _json_get(fetcher: "WebFetcher", url: str, **kw) -> Any:
    r = fetcher.session.get(url, timeout=(8, 20), headers={"Accept": "application/json"}, **kw)
    r.raise_for_status()
    return r.json()


def resolve_fdroid(fetcher: "WebFetcher", q: str) -> List[Dict[str, Any]]:
    pkgs: List[str] = []
    if _PKG_RX.match(q):
        pkgs = [q]
    else:
        r = fetcher.session.get("https://search.f-droid.org/", params={"q": q, "lang": "en"}, timeout=(8, 20))
        pkgs = list(dict.fromkeys(re.findall(r"https://f-droid\.org/(?:en/)?packages/([\w.]+)/", r.text)))[:3]
    out = []
    for p in pkgs:
        try:
            j = _json_get(fetcher, f"https://f-droid.org/api/v1/packages/{p}")
            code = j.get("suggestedVersionCode") or (j.get("packages") or [{}])[0].get("versionCode")
            if code:
                ver = next((x.get("versionName") for x in j.get("packages", []) if x.get("versionCode") == code), "")
                out.append({"url": f"https://f-droid.org/repo/{p}_{code}.apk", "source": "fdroid", "name": p, "package": p, "version": ver})
        except Exception:
            continue
    return out


def resolve_aptoide(fetcher: "WebFetcher", q: str) -> List[Dict[str, Any]]:
    j = _json_get(fetcher, "https://ws75.aptoide.com/api/7/apps/search", params={"query": q, "limit": 5})
    out = []
    for a in ((j.get("datalist") or {}).get("list") or []):
        f = a.get("file") or {}
        if f.get("path"):
            out.append({"url": f["path"], "source": "aptoide", "name": a.get("name", ""), "package": a.get("package", ""), "version": f.get("vername", ""), "md5": f.get("md5sum", "")})
    return out


def resolve_apkpure(fetcher: "WebFetcher", q: str) -> List[Dict[str, Any]]:
    """APKPure needs the package id (taken from an apkpure.com URL, or given directly)."""
    pkg = ""
    if _PKG_RX.match(q):
        pkg = q
    else:
        m = re.search(r"apkpure\.\w+/(?:[\w-]+/)?([A-Za-z][\w]*(?:\.[\w]+)+)(?:[/?#]|$)", q)
        pkg = m.group(1) if m else ""
    return [{"url": f"https://d.apkpure.com/b/APK/{pkg}?version=latest", "source": "apkpure", "name": pkg, "package": pkg, "version": "latest"}] if pkg else []


_APP_QUERY_STOPWORDS = {"the", "a", "an", "and", "of", "for", "game", "games", "app", "android", "apk",
                         "mobile", "free", "edition", "version", "official", "download", "play"}


def _app_query_matches(query: str, name: str, package: str) -> bool:
    """Guard against get_app() accepting whatever a loose-text search API happened to rank first, even when
    it has nothing to do with what was asked for (seen in practice: searching "Nexomon Extinction" or
    "PokeOne" returning an unrelated app as the top aptoide hit). A package-id query must match the
    candidate's package id exactly (case-insensitive); a free-text query needs real token overlap with the
    candidate's name/package, not just "downloaded fine and parses as an APK"."""
    if _PKG_RX.match(query):
        return query.strip().lower() == (package or "").strip().lower()
    q_tokens = {t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) >= 3 and t not in _APP_QUERY_STOPWORDS}
    if not q_tokens:
        return True   # nothing meaningful to check against; don't block on an uninformative query
    hay_tokens = set(re.findall(r"[a-z0-9]+", f"{name} {package}".lower()))
    hits = sum(1 for t in q_tokens if t in hay_tokens)
    n = len(q_tokens)
    # "at least half" is too weak for short queries: a 2-word query like "Nexomon Extinction" matching on
    # just "extinction" (real false positive hit live: aptoide's "Tap To Extinction") is one generic word in
    # common, not a match. Short queries need (almost) everything; longer ones can tolerate one miss.
    need = n if n <= 2 else max(2, n - 1)
    return hits >= need


def resolve_github(fetcher: "WebFetcher", url: str, exts: Sequence[str] = ()) -> List[Dict[str, Any]]:
    m = re.match(r"https?://github\.com/([\w.-]+)/([\w.-]+)", url)
    if not m:
        return []
    j = _json_get(fetcher, f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}/releases/latest")
    want = set(exts) or {"apk", "exe", "msi", "zip", "dmg", "deb", "rpm", "appimage", "pkg", "7z", "gz", "xz"}
    return [{"url": a["browser_download_url"], "source": "github", "name": a["name"], "package": f"{m.group(1)}/{m.group(2)}", "version": j.get("tag_name", "")}
            for a in j.get("assets", []) if a["name"].rsplit(".", 1)[-1].lower() in want]


def resolve_sourceforge(fetcher: "WebFetcher", url: str) -> List[Dict[str, Any]]:
    m = re.match(r"https?://sourceforge\.net/projects/([\w.-]+)", url)
    return [{"url": f"https://sourceforge.net/projects/{m.group(1)}/files/latest/download", "source": "sourceforge", "name": m.group(1), "package": m.group(1), "version": "latest"}] if m else []


_PROGRAM_EXTS = ("exe", "msi", "zip", "7z", "dmg", "pkg", "deb", "rpm", "appimage", "apk", "xapk", "apks", "gz", "xz", "iso")


def check_apk(data: bytes) -> Optional[Dict[str, Any]]:
    """Structural check that bytes are an Android package: an APK (zip with AndroidManifest.xml + dex) or an XAPK/APKS bundle."""
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
    except Exception:
        return None
    if "AndroidManifest.xml" in names:
        return {"type": "apk", "dex_files": sum(1 for n in names if n.endswith(".dex")), "signed": any(n.startswith("META-INF/") and n.rsplit(".", 1)[-1].upper() in ("RSA", "DSA", "EC", "SF") for n in names),
                "entries": len(names)}
    apks = [n for n in names if n.endswith(".apk")]
    if apks and ("manifest.json" in names or "info.json" in names or any(n.startswith("splits/") or n == "base.apk" for n in names)):
        return {"type": "bundle", "apks": len(apks), "entries": len(names)}
    return None


# ===========================================================================
# FileGrabber — point it at any URL, get the file(s)
#   direct file link  -> downloaded, sniffed by its bytes, saved under a safe name
#   web page          -> every file the page links to / embeds (filtered by kind or extension); "download" interstitial pages are followed
#   video/audio site  -> yt-dlp (YouTube, Vimeo, ...) when installed
#   app / program     -> get_app() (F-Droid, Aptoide, APKPure) and get_program() (GitHub, SourceForge, Softpedia-style pages)
# Public hosts only (every redirect hop resolved and checked), size-capped, nothing downloaded is ever run.
# ===========================================================================
_YTDLP_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "dailymotion.com", "twitch.tv", "soundcloud.com", "bandcamp.com",
                "tiktok.com", "twitter.com", "x.com", "facebook.com", "instagram.com", "reddit.com", "rumble.com")


def _is_ytdlp_url(url: str) -> bool:
    h = (urlparse(url).hostname or "").lower()
    return any(h == d or h.endswith("." + d) for d in _YTDLP_HOSTS)


class FileGrabber:
    def __init__(self, box: "WebBox", store: FileStore, cookies_file: Optional[str] = None, cookies_from_browser: Optional[str] = None,
                 on_challenge=None):
        self.box, self.store = box, store
        self.cookies_file, self.cookies_from_browser = cookies_file, cookies_from_browser
        self.last_ytdlp_attempts: List[str] = []
        self.on_challenge = on_challenge                  # optional callback(kind, url) -> True to retry once (e.g. after the user refreshed cookies)
        if cookies_file:
            box.load_cookies(cookies_file)

    # -- one URL that should be a file ---------------------------------------------------
    def _download(self, url: str, max_bytes: int, timeout: float, retries: int = 3) -> Dict[str, Any]:
        f = self.box.fetcher
        challenged = False
        for attempt in range(retries + 1):
            try:
                got = f.fetch_file(url, max_bytes=max_bytes, timeout=timeout)
                if got["ctype"].startswith("text/html") or got["data"][:15].lower().startswith((b"<!doctype", b"<html")):
                    kind = detect_challenge(200, got["data"][:60000].decode("utf-8", "replace"))
                    if kind:
                        raise ChallengeError(kind, got["url"])
                return got
            except ChallengeError as e:
                if not challenged and self.on_challenge and self.on_challenge(e.kind, e.url):
                    challenged = True; continue
                raise
            except Exception as e:
                resp = getattr(e, "response", None)
                if resp is not None:
                    try:
                        kind = detect_challenge(resp.status_code, resp.text[:60000], resp.headers)
                    except Exception:
                        kind = None
                    if kind:
                        if not challenged and self.on_challenge and self.on_challenge(kind, url):
                            challenged = True; continue
                        raise ChallengeError(kind, url)
                    if resp.status_code in (429, 503) and attempt < retries:
                        ra = resp.headers.get("Retry-After", "")
                        time.sleep(min(30.0, float(ra) if ra.isdigit() else 3.0 * 2 ** attempt))   # polite backoff, then try again
                        continue
                raise

    def _save(self, got: Dict[str, Any], origin: str, page: str = "", pin: bool = False) -> Dict[str, Any]:
        data = got["data"]
        sk, se = sniff_file(data)
        apk = check_apk(data) if (se in ("zip", "") or got["url"].lower().split("?")[0].endswith((".apk", ".xapk", ".apks"))) else None
        if apk:
            sk, se = "android-app", ("apk" if apk["type"] == "apk" else "xapk")
        name = safe_filename(got["filename"] or os.path.basename(urlparse(got["url"]).path) or "download", fallback_ext=se or _url_ext(got["url"]))
        cur = os.path.splitext(name)[1].lower().lstrip(".")
        if se and sk not in ("text", "binary", "html", "data") and cur != se and not (se == "jpg" and cur == "jpeg") and not (apk and cur in ("apk", "xapk", "apks")):
            name = safe_filename(os.path.splitext(name)[0] + "." + se)
        sha = hashlib.sha256(data).hexdigest()
        path = self.store.find_by_sha(sha)
        pruned: List[Dict[str, Any]] = []
        if path is None:
            pruned = self.store.make_room(len(data))
            path = os.path.join(self.store.root, sha[:10] + "_" + name)
            with open(path, "wb") as fh:
                fh.write(data)
            self.store.add(path, url=got["url"], sha256=sha, pinned=pin)
        else:
            self.store.touch(path)
            if pin:
                self.store.pin(path)
        rec = {"path": path, "filename": name, "size": len(data), "kind": sk, "ext": se, "mime": mimetypes.guess_type(name)[0] or got["ctype"],
               "url": got["url"], "origin": origin, "page_url": page, "sha256": sha, "pruned": [p["name"] for p in pruned],
               "check_url": f"https://www.virustotal.com/gui/file/{sha}"}
        if apk:
            rec["apk"] = apk
        if sk == "executable":
            rec["warning"] = "executable: saved but never scanned or run"
        return rec

    # -- video / audio platforms -----------------------------------------------------------
    def _ytdlp(self, url: str, audio_only: bool, max_bytes: int, timeout: float, pin: bool = False) -> Dict[str, Any]:
        try:
            import yt_dlp
        except ImportError:
            raise RuntimeError("yt-dlp is not installed (pip install yt-dlp)")
        import shutil
        merge = bool(shutil.which("ffmpeg"))
        mb = int(max_bytes)
        chains = ["bestaudio[ext=m4a]/bestaudio/best"] if audio_only else [
            f"bv*[ext=mp4][filesize<{mb}]+ba[ext=m4a]/b[ext=mp4][filesize<{mb}]/bv*[filesize<{mb}]+ba/b[filesize<{mb}]" if merge else f"b[ext=mp4][filesize<{mb}]/b[filesize<{mb}]",
            "bv*+ba/b" if merge else "b", "worst" if not merge else "bv*[height<=480]+ba/w"]
        base = {"outtmpl": os.path.join(self.store.root, "%(id)s.%(ext)s"), "quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
                "max_filesize": mb, "socket_timeout": 20, "retries": 2}
        if merge and not audio_only:
            base["merge_output_format"] = "mp4"
        node = shutil.which("node") or shutil.which("deno") or shutil.which("bun")
        if node:                                                         # recent YouTube formats need a JS runtime to be unlocked
            base["js_runtimes"] = {os.path.basename(node): {"path": node}}
            base["remote_components"] = ["ejs:github"]
        if self.cookies_file:
            base["cookiefile"] = self.cookies_file
        if self.cookies_from_browser:
            base["cookiesfrombrowser"] = (self.cookies_from_browser,)
        last: Optional[Exception] = None
        info, path = None, ""
        clients: List[Optional[List[str]]] = [None] if audio_only else [None, ["tv"], ["web_safari"], ["ios"], ["mweb"]]
        attempts = [(fmt, cl) for cl in clients for fmt in chains]          # per player client, try each format chain
        self.last_ytdlp_attempts = []
        for fmt, cl in attempts:                                             # the format list differs per video/client; move on when "not available"
            try:
                opts = {**base, "format": fmt}
                if cl:
                    opts["extractor_args"] = {"youtube": {"player_client": cl}}
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    path = (info.get("requested_downloads") or [{}])[0].get("filepath") or ydl.prepare_filename(info)
                break
            except Exception as e:
                last = e
                msg = str(e)
                self.last_ytdlp_attempts.append(f"client={cl} fmt={fmt[:40]}: {msg[:90]}")
                kind = detect_challenge(403, msg)
                if kind or "not a bot" in msg or "Sign in" in msg:
                    if self.on_challenge and self.on_challenge(kind or "bot-check", url):
                        continue
                    raise ChallengeError(kind or "bot-check", url)
                if "Requested format is not available" not in msg:
                    raise
        if not info or not path or not os.path.exists(path):
            raise last or RuntimeError("yt-dlp wrote no file (over the size limit?)")
        with open(path, "rb") as fh:
            blob = fh.read()
        sha = hashlib.sha256(blob).hexdigest()
        sk, se = sniff_file(blob[:65536])
        self.store.add(path, url=url, sha256=sha, pinned=pin)
        pruned = self.store.prune(target_bytes=self.store.quota_bytes, protect=[path]) if self.store.quota_bytes else []   # yt-dlp wrote it directly; trim others after
        return {"path": path, "filename": os.path.basename(path), "size": len(blob), "kind": sk, "ext": se, "mime": mimetypes.guess_type(path)[0] or "",
                "url": url, "origin": "yt-dlp", "page_url": url, "title": info.get("title", ""), "duration": info.get("duration"),
                "uploader": info.get("uploader", ""), "sha256": sha, "pruned": [p["name"] for p in pruned]}

    # -- public --------------------------------------------------------------------------------
    def grab(self, url: str, *, kinds: Sequence[str] = (), exts: Sequence[str] = (), limit: int = 10, audio_only: bool = False,
             max_bytes: int = 100_000_000, timeout: float = 120.0, follow_page: bool = True, use_ytdlp: bool = True, pin: bool = False,
             follow_download_pages: int = 3, shard_threshold: int = 64_000_000, shard_bytes: int = 64_000_000, max_total_bytes: int = 20_000_000_000,
             max_shards: Optional[int] = None, tar: Any = False, keep_files: bool = False, compress: Optional[str] = None) -> Dict[str, Any]:
        """Fetch whatever `url` points at. -> {"url", "files": [rec...], "errors": [...], "challenge": kind|None, "mode": ...}
        kinds / exts restrict what is taken from a *page* (a direct file is always taken). pin=True keeps the result safe from pruning."""
        kinds, exts = _as_list(kinds) or (), _as_list(exts) or ()
        t0 = time.time()
        res: Dict[str, Any] = {"url": url, "files": [], "errors": [], "mode": "", "challenge": None}
        exts = [e.lower().lstrip(".") for e in exts]

        def fail(e: Exception, what: str = "") -> None:
            if isinstance(e, ChallengeError):
                res["challenge"] = e.kind
                res["errors"].append(f"{what or e.url}: {e.kind} challenge. {_CHALLENGE_HINT.get(e.kind, '')}")
            else:
                res["errors"].append(f"{what or url}: {type(e).__name__}: {str(e)[:200]}")

        if use_ytdlp and _is_ytdlp_url(url):
            res["mode"] = "ytdlp"
            try:
                res["files"].append(self._ytdlp(url, audio_only, max_bytes, timeout, pin))
            except Exception as e:
                fail(e, "yt-dlp")
            res["seconds"] = round(time.time() - t0, 2)
            return res
        try:                                   # a file too big to pull in one go is fetched as Range shards and reassembled
            info = _probe_range(self.box.fetcher, url) if shard_threshold else None
        except Exception:
            info = None                        # blocked / challenged / odd server: the normal path below reports it properly
        if info and info["ok"] and info["total"] > shard_threshold and not info["ctype"].startswith("text/html"):
            res["mode"] = "sharded"
            try:
                sd = self.sharded_download(url, shard_bytes=shard_bytes, max_shards_per_call=max_shards, timeout=timeout if timeout > 600 else 3600.0,
                                           pin=pin, max_total_bytes=max_total_bytes)
                res["shards"] = {k: sd[k] for k in ("complete", "shards_done", "shards_total", "total")}
                if sd["complete"]:
                    res["files"].append(self._rec_for_path(sd["path"], url, "sharded", sd["sha256"], pin))
                else:
                    res["incomplete"] = True
                    res["errors"].append(f"{sd['shards_done']}/{sd['shards_total']} shards fetched - call again with the same arguments to continue")
            except Exception as e:
                fail(e)
            res["seconds"] = round(time.time() - t0, 2)
            return res
        try:
            got = self._download(url, max_bytes, timeout)
        except Exception as e:
            fail(e)
            res["seconds"] = round(time.time() - t0, 2)
            return res
        sk, se = sniff_file(got["data"])
        if sk != "html" or not follow_page:
            res["mode"] = "file"
            res["files"].append(self._save(got, "direct", pin=pin))
        else:                                                         # a web page: take the files it links to or embeds
            res["mode"] = "page"
            self._from_page(got, res, kinds, exts, limit, max_bytes, timeout, t0, pin, follow_download_pages)
        res["seconds"] = round(time.time() - t0, 2)
        if tar:
            self.bundle(res, safe_filename(urlparse(url).hostname or "grab") + "_" + hashlib.sha1(url.encode()).hexdigest()[:6], tar, keep_files, compress, None, pin)
        return res

    def _page_candidates(self, got: Dict[str, Any], kinds: Sequence[str], exts: Sequence[str]) -> Tuple[List[Dict[str, Any]], str]:
        html = got["data"].decode("utf-8", errors="replace")
        want_kinds = list(kinds)
        cands = harvest_file_links(got["url"], html, exts, want_kinds, max_items=80) if (exts or want_kinds) else []
        for m in _page_media(got["url"], html, max_items=60):
            if _MEDIA_JUNK.search(m["url"]) or _url_ext(m["url"]) == "svg":
                continue                                          # logos, icons, sprites, tracking pixels
            if (not want_kinds or m["kind"] in want_kinds) and not exts or (exts and _url_ext(m["url"]) in exts):
                cands.append({"url": m["url"], "text": m.get("alt", ""), "via": "page-media"})
        if not (exts or want_kinds):                              # no filter: every embedded media file + every linked file
            cands += harvest_file_links(got["url"], html, [], list(_FILE_EXTS), max_items=60)
        return cands, html

    def _from_page(self, got, res, kinds, exts, limit, max_bytes, timeout, t0, pin, hops) -> None:
        cands, html = self._page_candidates(got, kinds, exts)
        seen: Set[str] = {got["url"]}
        pages_followed = 0
        queue = list(cands)
        # "Download" buttons on software sites usually lead to an interstitial page that holds the real link: follow a few
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            host = urlparse(got["url"]).hostname or ""
            dl_pages = []
            for a in soup.find_all("a", href=True):
                label = (a.get_text(" ", strip=True) + " " + a["href"]).lower()
                if re.search(r"download|get[-_ ]?(?:apk|app)|/dl/|/d/", label) and not a["href"].startswith(("#", "javascript:", "mailto:")):
                    full = urljoin(got["url"], a["href"])
                    if full not in seen and _url_ext(full) not in _EXT_KIND:
                        dl_pages.append(full)
            for full in dict.fromkeys(dl_pages):
                if pages_followed >= hops:
                    break
                pages_followed += 1
                seen.add(full)
                try:
                    g2 = self._download(full, max_bytes, max(5.0, timeout - (time.time() - t0)))
                    if sniff_file(g2["data"])[0] == "html":
                        c2, _ = self._page_candidates(g2, kinds, exts or (_PROGRAM_EXTS if not kinds else ()))
                        queue += [dict(c, via="followed") for c in c2]
                    else:
                        res["files"].append(self._save(g2, "followed", page=got["url"], pin=pin))
                except Exception as e:
                    if isinstance(e, ChallengeError):
                        res["challenge"] = e.kind
                    res["errors"].append(f"{full[:90]}: {type(e).__name__}: {str(e)[:120]}")
        except Exception:
            pass
        for c in queue:
            if len(res["files"]) >= limit or time.time() - t0 > timeout:
                break
            if c["url"] in seen:
                continue
            seen.add(c["url"])
            try:
                g = self._download(c["url"], max_bytes, max(5.0, timeout - (time.time() - t0)))
                if sniff_file(g["data"])[0] == "html":
                    continue                                      # a link to another page, not a file
                res["files"].append(self._save(g, c.get("via", "page"), page=got["url"], pin=pin))
            except Exception as e:
                if isinstance(e, ChallengeError):
                    res["challenge"] = e.kind
                res["errors"].append(f"{c['url'][:90]}: {type(e).__name__}: {str(e)[:120]}")

    # -- apps and programs -------------------------------------------------------------------------
    def get_app(self, query: str, sources: Sequence[str] = ("fdroid", "aptoide", "apkpure"), pin: bool = False, max_bytes: int = 400_000_000,
                timeout: float = 180.0) -> Dict[str, Any]:
        """Android app by name or package id (com.example.app) or an apkpure/f-droid page URL. Tries each source in order, stops at the first
        candidate that both downloads as a structurally valid APK AND whose name/package actually resembles the query (a free-text search API
        ranking an unrelated app first is a real failure mode, not a hypothetical one -- a candidate that fails this check is skipped, not
        accepted). -> {"files": [...], "tried": [...], "errors": [...]}"""
        sources = _as_list(sources) or ()
        f = self.box.fetcher
        res: Dict[str, Any] = {"query": query, "files": [], "tried": [], "errors": [], "challenge": None}
        res_fn = {"fdroid": resolve_fdroid, "aptoide": resolve_aptoide, "apkpure": resolve_apkpure}
        pkg_from_url = re.search(r"apkpure\.\w+/(?:[\w-]+/)?([A-Za-z][\w]*(?:\.[\w]+)+)", query)
        for s in sources:
            try:
                cands = res_fn[s](f, query)
            except Exception as e:
                res["errors"].append(f"{s}: lookup failed: {type(e).__name__}: {str(e)[:120]}"); continue
            for c in cands[:2]:
                if not _app_query_matches(query, c.get("name", ""), c.get("package", "")):
                    res["errors"].append(
                        f"{s}: skipped {c.get('name') or c.get('package')!r} -- doesn't look like a match for {query!r}")
                    continue
                res["tried"].append({"source": s, "url": c["url"], "name": c.get("name"), "package": c.get("package"), "version": c.get("version")})
                try:
                    got = self._download(c["url"], max_bytes, timeout)
                    rec = self._save(got, s, pin=pin)
                    if rec["kind"] != "android-app":
                        res["errors"].append(f"{s}: not an Android package (bytes are {rec['kind']}/{rec['ext']})")
                        continue
                    rec.update({"package": c.get("package"), "version": c.get("version"), "source": s})
                    res["files"].append(rec)
                    return res
                except Exception as e:
                    if isinstance(e, ChallengeError):
                        res["challenge"] = e.kind
                    res["errors"].append(f"{s}: {c['url'][:70]}: {type(e).__name__}: {str(e)[:140]}")
        return res

    def get_program(self, url: str, exts: Sequence[str] = _PROGRAM_EXTS, pin: bool = False, max_bytes: int = 500_000_000, timeout: float = 180.0) -> Dict[str, Any]:
        """A PC program from a project page: GitHub releases and SourceForge are resolved through their public endpoints; any other site
        (Softpedia, FileHorse, MajorGeeks, vendor pages...) is read as a page, its download interstitials followed, and the first matching file taken."""
        exts = _as_list(exts) or _PROGRAM_EXTS
        f = self.box.fetcher
        res: Dict[str, Any] = {"url": url, "files": [], "errors": [], "challenge": None, "mode": "program"}
        cands: List[Dict[str, Any]] = []
        try:
            cands = resolve_github(f, url, exts) or resolve_sourceforge(f, url)
        except Exception as e:
            res["errors"].append(f"resolver: {type(e).__name__}: {str(e)[:120]}")
        for c in cands[:3]:
            try:
                res["files"].append(self._save(self._download(c["url"], max_bytes, timeout), c["source"], pin=pin))
                return res
            except Exception as e:
                res["errors"].append(f"{c['url'][:80]}: {type(e).__name__}: {str(e)[:120]}")
        if not res["files"]:
            r2 = self.grab(url, exts=exts, limit=1, max_bytes=max_bytes, timeout=timeout, pin=pin, use_ytdlp=False)
            res["files"], res["challenge"] = r2["files"], r2["challenge"]
            res["errors"] += r2["errors"]
            res["mode"] = "program/" + (r2["mode"] or "none")
        return res


def _wb_load_cookies(self, path: str) -> int:
    """Load a Netscape-format cookies.txt (export it from your own browser) into the fetcher's session. -> number of cookies."""
    import http.cookiejar
    jar = http.cookiejar.MozillaCookieJar(path)
    jar.load(ignore_discard=True, ignore_expires=True)
    for c in jar:
        self.fetcher.session.cookies.set_cookie(c)
    return len(jar)


def _wb_configure_storage(self, root: Optional[str] = None, quota_bytes: Optional[int] = 5_000_000_000, min_free_bytes: int = 0,
                          max_age_days: Optional[float] = None, cookies_file: Optional[str] = None, cookies_from_browser: Optional[str] = None,
                          on_challenge=None) -> FileStore:
    self.store = FileStore(root or os.path.join(tempfile.gettempdir(), "webbox_grabs"), quota_bytes, min_free_bytes, max_age_days)
    self._grabber = FileGrabber(self, self.store, cookies_file, cookies_from_browser, on_challenge)
    return self.store


def _wb_grabber(self) -> FileGrabber:
    if getattr(self, "_grabber", None) is None:
        self.configure_storage()
    return self._grabber


WebBox.analyze_page = lambda self, url, **kw: self.fetcher.analyze_page(url, **kw)
WebBox.render_page_analysis = staticmethod(render_page_analysis)
WebBox.load_cookies = _wb_load_cookies
WebBox.configure_storage = _wb_configure_storage
WebBox.grab = lambda self, url, **kw: _wb_grabber(self).grab(url, **kw)
WebBox.get_app = lambda self, query, **kw: _wb_grabber(self).get_app(query, **kw)
WebBox.get_program = lambda self, url, **kw: _wb_grabber(self).get_program(url, **kw)
WebBox.pin = lambda self, ref, note="": (_wb_grabber(self), self.store.pin(ref, note))[1]        # keep safe from pruning
WebBox.unpin = lambda self, ref: (_wb_grabber(self), self.store.unpin(ref))[1]
WebBox.prune = lambda self, **kw: (_wb_grabber(self), self.store.prune(**kw))[1]
WebBox.storage_report = lambda self: (_wb_grabber(self), self.store.report())[1]


# ===========================================================================
# HuggingFace — model / dataset / space repos: list files (public API), filter, stream big files to disk with resume and SHA-256
# verification against the Hub's LFS hash. A token (hf_token= or $HF_TOKEN) is needed only for gated/private repos and is sent
# to huggingface.co only — never to the CDN hosts the Hub redirects to.
# ===========================================================================
import fnmatch

_HF_HOSTS = ("huggingface.co", "hf.co")


def parse_hf_url(s: str) -> Optional[Dict[str, str]]:
    """'org/name', 'datasets/org/name', or any huggingface.co URL (repo page, /blob/, /resolve/, /tree/) -> {type, repo, rev, path}."""
    s = s.strip()
    m = re.match(r"https?://(?:www\.)?(?:huggingface|hf)\.co/(.+?)/?(?:[?#].*)?$", s)
    body = m.group(1) if m else s
    typ = "model"
    for pre, ty in (("datasets/", "dataset"), ("spaces/", "space"), ("models/", "model")):
        if body.startswith(pre):
            typ, body = ty, body[len(pre):]
            break
    parts = body.split("/")
    if len(parts) < 2 or not all(re.match(r"^[\w.-]+$", p) for p in parts[:2]):
        return None
    repo, rev, path = "/".join(parts[:2]), "main", ""
    if len(parts) >= 4 and parts[2] in ("blob", "resolve", "tree", "raw"):
        rev, path = unquote(parts[3]), "/".join(unquote(p) for p in parts[4:])
    return {"type": typ, "repo": repo, "rev": rev, "path": path}


class HFRepo:
    """One Hub repo. Uses the fetcher's session, so cookies/proxy settings apply."""

    def __init__(self, fetcher: "WebFetcher", repo: str, repo_type: str = "model", revision: str = "main", token: Optional[str] = None):
        self.f, self.repo, self.type, self.rev = fetcher, repo, repo_type, revision
        self.token = token or os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")

    def _auth(self, url: str) -> Dict[str, str]:
        h = (urlparse(url).hostname or "").lower()
        return {"Authorization": f"Bearer {self.token}"} if self.token and h in _HF_HOSTS else {}

    def api(self, path: str, **params) -> Any:
        r = self.f.session.get("https://huggingface.co/api" + path, params=params, headers={**self._auth("https://huggingface.co"), "Accept": "application/json"}, timeout=(8, 30))
        if r.status_code in (401, 403):
            raise PermissionError(f"{self.repo}: HTTP {r.status_code} - the repo is private or gated, or does not exist (the Hub answers {r.status_code} for all three without a token). "
                                  f"For gated repos accept the terms on huggingface.co and pass hf_token=... (or set HF_TOKEN)")
        if r.status_code == 404:
            raise FileNotFoundError(f"{self.type} repo {self.repo!r} (revision {self.rev}) not found")
        r.raise_for_status()
        return r.json()

    def files(self) -> List[Dict[str, Any]]:
        """-> [{path, size, sha256 (LFS files only), url}] for every file at the revision."""
        plural = {"model": "models", "dataset": "datasets", "space": "spaces"}[self.type]
        out: List[Dict[str, Any]] = []
        j = self.api(f"/{plural}/{self.repo}/tree/{quote(self.rev, safe='')}", recursive="true", expand="false")
        for it in j:
            if it.get("type") != "file":
                continue
            out.append({"path": it["path"], "size": int(it.get("size") or 0), "sha256": (it.get("lfs") or {}).get("oid", ""), "url": self.url_for(it["path"])})
        return out

    def url_for(self, path: str) -> str:
        pre = {"model": "", "dataset": "datasets/", "space": "spaces/"}[self.type]
        return f"https://huggingface.co/{pre}{self.repo}/resolve/{quote(self.rev, safe='')}/{quote(path)}"


def _stream_to_disk(fetcher: "WebFetcher", url: str, dest: str, *, max_bytes: int, timeout: float, auth: Optional[Dict[str, str]] = None,
                    expect_sha256: str = "", expect_size: int = 0, progress=None) -> Dict[str, Any]:
    """Download straight to `dest` (never held in memory) with resume (`.part` + Range), a hard size limit, a total timeout, redirect hops
    checked for public hosts, auth sent only to the first host, and an optional SHA-256 check. -> {path, size, sha256}"""
    part = dest + ".part"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    deadline = time.time() + timeout
    have = os.path.getsize(part) if os.path.exists(part) else 0
    first_host = (urlparse(url).hostname or "").lower()
    cur = url
    for _ in range(10):
        u = urlparse(cur)
        if u.scheme not in ("http", "https") or not host_is_public(u.hostname or "", resolve=True):
            raise PermissionError(f"blocked url: {cur}")
        hdr = {"Accept": "*/*", "Accept-Encoding": "identity"}
        if (u.hostname or "").lower() == first_host and auth:
            hdr.update(auth)
        if have:
            hdr["Range"] = f"bytes={have}-"
        r = fetcher.session.get(cur, timeout=(8, 30), allow_redirects=False, stream=True, headers=hdr)
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            cur = urljoin(cur, r.headers.get("Location", "")); r.close(); continue
        if r.status_code == 416 and have:                                        # partial file is already complete (or stale): start over once
            r.close(); os.remove(part); have = 0; continue
        r.raise_for_status()
        resumed = r.status_code == 206 and have
        total = (int(r.headers["Content-Length"]) + (have if resumed else 0)) if str(r.headers.get("Content-Length", "")).isdigit() else expect_size
        if total and total > max_bytes:
            r.close(); raise ValueError(f"file is {total/1e6:.1f} MB, over the {max_bytes/1e6:.0f} MB limit")
        h = hashlib.sha256()
        if resumed:
            with open(part, "rb") as fh:
                for blk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(blk)
        else:
            have = 0
        size = have
        with open(part, "ab" if resumed else "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk); h.update(chunk); size += len(chunk)
                if size > max_bytes:
                    r.close(); raise ValueError(f"file is larger than the {max_bytes/1e6:.0f} MB limit")
                if time.time() > deadline:
                    r.close(); raise TimeoutError(f"download passed {timeout:.0f}s (partial kept at {part}; call again to resume)")
                if progress:
                    progress(size, total)
        r.close()
        if total and size != total:
            raise IOError(f"incomplete download: {size} of {total} bytes (partial kept; call again to resume)")
        digest = h.hexdigest()
        if expect_sha256 and digest != expect_sha256.lower():
            os.remove(part)
            raise IOError(f"SHA-256 mismatch for {os.path.basename(dest)}: got {digest[:12]}..., the Hub says {expect_sha256[:12]}...")
        os.replace(part, dest)
        return {"path": dest, "size": size, "sha256": digest}
    raise ValueError("too many redirects")


def _grabber_get_hf(self, repo: str, repo_type: str = "", files: Optional[Sequence[str]] = None, revision: str = "", token: Optional[str] = None,
                    max_file_bytes: int = 20_000_000_000, max_total_bytes: int = 5_000_000_000, pin: bool = False, list_only: bool = False,
                    timeout: float = 3600.0, shard_threshold: int = 500_000_000, shard_bytes: int = 256_000_000, max_shards: Optional[int] = None,
                    tar: Any = "auto", keep_files: bool = False, compress: Optional[str] = None, tar_split_bytes: Optional[int] = None) -> Dict[str, Any]:
    """Files from a HuggingFace model / dataset / space repo.
    repo: 'org/name' or any huggingface.co URL (a /blob/ or /resolve/ file URL fetches just that file).
    files: exact paths or glob patterns ('*.json', 'onnx/*', '*.safetensors'); None = every file (refused if over max_total_bytes - pick files then).
    Files bigger than shard_threshold are pulled as resumable Range shards (shard_bytes each) and reassembled + SHA-256 verified; if
    max_shards is hit (or the time runs out) the result has 'incomplete' - call again with the same arguments to continue where it stopped.
    tar='auto' bundles the result into one .tar when it holds more than one file (True: always, False: never); the individual files are
    then removed unless keep_files=True. compress='gz'|'xz'; tar_split_bytes cuts the tar into verified parts.
    -> {repo, type, revision, files:[{path, size, sha256, verified}], listing:[...], errors:[...], incomplete:[...], tar:{...}}"""
    files = _as_list(files)
    t0 = time.time()
    p = parse_hf_url(repo) or {"type": "model", "repo": repo, "rev": "main", "path": ""}
    typ, rev = repo_type or p["type"], revision or p["rev"]
    if p["path"] and not files:
        files = [p["path"]]
    res: Dict[str, Any] = {"repo": p["repo"], "type": typ, "revision": rev, "files": [], "listing": [], "errors": [], "skipped": []}
    hf = HFRepo(self.box.fetcher, p["repo"], typ, rev, token)
    try:
        listing = hf.files()
    except Exception as e:
        res["errors"].append(f"{type(e).__name__}: {str(e)[:250]}")
        return res
    res["listing"] = [{k: v for k, v in x.items() if k != "url"} for x in listing]
    pats = list(files) if files else ["*"]
    chosen = [x for x in listing if any(x["path"] == q or fnmatch.fnmatch(x["path"], q) for q in pats)]
    if not chosen:
        res["errors"].append(f"no file in the repo matches {pats}")
        return res
    total = sum(x["size"] for x in chosen)
    res["selected_bytes"] = total
    if list_only:
        return res
    if total > max_total_bytes:
        res["errors"].append(f"selection is {total/1e9:.2f} GB, over max_total_bytes ({max_total_bytes/1e9:.1f} GB): choose files=[...] or raise the limit (see 'listing')")
        return res
    safe_repo = p["repo"].replace("/", "__")
    base = os.path.join(self.store.root, "hf", typ, safe_repo, re.sub(r"[^\w.-]", "_", rev))
    for x in chosen:
        if time.time() - t0 > timeout:
            res["skipped"].append(x["path"]); continue
        dest = os.path.abspath(os.path.join(base, *x["path"].split("/")))
        if not self.store._inside(dest):
            res["errors"].append(f"{x['path']}: unsafe path"); continue
        try:
            if os.path.exists(dest) and (not x["size"] or os.path.getsize(dest) == x["size"]):
                got = {"path": dest, "size": os.path.getsize(dest), "sha256": ""}          # already downloaded: reuse
                self.store.touch(dest)
            elif x["size"] > shard_threshold:
                left = None if max_shards is None else max(0, max_shards - res.get("shards_fetched", 0))
                if left == 0:
                    res.setdefault("incomplete", []).append({"path": x["path"], "reason": "max_shards reached for this call"}); continue
                sd = self.sharded_download(x["url"], name=os.path.basename(x["path"]), out_path=dest, shard_bytes=shard_bytes, max_shards_per_call=left,
                                           expect_sha256=x["sha256"], auth=hf._auth(x["url"]), timeout=max(60.0, timeout - (time.time() - t0)), pin=pin,
                                           max_total_bytes=max_file_bytes)
                res["shards_fetched"] = res.get("shards_fetched", 0) + sd.get("fetched", 0)
                if not sd["complete"]:
                    res.setdefault("incomplete", []).append({"path": x["path"], "shards_done": sd["shards_done"], "shards_total": sd["shards_total"],
                                                             "reason": "call again with the same arguments to continue"})
                    continue
                got = {"path": dest, "size": x["size"], "sha256": sd["sha256"]}
            else:
                self.store.make_room(x["size"])
                got = _stream_to_disk(self.box.fetcher, x["url"], dest, max_bytes=max_file_bytes, timeout=max(30.0, timeout - (time.time() - t0)),
                                      auth=hf._auth(x["url"]), expect_sha256=x["sha256"], expect_size=x["size"])
            self.store.add(dest, url=x["url"], sha256=got["sha256"], pinned=pin)
            if pin:
                self.store.pin(dest)
            res["files"].append({"path": dest, "repo_path": x["path"], "size": got["size"], "sha256": got["sha256"] or x["sha256"], "verified": bool(x["sha256"] and got["sha256"])})
        except Exception as e:
            res["errors"].append(f"{x['path']}: {type(e).__name__}: {str(e)[:200]}")
    res["seconds"] = round(time.time() - t0, 2)
    if tar:
        self.bundle(res, safe_repo + "__" + re.sub(r"[^\w.-]", "_", rev), tar, keep_files, compress, tar_split_bytes, pin, arcnames=[f["repo_path"] for f in res["files"]])
    return res


FileGrabber.get_hf = _grabber_get_hf
WebBox.get_hf = lambda self, repo, **kw: _wb_grabber(self).get_hf(repo, **kw)


# ===========================================================================
# Sharding + tar
#   sharded_download : a file too big to pull in one go is fetched as HTTP-Range shards (each verified, each resumable across
#                      calls), then reassembled into the real file and checked against its SHA-256 when the source gives one.
#                      Incomplete shard sets are pinned in the FileStore so pruning never eats a half-finished download.
#   make_tar         : bundle many files into one .tar (optionally .tar.gz/.xz), streamed from disk.
#   split_file/join_shards : cut any local file into verified parts (and back), e.g. to hand a huge result over in pieces.
# ===========================================================================
import tarfile


def _probe_range(fetcher: "WebFetcher", url: str, auth: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Does the server honour Range requests, and how big is the file? -> {ok, total, ctype, url}"""
    cur, first = url, (urlparse(url).hostname or "").lower()
    for _ in range(10):
        u = urlparse(cur)
        if u.scheme not in ("http", "https") or not host_is_public(u.hostname or "", resolve=True):
            raise PermissionError(f"blocked url: {cur}")
        hdr = {"Range": "bytes=0-0", "Accept-Encoding": "identity", "Accept": "*/*"}
        if (u.hostname or "").lower() == first and auth:
            hdr.update(auth)
        r = fetcher.session.get(cur, timeout=(8, 20), allow_redirects=False, stream=True, headers=hdr)
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            cur = urljoin(cur, r.headers.get("Location", "")); r.close(); continue
        r.raise_for_status()
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        m = re.match(r"bytes\s+0-0/(\d+)", r.headers.get("Content-Range", ""))
        out = {"ok": r.status_code == 206 and bool(m), "total": int(m.group(1)) if m else int(r.headers.get("Content-Length") or 0), "ctype": ctype, "url": cur}
        r.close()
        return out
    raise ValueError("too many redirects")


def _fetch_range(fetcher: "WebFetcher", url: str, start: int, end: int, dest: str, auth: Optional[Dict[str, str]] = None, timeout: float = 600.0) -> str:
    """Download bytes [start, end] of `url` into `dest`; every call re-resolves redirects from the original URL (CDN links expire).
    -> sha256 of the shard. The shard must be exactly the requested length."""
    want = end - start + 1
    cur, first = url, (urlparse(url).hostname or "").lower()
    deadline = time.time() + timeout
    for _ in range(10):
        u = urlparse(cur)
        if u.scheme not in ("http", "https") or not host_is_public(u.hostname or "", resolve=True):
            raise PermissionError(f"blocked url: {cur}")
        hdr = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity", "Accept": "*/*"}
        if (u.hostname or "").lower() == first and auth:
            hdr.update(auth)
        r = fetcher.session.get(cur, timeout=(8, 30), allow_redirects=False, stream=True, headers=hdr)
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            cur = urljoin(cur, r.headers.get("Location", "")); r.close(); continue
        r.raise_for_status()
        if r.status_code != 206 or not re.match(rf"bytes\s+{start}-", r.headers.get("Content-Range", "")):
            r.close(); raise ValueError(f"server ignored the Range request (HTTP {r.status_code})")
        h, n = hashlib.sha256(), 0
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest + ".part", "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                chunk = chunk[: want - n]
                fh.write(chunk); h.update(chunk); n += len(chunk)
                if n >= want:
                    break
                if time.time() > deadline:
                    r.close(); raise TimeoutError("shard download timed out")
        r.close()
        if n != want:
            raise IOError(f"short shard: got {n} of {want} bytes")
        os.replace(dest + ".part", dest)
        return h.hexdigest()
    raise ValueError("too many redirects")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def make_tar(paths: Sequence[str], out_path: str, arcnames: Optional[Sequence[str]] = None, compress: Optional[str] = None) -> Dict[str, Any]:
    """Bundle files into one tar (compress: None | 'gz' | 'xz'), read from disk one at a time. -> {path, size, sha256, members}"""
    mode = {"gz": "w:gz", "xz": "w:xz", None: "w"}[compress]
    names = list(arcnames) if arcnames else [os.path.basename(p) for p in paths]
    seen: Set[str] = set()
    with tarfile.open(out_path, mode) as tf:
        for p, n in zip(paths, names):
            n = n.lstrip("/").replace("\\", "/")
            while n in seen:
                n = "dup_" + n
            seen.add(n)
            tf.add(p, arcname=n, recursive=False)
    return {"path": out_path, "size": os.path.getsize(out_path), "sha256": _sha256_file(out_path), "members": sorted(seen)}


def split_file(path: str, shard_bytes: int, out_dir: Optional[str] = None) -> Dict[str, Any]:
    """Cut a local file into verified parts <name>.partNNNN plus <name>.shards.json (the manifest join_shards reads)."""
    out_dir = out_dir or os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    name, total = os.path.basename(path), os.path.getsize(path)
    shards, whole = [], hashlib.sha256()
    with open(path, "rb") as src:
        i = 0
        while True:
            fn = os.path.join(out_dir, f"{name}.part{i + 1:04d}")
            h, n = hashlib.sha256(), 0
            with open(fn, "wb") as dst:
                while n < shard_bytes:
                    blk = src.read(min(1 << 20, shard_bytes - n))
                    if not blk:
                        break
                    dst.write(blk); h.update(blk); whole.update(blk); n += len(blk)
            if n == 0:
                os.remove(fn); break
            shards.append({"file": os.path.basename(fn), "size": n, "sha256": h.hexdigest()})
            i += 1
    man = {"name": name, "total": total, "sha256": whole.hexdigest(), "shards": shards}
    mp = os.path.join(out_dir, name + ".shards.json")
    with open(mp, "w") as fh:
        json.dump(man, fh, indent=1)
    man["manifest"] = mp
    return man


def join_shards(manifest_path: str, out_path: Optional[str] = None, delete_shards: bool = False) -> Dict[str, Any]:
    """Reassemble parts listed in a manifest from split_file; every part and the whole are SHA-256 checked before the result is put in place."""
    with open(manifest_path) as fh:
        man = json.load(fh)
    d = os.path.dirname(os.path.abspath(manifest_path))
    out_path = out_path or os.path.join(d, man["name"])
    whole = hashlib.sha256()
    with open(out_path + ".part", "wb") as dst:
        for s in man["shards"]:
            fp = os.path.join(d, s["file"])
            if not os.path.exists(fp):
                raise FileNotFoundError(f"missing shard {s['file']}")
            h = hashlib.sha256()
            with open(fp, "rb") as src:
                for blk in iter(lambda: src.read(1 << 20), b""):
                    dst.write(blk); h.update(blk); whole.update(blk)
            if h.hexdigest() != s["sha256"]:
                raise IOError(f"shard {s['file']} is corrupt (hash mismatch)")
    if man.get("sha256") and whole.hexdigest() != man["sha256"]:
        raise IOError("reassembled file does not match the recorded SHA-256")
    os.replace(out_path + ".part", out_path)
    if delete_shards:
        for s in man["shards"]:
            os.remove(os.path.join(d, s["file"]))
    return {"path": out_path, "size": os.path.getsize(out_path), "sha256": whole.hexdigest()}


def _gr_sharded_download(self, url: str, name: Optional[str] = None, *, out_path: Optional[str] = None, shard_bytes: int = 256_000_000,
                         max_shards_per_call: Optional[int] = None, expect_sha256: str = "", auth: Optional[Dict[str, str]] = None,
                         timeout: float = 3600.0, pin: bool = False, max_total_bytes: int = 50_000_000_000) -> Dict[str, Any]:
    """Pull `url` as Range shards, resumable across calls, then reassemble. Call again with the same arguments to continue an incomplete set.
    -> {complete, path, shards_done, shards_total, total, sha256, dir}   (path only when complete)"""
    f, store = self.box.fetcher, self.store
    t0 = time.time()
    info = _probe_range(f, url, auth)
    if not info["ok"]:
        raise ValueError("the server does not support Range requests, so this file cannot be sharded")
    total = info["total"]
    if total > max_total_bytes:
        raise ValueError(f"file is {total/1e9:.1f} GB, over max_total_bytes ({max_total_bytes/1e9:.0f} GB)")
    name = safe_filename(name or os.path.basename(urlparse(info["url"]).path) or "download")
    sid = hashlib.sha1(f"{url}|{shard_bytes}".encode()).hexdigest()[:12]
    sdir = os.path.join(store.root, "shards", sid)
    os.makedirs(sdir, exist_ok=True)
    mpath = os.path.join(sdir, "manifest.json")
    man: Dict[str, Any] = {}
    if os.path.exists(mpath):
        try:
            man = json.load(open(mpath))
        except Exception:
            man = {}
    n = max(1, -(-total // shard_bytes))
    if man.get("total") != total or man.get("n") != n:               # new download, or the file changed on the server: start clean
        for fn in os.listdir(sdir):
            os.remove(os.path.join(sdir, fn))
        man = {"url": url, "name": name, "total": total, "shard_bytes": shard_bytes, "n": n, "shards": {}}

    def save():
        with open(mpath, "w") as fh:
            json.dump(man, fh)

    fetched = 0
    for i in range(n):
        key = str(i)
        sp = os.path.join(sdir, f"{name}.{i:05d}.shard")
        s0, e0 = i * shard_bytes, min(total, (i + 1) * shard_bytes) - 1
        done = man["shards"].get(key)
        if done and os.path.exists(sp) and os.path.getsize(sp) == e0 - s0 + 1:
            continue
        if max_shards_per_call is not None and fetched >= max_shards_per_call:
            break
        if time.time() - t0 > timeout:
            break
        store.make_room(e0 - s0 + 1)
        last: Optional[Exception] = None
        for attempt in range(4):
            try:
                sha = _fetch_range(f, url, s0, e0, sp, auth, timeout=max(30.0, timeout - (time.time() - t0)))
                last = None
                break
            except Exception as e:
                last = e
                resp = getattr(e, "response", None)
                time.sleep(min(30.0, 2.0 * 2 ** attempt) if (resp is None or resp.status_code in (429, 500, 502, 503, 504)) else 0)
                if resp is not None and resp.status_code not in (429, 500, 502, 503, 504):
                    break
        if last is not None:
            save()
            raise last
        man["shards"][key] = {"sha256": sha, "size": e0 - s0 + 1}
        store.add(sp, url=url, sha256=sha, pinned=True)               # pinned: pruning must never eat a half-finished set
        fetched += 1
        save()
    done_n = sum(1 for i in range(n) if str(i) in man["shards"] and os.path.exists(os.path.join(sdir, f"{name}.{i:05d}.shard")))
    res = {"complete": done_n == n, "shards_done": done_n, "shards_total": n, "total": total, "dir": sdir, "path": None, "sha256": "", "fetched": fetched}
    if done_n < n:
        return res
    # -- reassemble. With plenty of disk the shards stay until the whole checks out; when disk is tight each is deleted right after it is appended.
    final = out_path or os.path.join(store.root, "files", name)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    tight = store.free_disk() < total + shard_bytes
    whole = hashlib.sha256()
    with open(final + ".part", "wb") as dst:
        for i in range(n):
            sp = os.path.join(sdir, f"{name}.{i:05d}.shard")
            h = hashlib.sha256()
            with open(sp, "rb") as src:
                for blk in iter(lambda: src.read(1 << 20), b""):
                    dst.write(blk); h.update(blk); whole.update(blk)
            if h.hexdigest() != man["shards"][str(i)]["sha256"]:
                os.remove(sp); man["shards"].pop(str(i), None); save()
                dst.close(); os.remove(final + ".part")
                raise IOError(f"shard {i} failed its hash check and was discarded; call again to re-fetch it")
            if tight:
                store.remove(sp)
    digest = whole.hexdigest()
    if expect_sha256 and digest != expect_sha256.lower():
        os.remove(final + ".part")
        if tight:                                                    # shards are gone: the set cannot be repaired, start over next call
            for fn in os.listdir(sdir):
                os.remove(os.path.join(sdir, fn))
        raise IOError(f"reassembled file has SHA-256 {digest[:12]}..., expected {expect_sha256[:12]}...")
    os.replace(final + ".part", final)
    for i in range(n):
        store.remove(os.path.join(sdir, f"{name}.{i:05d}.shard"))
    for fn in os.listdir(sdir):
        try:
            os.remove(os.path.join(sdir, fn))
        except OSError:
            pass
    try:
        os.rmdir(sdir)
    except OSError:
        pass
    store.add(final, url=url, sha256=digest, pinned=pin)
    res.update({"complete": True, "path": final, "sha256": digest, "verified": bool(expect_sha256), "fetched": fetched})
    return res


def _gr_rec_for_path(self, path: str, url: str, origin: str, sha: str = "", pin: bool = False) -> Dict[str, Any]:
    with open(path, "rb") as fh:
        sk, se = sniff_file(fh.read(65536))
    sha = sha or _sha256_file(path)
    name = os.path.basename(path)
    return {"path": path, "filename": name, "size": os.path.getsize(path), "kind": sk, "ext": se, "mime": mimetypes.guess_type(name)[0] or "",
            "url": url, "origin": origin, "page_url": "", "sha256": sha, "pruned": [], "check_url": f"https://www.virustotal.com/gui/file/{sha}"}


def _gr_bundle(self, res: Dict[str, Any], name: str, tar: Any = "auto", keep_files: bool = False, compress: Optional[str] = None,
               split_bytes: Optional[int] = None, pin: bool = False, arcnames: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """tar=True, or 'auto' (only when the result holds more than one file): bundle res['files'] into one .tar. The originals are removed
    afterwards (keep_files=False), so the tar *replaces* them on disk. split_bytes: also cut the tar into verified parts."""
    files = res.get("files") or []
    if not tar or (tar == "auto" and len(files) < 2) or not files or res.get("incomplete"):
        return res
    out = os.path.join(self.store.root, "bundles", safe_filename(name) + (".tar" + ("." + compress if compress else "")))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    self.store.make_room(sum(f["size"] for f in files) // (2 if compress else 1) + 1024)
    info = make_tar([f["path"] for f in files], out, arcnames, compress)
    self.store.add(out, sha256=info["sha256"], pinned=pin)
    res["tar"] = {**info, "files": len(files), "originals_kept": keep_files}
    if not keep_files:
        for f in files:
            self.store.remove(f["path"])
        res["files_in_tar"], res["files"] = files, []
    if split_bytes and info["size"] > split_bytes:
        man = split_file(out, split_bytes, os.path.dirname(out))
        for s in man["shards"]:
            self.store.add(os.path.join(os.path.dirname(out), s["file"]), sha256=s["sha256"], pinned=pin)
        res["tar"]["split"] = {"manifest": man["manifest"], "parts": [s["file"] for s in man["shards"]]}
    return res


FileGrabber.sharded_download = _gr_sharded_download
FileGrabber._rec_for_path = _gr_rec_for_path
FileGrabber.bundle = _gr_bundle
WebBox.sharded_download = lambda self, url, **kw: _wb_grabber(self).sharded_download(url, **kw)
WebBox.make_tar = staticmethod(make_tar)
WebBox.split_file = staticmethod(split_file)
WebBox.join_shards = staticmethod(join_shards)
