import base64
import datetime
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
import warnings
import xml.etree.ElementTree as ET
import zlib
import zoneinfo
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

warnings.filterwarnings("ignore", category=UserWarning, module="google.genai")

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import feedparser
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

# === News-Hub Feed Resilience v71 Start ===
def _install_v71_feed_resilience():
    import io
    import time
    import urllib.error
    import urllib.parse
    import urllib.request
    from email.message import Message

    try:
        import requests as _std_requests
    except ImportError:
        _std_requests = None

    try:
        from curl_cffi import requests as _cffi_requests
    except ImportError:
        _cffi_requests = None

    _RETRY_CODES = {500, 502, 503, 504, 520, 521, 522, 523, 524}
    _FALLBACK_CODES = {301, 302, 303, 307, 308, 403, 406, 429, 451} | _RETRY_CODES
    _SKIP_HOSTS = ("news.google.com", "api.github.com", "raw.githubusercontent.com")
    _UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    _orig_urlopen = urllib.request.urlopen
    _orig_session_req = (
        _std_requests.Session.request if _std_requests is not None else None
    )

    def _should_skip(url):
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return True
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in _SKIP_HOSTS)

    def _is_feed_url(url):
        low = url.lower()
        return any(k in low for k in ("rss", "feed", "atom", ".xml", "rdf"))

    def _is_valid_feed_bytes(data):
        if not data:
            return False
        head = data[:2048].lstrip().lower()
        return any(tok in head for tok in (b"<rss", b"<feed", b"<rdf", b"<?xml", b"<channel"))

    def _base_domain(url):
        host = (urllib.parse.urlparse(url).hostname or "").lower().strip(".")
        parts = host.split(".")
        if len(parts) >= 3 and ".".join(parts[-2:]) in ("co.uk", "org.uk", "com.au"):
            return ".".join(parts[-3:])
        return ".".join(parts[-2:]) if len(parts) >= 2 else host

    def _gnews_url(url):
        dom = _base_domain(url)
        q = urllib.parse.quote_plus(f"site:{dom} when:2d")
        if dom.endswith((".de", ".at", ".ch")) or dom == "faz.net":
            return f"https://news.google.com/rss/search?q={q}&hl=de&gl=DE&ceid=DE:de", dom
        return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en", dom

    def _try_fallbacks(url, reason):
        is_feed = _is_feed_url(url)

        # Stufe 2: curl_cffi mit Chrome-TLS-Fingerprint (inkl. Redirect-Auflösung + XML-Check)
        if _cffi_requests is not None:
            for imp in ("chrome124", "chrome"):
                try:
                    r = _cffi_requests.get(
                        url,
                        impersonate=imp,
                        timeout=18,
                        allow_redirects=True,
                        headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
                    )
                    if r.status_code == 200 and r.content:
                        if (not is_feed) or _is_valid_feed_bytes(r.content):
                            ctype = r.headers.get("content-type", "application/xml; charset=utf-8")
                            print(f"🛡️ [v71] {url} ({reason}) -> curl_cffi ({imp}) OK")
                            return (200, r.content, ctype)
                except Exception:
                    pass

        # Stufe 3: Google-News-RSS-Fallback (nur für Feed-URLs)
        if is_feed:
            gn_url, dom = _gnews_url(url)
            try:
                req = urllib.request.Request(gn_url, headers={"User-Agent": _UA})
                with _orig_urlopen(req, timeout=15) as gr:
                    data = gr.read()
                    if data and _is_valid_feed_bytes(data):
                        print(f"🛡️ [v71] {url} ({reason}) -> Google-News-Fallback ({dom}) OK")
                        return (200, data, "application/rss+xml; charset=utf-8")
            except Exception as ge:
                print(f"⚠️ [v71] Google-News-Fallback für {dom} fehlgeschlagen: {ge}")
        return None

    if _std_requests is not None and _orig_session_req is not None:
        def _make_req_resp(url, status, content, ctype):
            resp = _std_requests.Response()
            resp.status_code = status
            resp.url = url
            resp._content = content
            resp.headers["Content-Type"] = ctype
            resp.encoding = "utf-8"
            return resp

        def _patched_session_request(self, method, url, *args, **kwargs):
            if str(method).upper() != "GET" or _should_skip(url):
                return _orig_session_req(self, method, url, *args, **kwargs)

            is_feed = _is_feed_url(url)
            last_exc = None
            resp = None
            bad_xml = False
            try:
                resp = _orig_session_req(self, method, url, *args, **kwargs)
                if resp.status_code == 200 and is_feed and not _is_valid_feed_bytes(resp.content):
                    bad_xml = True
                elif resp.status_code not in _FALLBACK_CODES:
                    return resp
            except _std_requests.exceptions.RequestException as e:
                last_exc = e

            # Stufe 1: 1x Retry bei 5xx/Timeout
            need_retry = last_exc is not None or (resp is not None and resp.status_code in _RETRY_CODES)
            if need_retry:
                time.sleep(1.5)
                retry_kw = dict(kwargs)
                cur_to = retry_kw.get("timeout", 10)
                if isinstance(cur_to, (int, float)):
                    retry_kw["timeout"] = max(cur_to, 18)
                try:
                    resp = _orig_session_req(self, method, url, *args, **retry_kw)
                    last_exc = None
                    if resp.status_code == 200 and is_feed and not _is_valid_feed_bytes(resp.content):
                        bad_xml = True
                    elif resp.status_code not in _FALLBACK_CODES:
                        print(f"🛡️ [v71] {url} -> Retry OK ({resp.status_code})")
                        return resp
                except _std_requests.exceptions.RequestException as e:
                    last_exc = e

            if bad_xml:
                reason = "Non-XML/HTML response"
            elif resp is not None:
                reason = f"HTTP {resp.status_code}"
            else:
                reason = type(last_exc).__name__

            fb = _try_fallbacks(url, reason)
            if fb is not None:
                return _make_req_resp(url, *fb)
            if last_exc is not None:
                raise last_exc
            return resp

        _std_requests.Session.request = _patched_session_request

    class _V71UrllibResp(io.BytesIO):
        def __init__(self, url, status, content, ctype):
            super().__init__(content)
            self.url = url
            self.status = status
            self.code = status
            self.headers = Message()
            self.headers["Content-Type"] = ctype

        def geturl(self):
            return self.url

        def getcode(self):
            return self.status

        def info(self):
            return self.headers

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.close()

    def _patched_urlopen(url_or_req, data=None, timeout=15, *args, **kwargs):
        url = url_or_req.full_url if hasattr(url_or_req, "full_url") else str(url_or_req)
        method = url_or_req.get_method() if hasattr(url_or_req, "get_method") else ("POST" if data is not None else "GET")
        if str(method).upper() != "GET" or _should_skip(url):
            return _orig_urlopen(url_or_req, data=data, timeout=timeout, *args, **kwargs)

        is_feed = _is_feed_url(url)
        try:
            res = _orig_urlopen(url_or_req, data=data, timeout=timeout, *args, **kwargs)
            status = getattr(res, "status", getattr(res, "code", 200))
            if status in _FALLBACK_CODES:
                fb = _try_fallbacks(url, f"HTTP {status}")
                if fb is not None:
                    return _V71UrllibResp(url, *fb)
                return res
            if is_feed:
                body = res.read()
                ctype = res.headers.get("Content-Type", "application/xml; charset=utf-8") if hasattr(res, "headers") else "application/xml; charset=utf-8"
                if not _is_valid_feed_bytes(body):
                    fb = _try_fallbacks(url, "Non-XML/HTML response")
                    if fb is not None:
                        return _V71UrllibResp(url, *fb)
                return _V71UrllibResp(res.geturl() if hasattr(res, "geturl") else url, status, body, ctype)
            return res
        except urllib.error.HTTPError as e:
            if e.code not in _FALLBACK_CODES:
                raise
            if e.code in _RETRY_CODES:
                time.sleep(1.5)
                try:
                    r = _orig_urlopen(url_or_req, data=data, timeout=max(timeout or 15, 18), *args, **kwargs)
                    print(f"🛡️ [v71] {url} -> Retry OK")
                    return r
                except Exception:
                    pass
            fb = _try_fallbacks(url, f"HTTP {e.code}")
            if fb is not None:
                return _V71UrllibResp(url, *fb)
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            time.sleep(1.5)
            try:
                r = _orig_urlopen(url_or_req, data=data, timeout=max(timeout or 15, 18), *args, **kwargs)
                print(f"🛡️ [v71] {url} -> Retry OK")
                return r
            except Exception:
                pass
            fb = _try_fallbacks(url, type(e).__name__)
            if fb is not None:
                return _V71UrllibResp(url, *fb)
            raise

    urllib.request.urlopen = _patched_urlopen

_install_v71_feed_resilience()
# === News-Hub Feed Resilience v71 End ===




# --- Konfiguration ---
DEFAULT_PRIO = 1
MAX_RETENTION_HOURS, MAX_DEDUP_HOURS = 48, 20
OFFLINE_RETENTION_HOURS = 48
REMOTE_DATA_URL = "https://schoerb.github.io/news-hub/data.json"
REMOTE_OFFLINE_URL = "https://schoerb.github.io/news-hub/offline.json"
REMOTE_META_URL = "https://schoerb.github.io/news-hub/cache_meta.json"
REMOTE_TRANS_URL = "https://schoerb.github.io/news-hub/translation_cache.json"
BERLIN_TZ = zoneinfo.ZoneInfo("Europe/Berlin")
DEDUP_RATIO = float(os.environ.get("DEDUP_RATIO", "0.82"))
DEDUP_OVERLAP = float(os.environ.get("DEDUP_OVERLAP", "0.72"))

STOPWORDS = {
    "im", "in", "der", "die", "das", "den", "dem", "des", "für", "von", "mit", "ab", "sofort",
    "neu", "neue", "neues", "neuen", "neuer", "update", "bringt", "startet", "erhält", "offiziell",
    "jetzt", "nach", "zum", "zur", "wie", "auf", "ein", "eine", "einen", "einem", "einer",
    "als", "sich", "nicht", "auch", "über", "test", "bericht", "schlägt", "zeigt", "soll", "gibt",
    "stellt", "vor", "rollt", "aus", "wird", "werden", "sind", "hat", "haben", "bei", "aus",
    "the", "a", "an", "and", "or", "to", "for", "of", "with", "by", "from", "is", "are", "new",
    "out", "now", "gets", "launches", "announces", "reveals", "shows", "first", "more", "into", "on"
}

BAD_IMAGE_MARKERS = [
    "favicon", "avatar", "logo", "tracking", "1x1", "pixel", "icon", "share-button",
    "author", "badge", "emoji", "smiley", "vgwort", "ivw", "metis", "placeholder",
    "default-", "default_", " fallback", "banner-ad", "podcast-cover", "rss-", "feed-"
]

# --- Connection Pool ---
session = requests.Session()
adapter = HTTPAdapter(pool_connections=25, pool_maxsize=25, max_retries=Retry(total=2, backoff_factor=0.2))
session.mount("https://", adapter)
session.mount("http://", adapter)
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
})


def clean_text(s: str) -> str:
    if not s:
        return ""
    unescaped = html.unescape(html.unescape(re.sub(r"<[^>]+>", " ", s)))
    normalized = unescaped.replace("\u00a0", " ").replace("\u202f", " ").replace("\u200b", "").replace("", "")
    return " ".join(normalized.split()).strip()


def clean_url(url: str) -> str:
    if not url:
        return ""
    p = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if not (k.startswith("utm_") or k in ("wt_mc", "fbclid", "gclid", "ocid", "mc_cid", "mc_eid", "ref", "source"))]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), p.fragment))


def normalize_img_url(url: str | None) -> str | None:
    if not url:
        return None
    u = html.unescape(url.strip())
    if u.startswith("data:") or u.startswith("blob:"):
        return None
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("http://"):
        u = "https://" + u[7:]
    low = u.lower().split("?")[0]
    if low.endswith((".svg", ".gif", ".ico")):
        return None
    if any(b in u.lower() for b in BAD_IMAGE_MARKERS):
        return None
    return u


def pick_best_from_srcset(srcset: str) -> str | None:
    if not srcset:
        return None
    candidates = []
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = normalize_img_url(tokens[0])
        if not url:
            continue
        width = 0
        if len(tokens) > 1 and tokens[1].endswith("w") and tokens[1][:-1].isdigit():
            width = int(tokens[1][:-1])
        candidates.append((width, url))
    if not candidates:
        return None
    ideal = [c for c in candidates if 500 <= c[0] <= 1200]
    if ideal:
        return sorted(ideal, key=lambda x: x[0])[0][1]
    return sorted(candidates, key=lambda x: x[0], reverse=True)[0][1]


# --- Krypto & Zlib-Komprimierung (OpenSSL Salted__ Format, kompatibel mit CryptoJS + DecompressionStream) ---
def openssl_kdf(pw: bytes, salt: bytes, klen=32, ivlen=16) -> tuple[bytes, bytes]:
    d = b""
    while len(d) < (klen + ivlen):
        d += hashlib.md5(d[-16:] + pw + salt if d else pw + salt).digest()
    return d[:klen], d[klen:klen + ivlen]


def compress_text(data: str) -> str:
    compressed = zlib.compress(data.encode("utf-8"), level=9)
    return "GZ1:" + base64.b64encode(compressed).decode("ascii")


def decompress_text(data: str) -> str:
    if data.startswith("GZ1:"):
        raw_bytes = base64.b64decode(data[4:])
        return zlib.decompress(raw_bytes).decode("utf-8")
    return data


def encrypt_payload(data: str, pw: str, compress: bool = True) -> str:
    payload_str = compress_text(data) if compress else data
    if not pw:
        return data
    salt = os.urandom(8)
    key, iv = openssl_kdf(pw.encode(), salt)
    raw_bytes = payload_str.encode("utf-8")
    pad = 16 - (len(raw_bytes) % 16)
    c = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(b"Salted__" + salt + c.update(raw_bytes + bytes([pad] * pad)) + c.finalize()).decode()


def decrypt_payload(enc: str, pw: str) -> str:
    if not pw:
        return decompress_text(enc)
    try:
        raw = base64.b64decode(enc)
        if not raw.startswith(b"Salted__"):
            return decompress_text(enc)
        key, iv = openssl_kdf(pw.encode(), raw[8:16])
        c = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        d = c.update(raw[16:]) + c.finalize()
        plain = d[:-d[-1]].decode("utf-8")
        return decompress_text(plain)
    except Exception:
        return ""


def hash_feed(url: str) -> str:
    return hashlib.sha256((url + os.environ.get("PAGE_PASSWORD", "static_news_salt")).encode()).hexdigest()[:16]


# --- Reader-Mode Volltext-Extraktor (für Offline-Modus) ---
def html_to_reader_blocks(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaned = re.sub(r"<(script|style|noscript|svg|iframe|form|nav|footer|header|aside|button)\b[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    cleaned = re.sub(r"<figure\b[^>]*class=[\"\x27][^\"\x27]*ad[^>]*>.*?</figure>", " ", cleaned, flags=re.I | re.S)
    art_m = re.search(r"<(article|main)\b[^>]*>(.*?)</\1>", cleaned, flags=re.I | re.S)
    target_html = art_m.group(2) if (art_m and len(art_m.group(2)) > 250) else cleaned
    target_html = re.sub(r"(?:<br\s*/?>\s*){2,}", "</p><p>", target_html, flags=re.I)

    blocks, seen_texts = [], set()
    for m in re.finditer(r"<(h2|h3|p|li|blockquote|div)\b[^>]*>(.*?)</\1>", target_html, flags=re.I | re.S):
        tag, inner = m.group(1).lower(), m.group(2)
        if tag == "div" and re.search(r"<(p|div|h2|h3|ul|ol|article)\b", inner, flags=re.I):
            continue
        txt = clean_text(inner)
        if not txt or (tag in ("p", "div") and len(txt) < 28) or (tag == "li" and len(txt) < 20):
            continue
        if any(b in txt.lower() for b in ["cookie", "datenschutz", "newsletter", "jetzt abonnieren", "alle rechte vorbehalten", "weiterlesen", "kommentare lesen", "inhaltsverzeichnis", "privacy policy"]):
            continue
        if txt in seen_texts:
            continue
        seen_texts.add(txt)
        safe_txt = html.escape(txt)
        if tag in ("h2", "h3") and len(txt) >= 10:
            blocks.append(f"<h3>{safe_txt}</h3>")
        elif tag == "blockquote":
            blocks.append(f"<blockquote>{safe_txt}</blockquote>")
        elif tag == "li":
            blocks.append(f"<p>• {safe_txt}</p>")
        else:
            blocks.append(f"<p>{safe_txt}</p>")

    if not blocks:
        plain = clean_text(target_html)
        if len(plain) >= 60:
            blocks.append(f"<p>{html.escape(plain)}</p>")

    return "".join(blocks)[:15000]


def fetch_article_reader_html(url: str, fallback_rss_html: str = "") -> str:
    rss_extracted = html_to_reader_blocks(fallback_rss_html)
    if len(rss_extracted) >= 650:
        return rss_extracted
    try:
        r = session.get(url, timeout=(2.5, 4.0))
        if r.ok and "text/html" in r.headers.get("Content-Type", "").lower():
            r.encoding = r.apparent_encoding or "utf-8"
            web_extracted = html_to_reader_blocks(r.text)
            if len(web_extracted) > len(rss_extracted):
                return web_extracted
    except Exception:
        pass
    return rss_extracted


# --- Feed Parsing ---
def parse_opml():
    raw = os.environ.get("FEEDS_OPML", "").strip()
    prios = json.loads(os.environ.get("FEED_PRIORITIES", "{}"))
    try:
        tree = ET.fromstring(raw) if raw else (ET.parse("feeds.opml").getroot() if os.path.exists("feeds.opml") else None)
    except Exception:
        return []
    if tree is None:
        return []
    return [{"title": (n.get("text") or n.get("title") or "Feed").strip(), "url": n.get("xmlUrl", "").strip(),
             "priority": int(n.get("priority")) if n.get("priority", "").isdigit() else prios.get(n.get("text", "").strip(), DEFAULT_PRIO)}
            for n in tree.findall(".//outline[@xmlUrl]") if n.get("xmlUrl", "").strip()]


def extract_image(e):
    for k in ("media_content", "media_thumbnail"):
        if e.get(k):
            for item in e[k]:
                w = item.get("width")
                if w and str(w).isdigit() and int(w) < 120:
                    continue
                u = normalize_img_url(item.get("url"))
                if u:
                    return u

    for enc in e.get("enclosures", []):
        href = enc.get("href", "")
        enc_type = enc.get("type", "").lower()
        if href and (enc_type.startswith("image/") or any(ext in href.lower() for ext in [".jpg", ".jpeg", ".png", ".webp"])):
            u = normalize_img_url(href)
            if u:
                return u

    c = e.get("summary", "")
    if "content" in e and e.content:
        c += " " + e.content[0].get("value", "")

    c = re.split(r'(?:id|class)=["\'][^"\']*(?:related|similar|more-articles|empfehlung|leseempfehlung)', c, maxsplit=1, flags=re.I)[0]

    for tag_match in re.finditer(r'<img\b[^>]*>', c, re.I):
        tag = tag_match.group(0)
        w_m = re.search(r'\bwidth=["\']?(\d+)', tag, re.I)
        h_m = re.search(r'\bheight=["\']?(\d+)', tag, re.I)
        if (w_m and int(w_m.group(1)) < 120) or (h_m and int(h_m.group(1)) < 90):
            continue
        if any(cls in tag.lower() for cls in ["wp-smiley", "emoji", "avatar", "author", "icon"]):
            continue

        srcset_m = re.search(r'\b(?:data-srcset|srcset)=["\']([^"\']+)["\']', tag, re.I)
        if srcset_m:
            best_u = pick_best_from_srcset(srcset_m.group(1))
            if best_u:
                return best_u

        src_m = re.search(r'\b(?:data-src|data-original|src)=["\']([^\s"\'<>]+)["\']', tag, re.I)
        if src_m:
            u = normalize_img_url(src_m.group(1))
            if u:
                return u

    return None


def parse_ts(val) -> int:
    if isinstance(val, (int, float)):
        return int(val)
    if not val:
        return 0
    try:
        return int(datetime.datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def load_cached_state():
    arts, meta, offline_map, pw = [], {}, {}, os.environ.get("PAGE_PASSWORD", "")
    force = os.environ.get("FORCE_REFRESH", "").lower() in ("true", "1")
    raw = ""

    if os.path.exists("public/data.json"):
        try:
            raw = open("public/data.json", "r", encoding="utf-8").read().strip()
        except Exception:
            pass
    elif REMOTE_DATA_URL and not force:
        try:
            r = session.get(REMOTE_DATA_URL, timeout=(3.05, 4.0))
            if r.ok:
                raw = r.text.strip()
        except Exception:
            pass

    if raw and raw != "[]":
        try:
            arts = json.loads(decrypt_payload(raw, pw) if pw else decompress_text(raw))
        except Exception:
            pass

    raw_off = ""
    if os.path.exists("public/offline.json") and not force:
        try:
            raw_off = open("public/offline.json", "r", encoding="utf-8").read().strip()
        except Exception:
            pass
    elif REMOTE_OFFLINE_URL and not force:
        try:
            r = session.get(REMOTE_OFFLINE_URL, timeout=(3.05, 4.0))
            if r.ok:
                raw_off = r.text.strip()
        except Exception:
            pass

    if raw_off and raw_off != "{}":
        try:
            offline_map = json.loads(decrypt_payload(raw_off, pw) if pw else decompress_text(raw_off))
        except Exception:
            offline_map = {}

    if not force:
        loaded_meta = False
        for p in ("public/cache_meta.json", "cache_meta.json"):
            if os.path.exists(p):
                try:
                    meta = json.load(open(p, "r", encoding="utf-8"))
                    loaded_meta = True
                    break
                except Exception:
                    pass
        if not loaded_meta and REMOTE_META_URL:
            try:
                r = session.get(REMOTE_META_URL, timeout=(3.05, 4.0))
                if r.ok:
                    meta = r.json()
            except Exception:
                pass

    for a in arts:
        a["title"] = clean_text(a.get("title", ""))
        a["_ts"] = parse_ts(a.get("published"))
        if a.get("image"):
            a["image"] = normalize_img_url(a["image"])
    return arts, meta, offline_map


def fetch_all_feeds(feeds, cache_meta):
    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = int((now - datetime.timedelta(hours=MAX_RETENTION_HOURS)).timestamp())
    new_meta, health = dict(cache_meta), []

    def _fetch(f):
        url, key = f["url"], hash_feed(f["url"])
        headers = {}
        entry_meta = dict(cache_meta.get(key, {})) if isinstance(cache_meta.get(key), dict) else {}
        fails = entry_meta.get("fails", 0)

        if "etag" in entry_meta:
            headers["If-None-Match"] = entry_meta["etag"]
        if "modified" in entry_meta:
            headers["If-Modified-Since"] = entry_meta["modified"]

        read_timeout = 2.0 if fails >= 3 else 5.0

        try:
            p = urllib.parse.urlsplit(url)
            if p.scheme and p.netloc:
                headers["Referer"] = f"{p.scheme}://{p.netloc}/"
            r = session.get(url, headers=headers, timeout=(2.5, read_timeout))
            if r.status_code == 304:
                entry_meta["fails"] = 0
                new_meta[key] = entry_meta
                return [], {"title": f["title"], "status": "ok", "code": 304}
            if not r.ok:
                entry_meta["fails"] = fails + 1
                new_meta[key] = entry_meta
                return [], {"title": f["title"], "status": "error", "code": r.status_code}

            entry_meta["fails"] = 0
            if "etag" in r.headers:
                entry_meta["etag"] = r.headers["etag"]
            if "last-modified" in r.headers:
                entry_meta["modified"] = r.headers["last-modified"]
            new_meta[key] = entry_meta

            parsed = feedparser.parse(r.content)
            if parsed.bozo and not parsed.entries:
                return [], {"title": f["title"], "status": "parse_error", "code": r.status_code}

            items = []
            for e in parsed.entries[:15]:
                dt = None
                for attr in ("published_parsed", "updated_parsed", "created_parsed"):
                    if getattr(e, attr, None):
                        dt = datetime.datetime(*getattr(e, attr)[:6], tzinfo=datetime.timezone.utc)
                        break
                ts = int(dt.timestamp()) if dt else int(now.timestamp())
                if ts > cutoff:
                    rss_raw_html = e.get("summary", "")
                    if "content" in e and e.content:
                        rss_raw_html += " " + e.content[0].get("value", "")
                    items.append({
                        "title": clean_text(e.title),
                        "summary": clean_text(e.get("summary", ""))[:320],
                        "_rss_html": rss_raw_html,
                        "link": clean_url(e.link.strip()),
                        "image": extract_image(e),
                        "source": f["title"].strip(),
                        "priority": f["priority"],
                        "published": dt.isoformat() if dt else now.isoformat(),
                        "_ts": ts,
                    })
            return items, {"title": f["title"], "status": "ok", "code": r.status_code}
        except Exception:
            entry_meta["fails"] = fails + 1
            new_meta[key] = entry_meta
            return [], {"title": f["title"], "status": "exception", "code": "timeout"}

    all_items = []
    with ThreadPoolExecutor(max_workers=14) as ex:
        for items, h in ex.map(_fetch, feeds):
            all_items.extend(items)
            health.append(h)
    return all_items, new_meta, health


# --- Präzise Deduplizierung (EN <-> DE) & API-Key-freie Übersetzung (v76) ---
TITLE_PREFIX_RE = re.compile(
    r"^\s*(?:\[[^\]]{2,24}\]\s*|(?:test|kurz notiert|bericht|report|review|hands-on|deal|anzeige|werbung|update|exklusiv|breaking|tipp|news)\s*[:\-–|]\s*)+",
    re.I,
)
TEASER_BOILERPLATE_RE = re.compile(
    r"(?:the post .*? appeared first on .*|der beitrag .*? erschien zuerst auf .*|weiterlesen(?:\s*[→»>…\.]+)?$|read more(?:\s*[→»>…\.]+)?$|mehr lesen(?:\s*[→»>…\.]+)?$|\[\s*(?:\.\.\.|…)\s*\]$)",
    re.I,
)
EN_SOURCE_HINTS = (
    "9to5google", "9to5linux", "9to5mac", "omg! ubuntu", "android headlines",
    "android police", "android authority", "android sage", "xda", "the verge",
    "ars technica", "techcrunch", "phoronix", "engadget", "wired",
)
EN_WORDS = {
    "the", "and", "with", "for", "from", "that", "this", "your", "will", "have",
    "into", "after", "now", "new", "gets", "launches", "brings", "how", "why",
    "best", "here", "more", "than", "over", "about", "first", "update", "using",
}
DE_WORDS = {
    "der", "die", "das", "und", "mit", "für", "von", "auf", "ist", "sind",
    "wird", "werden", "nicht", "auch", "nach", "über", "bei", "aus", "ein",
    "eine", "einen", "jetzt", "sofort", "neue", "neues", "neuen", "zeigt", "bringt",
}


def strip_title_prefix(title: str) -> str:
    return TITLE_PREFIX_RE.sub("", title or "").strip() or (title or "")


def clean_teaser(summary: str, title: str = "") -> str:
    s = clean_text(summary)
    if not s:
        return ""
    s = TEASER_BOILERPLATE_RE.sub("", s).strip(" -–—|•")
    if title:
        t_clean = clean_text(title)
        if t_clean and s.lower().startswith(t_clean.lower()):
            s = s[len(t_clean):].lstrip(" :–—-•.")
    sents = re.split(r"(?<=[.!?])\s+", s)
    out = ""
    for sent in sents:
        if not sent:
            continue
        if out and len(out) + len(sent) + 1 > 260:
            break
        out = (out + " " + sent).strip()
        if len(out) >= 140:
            break
    if not out:
        out = s[:250].rsplit(" ", 1)[0] + "…" if len(s) > 250 else s
    return out.strip()


def is_german_article(art: dict) -> bool:
    src = (art.get("source") or "").lower()
    link = (art.get("link") or "").lower()
    if any(h in src for h in EN_SOURCE_HINTS):
        return False
    host = (urllib.parse.urlsplit(link).hostname or "").lower()
    if host.endswith((".de", ".at", ".ch")) or host.endswith("faz.net"):
        return True
    txt = f"{art.get('orig_title') or art.get('title', '')} {art.get('summary', '')}"
    if any(ch in txt for ch in "äöüÄÖÜß"):
        return True
    words = re.findall(r"[a-zA-Z]+", txt.lower())
    de_hits = sum(1 for w in words if w in DE_WORDS)
    en_hits = sum(1 for w in words if w in EN_WORDS)
    return de_hits >= en_hits


def load_translation_cache() -> dict:
    for p in ("public/translation_cache.json", "translation_cache.json"):
        if os.path.exists(p):
            try:
                data = json.load(open(p, "r", encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    try:
        r = session.get(REMOTE_TRANS_URL, timeout=(3.05, 4.0))
        if r.ok:
            data = r.json()
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def translate_text_free(text: str) -> str:
    txt = clean_text(text)
    if not txt:
        return ""
    try:
        from deep_translator import GoogleTranslator
        res = GoogleTranslator(source="auto", target="de").translate(txt[:450])
        if res and res.strip():
            return clean_text(res)
    except Exception:
        pass
    try:
        r = session.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "de", "dt": "t", "q": txt[:450]},
            timeout=(3.0, 5.0),
        )
        if r.ok:
            parts = r.json()[0]
            res = "".join(p[0] for p in parts if p and p[0])
            if res.strip():
                return clean_text(res)
    except Exception:
        pass
    return txt


def process_delta_free(items: list[dict], trans_cache: dict) -> list[dict]:
    if not items:
        return []

    def _proc(art):
        c = dict(art)
        raw_title = clean_text(c.get("title", ""))
        raw_sum = clean_teaser(c.get("summary", ""), raw_title)
        c["title"] = raw_title
        c["summary"] = raw_sum

        if is_german_article(c):
            return c

        key = hashlib.sha1(f"{raw_title}||{raw_sum[:160]}".encode("utf-8")).hexdigest()[:16]
        hit = trans_cache.get(key)
        if isinstance(hit, dict) and hit.get("t"):
            de_title = hit["t"]
            de_sum = hit.get("s", raw_sum)
        else:
            de_title = translate_text_free(raw_title)
            de_sum = translate_text_free(raw_sum) if raw_sum else ""
            if de_title and de_title.lower() != raw_title.lower():
                trans_cache[key] = {"t": de_title, "s": de_sum, "ts": int(time.time())}

        if de_title and de_title.lower() != raw_title.lower():
            c["orig_title"] = raw_title
            c["title"] = de_title
            c["translated"] = True
        if de_sum:
            c["summary"] = de_sum
        return c

    with ThreadPoolExecutor(max_workers=6) as ex:
        return list(ex.map(_proc, items))


def extract_features(title: str):
    cleaned = strip_title_prefix(title)
    words = re.sub(r"[^\w\s\.\-]", " ", cleaned.lower()).replace("-", " ").split()
    nums = {w.strip(".") for w in words if any(c.isdigit() for c in w) and len(w.strip(".")) >= 1}
    kws = {
        w[:-2] if len(w) > 5 and w.endswith(("en", "er", "es", "ed", "in", "ng")) else w
        for w in words
        if w not in STOPWORDS and len(w) > 2 and w.strip(".") not in nums
    }
    raw_tokens = re.findall(r"\b[A-ZÄÖÜ][A-Za-z0-9ÄÖÜäöüß]{2,}\b", cleaned)
    entities = {t.lower() for t in raw_tokens if t.lower() not in STOPWORDS}
    return kws, nums, entities


def is_dup(t_a: str, t_b: str, feat_a, feat_b) -> bool:
    kw_a, num_a = feat_a[0], feat_a[1]
    kw_b, num_b = feat_b[0], feat_b[1]
    ent_a = feat_a[2] if len(feat_a) > 2 else set()
    ent_b = feat_b[2] if len(feat_b) > 2 else set()

    if num_a and num_b and not (num_a & num_b):
        return False

    common_kws = kw_a & kw_b
    sub = {wa[:5] for wa in kw_a for wb in kw_b if len(wa) >= 5 and len(wb) >= 5 and wa[:5] == wb[:5]}
    effective_common = len(common_kws | sub)
    min_len = min(len(kw_a), len(kw_b))

    # Entitäts- + Versions-/Modell-Matching (stark für EN <-> DE Tech-News)
    common_ent = ent_a & ent_b
    if (num_a & num_b) and len(common_ent) >= 1 and effective_common >= 2:
        return True
    if len(common_ent) >= 2 and effective_common >= 2 and min_len >= 2 and (effective_common / min_len) >= 0.55:
        return True

    if min_len >= 3 and effective_common >= 3 and (effective_common / min_len) >= DEDUP_OVERLAP:
        return True

    if (num_a & num_b) and effective_common >= 3:
        return True

    ta = strip_title_prefix(t_a).lower()
    tb = strip_title_prefix(t_b).lower()
    if effective_common >= 2 and (min(len(ta), len(tb)) / max(len(ta), len(tb), 1) >= 0.68):
        clean_a = re.sub(r"[^\w\s]", "", ta)
        clean_b = re.sub(r"[^\w\s]", "", tb)
        return SequenceMatcher(None, clean_a, clean_b).quick_ratio() >= DEDUP_RATIO

    return False


def consolidate_articles(articles: list[dict], allow_image_adopt: bool = True) -> list[dict]:
    # Priorität > deutsche Quelle > mit Bild > neuer Zeitstempel
    sorted_arts = sorted(
        articles,
        key=lambda x: (
            x.get("priority", DEFAULT_PRIO),
            1 if (is_german_article(x) and not x.get("translated")) else 0,
            1 if x.get("image") else 0,
            x.get("_ts", 0),
        ),
        reverse=True,
    )
    res, feats, max_diff = [], [], MAX_DEDUP_HOURS * 3600

    for item in sorted_arts:
        feat_main = extract_features(item["title"])
        feat_orig = extract_features(item["orig_title"]) if item.get("orig_title") else None
        ts = item.get("_ts", 0)
        match = None
        for i, ex in enumerate(res):
            ex_ts = ex.get("_ts", 0)
            if ts and ex_ts and abs(ts - ex_ts) > max_diff:
                continue
            ex_feat_main, ex_feat_orig = feats[i]
            if is_dup(item["title"], ex["title"], feat_main, ex_feat_main):
                match = ex
                break
            if feat_orig and is_dup(item["orig_title"], ex["title"], feat_orig, ex_feat_main):
                match = ex
                break
            if ex_feat_orig and is_dup(item["title"], ex["orig_title"], feat_main, ex_feat_orig):
                match = ex
                break
            if feat_orig and ex_feat_orig and is_dup(item["orig_title"], ex["orig_title"], feat_orig, ex_feat_orig):
                match = ex
                break

        if match:
            src = item.get("source")
            others = match.setdefault("other_sources", [])
            if src and src != match.get("source") and src not in others:
                others.append(src)
            for osrc in item.get("other_sources", []):
                if osrc != match.get("source") and osrc not in others:
                    others.append(osrc)

            if allow_image_adopt and not match.get("image") and not match.get("_img_rejected") and item.get("image"):
                match["image"] = item["image"]

            seen_links = {d.get("link") for d in match.setdefault("merged_details", [])}
            if item.get("link") and item["link"] not in seen_links and item["link"] != match.get("link"):
                match["merged_details"].append({
                    "source": src or "Unbekannt",
                    "title": item.get("title", ""),
                    "link": item.get("link", ""),
                    "matched_with": match.get("title", "")
                })
                seen_links.add(item["link"])
            for det in item.get("merged_details", []):
                if det.get("link") and det["link"] not in seen_links and det["link"] != match.get("link"):
                    match["merged_details"].append(det)
                    seen_links.add(det["link"])
        else:
            c = dict(item)
            c.setdefault("other_sources", [])
            c.setdefault("merged_details", [])
            res.append(c)
            feats.append((feat_main, feat_orig))
    return res


def build_offline_archive(articles: list[dict], existing_offline: dict) -> dict:
    cutoff_48h = int((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=OFFLINE_RETENTION_HOURS)).timestamp())
    recent = [a for a in articles if a.get("_ts", 0) >= cutoff_48h]
    out_map = {}
    to_fetch = []

    for a in recent:
        link = a.get("link", "")
        if not link:
            continue
        if link in existing_offline and len(existing_offline[link]) > 350:
            out_map[link] = existing_offline[link]
        else:
            to_fetch.append(a)

    if to_fetch:
        print(f"📖 Extrahiere Offline-Volltexte für {len(to_fetch)} Artikel (48h inkl. Archiv)...")
        def _extract_one(art):
            res_html = fetch_article_reader_html(art["link"], art.get("_rss_html", "") or art.get("summary", ""))
            if not res_html and art.get("summary"):
                res_html = f"<p>{art['summary']}</p>"
            return art["link"], res_html

        with ThreadPoolExecutor(max_workers=12) as ex:
            for link, content_html in ex.map(_extract_one, to_fetch):
                if content_html:
                    out_map[link] = content_html

    return out_map


# --- Frontend Template ---
PAGE_TEMPLATE = r"""<!DOCTYPE html>
<html lang="de" data-theme="dark">
<head>
  <meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>__PAGE_TITLE__</title>
  <meta name="mobile-web-app-capable" content="yes"><meta name="theme-color" content="#121418">
  <link rel="manifest" href="manifest.json">
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap">
  <script src="https://cdnjs.cloudflare.com/ajax/libs/crypto-js/4.2.0/crypto-js.min.js"></script>
  <style>
    :root{--bg:#121418;--sidebar:#181b20;--card:#1e2229;--hover:#262b34;--border:#2e3440;--text:#e2e8f0;--muted:#94a3b8;--bold:#f1f5f9;--accent:#2ecc71;--accent-dim:rgba(46,204,113,.15);--link:#60a5fa;--reader-font-size:.98rem}
    [data-theme="light"]{--bg:#f8fafc;--sidebar:#fff;--card:#fff;--hover:#f1f5f9;--border:#e2e8f0;--text:#1e293b;--muted:#64748b;--bold:#0f172a;--accent:#16a34a;--accent-dim:rgba(22,163,74,.12);--link:#2563eb}
    *{box-sizing:border-box;margin:0;padding:0}
    
    html, body {
      height: 100vh;
      overflow: hidden;
      overscroll-behavior-y: none;
      overscroll-behavior-x: none;
    }
    body{font-family:'Inter',system-ui,sans-serif;background:var(--bg);color:var(--text);display:flex}
    
    .modal-overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.78);backdrop-filter:blur(3px);z-index:1100;align-items:center;justify-content:center;padding:16px}
    .modal-card{background:var(--sidebar);border:1px solid var(--border);border-radius:12px;padding:24px;width:100%;max-width:540px;max-height:82vh;display:flex;flex-direction:column;box-shadow:0 16px 36px rgba(0,0,0,.35)}
    .modal-card.reader-modal{max-width:720px;max-height:88vh;padding:20px;transition:transform .16s ease, opacity .16s ease;touch-action:pan-y;position:relative;overflow:hidden}
    .reader-progress{position:absolute;top:0;left:0;height:3px;background:var(--accent);width:0%;transition:width .08s linear;z-index:10}
    .modal-header{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:14px;border-bottom:1px solid var(--border);padding-bottom:12px;gap:12px}
    .reader-toolbar{display:flex;justify-content:space-between;align-items:center;gap:8px;width:100%;padding-bottom:10px;margin-bottom:12px;border-bottom:1px solid var(--border);flex-shrink:0}
    .reader-controls{display:flex;gap:5px;align-items:center;flex-shrink:0;margin-left:auto}
    .reader-article-title{display:block;width:100%;max-width:100%;font-size:calc(var(--reader-font-size, .98rem) * 1.24);font-weight:700;line-height:1.38;color:var(--bold);margin:0 0 14px 0;white-space:normal;word-break:normal;overflow-wrap:break-word;hyphens:none;-webkit-hyphens:none}
    .modal-body{overflow-y:auto;flex-grow:1;font-size:.9rem}
    .reader-content{font-size:var(--reader-font-size, .98rem);line-height:1.68;color:var(--text);padding-right:4px;transition:font-size .12s ease}
    .reader-content p{margin-bottom:14px}
    .reader-content h3{display:block;width:100%;color:var(--bold);font-size:calc(var(--reader-font-size, .98rem) * 1.12);line-height:1.38;margin:18px 0 8px;white-space:normal;word-break:normal;overflow-wrap:break-word;hyphens:none;-webkit-hyphens:none}
    .reader-content blockquote{border-left:3px solid var(--accent);padding-left:12px;color:var(--muted);margin:12px 0;font-style:italic}
    .reader-thumb{width:100%;max-height:280px;object-fit:cover;border-radius:8px;margin-bottom:16px}
    .reader-nav-pos{font-size:.75rem;color:var(--muted);font-variant-numeric:tabular-nums;min-width:34px;text-align:center}
    .modal-row{display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-bottom:1px solid var(--border);gap:12px}
    .btn, .btn-open-all{
      background:var(--card);border:1px solid var(--border);border-radius:6px;color:var(--text);
      font-size:1.0rem;line-height:1.2;padding:6px 10px;cursor:pointer;flex-shrink:0;
      display:inline-flex;align-items:center;justify-content:center;box-sizing:border-box;
      user-select:none;-webkit-user-select:none;gap:4px;
    }
    .btn:disabled{opacity:.3;cursor:default}
    .btn.active{background:var(--accent-dim);border-color:var(--accent);color:var(--accent)}
    .btn.bm-active{background:rgba(234,179,8,.15);border-color:#eab308;color:#eab308}
    .btn-open-all{background:var(--accent);border-color:var(--accent);color:#fff;font-size:.85rem;font-weight:600;display:none;white-space:nowrap}
    .btn-action{width:100%;background:var(--accent);color:#fff;border:none;padding:12px;border-radius:6px;font-weight:600;cursor:pointer;margin-top:14px}
    .sidebar-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,.65);z-index:110}
    .sidebar{width:290px;background:var(--sidebar);border-right:1px solid var(--border);display:flex;flex-direction:column;flex-shrink:0;z-index:120;transition:all .25s ease;overflow:hidden;white-space:nowrap}
    .sidebar.collapsed{width:0!important;border:none!important;visibility:hidden}
    .sidebar-header{padding:16px 20px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center}
    .source-list{list-style:none;padding:12px;overflow-y:auto;flex-grow:1}
    .sidebar-section-title{font-size:.72rem;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);padding:14px 14px 6px;margin-top:6px;border-top:1px solid var(--border)}
    .source-btn{width:100%;text-align:left;padding:10px 14px;margin-bottom:4px;border-radius:6px;background:transparent;border:none;color:var(--muted);font-size:.85rem;font-weight:500;cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:8px}
    .source-btn:hover,.source-btn.active{background:var(--accent-dim);color:var(--accent);font-weight:600}
    .badge-group{display:inline-flex;align-items:center;gap:4px}
    .badge{background:var(--border);padding:2px 7px;border-radius:10px;font-size:.7rem;color:var(--muted);font-weight:500}
    .badge-new{background:var(--accent);color:#fff;font-weight:700}
    .source-btn.active .badge{background:rgba(255,255,255,.15);color:var(--text)}
    .sidebar-footer{padding:16px;border-top:1px solid var(--border)}
    .nav-link{display:block;text-align:center;color:var(--accent);text-decoration:none;font-size:.82rem;font-weight:600;padding:8px;border-radius:6px;background:var(--accent-dim);margin-bottom:8px}
    
    .main{
      flex-grow:1;
      overflow-y:auto;
      position:relative;
      overscroll-behavior-y:none;
      -webkit-overflow-scrolling:touch;
      scrollbar-width: auto;
      scrollbar-color: var(--accent) var(--border);
    }
    .main::-webkit-scrollbar{width:8px}
    .main::-webkit-scrollbar-track{background:var(--card)}
    .main::-webkit-scrollbar-thumb{background:var(--accent);border-radius:4px}
    .main::-webkit-scrollbar-thumb:hover{background:var(--bold)}
    .stream-header{position:sticky;top:0;z-index:50;background:rgba(18,20,24,.55);backdrop-filter:blur(20px);border-bottom:1px solid var(--border);padding:10px 16px;display:flex;justify-content:space-between;align-items:center;gap:12px;transition:transform .28s ease}
    .stream-header.header-hidden{transform:translateY(-100%)}
    [data-theme="light"] .stream-header{background:rgba(248,250,252,.65)}
    .header-left{display:flex;align-items:center;gap:12px;flex-shrink:0;min-width:0}
    .header-title-group{display:flex;flex-direction:column;gap:2px}
    .stream-header h2{font-size:1.15rem;font-weight:700;color:var(--bold);white-space:nowrap;cursor:pointer}
    .stream-header h2:hover{color:var(--accent)}
    .header-meta{display:flex;align-items:center;gap:6px;font-size:.8rem;color:var(--muted);white-space:nowrap}
    .header-right{display:flex;align-items:center;gap:6px;flex-grow:1;justify-content:flex-end;max-width:680px;flex-wrap:nowrap}
    .search-wrap{position:relative;flex:1 1 140px;min-width:65px;display:flex;align-items:center;gap:4px}
    .search-toggle-btn{background:var(--card);border:1px solid var(--border);color:var(--accent);padding:0 8px;border-radius:6px;font-size:.82rem;font-weight:700;cursor:pointer;height:34px;flex-shrink:0;display:inline-flex;align-items:center;justify-content:center;transition:all .15s}
    .search-toggle-btn.exclude{background:rgba(239,68,68,.15);border-color:#ef4444;color:#ef4444}
    .search-input{background:var(--card);border:1px solid var(--border);color:var(--text);padding:6px 26px 6px 10px;border-radius:6px;font-size:.85rem;outline:none;width:100%;height:34px}
    .search-input:focus{border-color:var(--accent)}
    .search-clear{position:absolute;right:6px;background:none;border:none;color:var(--muted);font-size:1.05rem;cursor:pointer;display:none;padding:0 4px;line-height:1}
    .search-clear:hover{color:var(--text)}
    mark.hl{background:rgba(234,179,8,.28);color:var(--bold);border-radius:3px;padding:0 2px}
    
    .ptr-box{position:fixed;top:8px;left:0;right:0;height:0;overflow:hidden;display:flex;align-items:center;justify-content:center;z-index:60;pointer-events:none;transition:height .15s ease}
    .ptr-content{background:var(--card);border:1px solid var(--border);border-radius:24px;padding:6px 16px;display:inline-flex;align-items:center;gap:8px;font-size:.82rem;font-weight:600;color:var(--text);box-shadow:0 6px 18px rgba(0,0,0,.4);transition:border-color .15s, color .15s}
    .ptr-content.dispatch{border-color:var(--accent);color:var(--accent)}
    .ptr-icon{display:inline-block;transition:transform .15s ease}

    .cards-grid{padding:14px 16px calc(24px + env(safe-area-inset-bottom,0px));display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
    .seen-divider{
      grid-column:1 / -1;display:flex;align-items:center;gap:12px;color:var(--muted);
      font-size:.76rem;font-weight:600;text-transform:uppercase;letter-spacing:.05em;margin:6px 0;
    }
    .seen-divider::before, .seen-divider::after{content:"";flex:1;height:1px;background:var(--border)}
    .feed-card{
      background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px;
      display:flex;flex-direction:column;justify-content:space-between;
      transition:transform .15s ease, background .15s ease, border-color .15s ease, box-shadow .15s ease;
      content-visibility:auto;contain-intrinsic-size:0 150px;touch-action:pan-y;
    }
    .feed-card:hover{transform:translateY(-2px);background:var(--hover)}
    .feed-card.kb-focus{border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-dim)}
    .feed-card.swipe-bm{border-color:#eab308;box-shadow:0 0 12px rgba(234,179,8,.25)}
    .feed-card.swipe-rd{border-color:var(--accent);box-shadow:0 0 12px var(--accent-dim)}
    .unread-dot-btn{background:none;border:none;padding:4px;margin:-4px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;width:24px;height:24px;border-radius:50%;flex-shrink:0}
    .unread-dot-btn:hover{background:var(--hover)}
    .unread-dot{width:8px;height:8px;border-radius:50%;background:var(--accent);box-shadow:0 0 8px var(--accent);transition:all .2s}
    .feed-card.seen .unread-dot{background:var(--muted);box-shadow:none;opacity:.55}
    .feed-card.read .unread-dot{background:transparent;box-shadow:none;border:1.5px solid var(--muted);opacity:.35}
    .feed-card.read .feed-title{color:var(--muted)}
    .action-icon-btn{
      background:none;border:1px solid transparent;padding:3px 6px;border-radius:6px;
      cursor:pointer;font-size:.95rem;opacity:.55;transition:all .15s;
      display:inline-flex;align-items:center;justify-content:center;min-width:28px;min-height:26px;flex-shrink:0;
    }
    .action-icon-btn:hover{opacity:1;background:var(--hover);border-color:var(--border);transform:scale(1.08)}
    .action-icon-btn.has-offline{opacity:.9;color:var(--accent)}
    .feed-card.bookmarked .bookmark-btn{opacity:1;filter:drop-shadow(0 0 4px rgba(234,179,8,.6))}
    .feed-meta{display:flex;align-items:center;gap:6px;font-size:.76rem;margin-bottom:8px;flex-wrap:wrap;min-height:26px}
    .feed-source{
      color:var(--accent);font-weight:600;background:none;border:none;padding:2px 6px;margin:-2px -4px;
      border-radius:5px;cursor:pointer;font-family:inherit;font-size:inherit;transition:background .15s, color .15s;
      display:inline-flex;align-items:center;white-space:nowrap;flex-shrink:0;
    }
    .feed-source:hover{background:var(--accent-dim);color:var(--bold);text-decoration:underline}
    .feed-time{
      color:var(--muted);font-size:.73rem;background:none;border:none;padding:2px 5px;margin:-2px -3px;
      border-radius:5px;cursor:pointer;font-family:inherit;transition:all .15s;white-space:nowrap;flex-shrink:0;
    }
    .feed-time:hover{color:var(--text);background:var(--hover);text-decoration:underline}
    .feed-others{color:var(--muted);font-size:.72rem}
    .other-src-link{color:var(--muted);text-decoration:underline;text-decoration-color:var(--border);transition:color .15s}
    .other-src-link:hover{color:var(--link);text-decoration-color:var(--link)}
    .feed-title{font-size:1.02rem;font-weight:600;color:var(--bold);text-decoration:none;line-height:1.4;margin-bottom:8px}
    .feed-title:hover{color:var(--link);text-decoration:underline}
    .feed-summary{font-size:.86rem;color:var(--muted);line-height:1.45;margin-bottom:12px}
    .feed-summary strong{color:var(--bold);font-weight:600}
    .feed-thumb{width:100%;height:150px;object-fit:cover;border-radius:6px;margin-top:auto}
    .meta-clickable{color:var(--accent);cursor:pointer}
    .meta-clickable:hover{text-decoration:underline}
    .toast-container{position:fixed;bottom:20px;right:20px;z-index:1000;display:none;max-width:380px;background:var(--sidebar);border:1px solid var(--border);border-radius:10px;padding:12px 16px;box-shadow:0 8px 24px rgba(0,0,0,.45);font-size:.85rem;color:var(--text);align-items:center;gap:12px;animation:slideUp .25s ease}
    @keyframes slideUp{from{transform:translateY(20px);opacity:0}to{transform:translateY(0);opacity:1}}
    @keyframes spin{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}
    .spin{display:inline-block;animation:spin 1.2s linear infinite}
    .toast-link{color:inherit;text-decoration:none;display:inline-flex;align-items:center;gap:6px}
    .toast-link:hover{text-decoration:underline;color:var(--link)}
    .toast-container a{color:var(--link);text-decoration:none;font-weight:600}
    .toast-close{background:none;border:none;color:var(--muted);font-size:1.2rem;cursor:pointer;padding:0 4px}
    @media (max-width:768px){
      .sidebar{position:fixed;inset:0 auto 0 0;transform:translateX(-100%);box-shadow:4px 0 24px rgba(0,0,0,.6)}
      .sidebar.open{transform:translateX(0);visibility:visible!important;width:290px!important}
      .sidebar-backdrop.open{display:block}
      .stream-header{padding:8px 10px;flex-direction:column;align-items:stretch;gap:8px}
      .header-left{width:100%}
      .stream-header h2{font-size:1rem;white-space:normal}
      .header-meta{font-size:.75rem;flex-wrap:wrap}
      .header-right{width:100%;max-width:100%;display:flex;gap:5px;flex-wrap:nowrap;justify-content:space-between}
      .search-wrap{flex:1 1 auto;min-width:55px}
      .btn, .btn-open-all{padding:6px 7px;font-size:.82rem;height:34px}
      .btn-open-all{font-size:.75rem}
      .cards-grid{grid-template-columns:1fr;gap:8px;padding:8px 8px calc(24px + env(safe-area-inset-bottom,0px))}
      .feed-card{padding:14px}
      .modal-overlay{padding:8px}
      .modal-card.reader-modal{padding:14px;max-height:94vh}
      .reader-controls .btn{padding:4px 8px;height:30px;font-size:.82rem}
      .toast-container{left:12px;right:12px;bottom:calc(16px + env(safe-area-inset-bottom,0px));max-width:none}
    }



    /* === News-Hub v74 Unified CSS Start === */
    :root{
      --m3-spring:cubic-bezier(0.34,1.56,0.64,1);
      --m3-ease:cubic-bezier(0.2,0,0,1);
      --m3-tint:rgba(46,204,113,0.15);
      --m3-tint-strong:rgba(46,204,113,0.32);
    }




    html[data-v74-amoled="1"]{--bg:#000;--card:#0a0a0a;--surface:#0a0a0a;--border:#1e1e1e}
    html[data-v74-amoled="1"] body,html[data-v74-amoled="1"] .main{background:#000!important}

    /* Enge Abstände & M3-Karten */
    .main,main,.content,#content{padding:6px 8px!important}
    .feed-grid,#feed-container,#feed,.cards-grid{gap:8px!important;padding:6px 8px!important}
    .main .feed-grid,.main #feed-container,.main #feed,.main .cards-grid,
    main .feed-grid,main #feed-container,main #feed,main .cards-grid,
    .content .feed-grid,.content #feed-container,#content .feed-grid,#content #feed-container{padding:4px 0 0 0!important}

    .feed-card{
      content-visibility:auto;contain-intrinsic-size:0 190px;
      border-radius:12px!important;padding:8px 10px!important;margin:0!important;gap:4px!important;
      border:1px solid rgba(127,127,127,0.14)!important;
      box-shadow:0 1px 2px rgba(0,0,0,0.05),0 3px 10px rgba(0,0,0,0.03);
      transition:transform .24s var(--m3-spring),box-shadow .24s var(--m3-ease),border-color .2s ease,opacity .2s ease,filter .2s ease!important;
    }
    html[data-theme="dark"] .feed-card{border-color:rgba(255,255,255,0.06)!important;box-shadow:0 1px 6px rgba(0,0,0,0.22)}
    html[data-v74-amoled="1"] .feed-card{border-color:#1f1f1f!important;box-shadow:none!important}
    .feed-card.v74-kbd-focus{outline:2px solid var(--accent,#3b82f6);outline-offset:2px}
    .feed-card:active{transform:scale(0.988)!important}
    @media (hover:hover){
      .feed-card:hover{transform:translateY(-2px);border-color:var(--m3-tint-strong)!important;box-shadow:0 6px 18px rgba(0,0,0,0.12)}
      html[data-theme="dark"] .feed-card:hover{box-shadow:0 8px 20px rgba(0,0,0,0.38)}
    }
    .feed-card .card-body,.feed-card .card-content,.feed-card .feed-card-body,.feed-card .card-inner{padding:0!important;margin:0!important;gap:4px!important}
    .feed-card .card-header,.feed-card .card-meta,.feed-card .meta,.feed-card .source-row{padding:0!important;margin:0 0 2px 0!important}
    .feed-card h3,.feed-card .card-title,.feed-card a.title{letter-spacing:-0.02em;font-weight:680;line-height:1.25;margin:2px 0 3px 0!important;padding:0!important}
    .feed-card p,.feed-card .card-summary,.feed-card .summary{line-height:1.35;margin:0!important;padding:0!important}
    .feed-card img{border-radius:8px!important;max-height:155px;object-fit:cover;margin:5px 0 0 0!important;transition:transform .35s var(--m3-ease),opacity .25s ease!important}
    mark.v74-hl{background:var(--m3-tint-strong)!important;color:inherit;padding:0 3px;border-radius:4px}

    /* Kompaktliste */
    body.v74-compact .feed-grid,body.v74-compact #feed-container,body.v74-compact #feed,body.v74-compact .cards-grid{display:flex!important;flex-direction:column!important;gap:4px!important}
    body.v74-compact .feed-card{display:flex!important;flex-direction:row!important;align-items:center!important;gap:8px!important;padding:5px 8px!important;border-radius:10px!important;min-height:0!important;contain-intrinsic-size:0 72px}
    body.v74-compact .feed-card img{width:64px!important;height:48px!important;max-height:46px;object-fit:cover!important;border-radius:6px!important;flex-shrink:0!important;margin:0!important}
    body.v74-compact .feed-card p,body.v74-compact .feed-card .card-summary,body.v74-compact .feed-card .summary{display:none!important}

    /* Reader */
    #reader-body,.reader-body,.reader-content{max-width:65ch;margin:0 auto;line-height:1.68;touch-action:pan-y}
    .v74-serif #reader-body,.v74-serif .reader-body,.v74-serif .reader-content{font-family:Georgia,'Times New Roman',serif!important}
    .v74-sepia,.v74-sepia .reader-modal-content,.v74-sepia .modal-content,.v74-sepia .v74-bottom-bar{background:#f4ecd8!important;color:#3b2f1e!important;border-color:#d8cbb0!important}
    .v74-sepia a{color:#8b4513!important}
    #reader-body blockquote,.reader-body blockquote{border-left:3px solid var(--accent);background:var(--m3-tint);padding:8px 12px;border-radius:0 10px 10px 0;margin:12px 0}
    #v74-progress{position:sticky;top:0;left:0;height:3px;width:0%;background:var(--accent,#3b82f6);box-shadow:0 0 10px var(--m3-tint-strong);z-index:1002;transition:width 60ms linear;border-radius:2px}
    .v74-reader-bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:8px 0 10px;margin-bottom:10px;border-bottom:1px solid var(--border);font-size:13px}
    .v74-btn{background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:999px;padding:4px 10px;cursor:pointer;font-size:13px;font-weight:600;display:inline-flex;align-items:center;justify-content:center;transition:border-radius .22s var(--m3-spring),transform .16s var(--m3-spring),background .16s ease,border-color .16s ease}
    .v74-btn:active{transform:scale(0.93)}
    .v74-btn:hover,.v74-btn.active{border-color:var(--accent);color:var(--accent)}
    .v74-btn.active{border-radius:10px;background:var(--m3-tint)}
    .v74-meta{margin-left:auto;opacity:0.75;font-size:12px;display:inline-flex;align-items:center;gap:4px}
    .v74-meta .v74-svg{width:14px;height:14px}
    .v74-bottom-bar{position:sticky;bottom:0;left:0;right:0;display:flex;justify-content:space-around;align-items:center;gap:6px;padding:8px 6px calc(8px + env(safe-area-inset-bottom,0px));margin-top:16px;background:var(--card);border-top:1px solid var(--border);border-radius:16px 16px 0 0;backdrop-filter:blur(10px);z-index:1001}
    .v74-bottom-bar button{flex:1;background:transparent;color:inherit;border:1px solid var(--border);border-radius:999px;padding:7px 4px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;transition:border-radius .22s var(--m3-spring),transform .16s var(--m3-spring),background .16s ease}
    .v74-bottom-bar button:active{transform:scale(0.93)}
    .v74-bottom-bar button.active{border-radius:11px;border-color:var(--accent);color:var(--accent);background:var(--m3-tint)}

    /* Suchzeile & Shape-Morphing-Buttons */
    .v74-search-row{backdrop-filter:blur(14px) saturate(150%);-webkit-backdrop-filter:blur(14px) saturate(150%)}
    .v74-search-inp{border-radius:999px!important;height:32px!important;transition:border-color .18s ease,box-shadow .18s ease!important}
    .v74-search-inp:focus{border-color:var(--accent)!important;box-shadow:0 0 0 3px var(--m3-tint)!important;outline:none!important}
    .v74-desk-btn,.v74-search-row button:not(#v74-fab-btn){display:inline-flex;align-items:center;justify-content:center;gap:5px;border-radius:999px!important;transition:border-radius .24s var(--m3-spring),transform .18s var(--m3-spring),background .18s ease,border-color .18s ease,color .18s ease!important}
    .v74-desk-btn:active,.v74-search-row button:active{transform:scale(0.94)}
    .v74-desk-btn.active,.v74-search-row button.active{border-radius:10px!important;background:var(--m3-tint)!important;border-color:var(--accent)!important;color:var(--accent)!important}

    /* SVG-Icons & Status-Dots */
    .v74-svg{display:block;width:18px;height:18px;flex-shrink:0}
    .v74-ico{display:inline-flex;align-items:center;justify-content:center;vertical-align:-0.18em;line-height:1;flex-shrink:0}
    .v74-ico .v74-svg{width:16px;height:16px}
    .v74-search-row button .v74-ico .v74-svg{width:18px;height:18px}
    .active .v74-ico-bookmark .v74-svg,.bookmarked .v74-ico-bookmark .v74-svg,.saved .v74-ico-bookmark .v74-svg{fill:currentColor}
    .v74-ico-ok{color:#22c55e}.v74-ico-err{color:#ef4444}.v74-ico-warn{color:#f59e0b}
    .v74-ico-bolt,.v74-ico-rocket{color:var(--accent,#3b82f6)}
    .v74-ico-spin .v74-svg{color:var(--accent,#3b82f6);animation:v74spin .85s linear infinite}
    @keyframes v74spin{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}
    .v74-dot{display:inline-block;width:9px;height:9px;border-radius:50%;vertical-align:middle;margin-right:2px;flex-shrink:0}
    .v74-dot-green{background:#22c55e;box-shadow:0 0 6px rgba(34,197,94,0.45)}
    .v74-dot-yellow{background:#eab308;box-shadow:0 0 6px rgba(234,179,8,0.45)}
    .v74-dot-orange{background:#f97316;box-shadow:0 0 6px rgba(249,115,22,0.45)}
    .v74-dot-red{background:#ef4444;box-shadow:0 0 6px rgba(239,68,68,0.45)}
    .v74-dot-gray{background:#94a3b8}

    /* Mobile FAB & Menü */
    #v74-desktop-bar{display:none}
    #v74-fab-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,0.34);backdrop-filter:blur(2px);z-index:900}
    #v74-fab-backdrop.open{display:block}
    #v74-fab-wrap{position:fixed;right:16px;bottom:calc(16px + env(safe-area-inset-bottom,0px));z-index:910;display:flex;flex-direction:column;align-items:flex-end;gap:10px}
    #v74-fab-btn{width:48px;height:48px;border-radius:16px;background:var(--card);color:var(--text);border:1px solid var(--m3-tint-strong);box-shadow:0 6px 20px rgba(0,0,0,0.28),0 0 0 1px var(--m3-tint);cursor:pointer;display:flex;align-items:center;justify-content:center;transition:border-radius .28s var(--m3-spring),transform .28s var(--m3-spring),background .2s ease,border-color .2s ease,color .2s ease}
    #v74-fab-btn .v74-svg{width:22px;height:22px}
    #v74-fab-btn:active{transform:scale(0.92)}
    #v74-fab-wrap.open #v74-fab-btn{border-radius:50%;background:var(--m3-tint);border-color:var(--accent);color:var(--accent);transform:rotate(90deg) scale(0.96)}
    #v74-fab-menu{display:none;flex-direction:column;gap:4px;min-width:244px;max-width:min(290px,calc(100vw - 32px));max-height:74vh;overflow-y:auto;padding:8px;border-radius:20px;background:var(--card);border:1px solid var(--m3-tint-strong);backdrop-filter:blur(18px) saturate(160%);-webkit-backdrop-filter:blur(18px) saturate(160%);box-shadow:0 14px 36px rgba(0,0,0,0.38)}
    #v74-fab-wrap.open #v74-fab-menu{display:flex;animation:v74pop .24s var(--m3-spring)}
    @keyframes v74pop{from{opacity:0;transform:translateY(12px) scale(0.92)}to{opacity:1;transform:translateY(0) scale(1)}}
    .v74-menu-sec{font-size:10px;font-weight:700;letter-spacing:0.07em;text-transform:uppercase;opacity:0.55;padding:6px 8px 2px}
    .v74-menu-sep{height:1px;background:var(--border);margin:4px;opacity:0.8}
    .v74-menu-item{width:100%;display:flex;align-items:center;gap:10px;padding:9px 10px;border-radius:11px;border:1px solid transparent;background:transparent;color:var(--text);font-size:13.5px;font-weight:500;cursor:pointer;text-align:left;transition:background .16s ease,border-color .16s ease,transform .16s var(--m3-spring)}
    .v74-menu-item:hover{background:rgba(127,127,127,0.12)}
    .v74-menu-item:active{transform:scale(0.97)}
    .v74-menu-item.active{border-color:var(--accent);color:var(--accent);background:var(--m3-tint)}
    .v74-menu-ico{width:24px;height:24px;display:inline-flex;align-items:center;justify-content:center;flex-shrink:0}
    .v74-menu-ico .v74-svg{width:19px;height:19px}
    .v74-menu-lbl{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .v74-menu-pill{font-size:11px;font-weight:600;opacity:0.78;padding:2px 7px;border-radius:999px;border:1px solid var(--border);flex-shrink:0}
    .v74-menu-item.active .v74-menu-pill{border-color:var(--accent);opacity:1}

    /* Mobil (<= 768px) */
    @media (max-width: 768px){
      .main,main,.content,#content,header,.header,.topbar,.top-bar{padding:4px 5px!important}
      .feed-grid,#feed-container,#feed,.cards-grid{gap:5px!important;padding:4px 5px!important}
      .main .feed-grid,.main #feed-container,.main #feed,.main .cards-grid,
      main .feed-grid,main #feed-container,main #feed,main .cards-grid{padding:4px 0 0 0!important}
      .feed-card{padding:7px 9px!important;border-radius:11px!important}
      .feed-card img{max-height:165px;margin-top:4px!important}
      body.v74-compact .feed-card{padding:5px 7px!important}
      .v74-search-row{display:flex!important;align-items:center!important;gap:6px!important;width:100%!important;flex-wrap:nowrap!important}
      .v74-search-box{display:flex!important;align-items:center!important;flex:1 1 0!important;min-width:0!important}
      .v74-search-inp{flex:1 1 auto!important;width:100%!important;min-width:0!important}
      .v74-search-row button{font-size:14.5px!important}
      #toast,.toast,.toast-msg,#status-toast,#action-toast,#workflow-toast,[id*="toast"],[class*="toast"],#v74-undo-toast{
        bottom:calc(16px + env(safe-area-inset-bottom,0px))!important;left:16px!important;right:auto!important;
        transform:none!important;width:auto!important;max-width:calc(100vw - 92px)!important;box-sizing:border-box!important;z-index:2000!important;
      }
    }

    /* Desktop (>= 769px): einzeilige Kopfzeile ohne Abschneiden */
    @media (min-width: 769px){
      #v74-fab-wrap,#v74-fab-backdrop{display:none!important}
      .v74-header-flex{display:flex!important;align-items:center!important;justify-content:space-between!important;gap:10px!important;flex-wrap:nowrap!important;padding:4px 0 6px 0!important}
      .v74-title-block{flex:0 0 auto!important;min-width:0!important}
      .v74-search-row{display:flex!important;align-items:center!important;justify-content:flex-end!important;gap:5px!important;flex:1 1 auto!important;min-width:0!important;width:auto!important;max-width:none!important;overflow:visible!important;flex-wrap:nowrap!important}
      .v74-search-row > *{flex-shrink:0;width:auto!important;max-width:none!important}
      .v74-search-box{display:flex!important;align-items:center!important;flex:1 1 180px!important;min-width:130px!important;max-width:420px!important}
      .v74-search-inp{flex:1 1 auto!important;min-width:80px!important;width:100%!important}
      .v74-search-row button:not(.v74-desk-btn){font-size:14px!important;min-height:32px}
      #v74-desktop-bar{display:inline-flex!important;align-items:center;gap:4px;flex-wrap:nowrap!important;flex-shrink:0}
      .v74-desk-btn{height:32px;min-width:34px;padding:0 9px;border:1px solid var(--border);background:var(--card);color:var(--text);cursor:pointer;white-space:nowrap;line-height:1}
      .v74-desk-btn:hover{border-color:var(--accent);color:var(--accent)}
      #v74-undo-toast{bottom:24px}
    }

    /* Skeleton & Undo-Toast */
    .v74-skel-wrap{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:8px;padding:6px 8px}
    .v74-skel{height:200px;border-radius:12px;background:linear-gradient(90deg,var(--card) 25%,var(--border) 50%,var(--card) 75%);background-size:200% 100%;animation:v74shimmer 1.2s infinite}
    @keyframes v74shimmer{0%{background-position:200% 0}100%{background-position:-200% 0}}
    #v74-undo-toast{position:fixed;bottom:calc(16px + env(safe-area-inset-bottom,0px));left:50%;transform:translateX(-50%);background:var(--card);color:var(--text);border:1px solid var(--accent);border-radius:999px;padding:8px 14px;display:flex;align-items:center;gap:10px;z-index:2000;box-shadow:0 4px 16px rgba(0,0,0,0.35);font-size:13px}
    #v74-undo-toast button{background:var(--accent);color:#fff;border:none;border-radius:999px;padding:4px 10px;cursor:pointer;font-weight:600}

    @media (prefers-reduced-motion:reduce){
      .feed-card,.feed-card img,.v74-desk-btn,#v74-fab-btn,#v74-fab-menu,.v74-menu-item,.v74-btn,.v74-bottom-bar button,.v74-ico-spin .v74-svg{transition:none!important;animation:none!important;transform:none!important}
    }
    
    /* === News-Hub v75 Build-Status CSS Start === */
    [data-v75-act="refresh"],#v74-fab-btn{position:relative}
    .v79-refresh-wrap{display:inline-flex;align-items:center;flex-shrink:0}
    .v79-desk-txt{display:none;font-size:12px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
    .v79-log-link{
      display:none;align-items:center;justify-content:center;
      height:32px;padding:0 8px;font-size:12px;font-weight:700;text-decoration:none;
      border:1px solid var(--border);border-left:1px solid rgba(127,127,127,0.22);
      border-radius:0 999px 999px 0;color:inherit;background:var(--card);
      transition:background .16s ease,color .16s ease,border-color .16s ease;
    }
    .v79-log-link:hover{filter:brightness(1.15)}
    .v79-refresh-wrap[data-build-state] .v74-desk-btn{
      border-radius:999px 0 0 999px!important;
      border-right:none!important;
      padding:0 8px 0 9px!important;
      gap:5px!important;
    }
    .v79-refresh-wrap[data-build-state] .v79-log-link{display:inline-flex}
    .v79-refresh-wrap[data-build-state="running"] .v79-log-link{border-color:var(--accent);color:var(--accent);background:var(--m3-tint)}
    .v79-refresh-wrap[data-build-state="ready"] .v79-log-link{border-color:#22c55e;color:#22c55e;background:rgba(34,197,94,0.14)}
    .v79-refresh-wrap[data-build-state="error"] .v79-log-link{border-color:#ef4444;color:#ef4444;background:rgba(239,68,68,0.14)}

    .v79-mob-row{display:flex;align-items:center;gap:4px;width:100%}
    .v79-mob-row .v74-menu-item{flex:1;min-width:0}
    .v79-mob-log{
      display:none;align-items:center;justify-content:center;flex-shrink:0;
      width:34px;height:36px;border-radius:11px;text-decoration:none;
      font-size:14px;font-weight:700;border:1px solid var(--border);color:var(--text);background:transparent;
    }
    .v79-mob-row[data-build-state] .v79-mob-log{display:inline-flex}
    .v79-mob-row[data-build-state="running"] .v79-mob-log{border-color:var(--accent);color:var(--accent);background:var(--m3-tint)}
    .v79-mob-row[data-build-state="ready"] .v79-mob-log{border-color:#22c55e;color:#22c55e;background:rgba(34,197,94,0.14)}
    .v79-mob-row[data-build-state="error"] .v79-mob-log{border-color:#ef4444;color:#ef4444;background:rgba(239,68,68,0.14)}

    [data-v75-act="refresh"][data-build-state="running"]{border-color:var(--accent)!important;color:var(--accent)!important;background:var(--m3-tint)!important}
    [data-v75-act="refresh"][data-build-state="running"] .v74-svg{animation:v74spin 1s linear infinite}
    [data-v75-act="refresh"][data-build-state="ready"]{border-color:#22c55e!important;color:#22c55e!important;background:rgba(34,197,94,0.14)!important}
    [data-v75-act="refresh"][data-build-state="error"]{border-color:#ef4444!important;color:#ef4444!important;background:rgba(239,68,68,0.14)!important}

    #v74-fab-btn[data-build-state="running"]::after,
    #v74-fab-btn[data-build-state="ready"]::after,
    #v74-fab-btn[data-build-state="error"]::after{
      content:"";position:absolute;top:2px;right:2px;width:9px;height:9px;border-radius:50%;
      border:2px solid var(--card);pointer-events:none;
    }
    #v74-fab-btn[data-build-state="ready"]::after{background:#22c55e;box-shadow:0 0 8px rgba(34,197,94,0.7)}
    #v74-fab-btn[data-build-state="running"]::after{background:var(--accent);animation:v75pulse 1.2s ease-in-out infinite}
    #v74-fab-btn[data-build-state="error"]::after{background:#ef4444}
    @keyframes v75pulse{0%,100%{transform:scale(0.85);opacity:.65}50%{transform:scale(1.2);opacity:1}}
    @media (prefers-reduced-motion:reduce){
      [data-v75-act="refresh"][data-build-state="running"] .v74-svg,#v74-fab-btn[data-build-state="running"]::after{animation:none!important}
    }
    /* === News-Hub v75 Build-Status CSS End === */

    
    /* === News-Hub v76 UI CSS Start === */
    .feed-card p.feed-summary,.feed-card .card-summary,.feed-card .summary{
      display:-webkit-box;
      -webkit-line-clamp:3;
      -webkit-box-orient:vertical;
      overflow:hidden;
      text-overflow:ellipsis;
    }
    .v76-tr-badge{
      display:inline-flex;align-items:center;justify-content:center;
      font-size:10px;font-weight:700;letter-spacing:0.04em;line-height:1;
      padding:2px 5px;border-radius:999px;cursor:pointer;flex-shrink:0;
      border:1px solid var(--m3-tint-strong);background:var(--m3-tint);color:var(--accent);
      transition:transform .16s var(--m3-spring),background .16s ease,color .16s ease;
    }
    .v76-tr-badge:active{transform:scale(0.92)}
    .v76-tr-badge.orig{background:var(--card);border-color:var(--border);color:var(--muted)}
    /* === News-Hub v76 UI CSS End === */

    
    /* === News-Hub v77 Reader CSS Start === */
    #v74-bottom-bar,#v74-progress,#reader-font-btn{display:none!important}
    #reader-card{width:min(760px,94vw)!important;max-width:760px!important;max-height:92vh!important;padding:14px 16px!important}
    #reader-card .reader-toolbar{padding-bottom:8px!important;margin-bottom:6px!important;gap:6px!important}
    #reader-card .v74-reader-bar{
      display:flex!important;align-items:center!important;flex-wrap:nowrap!important;
      overflow-x:auto!important;scrollbar-width:none;gap:5px!important;
      padding:2px 0 8px!important;margin-bottom:8px!important;flex-shrink:0!important;
    }
    #reader-card .v74-reader-bar::-webkit-scrollbar{display:none}
    #reader-card .v74-btn{height:28px!important;padding:0 8px!important;font-size:12px!important;white-space:nowrap!important;flex-shrink:0!important}
    #reader-card .v74-btn .v74-svg{width:15px!important;height:15px!important}
    #reader-card .v74-meta{white-space:nowrap!important;flex-shrink:0!important;padding-left:4px}
    #reader-body{max-width:100%!important;width:100%!important;padding-right:2px!important}
    #reader-card > div:last-child{margin-top:8px!important;padding-top:8px!important;gap:8px!important}
    #reader-card > div:last-child > button{display:none!important}
    #reader-orig-link{padding:9px 12px!important;font-size:0.88rem!important;white-space:nowrap!important;border-radius:10px!important}
    .v74-sepia #reader-card,#reader-card.v74-sepia{background:#f4ecd8!important;color:#3b2f1e!important;border-color:#d8cbb0!important}
    .v74-sepia #reader-card .reader-article-title,.v74-sepia #reader-card h3{color:#2b2115!important}

    @media (max-width: 768px){
      #reader-modal{padding:0!important;align-items:stretch!important;justify-content:stretch!important}
      #reader-card{
        width:100vw!important;max-width:100vw!important;
        height:100dvh!important;max-height:100dvh!important;
        border-radius:0!important;border:none!important;
        padding:10px 12px calc(10px + env(safe-area-inset-bottom,0px))!important;
      }
      #reader-card .reader-thumb{max-height:200px!important;margin-bottom:10px!important}
      #reader-card .reader-article-title{margin-bottom:10px!important}
    }
    /* === News-Hub v77 Reader CSS End === */

    
    /* === News-Hub v78 CardStatus CSS Start === */
    .feed-card.seen,
    .feed-card.read,
    .feed-card.is-read,
    .feed-card.bookmarked{
      opacity:1!important;
      filter:none!important;
    }
    .feed-card.seen .feed-title,
    .feed-card.read .feed-title,
    .feed-card.is-read .feed-title,
    .feed-card.bookmarked .feed-title{
      color:var(--bold)!important;
    }
    .feed-card.bookmarked .bookmark-btn{
      filter:none!important;
    }
    .feed-card .unread-dot{
      width:9px!important;
      height:9px!important;
      border-radius:50%!important;
      border:none!important;
      opacity:1!important;
      background:#22c55e!important;
      box-shadow:0 0 6px rgba(34,197,94,0.45)!important;
      transition:background .18s ease,box-shadow .18s ease!important;
    }
    .feed-card.seen .unread-dot,
    .feed-card.read .unread-dot,
    .feed-card.is-read .unread-dot{
      background:#94a3b8!important;
      box-shadow:none!important;
      opacity:0.85!important;
    }
    .feed-card.bookmarked .unread-dot{
      background:#ef4444!important;
      box-shadow:0 0 6px rgba(239,68,68,0.5)!important;
      opacity:1!important;
    }
    /* === News-Hub v78 CardStatus CSS End === */

    /* === News-Hub v74 Unified CSS End === */

  </style>
</head>
<body>
  <div id="auth-overlay" class="modal-overlay" style="z-index:2000">
    <div class="modal-card" style="max-width:380px;text-align:center">
      <h2 style="margin-bottom:8px">🔐 Geschützt</h2>
      <input type="password" id="auth-pwd" class="search-input" style="max-width:100%;margin-bottom:12px" placeholder="Passwort..." onkeydown="if(event.key==='Enter')submitAuth()">
      <button class="btn-action" style="margin-top:0" onclick="submitAuth()">Entschlüsseln</button>
      <div id="auth-err" style="color:#ef4444;font-size:.8rem;margin-top:8px;display:none">Ungültiges Passwort!</div>
    </div>
  </div>
  <div id="reader-modal" class="modal-overlay" onclick="if(event.target===this)toggleModal('reader-modal',false)">
    <div class="modal-card reader-modal" id="reader-card">
      <div id="reader-progress" class="reader-progress"></div>
      <div class="reader-toolbar">
        <div id="reader-meta" style="font-size:.78rem;color:var(--accent);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis"></div>
        <div class="reader-controls">
          <button class="btn" id="reader-prev-btn" onclick="navigateReader(-1)" title="Vorheriger Artikel (Pfeil links / Nach rechts wischen)">‹</button>
          <span id="reader-pos" class="reader-nav-pos"></span>
          <button class="btn" id="reader-next-btn" onclick="navigateReader(1)" title="Nächster Artikel (Pfeil rechts / Nach links wischen)">›</button>
          <button class="btn" id="reader-bm-btn" onclick="toggleCurrentReaderBookmark()" title="Lesezeichen setzen/entfernen (Taste: b)">🔖</button>
          <button class="btn" id="reader-font-btn" onclick="cycleReaderFontSize()" title="Schriftgröße anpassen (Taste: + / -)" style="font-weight:700">Aa</button>
          <button class="btn" onclick="shareCurrentReaderArticle()" title="Artikel teilen">📤</button>
          <button class="btn" onclick="toggleModal('reader-modal',false)">&times;</button>
        </div>
      </div>
      <div id="reader-body" class="modal-body reader-content" onscroll="updateReaderProgress()"></div>
      <div style="display:flex;gap:10px;margin-top:12px;padding-top:10px;border-top:1px solid var(--border);flex-shrink:0">
        <a id="reader-orig-link" href="#" target="_blank" rel="noopener" class="btn-action" style="margin-top:0;text-align:center;text-decoration:none;flex:1">Original-Webseite öffnen ↗</a>
        <button class="btn" style="padding:10px 16px" onclick="toggleModal('reader-modal',false)">Schließen</button>
      </div>
    </div>
  </div>
  <div id="health-modal" class="modal-overlay" onclick="if(event.target===this)toggleModal('health-modal',false)">
    <div class="modal-card">
      <div class="modal-header"><h2 id="health-modal-title">📡 Feed-Status</h2><button class="btn" onclick="toggleModal('health-modal',false)">&times;</button></div>
      <div class="modal-body">
        <div style="margin-bottom:12px;padding:10px;background:var(--card);border:1px solid var(--border);border-radius:6px">
          <a href="https://github.com/schoerb/news-hub/actions" target="_blank" rel="noopener" style="color:var(--link);text-decoration:none;display:flex;justify-content:space-between"><span>⚙️ Workflow-Status</span><span>↗</span></a>
        </div>
        <div id="health-list"></div>
      </div>
      <button class="btn-action" onclick="toggleModal('health-modal',false)">Schließen</button>
    </div>
  </div>
  <div id="dup-modal" class="modal-overlay" onclick="if(event.target===this)toggleModal('dup-modal',false)">
    <div class="modal-card">
      <div class="modal-header"><h2>🧹 Bereinigte Duplikate</h2><button class="btn" onclick="toggleModal('dup-modal',false)">&times;</button></div>
      <div id="dup-list" class="modal-body"></div>
      <button class="btn-action" onclick="toggleModal('dup-modal',false)">Schließen</button>
    </div>
  </div>
  <div id="toast" class="toast-container"><span id="toast-msg" style="flex:1"></span><button class="toast-close" onclick="hideToast()">&times;</button></div>
  <div class="sidebar-backdrop" id="backdrop" onclick="toggleSidebar()"></div>
  <aside class="sidebar" id="sidebar">
    <div class="sidebar-header"><h1>⚡ __SIDEBAR_TITLE__</h1><button class="btn" onclick="toggleSidebar()">&times;</button></div>
    <ul class="source-list" id="source-list"></ul>
    <div class="sidebar-footer">
      <a href="__NAV_TARGET_URL__" class="nav-link">__NAV_TARGET_TEXT__</a>
      __MARK_ALL_BTN__
    </div>
  </aside>
  <main class="main" id="main-scroller">
    <div id="ptr-box" class="ptr-box">
      <div id="ptr-content" class="ptr-content">
        <span id="ptr-icon" class="ptr-icon">↓</span>
        <span id="ptr-text">Lokale Feeds laden</span>
      </div>
    </div>
    <div class="stream-header">
      <div class="header-left">
        <button class="btn" onclick="toggleSidebar()">☰</button>
        <div class="header-title-group">
          <h2 id="current-title" onclick="document.getElementById('main-scroller').scrollTo({top:0,behavior:'smooth'})" title="Nach oben scrollen">Meldungen laden...</h2>
          <div class="header-meta">
            <span class="meta-clickable" id="header-dup-info" onclick="openDupModal()">🧹 Duplikate</span>
            <span style="color:var(--border)">•</span>
            __HEALTH_BLOCK__
            <span style="color:var(--border)">•</span>
            <span class="meta-clickable" id="sync-status" onclick="manualSyncClick()" title="Geräte-Sync Status">☁️ Sync</span>
            <span style="color:var(--border)">•</span>
            <span class="meta-clickable" id="offline-status" onclick="preloadOfflineArchive(true)" title="Offline-Volltexte & Bilder vorladen">📥 Offline</span>
          </div>
        </div>
      </div>
      <div class="header-right">
        <div class="search-wrap">
          <button class="search-toggle-btn" id="search-mode-btn" onclick="toggleSearchMode()" title="Standard-Modus für Begriffe ohne Vorzeichen: Enthält (+) oder Enthält nicht (-). Tipp: Komma-Trennung wie 'linux, -apple' kombiniert beides!">+</button>
          <input type="text" class="search-input" id="search-box" placeholder="Filter: z.B. ki, -apple..." oninput="filterSearch(this.value)">
          <button class="search-clear" id="search-clear-btn" onclick="clearSearch()" title="Filter löschen">&times;</button>
        </div>
        <button class="btn-open-all" id="open-all-btn" onclick="openAllBookmarked()" title="Alle gemerkten Artikel in neuen Tabs öffnen">Alle öffnen ↗</button>
        <button class="btn" id="sort-unseen-btn" onclick="toggleSortUnseen()" title="Ungesehene Artikel zuerst sortieren (Taste: s)">⇅</button>
        <button class="btn" id="unread-filter-btn" onclick="toggleUnreadFilter()" title="Nur ungesehene Artikel anzeigen (Taste: u)">👁️ <span id="unread-count">0</span></button>
        <button class="btn" id="saved-filter-btn" onclick="toggleSavedFilter()" title="Später lesen / Lesezeichen">🔖 <span id="saved-count">0</span></button>
        __DESKTOP_REFRESH_BTN__
        <button class="btn" onclick="toggleTheme()" title="Design wechseln">🌓</button>
      </div>
    </div>
    <div id="articles-container" class="cards-grid"></div>
  </main>
  <script>
    window.IS_ARCHIVE = __IS_ARCHIVE__;
    const configuredSources = __CONFIGURED_SOURCES__, feedHealth = __HEALTH_DATA__, buildTime = "__NOW_STR__";
    const SYNC_VAR_URL = "https://api.github.com/repos/schoerb/news-hub/actions/variables/NEWSHUB_SYNC";
    const SYNC_VARS_CREATE_URL = "https://api.github.com/repos/schoerb/news-hub/actions/variables";
    let rawData = "", globalArticles = [], liveArticles = [], offlineMap = {}, counts = {}, tagCounts = {}, activeSource = 'all', activeTag = '', searchQuery = localStorage.getItem('hub_search_q') || '', searchExcludeMode = localStorage.getItem('hub_search_ex') === 'true', onlySaved = false, onlyUnread = false, sortUnseenFirst = localStorage.getItem('sort_unseen') === 'true', kbIndex = -1, sTimer = null, toastTimer = null, pollInterval = null, syncPushTimer = null, isSyncing = false, lastFetchTs = Date.now();
    let currentReaderId = '', currentReaderUrl = '', currentReaderTitle = '';

    const TAG_KEYWORDS = {
      'Linux': ['linux', 'ubuntu', 'debian', 'kernel', 'arch', 'fedora'],
      'KI / AI': ['ki', 'ai', 'gpt', 'gemini', 'llm', 'openai', 'anthropic', 'claude', 'chatgpt'],
      'Docker': ['docker', 'container', 'kubernetes', 'k8s', 'podman'],
      'Security': ['security', 'cve', 'schwachstelle', 'exploit', 'hacker', 'malware', 'update', 'patch'],
      'Apple': ['apple', 'iphone', 'ipad', 'macbook', 'macos', 'ios'],
      'Windows': ['windows', 'microsoft', 'win11', 'win10'],
      'Python': ['python', 'pip', 'py'],
      'Cloud': ['cloud', 'aws', 'azure', 'gcp', 'serverless'],
      'Hardware': ['hardware', 'cpu', 'gpu', 'amd', 'intel', 'nvidia', 'ssd', 'ram'],
      'Mobile': ['android', 'smartphone', 'pixel', 'galaxy', 'samsung']
    };

    function getArticleTags(art){
      const text = `${art.title || ''} ${art.summary || ''}`.toLowerCase();
      const tags = [];
      for(const [tagName, kws] of Object.entries(TAG_KEYWORDS)){
        if(kws.some(kw => text.includes(kw))){
          tags.push(tagName);
        }
      }
      return tags;
    }

    // Korrekte 4-stellige Hex-Escapes (\u00AD statt !), damit keine 'u', 'A', 'D' verschluckt werden
    function normalizeSpaces(s){ return (s || ""); }

    // --- Kombinierter +/- Mehrfach-Filter-Parser ---
    function parseSearchRules(rawQuery, defaultExclude){
      const inc = [], exc = [];
      if(!rawQuery || !rawQuery.trim()) return { inc, exc };
      const parts = rawQuery.toLowerCase().split(/[,;]+/);
      for(let part of parts){
        let t = part.trim();
        if(!t) continue;
        if(t.startsWith('-')){
          t = t.slice(1).trim();
          if(t) exc.push(t);
        } else if(t.startsWith('+')){
          t = t.slice(1).trim();
          if(t) inc.push(t);
        } else {
          if(defaultExclude) exc.push(t);
          else inc.push(t);
        }
      }
      return { inc, exc };
    }

    // --- Native Zlib/Deflate Dekomprimierung im Browser ---
    async function decompressIfNeeded(str){
      if(!str || !str.startsWith('GZ1:')) return str;
      try {
        const b64 = str.slice(4);
        const binStr = atob(b64);
        const bytes = new Uint8Array(binStr.length);
        for(let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);
        const ds = new DecompressionStream('deflate');
        const writer = ds.writable.getWriter();
        writer.write(bytes);
        writer.close();
        return await new Response(ds.readable).text();
      } catch(e){
        console.error('Decompression error:', e);
        return '';
      }
    }

    async function parsePayloadAsync(rawText, pw){
      try {
        if(!rawText) return null;
        const trimmed = rawText.trim();
        if(trimmed.startsWith('[') || trimmed.startsWith('{')) return JSON.parse(trimmed);
        if(trimmed.startsWith('GZ1:')){
          const decStr = await decompressIfNeeded(trimmed);
          return (decStr.startsWith('[') || decStr.startsWith('{')) ? JSON.parse(decStr) : null;
        }
        if(!pw) return null;
        const dec = CryptoJS.AES.decrypt(trimmed, pw).toString(CryptoJS.enc.Utf8);
        if(!dec) return null;
        const unpacked = await decompressIfNeeded(dec);
        return (unpacked.startsWith('[') || unpacked.startsWith('{')) ? JSON.parse(unpacked) : null;
      } catch(e){ return null; }
    }

    const READER_FONTS = [
      { size: '0.88rem', label: 'Klein (90%)' },
      { size: '0.98rem', label: 'Standard (100%)' },
      { size: '1.12rem', label: 'Groß (115%)' },
      { size: '1.26rem', label: 'Sehr groß (130%)' }
    ];
    let readerFontIdx = parseInt(localStorage.getItem('reader_font_idx') || '1', 10);
    if(isNaN(readerFontIdx) || readerFontIdx < 0 || readerFontIdx >= READER_FONTS.length) readerFontIdx = 1;

    function applyReaderFont(){
      document.documentElement.style.setProperty('--reader-font-size', READER_FONTS[readerFontIdx].size);
      const btn = document.getElementById('reader-font-btn');
      if(btn) btn.classList.toggle('active', readerFontIdx !== 1);
    }

    function changeReaderFontSize(delta){
      readerFontIdx = Math.max(0, Math.min(READER_FONTS.length - 1, readerFontIdx + delta));
      localStorage.setItem('reader_font_idx', readerFontIdx);
      applyReaderFont();
      showToast(`🔠 Schriftgröße: ${READER_FONTS[readerFontIdx].label}`, 1600);
    }

    function cycleReaderFontSize(){
      readerFontIdx = (readerFontIdx + 1) % READER_FONTS.length;
      localStorage.setItem('reader_font_idx', readerFontIdx);
      applyReaderFont();
      showToast(`🔠 Schriftgröße: ${READER_FONTS[readerFontIdx].label}`, 1600);
    }

    function updateReaderProgress(){
      const body = document.getElementById('reader-body');
      const bar = document.getElementById('reader-progress');
      if(!body || !bar) return;
      const st = body.scrollTop;
      const sh = body.scrollHeight - body.clientHeight;
      const pct = sh > 0 ? (st / sh) * 100 : 0;
      bar.style.width = `${pct}%`;
    }

    if('serviceWorker' in navigator) window.addEventListener('load', () => navigator.serviceWorker.register('./sw.js').catch(()=>{}));

    const hStr = s => {
      let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
      for (let i = 0, ch; i < (s || '').length; i++) {
        ch = s.charCodeAt(i);
        h1 = Math.imul(h1 ^ ch, 2654435761);
        h2 = Math.imul(h2 ^ ch, 1597334677);
      }
      h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
      h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
      return (4294967296 * (2097151 & h2) + (h1 >>> 0)).toString(36);
    };

    const escAttr = s => (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/'/g,'&#39;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
    
    const relTime = d => {
      if(!d) return ''; const diff = Math.floor((Date.now() - new Date(d))/1000);
      return isNaN(diff)?'':diff<60?'gerade':diff<3600?`vor ${Math.floor(diff/60)}m`:`vor ${Math.floor(diff/3600)}h`;
    };

    function pad2(n){ return n < 10 ? '0' + n : n; }
    function formatExactTime(isoStr){
      if(!isoStr) return '';
      const d = new Date(isoStr);
      if(isNaN(d.getTime())) return '';
      return `${pad2(d.getDate())}.${pad2(d.getMonth()+1)}.${d.getFullYear()} um ${pad2(d.getHours())}:${pad2(d.getMinutes())} Uhr`;
    }

    function getDisplayTime(articles) {
      if (!articles || !articles.length) return buildTime;
      let maxTs = 0;
      for (let i = 0; i < articles.length; i++) { if (articles[i]._ts > maxTs) maxTs = articles[i]._ts; }
      if (!maxTs) return buildTime;
      const d = new Date(maxTs * 1000);
      return `${pad2(d.getDate())}.${pad2(d.getMonth()+1)}.${d.getFullYear()} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    }

    function initTheme(){
      const saved = localStorage.getItem('hub_theme');
      if(saved){
        document.documentElement.setAttribute('data-theme', saved);
      } else {
        const sysLight = matchMedia('(prefers-color-scheme: light)').matches;
        document.documentElement.setAttribute('data-theme', sysLight ? 'light' : 'dark');
        matchMedia('(prefers-color-scheme: light)').addEventListener('change', e => {
          if(!localStorage.getItem('hub_theme')){
            document.documentElement.setAttribute('data-theme', e.matches ? 'light' : 'dark');
          }
        });
      }
    }
    function toggleTheme(){ const t = document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark'; document.documentElement.setAttribute('data-theme',t); localStorage.setItem('hub_theme',t); }
    function toggleSidebar(){
      const sb = document.getElementById('sidebar');
      if(window.innerWidth<=768){
        const willOpen = !sb.classList.contains('open');
        sb.classList.toggle('open', willOpen);
        document.getElementById('backdrop').classList.toggle('open', willOpen);
        if(willOpen && (!history.state || history.state.modal !== 'sidebar')){
          history.pushState({ modal: 'sidebar' }, '');
        } else if(!willOpen && history.state && history.state.modal === 'sidebar'){
          history.back();
        }
      } else {
        sb.classList.toggle('collapsed');
        localStorage.setItem('sidebar_closed', sb.classList.contains('collapsed'));
      }
    }

    function toggleModal(id, open){
      const el = document.getElementById(id);
      if(!el) return;
      const isCurrentlyOpen = el.style.display === 'flex';
      if(open){
        el.style.display = 'flex';
        if(!isCurrentlyOpen && (!history.state || history.state.modal !== id)){
          history.pushState({ modal: id }, '');
        }
      } else {
        el.style.display = 'none';
        if(isCurrentlyOpen && history.state && history.state.modal === id){
          history.back();
        }
      }
    }

    window.addEventListener('popstate', () => {
      ['reader-modal', 'health-modal', 'dup-modal'].forEach(id => {
        const el = document.getElementById(id);
        if(el && el.style.display === 'flex'){
          el.style.display = 'none';
        }
      });
      const sb = document.getElementById('sidebar');
      if(window.innerWidth <= 768 && sb && sb.classList.contains('open')){
        sb.classList.remove('open');
        document.getElementById('backdrop').classList.remove('open');
      }
    });

    const getStorage = k => { try { return JSON.parse(localStorage.getItem(k)||'[]'); } catch(e){ return []; } };
    const setStorage = (k,v) => { try { localStorage.setItem(k, JSON.stringify(v.slice(-1000))); } catch(e){} };
    const getRemovedMap = () => { try { return JSON.parse(localStorage.getItem('removed_news_map')||'{}'); } catch(e){ return {}; } };
    const setRemovedMap = m => {
      try {
        const cutoff = Date.now() - 172800000;
        const clean = {};
        for(const [k, ts] of Object.entries(m)) { if(ts > cutoff) clean[k] = ts; }
        localStorage.setItem('removed_news_map', JSON.stringify(clean));
      } catch(e){}
    };

    function markRemoved(id, type){ const m = getRemovedMap(); m[`${type}:${id}`] = Date.now(); setRemovedMap(m); }
    function unmarkRemoved(id, type){ const m = getRemovedMap(); delete m[`${type}:${id}`]; setRemovedMap(m); }

    function updateOnlineStatusUI(){
      const el = document.getElementById('offline-status');
      if(!el) return;
      if(!navigator.onLine){
        el.innerHTML = '⚡ Offline-Modus';
        el.style.color = '#eab308';
      } else {
        loadLocalOfflineCache();
      }
    }
    window.addEventListener('online', updateOnlineStatusUI);
    window.addEventListener('offline', updateOnlineStatusUI);

        const OFFLINE_STORAGE_KEY = 'offline_articles_48h_v76';
    function getShortCacheTime(){
      const ts = parseInt(localStorage.getItem('offline_cache_ts') || '0', 10);
      if (!ts) return '';
      const d = new Date(ts);
      return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    }
    async function loadLocalOfflineCache(){
      try {
        const rawStored = localStorage.getItem(OFFLINE_STORAGE_KEY);
        if(rawStored){
          const pw = localStorage.getItem('hub_key') || '';
          const parsed = await parsePayloadAsync(rawStored, pw);
          if(parsed && Object.keys(parsed).length > 0) offlineMap = parsed;
        }
        if(Object.keys(offlineMap).length === 0 && 'caches' in window){
          const cRes = await caches.match('offline.json', {ignoreSearch: true});
          if(cRes){
            const rawCache = (await cRes.text()).trim();
            const pw = localStorage.getItem('hub_key') || '';
            const parsed = await parsePayloadAsync(rawCache, pw);
            if(parsed) offlineMap = parsed;
          }
        }
        const cnt = Object.keys(offlineMap).length;
        const el = document.getElementById('offline-status');
        if(cnt > 0){
          document.querySelectorAll('.feed-card').forEach(c => {
            const rBtn = c.querySelector('.reader-btn');
            if(rBtn) rBtn.classList.toggle('has-offline', Boolean(offlineMap[c.dataset.link]));
          });
          if(el && navigator.onLine){
            const stTime = getShortCacheTime();
            el.innerHTML = `📥 ${cnt} Offline${stTime ? ' (' + stTime + ')' : ''}`;
            el.style.color = 'var(--accent)';
          }
        }
      } catch(e){ console.error(e); }
    }

    async function preloadOfflineArchive(manualTrigger = false){
      const el = document.getElementById('offline-status');
      if(el) { el.innerHTML = '📥 ⏳'; el.style.color = 'var(--muted)'; }
      if(manualTrigger) showToast('<span class="spin">⏳</span> Lade Volltexte & Bilder für Offline-Modus...', 0);

      try {
        const r = await fetch('offline.json?t=' + Date.now(), {cache:'no-store'}).catch(() => fetch('offline.json'));
        if(!r.ok) throw new Error(r.status);
        const rawOff = (await r.text()).trim();
        const pw = localStorage.getItem('hub_key') || '';
        const parsedOff = await parsePayloadAsync(rawOff, pw);

        if(parsedOff){
          offlineMap = parsedOff;
          try { localStorage.setItem(OFFLINE_STORAGE_KEY, JSON.stringify(offlineMap)); localStorage.setItem('offline_cache_ts', String(Date.now())); } catch(e){}
          const cnt = Object.keys(offlineMap).length;
          if(el){ el.innerHTML = `📥 ${cnt} Offline`; el.style.color = 'var(--accent)'; }

          document.querySelectorAll('.feed-card').forEach(c => {
            const rBtn = c.querySelector('.reader-btn');
            if(rBtn) rBtn.classList.toggle('has-offline', Boolean(offlineMap[c.dataset.link]));
          });

          if('caches' in window){
            const imgUrls = liveArticles.map(a => a.image).filter(Boolean).slice(0, 120);
            caches.open('news-hub-v79').then(async cache => {
              for(const u of imgUrls){
                try {
                  const match = await cache.match(u, {ignoreSearch: true});
                  if(!match){
                    const res = await fetch(u, {mode: 'no-cors', referrerPolicy: 'no-referrer'});
                    await cache.put(u, res);
                  }
                } catch(e){}
              }
            });
            if(manualTrigger) showToast(`✅ ${cnt} Artikel + Bilder (Stand ${getShortCacheTime() || 'jetzt'}) für Offline-Modus gespeichert!`, 3500);
          }
        }
      } catch(e){
        loadLocalOfflineCache();
        if(manualTrigger) showToast('⚠️ Offline-Archiv derzeit nur aus lokalem Cache verfügbar.', 3000);
      }
    }

    function updateReaderBookmarkUI(){
      const bmBtn = document.getElementById('reader-bm-btn');
      if(!bmBtn || !currentReaderId) return;
      const isBm = getStorage('bookmarked_news').includes(String(currentReaderId));
      bmBtn.classList.toggle('bm-active', isBm);
    }

    function toggleCurrentReaderBookmark(){
      if(!currentReaderId) return;
      toggleBookmark(String(currentReaderId));
      updateReaderBookmarkUI();
    }

    async function openReaderModal(id, slideDir = 0){
      if(Object.keys(offlineMap).length === 0) await loadLocalOfflineCache();
      const art = liveArticles.find(a => String(hStr(a.link||'')) === String(id)) || globalArticles.find(a => String(hStr(a.link||'')) === String(id));
      if(!art) return;

      currentReaderId = String(id);
      if(!getStorage('read_news').includes(currentReaderId)){
        let r = getStorage('read_news'), s = getStorage('seen_news');
        r.push(currentReaderId);
        if(!s.includes(currentReaderId)) s.push(currentReaderId);
        unmarkRemoved(currentReaderId, 'r');
        unmarkRemoved(currentReaderId, 's');
        const cardEl = document.querySelector(`.feed-card[data-id="${currentReaderId}"]`);
        if(cardEl) cardEl.classList.add('read', 'seen');
        setStorage('read_news', r);
        setStorage('seen_news', s);
        updateUnreadCount();
        scheduleCloudPush();
      }

      updateReaderBookmarkUI();

      const isCardShown = c => {
        if(c.style.display === 'none') return false;
        if(activeTag && !(c.dataset.tags || '').split(';;;').includes(activeTag)) return false;
        if(onlySaved && !getStorage('bookmarked_news').includes(c.dataset.id)) return false;
        return true;
      };

      const navigationPool = Array.from(document.querySelectorAll('.feed-card')).filter(isCardShown);

      const idx = navigationPool.findIndex(c => c.dataset.id === currentReaderId);
      const posEl = document.getElementById('reader-pos');
      if(posEl) posEl.textContent = idx >= 0 ? `${idx + 1}/${navigationPool.length}` : '';
      const prevBtn = document.getElementById('reader-prev-btn');
      const nextBtn = document.getElementById('reader-next-btn');
      if(prevBtn) prevBtn.disabled = (idx <= 0);
      if(nextBtn) nextBtn.disabled = (idx < 0 || idx >= navigationPool.length - 1);

      if(idx >= 0){
        kbIndex = idx;
        navigationPool.forEach(c => c.classList.remove('kb-focus'));
        navigationPool[idx].classList.add('kb-focus');
        navigationPool[idx].scrollIntoView({behavior:'smooth', block:'nearest'});
      }

      const rCard = document.getElementById('reader-card');
      if(slideDir !== 0 && rCard){
        rCard.style.transition = 'none';
        rCard.style.transform = `translateX(${slideDir * 36}px)`;
        rCard.style.opacity = '0.45';
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            rCard.style.transition = 'transform .16s ease, opacity .16s ease';
            rCard.style.transform = 'translateX(0)';
            rCard.style.opacity = '1';
          });
        });
      }

      currentReaderUrl = art.link || '';
      currentReaderTitle = normalizeSpaces(art.title || '');
      document.getElementById('reader-meta').textContent = `${art.source || 'News'} • ${relTime(art.published)}${!navigator.onLine ? ' • ⚡ OFFLINE' : ''}`;
      document.getElementById('reader-orig-link').href = currentReaderUrl;

      const fullHtml = normalizeSpaces(offlineMap[art.link] || '');
      const titleHtml = `<h2 class="reader-article-title">${escAttr(currentReaderTitle)}</h2>`;
      const imgHtml = art.image ? `<img class="reader-thumb" src="${escAttr(art.image)}" referrerpolicy="no-referrer" onerror="this.remove()">` : '';
      const summaryBox = `<div style="padding:12px;background:var(--card);border-left:3px solid var(--accent);border-radius:6px;margin-bottom:16px;font-weight:500">${normalizeSpaces(art.summary || '')}</div>`;

      const bodyEl = document.getElementById('reader-body');
      bodyEl.innerHTML = titleHtml + imgHtml + summaryBox + (fullHtml || `<p style="color:var(--muted)">Für diesen Artikel ist nur die KI-Zusammenfassung offline hinterlegt. Klicke unten auf „Original-Webseite öffnen“, sobald du wieder Empfang hast.</p>`);
      bodyEl.scrollTop = 0;
      updateReaderProgress();
      toggleModal('reader-modal', true);
    }

    function navigateReader(dir){
      const isCardShown = c => {
        if(c.style.display === 'none') return false;
        if(activeTag && !(c.dataset.tags || '').split(';;;').includes(activeTag)) return false;
        if(onlySaved && !getStorage('bookmarked_news').includes(c.dataset.id)) return false;
        return true;
      };
      const navigationPool = Array.from(document.querySelectorAll('.feed-card')).filter(isCardShown);

      if(!navigationPool.length) return;
      const idx = navigationPool.findIndex(c => c.dataset.id === String(currentReaderId));
      const nextIdx = idx + dir;
      if(nextIdx >= 0 && nextIdx < navigationPool.length){
        if(navigator.vibrate) navigator.vibrate(12);
        openReaderModal(navigationPool[nextIdx].dataset.id, dir);
      } else {
        showToast(dir > 0 ? '🏁 Ende der Liste erreicht' : '⬆️ Du bist bereits beim ersten Artikel', 1800);
      }
    }

    async function shareCurrentReaderArticle(){
      if(currentReaderUrl) await shareArticle(currentReaderTitle, currentReaderUrl);
    }

    function handleArticleClick(e, id, url){
      if(!navigator.onLine){
        e.preventDefault();
        openReaderModal(id);
        return false;
      }
      if(!getStorage('read_news').includes(String(id))) toggleRead(String(id));
      return true;
    }

    function handleTimeClick(id){
      const art = liveArticles.find(a => String(hStr(a.link||'')) === String(id));
      const exactStr = art && art.published ? formatExactTime(art.published) : '';
      const visibleCards = Array.from(document.querySelectorAll('.feed-card')).filter(c => c.style.display !== 'none');
      const idx = visibleCards.findIndex(c => c.dataset.id === String(id));
      if(idx < 0) return;

      const r = getStorage('read_news'), s = getStorage('seen_news');
      let markedCount = 0;
      for(let i = idx; i < visibleCards.length; i++){
        const cid = visibleCards[i].dataset.id;
        if(!r.includes(cid) || !s.includes(cid)){
          if(!r.includes(cid)) r.push(cid);
          if(!s.includes(cid)) s.push(cid);
          unmarkRemoved(cid, 'r'); unmarkRemoved(cid, 's');
          visibleCards[i].classList.add('read', 'seen');
          markedCount++;
        }
      }
      setStorage('read_news', r);
      setStorage('seen_news', s);
      updateUnreadCount();
      if(onlyUnread) applyFilters();
      if(markedCount > 0) scheduleCloudPush();
      if(navigator.vibrate) navigator.vibrate(20);

      showToast(`🕒 ${exactStr ? exactStr + ' • ' : ''}${markedCount} Artikel ab hier abwärts gelesen`, 3200);
    }

    function setSyncUI(text, color = 'var(--muted)'){
      const el = document.getElementById('sync-status');
      if(el){ el.innerHTML = text; el.style.color = color; }
    }

    function manualSyncClick(){
      const tk = localStorage.getItem('gh_token');
      if(!tk){ triggerWorkflow(); } else { pullCloudSync(true); }
    }

    function scheduleCloudPush(){
      if(!localStorage.getItem('gh_token') || !navigator.onLine) return;
      clearTimeout(syncPushTimer);
      setSyncUI('☁️ ⏳', 'var(--muted)');
      syncPushTimer = setTimeout(() => pushCloudSync(), 2200);
    }

    function updateSearchModeUI(){
      const sb = document.getElementById('search-box');
      if(sb && sb.value !== searchQuery) sb.value = searchQuery;
      const clr = document.getElementById('search-clear-btn');
      if(clr) clr.style.display = searchQuery.length > 0 ? 'block' : 'none';
      const toggleBtn = document.getElementById('search-mode-btn');
      if(toggleBtn){
        toggleBtn.textContent = searchExcludeMode ? '-' : '+';
        toggleBtn.classList.toggle('exclude', searchExcludeMode);
      }
    }

    async function pullCloudSync(showFeedback = false){
      const tk = localStorage.getItem('gh_token');
      if(!tk || isSyncing || !navigator.onLine) return;
      isSyncing = true;
      setSyncUI('☁️ 🔄', 'var(--muted)');
      try {
        const r = await fetch(SYNC_VAR_URL, {
          headers: {'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + tk},
          cache: 'no-store'
        });
        if(r.status === 404){ isSyncing = false; await pushCloudSync(); return; }
        if(!r.ok) throw new Error(r.status);
        const data = await r.json();
        const remote = JSON.parse(data.value || '{}');

        const localRem = getRemovedMap(), remoteRem = remote.rem || {};
        const mergedRem = {...localRem};
        for(const [k, ts] of Object.entries(remoteRem)){
          if(!mergedRem[k] || ts > mergedRem[k]) mergedRem[k] = ts;
        }
        setRemovedMap(mergedRem);

        const valid = new Set(globalArticles.map(a => String(hStr(a.link||''))));
        const mergeList = (localKey, remoteArr, typePrefix) => {
          const loc = getStorage(localKey);
          const combined = Array.from(new Set([...loc, ...(remoteArr || [])])).filter(id => {
            if(valid.size > 0 && !valid.has(id)) return false;
            return !mergedRem[`${typePrefix}:${id}`];
          });
          setStorage(localKey, combined);
          return combined;
        };

        const newRead = mergeList('read_news', remote.r, 'r');
        const newSeen = mergeList('seen_news', remote.s, 's');
        const newBm   = mergeList('bookmarked_news', remote.b, 'b');

        if(remote.st) {
          searchQuery = remote.st.q || '';
          searchExcludeMode = Boolean(remote.st.ex);
          localStorage.setItem('hub_search_q', searchQuery);
          localStorage.setItem('hub_search_ex', searchExcludeMode);
          updateSearchModeUI();
        }

        document.querySelectorAll('.feed-card').forEach(c => {
          const id = c.dataset.id;
          c.classList.toggle('read', newRead.includes(id));
          c.classList.toggle('seen', newSeen.includes(id));
          c.classList.toggle('bookmarked', newBm.includes(id));
        });
        updateBookmarkCount();
        updateReaderBookmarkUI();
        updateUnreadCount();
        applyFilters();

        setSyncUI('☁️ ✓', 'var(--accent)');
        if(showFeedback) showToast('☁️ Lese-Status & Suchfilter synchronisiert!', 2000);
      } catch(e){
        setSyncUI('☁️ ⚠️', '#eab308');
      } finally {
        isSyncing = false;
      }
    }

    async function pushCloudSync(){
      const tk = localStorage.getItem('gh_token');
      if(!tk || !navigator.onLine) return;
      try {
        const payloadObj = {
          r: getStorage('read_news').slice(-600),
          s: getStorage('seen_news').slice(-600),
          b: getStorage('bookmarked_news').slice(-200),
          st: { q: searchQuery, ex: searchExcludeMode },
          rem: getRemovedMap(),
          t: Date.now()
        };
        const valStr = JSON.stringify(payloadObj);
        let r = await fetch(SYNC_VAR_URL, {
          method: 'PATCH',
          headers: {'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + tk},
          body: JSON.stringify({name: 'NEWSHUB_SYNC', value: valStr})
        });
        if(r.status === 404){
          r = await fetch(SYNC_VARS_CREATE_URL, {
            method: 'POST',
            headers: {'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + tk},
            body: JSON.stringify({name: 'NEWSHUB_SYNC', value: valStr})
          });
        }
        if(r.ok || r.status === 204 || r.status === 201){
          setSyncUI('☁️ ✓', 'var(--accent)');
        } else {
          setSyncUI('☁️ ⚠️', '#eab308');
        }
      } catch(e){
        setSyncUI('☁️ ⚠️', '#eab308');
      }
    }

    function showToast(htmlMsg, autoHideMs = 6000){
      clearTimeout(toastTimer);
      const t = document.getElementById('toast');
      document.getElementById('toast-msg').innerHTML = htmlMsg;
      t.style.display = 'flex';
      if(autoHideMs > 0) toastTimer = setTimeout(() => { t.style.display = 'none'; }, autoHideMs);
    }
    function hideToast(){ clearTimeout(toastTimer); document.getElementById('toast').style.display = 'none'; }

    async function shareCard(btnEl){
      const card = btnEl.closest('.feed-card');
      if(!card) return;
      await shareArticle(card.dataset.title, card.dataset.link);
    }

    async function shareArticle(title, url){
      if(navigator.share){ try { await navigator.share({ title: title, url: url }); } catch(e){} }
      else {
        try { await navigator.clipboard.writeText(url); showToast('📋 Link kopiert!', 2000); }
        catch(e){}
      }
    }

    function updateBookmarkCount(){
      const b = getStorage('bookmarked_news');
      const el = document.getElementById('saved-count');
      if(el) el.textContent = b.length;
      const openBtn = document.getElementById('open-all-btn');
      if(openBtn) openBtn.style.display = (onlySaved && b.length > 0) ? 'inline-flex' : 'none';
    }

    function updateUnreadCount(){
      const rList = getStorage('read_news'), sList = getStorage('seen_news');
      let unreadTotal = 0;
      const unreadBySrc = {};
      const unreadByTag = {};

      document.querySelectorAll('.feed-card').forEach(c => {
        const id = c.dataset.id;
        const isUnread = !rList.includes(id) && !sList.includes(id);
        if(isUnread && c.style.display !== 'none'){
          unreadTotal++;
          (c.dataset.sources || '').split(';;;').forEach(s => {
            if(s) unreadBySrc[s] = (unreadBySrc[s] || 0) + 1;
          });
          (c.dataset.tags || '').split(';;;').forEach(tag => {
            if(tag) unreadByTag[tag] = (unreadByTag[tag] || 0) + 1;
          });
        }
      });

      const el = document.getElementById('unread-count');
      if(el) el.textContent = unreadTotal;

      document.querySelectorAll('#source-list .source-btn').forEach(btn => {
        const src = btn.dataset.src;
        const tag = btn.dataset.tag;
        const bGroup = btn.querySelector('.badge-group');
        if(!bGroup) return;

        if(src){
          const tot = src === 'all' ? liveArticles.length : (counts[src] || 0);
          const unr = src === 'all' ? unreadTotal : (unreadBySrc[src] || 0);
          bGroup.innerHTML = (unr > 0 ? `<span class="badge badge-new">${unr}</span>` : '') + `<span class="badge">${tot}</span>`;
        } else if(tag){
          const tot = tagCounts[tag] || 0;
          const unr = unreadByTag[tag] || 0;
          bGroup.innerHTML = (unr > 0 ? `<span class="badge badge-new">${unr}</span>` : '') + `<span class="badge">${tot}</span>`;
        }
      });
    }

    function toggleBookmark(id){
      let b = getStorage('bookmarked_news'); const idx = b.indexOf(id);
      const el = document.querySelector(`.feed-card[data-id="${id}"]`);
      if(idx >= 0){
        b.splice(idx, 1);
        markRemoved(id, 'b');
        if(el) el.classList.remove('bookmarked');
      } else {
        b.push(id);
        unmarkRemoved(id, 'b');
        if(el) el.classList.add('bookmarked');
        if(navigator.vibrate) navigator.vibrate(20);
      }
      setStorage('bookmarked_news', b);
      updateBookmarkCount();
      updateReaderBookmarkUI();
      if(onlySaved) applyFilters();
      scheduleCloudPush();
    }

    function toggleSortUnseen(){
      sortUnseenFirst = !sortUnseenFirst;
      localStorage.setItem('sort_unseen', sortUnseenFirst);
      const btn = document.getElementById('sort-unseen-btn');
      if(btn) btn.classList.toggle('active', sortUnseenFirst);
      renderUI(liveArticles);
      showToast(sortUnseenFirst ? '⇅ Sortierung: Ungesehene zuerst' : '⇅ Sortierung: Chronologisch', 2000);
    }

    function toggleUnreadFilter(){
      onlyUnread = !onlyUnread;
      const btn = document.getElementById('unread-filter-btn');
      if(btn) btn.classList.toggle('active', onlyUnread);
      applyFilters();
    }

    function toggleSavedFilter(){
      onlySaved = !onlySaved;
      const btn = document.getElementById('saved-filter-btn');
      if(btn) btn.classList.toggle('active', onlySaved);
      updateBookmarkCount(); applyFilters();
      const t = document.getElementById('current-title');
      const dTime = getDisplayTime(liveArticles);
      if(t) t.textContent = onlySaved ? `🔖 ${getStorage('bookmarked_news').length} Gemerkte News` : (window.IS_ARCHIVE ? `Archiv: ${liveArticles.length} News bis ${dTime}` : `${liveArticles.length} News bis ${dTime}`);
    }

    function openAllBookmarked(){
      const bList = getStorage('bookmarked_news');
      if(!bList.length) return;
      const toOpen = liveArticles.filter(a => bList.includes(String(hStr(a.link||''))));
      if(!toOpen.length) return;
      toOpen.forEach(a => window.open(a.link, '_blank'));
      const r = getStorage('read_news'), s = getStorage('seen_news');
      toOpen.forEach(a => {
        const id = String(hStr(a.link||''));
        if(!r.includes(id)) r.push(id);
        if(!s.includes(id)) s.push(id);
        unmarkRemoved(id, 'r'); unmarkRemoved(id, 's'); markRemoved(id, 'b');
      });
      setStorage('read_news', r); setStorage('seen_news', s); setStorage('bookmarked_news', []);
      document.querySelectorAll('.feed-card.bookmarked').forEach(c => { c.classList.remove('bookmarked'); c.classList.add('read', 'seen'); });
      updateBookmarkCount(); updateReaderBookmarkUI(); updateUnreadCount(); showToast(`🚀 ${toOpen.length} Artikel geöffnet.`, 3000); toggleSavedFilter();
      scheduleCloudPush();
    }

    function toggleRead(id){
      let r = getStorage('read_news'), s = getStorage('seen_news');
      const el = document.querySelector(`.feed-card[data-id="${id}"]`);
      const isMarked = r.includes(id) || s.includes(id);

      if(isMarked){
        r = r.filter(x => x !== id);
        s = s.filter(x => x !== id);
        markRemoved(id, 'r');
        markRemoved(id, 's');
        if(el) el.classList.remove('read', 'seen');
      } else {
        r.push(id);
        if(!s.includes(id)) s.push(id);
        unmarkRemoved(id, 'r');
        unmarkRemoved(id, 's');
        if(el) el.classList.add('read', 'seen');
      }
      setStorage('read_news', r);
      setStorage('seen_news', s);
      updateUnreadCount();
      if(onlyUnread) applyFilters();
      scheduleCloudPush();
    }

    function markAllRead(){
      const r = getStorage('read_news'), s = getStorage('seen_news');
      document.querySelectorAll('.feed-card').forEach(c => {
        const id = c.dataset.id;
        c.classList.add('read', 'seen');
        if(!r.includes(id)) r.push(id);
        if(!s.includes(id)) s.push(id);
        unmarkRemoved(id, 'r'); unmarkRemoved(id, 's');
      });
      setStorage('read_news', r);
      setStorage('seen_news', s);
      updateUnreadCount();
      if(onlyUnread) applyFilters();
      scheduleCloudPush();
    }

    function renderOtherSources(a) {
      if (!a.other_sources || !a.other_sources.length) return '';
      const details = a.merged_details || [];
      const linksHtml = a.other_sources.map(src => {
        const match = details.find(d => d.source === src && d.link);
        return match ? `<a href="${escAttr(match.link)}" target="_blank" rel="noopener" class="other-src-link" onclick="event.stopPropagation()">${escAttr(src)}</a>` : escAttr(src);
      }).join(', ');
      return `<span class="feed-others">• Auch bei: ${linksHtml}</span>`;
    }

    function renderUI(articles){
      let totalDups = 0; counts = {}; tagCounts = {};
      for(let i = 0; i < articles.length; i++) {
        const a = articles[i];
        const dupCount = (a.merged_details && a.merged_details.length) ? a.merged_details.length : (a.other_sources || []).length;
        totalDups += dupCount;
        counts[a.source||"Unbekannt"] = (counts[a.source||"Unbekannt"]||0) + 1;

        const artTags = getArticleTags(a);
        a._tagsList = artTags;
        artTags.forEach(t => {
          tagCounts[t] = (tagCounts[t] || 0) + 1;
        });
      }
      const tEl = document.getElementById('current-title');
      const dTime = getDisplayTime(articles);
      if(tEl && !onlySaved) tEl.textContent = window.IS_ARCHIVE ? `Archiv: ${articles.length} News bis ${dTime}` : `${articles.length} News bis ${dTime}`;
      const dEl = document.getElementById('header-dup-info'); if(dEl) dEl.innerHTML = `🧹 ${totalDups} Duplikate`;

      const sortBtn = document.getElementById('sort-unseen-btn');
      if(sortBtn) sortBtn.classList.toggle('active', sortUnseenFirst);
      updateSearchModeUI();

      const sortedSources = Array.from(new Set([...configuredSources, ...Object.keys(counts)])).sort((a,b)=>(counts[b]||0)-(counts[a]||0));
      const activeTagsList = Object.keys(tagCounts).sort((a,b) => tagCounts[b] - tagCounts[a]);

      const sl = document.getElementById('source-list');
      if(sl) {
        let sbHtml = `<li><button class="source-btn ${activeSource==='all'&&!activeTag?'active':''}" data-src="all" onclick="filterSource('all',this)"><span>Alle Feeds</span><span class="badge-group"><span class="badge">${articles.length}</span></span></button></li>` +
          sortedSources.map(s => `<li><button class="source-btn ${activeSource===s&&!activeTag?'active':''}" data-src="${escAttr(s)}" onclick="filterSource('${escAttr(s)}',this)"><span>${escAttr(s)}</span><span class="badge-group"><span class="badge">${counts[s]||0}</span></span></button></li>`).join('');

        if(activeTagsList.length > 0){
          sbHtml += `<div class="sidebar-section-title">🏷️ Schlagwörter</div>` +
            activeTagsList.map(tag => `<li><button class="source-btn ${activeTag===tag?'active':''}" data-tag="${escAttr(tag)}" onclick="filterTag('${escAttr(tag)}',this)"><span>${escAttr(tag)}</span><span class="badge-group"><span class="badge">${tagCounts[tag]}</span></span></button></li>`).join('');
        }
        sl.innerHTML = sbHtml;
      }

      const rList = getStorage('read_news'), sList = getStorage('seen_news'), bList = getStorage('bookmarked_news');
      updateBookmarkCount();

      let displayArts = [...articles];
      if(sortUnseenFirst){
        displayArts.sort((a, b) => {
          const idA = String(hStr(a.link||'')), idB = String(hStr(b.link||''));
          const uA = (!rList.includes(idA) && !sList.includes(idA)) ? 1 : 0;
          const uB = (!rList.includes(idB) && !sList.includes(idB)) ? 1 : 0;
          return uB !== uA ? uB - uA : (b._ts || 0) - (a._ts || 0);
        });
      }

      const cont = document.getElementById('articles-container');
      if(cont) {
        let htmlBuf = '';
        let dividerInserted = false;
        let hasAnyUnseen = false;

        for(let i = 0; i < displayArts.length; i++) {
          const a = displayArts[i];
          const id = String(hStr(a.link||'')), oth = renderOtherSources(a);
          const isUnseen = !rList.includes(id) && !sList.includes(id);
          if(isUnseen) hasAnyUnseen = true;

          if(sortUnseenFirst && !isUnseen && hasAnyUnseen && !dividerInserted && !onlyUnread){
            htmlBuf += `<div class="seen-divider" id="seen-divider">✓ Bis hierhin bereits gesehen</div>`;
            dividerInserted = true;
          }

          const img = a.image ? `<img class="feed-thumb" src="${escAttr(a.image)}" loading="lazy" referrerpolicy="no-referrer" onload="if(this.naturalWidth<80||this.naturalHeight<60)this.remove()" onerror="this.remove()">` : '';
          const cls = (rList.includes(id)?' read':'') + (sList.includes(id)?' seen':'') + (bList.includes(id)?' bookmarked':'');
          const safeTitle = escAttr(normalizeSpaces(a.title||'Ohne Titel')), safeLink = escAttr(a.link||'#'), safeSrcs = escAttr([a.source||'',...(a.other_sources||[])].join(';;;'));
          const safeTags = escAttr((a._tagsList || []).join(';;;'));
          const hasOff = Boolean(offlineMap[a.link]);
          const exactTimeTooltip = escAttr(formatExactTime(a.published));
          const safeOrigTitle = a.orig_title ? escAttr(normalizeSpaces(a.orig_title)) : '';
          const trBadge = safeOrigTitle ? `<button class="v76-tr-badge" onclick="event.stopPropagation();window.__nhToggleOrigTitle(this)" title="Übersetzt – Original anzeigen: ${safeOrigTitle}">DE</button>` : '';
          const isDeal = /(tiefstpreis|bestpreis|rabatt|gutschein|schnäppchen|angebots?-?preis|black friday|cyber monday|prime day|dealz|\bdeals?\b|\d{2}\s?%\s*(?:rabatt|sparen|günstiger|off)|für nur \d|jetzt nur \d)/i.test(`${a.title||''} ${a.summary||''}`);

          htmlBuf += `<article class="feed-card${cls}" data-id="${id}" data-link="${safeLink}" data-title="${safeTitle}" data-orig-title="${safeOrigTitle}" data-deal="${isDeal?'1':'0'}" data-sources="${safeSrcs}" data-tags="${safeTags}">
            <div class="feed-content">
              <div class="feed-meta">
                <button class="action-icon-btn bookmark-btn" onclick="event.stopPropagation();toggleBookmark('${id}')" title="Merken (Taste: b)">🔖</button>
                <button class="feed-source" onclick="event.stopPropagation();shareCard(this)" title="Link teilen / kopieren">${escAttr(a.source||'Quelle')}</button>
                <button class="unread-dot-btn" onclick="event.stopPropagation();toggleRead('${id}')" title="Status umschalten (Taste: m)"><span class="unread-dot"></span></button>
                <button class="feed-time" onclick="event.stopPropagation();handleTimeClick('${id}')" title="${exactTimeTooltip ? exactTimeTooltip + ' – ' : ''}Klicken: Ab hier abwärts als gelesen markieren">${relTime(a.published)}</button>
                <button class="action-icon-btn reader-btn ${hasOff?'has-offline':''}" onclick="event.stopPropagation();openReaderModal('${id}')" title="Offline-Lesemodus öffnen (Taste: v)">📖</button>
                ${trBadge}${oth}
              </div>
              <a class="feed-title" href="${safeLink}" target="_blank" rel="noopener" onclick="return handleArticleClick(event, '${id}', '${safeLink}')">${safeTitle}</a>
              <p class="feed-summary" data-raw="${escAttr(normalizeSpaces(a.summary||''))}">${normalizeSpaces(a.summary||'')}</p>
            </div>${img}
          </article>`;
        }
        cont.innerHTML = htmlBuf;
        updateUnreadCount();
        applyFilters();
      }
    }

    function toggleSearchMode(){
      searchExcludeMode = !searchExcludeMode;
      localStorage.setItem('hub_search_ex', searchExcludeMode);
      updateSearchModeUI();
      applyFilters();
      scheduleCloudPush();
      showToast(searchExcludeMode ? '🟥 Standard-Modus: Enthält nicht (-)' : '🟩 Standard-Modus: Enthält (+)', 1800);
    }

    function openDupModal(){
      const el = document.getElementById('dup-list'); if(!el) return;
      const m = {};
      let tot = 0;
      
      liveArticles.forEach(a => {
        const details = a.merged_details || [];
        if (details.length) {
          details.forEach(d => {
            const s = d.source || "Unbekannt";
            (m[s] = m[s] || []).push(d);
            tot++;
          });
        } else if (a.other_sources && a.other_sources.length) {
          a.other_sources.forEach(src => {
            (m[src] = m[src] || []).push({ source: src, title: "Zusammengefasste Quelle", link: a.link, matched_with: a.title, is_legacy: true });
            tot++;
          });
        }
      });

      const entries = Object.entries(m).sort((a,b) => b[1].length - a[1].length);
      el.innerHTML = !entries.length ? '<p style="color:var(--muted);padding:10px 0">Keine Duplikate gefunden.</p>' :
        `<div style="margin-bottom:10px;font-weight:600;color:var(--accent)">Gesamt: ${tot} bereinigte Berichte</div>` +
        entries.map(([src, items], i) => `<div style="border-bottom:1px solid var(--border);padding:6px 0">
          <div class="modal-row" style="border:none;cursor:pointer" onclick="const e=document.getElementById('dd-${i}');e.style.display=e.style.display==='none'?'block':'none'">
            <strong>${escAttr(src)}</strong><span class="badge">${items.length} ▾</span>
          </div>
          <div id="dd-${i}" style="display:none;padding-left:8px;border-left:2px solid var(--accent);margin-top:4px">
            ${items.map(it=>`<div style="margin-bottom:6px">${it.is_legacy?escAttr(it.title):`<a href="${escAttr(it.link)}" target="_blank" rel="noopener" style="color:var(--link);text-decoration:none">🔗 ${escAttr(it.title)}</a>`}<div style="color:var(--muted);font-size:.72rem">↳ Mit: "${escAttr(it.matched_with)}"</div></div>`).join('')}
          </div>
        </div>`).join('');
      toggleModal('dup-modal', true);
    }

    function filterSource(src, btn){
      activeSource = src; activeTag = ''; document.querySelectorAll('.source-btn').forEach(b => b.classList.remove('active'));
      if(btn) btn.classList.add('active');
      const t = document.getElementById('current-title');
      const dTime = getDisplayTime(liveArticles);
      if(t && !onlySaved) t.textContent = (src==='all')?(window.IS_ARCHIVE?`Archiv: ${liveArticles.length} News bis ${dTime}`:`${liveArticles.length} News bis ${dTime}`):`${src} (${counts[src]||0}) bis ${dTime}`;
      applyFilters(); if(window.innerWidth<=768) toggleSidebar();
    }

    function filterTag(tag, btn){
      activeTag = tag; activeSource = ''; document.querySelectorAll('.source-btn').forEach(b => b.classList.remove('active'));
      if(btn) btn.classList.add('active');
      const t = document.getElementById('current-title');
      const dTime = getDisplayTime(liveArticles);
      if(t && !onlySaved) t.textContent = `🏷️ ${tag} (${tagCounts[tag]||0}) bis ${dTime}`;
      applyFilters(); if(window.innerWidth<=768) toggleSidebar();
    }

    function clearSearch(){
      const sb = document.getElementById('search-box');
      if(sb){ sb.value = ''; filterSearch(''); sb.focus(); }
    }

    function filterSearch(q){
      const clr = document.getElementById('search-clear-btn');
      if(clr) clr.style.display = q.length > 0 ? 'block' : 'none';
      clearTimeout(sTimer);
      sTimer = setTimeout(()=>{
        searchQuery = q.trim();
        localStorage.setItem('hub_search_q', searchQuery);
        applyFilters();
        scheduleCloudPush();
      }, 120);
    }

    function highlightTerms(htmlStr, incTerms){
      if(!incTerms || !incTerms.length) return htmlStr;
      const valid = incTerms.filter(t => t.length >= 2).map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
      if(!valid.length) return htmlStr;
      const re = new RegExp(`(${valid.join('|')})(?![^<]*>)`, 'gi');
      return htmlStr.replace(re, '<mark class="hl">$1</mark>');
    }

    function applyFilters(){
      const bList = getStorage('bookmarked_news'), rList = getStorage('read_news'), sList = getStorage('seen_news');
      const rules = parseSearchRules(searchQuery, searchExcludeMode);
      kbIndex = -1;

      document.querySelectorAll('.feed-card').forEach(c => {
        c.classList.remove('kb-focus');
        const id = c.dataset.id;
        const textContent = c.textContent.toLowerCase();
        const hasGreenDot = !rList.includes(id) && !sList.includes(id);
        const matchesSource = activeSource === '' || activeSource === 'all' || (c.dataset.sources||'').split(';;;').includes(activeSource);
        const matchesTag = !activeTag || (c.dataset.tags || '').split(';;;').includes(activeTag);
        
        let matchesSearch = true;
        if(rules.exc.length > 0 && rules.exc.some(term => textContent.includes(term))){
          matchesSearch = false;
        }
        if(matchesSearch && rules.inc.length > 0 && !rules.inc.some(term => textContent.includes(term))){
          matchesSearch = false;
        }

        const hideDeals = localStorage.getItem('v76_hide_deals') === '1';
        const matchesDeal = !hideDeals || onlySaved || Boolean(searchQuery) || c.dataset.deal !== '1';
        const show = (!onlySaved || bList.includes(id)) &&
                     (!onlyUnread || hasGreenDot) &&
                     matchesDeal && matchesSource && matchesTag && matchesSearch;
        c.style.display = show ? '' : 'none';

        if(show){
          const titleEl = c.querySelector('.feed-title');
          const sumEl = c.querySelector('.feed-summary');
          if(titleEl) titleEl.innerHTML = highlightTerms(escAttr(c.dataset.title), rules.inc);
          if(sumEl && sumEl.dataset.raw !== undefined) sumEl.innerHTML = highlightTerms(sumEl.dataset.raw, rules.inc);
        }
      });
      const div = document.getElementById('seen-divider');
      if(div) div.style.display = (onlyUnread || onlySaved || searchQuery || activeSource !== 'all' || activeTag) ? 'none' : '';
      updateUnreadCount();
    }

    function triggerWorkflow(){
      const tk = localStorage.getItem('gh_token');
      if(!tk){
        showToast(`
          <div style="display:flex;flex-direction:column;gap:6px">
            <span>GitHub PAT (für Sync & Action-Start):</span>
            <div style="display:flex;gap:6px">
              <input type="password" id="toast-token-inp" class="search-input" style="padding:4px 8px;font-size:.8rem;height:28px" placeholder="ghp_...">
              <button class="btn" style="font-size:.8rem;padding:4px 8px;height:28px" onclick="saveToastToken()">OK</button>
            </div>
          </div>
        `, 0);
      } else { dispatchWorkflow(tk); }
    }

    function saveToastToken(){
      const el = document.getElementById('toast-token-inp');
      if(el && el.value.trim()){
        const val = el.value.trim();
        localStorage.setItem('gh_token', val);
        pullCloudSync(true);
        dispatchWorkflow(val);
      }
    }

    window.__nhBuildState = 'idle';
    window.__nhRunUrl = 'https://github.com/schoerb/news-hub/actions';
    window.__nhSetBuildStatus = function(state, tip, pillTxt, runUrl){
      window.__nhBuildState = state || 'idle';
      if (runUrl) window.__nhRunUrl = runUrl;
      const active = Boolean(state && state !== 'idle');
      const url = window.__nhRunUrl || 'https://github.com/schoerb/news-hub/actions';

      const fab = document.getElementById('v74-fab-btn');
      if (fab) {
        if (active) fab.setAttribute('data-build-state', state);
        else fab.removeAttribute('data-build-state');
        fab.title = (active && tip) ? tip : 'Aktionen & Ansicht';
      }

      document.querySelectorAll('.v79-refresh-wrap, .v79-mob-row').forEach(w => {
        if (active) w.setAttribute('data-build-state', state);
        else w.removeAttribute('data-build-state');
      });

      document.querySelectorAll('.v79-log-link, .v79-mob-log').forEach(a => {
        a.href = url;
        a.title = (tip ? tip + ' – ' : '') + 'GitHub Action öffnen';
      });

      document.querySelectorAll('[data-v75-act="refresh"]').forEach(el => {
        if (active) el.setAttribute('data-build-state', state);
        else el.removeAttribute('data-build-state');
        el.title = tip || 'Aktualisieren';

        const dTxt = el.querySelector('.v79-desk-txt');
        if (dTxt) {
          dTxt.textContent = active ? (pillTxt || '') : '';
          dTxt.style.display = (active && pillTxt) ? '' : 'none';
        }
        const pill = el.querySelector('.v75-mob-pill');
        if (pill) {
          pill.textContent = active ? (pillTxt || '') : '';
          pill.style.display = (active && pillTxt) ? '' : 'none';
        }
      });
    };
    window.__nhApplyReadyUpdate = async function(){
      window.__nhSetBuildStatus('running', 'Lade neue Meldungen...', 'Lädt...', window.__nhRunUrl);
      try {
        await reloadDataSilent(false);
        window.__nhSetBuildStatus('idle', 'Aktualisieren', '', 'https://github.com/schoerb/news-hub/actions');
      } catch(e) {
        window.__nhSetBuildStatus('error', 'Laden fehlgeschlagen – erneut versuchen', 'Fehler', window.__nhRunUrl);
      }
    };

    async function dispatchWorkflow(tk){
      if (window.__nhBuildState === 'running') {
        window.open(window.__nhRunUrl || 'https://github.com/schoerb/news-hub/actions', '_blank', 'noopener');
        return;
      }
      const baseUrl = 'https://github.com/schoerb/news-hub/actions';
      window.__nhSetBuildStatus('running', 'Starte Build… (klicken für GitHub Actions)', 'Startet…', baseUrl);
      const startTime = new Date(Date.now() - 30000).toISOString();
      try {
        const r = await fetch('https://api.github.com/repos/schoerb/news-hub/actions/workflows/deploy.yml/dispatches', {
          method:'POST', headers:{'Accept':'application/vnd.github+json','Authorization':'Bearer ' + tk}, body:JSON.stringify({ref:'main'})
        });
        if(r.status === 204){
          window.__nhSetBuildStatus('running', 'GitHub Action läuft… (klicken für Log)', 'Läuft…', baseUrl);
          startWorkflowPolling(tk, startTime);
        } else {
          window.__nhSetBuildStatus('error', `Build-Fehler (${r.status}) – klicken für neuen Versuch`, `Err ${r.status}`, baseUrl);
          if (r.status === 401 || r.status === 403) {
            showToast(`⚠️ Token-Fehler (${r.status}). <a href="#" onclick="localStorage.removeItem('gh_token');triggerWorkflow();return false;">Token neu</a>`, 8000);
          }
        }
      } catch(e){
        window.__nhSetBuildStatus('error', 'Netzwerkfehler: ' + e.message, 'Fehler', baseUrl);
      }
    }

    function startWorkflowPolling(tk, startTime){
      clearInterval(pollInterval);
      let attempts = 0;
      pollInterval = setInterval(async () => {
        if(++attempts > 50){
          clearInterval(pollInterval);
          window.__nhSetBuildStatus('error', 'Build-Timeout – ↗ Actions prüfen', 'Timeout', window.__nhRunUrl);
          return;
        }
        try {
          const r = await fetch('https://api.github.com/repos/schoerb/news-hub/actions/runs?event=workflow_dispatch&per_page=1', {
            headers:{'Accept':'application/vnd.github+json','Authorization':'Bearer ' + tk}
          });
          if(!r.ok) return;
          const data = await r.json(), run = data.workflow_runs && data.workflow_runs[0];
          const runUrl = (run && run.html_url) || window.__nhRunUrl || 'https://github.com/schoerb/news-hub/actions';
          if(run && new Date(run.created_at) >= new Date(startTime)){
            if(run.status === 'in_progress' || run.status === 'queued'){
              const sec = attempts * 5;
              const lbl = run.status === 'queued' ? `Wartet ${sec}s` : `${sec}s`;
              window.__nhSetBuildStatus('running', `Build läuft (${sec}s) – klicken für Action-Log`, lbl, runUrl);
            } else if(run.status === 'completed'){
              clearInterval(pollInterval);
              if(run.conclusion === 'success'){
                window.__nhSetBuildStatus('ready', 'Neue Meldungen bereit – klicken zum Laden (↗ für Log)', 'Neu', runUrl);
              } else {
                window.__nhSetBuildStatus('error', `Build fehlgeschlagen (${run.conclusion}) – ↗ für Log`, 'Fehler', runUrl);
              }
            }
          }
        } catch(e) {}
      }, 5000);
    }

    async function reloadDataSilent(showFeedback = true){
      if(showFeedback) showToast('<span class="spin">⏳</span> Lade lokale Feeds...', 2000);
      try {
        const r = await fetch('data.json?t=' + Date.now(), {cache:'no-store'});
        if(!r.ok) throw new Error();
        rawData = await r.text();
        lastFetchTs = Date.now();
        const parsed = await parsePayloadAsync(rawData, localStorage.getItem('hub_key')||"");
        if(parsed) {
          globalArticles = parsed;
          onLoaded();
          if(showFeedback) showToast('✅ Feeds aktualisiert!', 3000);
        } else {
          location.reload();
        }
      } catch(e){
        if(showFeedback) showToast('⚡ Offline-Modus aktiv (lokaler Cache)', 2500);
      }
    }

    async function init(){
      initTheme();
      applyReaderFont();
      updateSearchModeUI();
      loadLocalOfflineCache();
      updateOnlineStatusUI();
      if(window.innerWidth>768 && localStorage.getItem('sidebar_closed')==='true') document.getElementById('sidebar').classList.add('collapsed');
      
      const scroller = document.getElementById('main-scroller');
      const ptrBox = document.getElementById('ptr-box');
      const ptrContent = document.getElementById('ptr-content');
      const ptrIcon = document.getElementById('ptr-icon');
      const ptrText = document.getElementById('ptr-text');

      let touchStartX = 0, touchStartY = 0, isPulling = false, touchTargetCard = null, hasVibrated = false;

      const PULL_MIN = 25;
      const PULL_WORKFLOW = 180;

      scroller.addEventListener('touchstart', e => {
        touchStartX = e.touches[0].screenX;
        touchStartY = e.touches[0].screenY;
        touchTargetCard = e.target.closest('.feed-card');
        isPulling = (scroller.scrollTop <= 0);
        hasVibrated = false;
      }, {passive:true});

      scroller.addEventListener('touchmove', e => {
        const currentY = e.touches[0].screenY;
        const currentX = e.touches[0].screenX;
        const diffY = currentY - touchStartY;
        const diffX = currentX - touchStartX;

        if(isPulling && diffY > PULL_MIN && Math.abs(diffY) > Math.abs(diffX) && scroller.scrollTop <= 0){
          if(e.cancelable) e.preventDefault();

          const pullDist = Math.min(48 + (diffY - PULL_MIN) * 0.28, 105);
          ptrBox.style.height = `${pullDist}px`;

          if(diffY >= PULL_WORKFLOW){
            if(!hasVibrated && navigator.vibrate){ navigator.vibrate(35); hasVibrated = true; }
            ptrContent.classList.add('dispatch');
            ptrIcon.style.transform = 'rotate(180deg)';
            ptrIcon.innerHTML = '🚀';
            ptrText.textContent = 'Workflow starten (Loslassen)';
          } else {
            hasVibrated = false;
            ptrContent.classList.remove('dispatch');
            ptrIcon.style.transform = 'rotate(0deg)';
            ptrIcon.innerHTML = '↓';
            ptrText.textContent = 'Lokale Feeds laden';
          }
        } 
        else if(touchTargetCard && Math.abs(diffX) > Math.abs(diffY) && Math.abs(diffX) < 120){
          touchTargetCard.style.transform = `translateX(${diffX * 0.35}px)`;
          const ready = Math.abs(diffX) > 60 && Math.abs(diffX) > Math.abs(diffY) * 1.4;
          const wasReady = touchTargetCard.classList.contains('swipe-rd') || touchTargetCard.classList.contains('swipe-bm');
          touchTargetCard.classList.toggle('swipe-rd', ready && diffX > 0);
          touchTargetCard.classList.toggle('swipe-bm', ready && diffX < 0);
          if(ready && !wasReady && navigator.vibrate) navigator.vibrate(18);
        }
      }, {passive:false});

      scroller.addEventListener('touchend', e => {
        const diffY = e.changedTouches[0].screenY - touchStartY;
        const diffX = e.changedTouches[0].screenX - touchStartX;

        if(isPulling && diffY >= PULL_MIN && scroller.scrollTop <= 0){
          if(diffY >= PULL_WORKFLOW){
            ptrBox.style.height = '48px';
            ptrIcon.innerHTML = '🔄';
            ptrIcon.className = 'ptr-icon spin';
            ptrText.textContent = 'Starte Workflow...';
            triggerWorkflow();
            setTimeout(() => {
              ptrBox.style.height = '0';
              ptrIcon.className = 'ptr-icon';
              ptrContent.classList.remove('dispatch');
            }, 1200);
          } else {
            ptrBox.style.height = '48px';
            ptrIcon.innerHTML = '🔄';
            ptrIcon.className = 'ptr-icon spin';
            ptrText.textContent = 'Lade Artikel...';
            reloadDataSilent(false);
            setTimeout(() => {
              ptrBox.style.height = '0';
              ptrIcon.className = 'ptr-icon';
            }, 700);
          }
        } else {
          ptrBox.style.height = '0';
        }
        isPulling = false;

        if(touchTargetCard){
          touchTargetCard.style.transform = '';
          touchTargetCard.classList.remove('swipe-rd', 'swipe-bm');
          if(Math.abs(diffX) > 60 && Math.abs(diffX) > Math.abs(diffY) * 1.4){
            if(diffX > 0) openReaderModal(touchTargetCard.dataset.id);
            else toggleBookmark(touchTargetCard.dataset.id);
          }
          touchTargetCard = null;
        }
      }, {passive:true});

      // --- Wischgeste (Links/Rechts) direkt im geöffneten Lesemodus zum Blättern ---
      const readerCard = document.getElementById('reader-card');
      let rTouchStartX = 0, rTouchStartY = 0;
      if(readerCard){
        readerCard.addEventListener('touchstart', e => {
          rTouchStartX = e.touches[0].screenX;
          rTouchStartY = e.touches[0].screenY;
        }, {passive:true});

        readerCard.addEventListener('touchend', e => {
          const dx = e.changedTouches[0].screenX - rTouchStartX;
          const dy = e.changedTouches[0].screenY - rTouchStartY;
          if(Math.abs(dx) > 65 && Math.abs(dx) > Math.abs(dy) * 1.5){
            if(dx < 0) navigateReader(1);   // Nach links wischen -> Nächster Artikel
            else navigateReader(-1);        // Nach rechts wischen -> Vorheriger Artikel
          }
        }, {passive:true});
      }

      try {
        const r = await fetch('data.json?t=' + Date.now(), {cache:'no-store'}).catch(() => fetch('data.json'));
        if(!r.ok) throw new Error(r.status);
        rawData = await r.text();
        lastFetchTs = Date.now();
      } catch(e){
        document.getElementById('current-title').textContent = "Fehler beim Laden von data.json";
        return;
      }

      let parsed = await parsePayloadAsync(rawData, '');
      if(!parsed && localStorage.getItem('hub_key')){
        parsed = await parsePayloadAsync(rawData, localStorage.getItem('hub_key'));
      }
      if(parsed) {
        globalArticles = parsed;
        onLoaded();
      } else {
        document.getElementById('auth-overlay').style.display = 'flex';
        document.getElementById('auth-pwd').focus();
      }
    }

    async function submitAuth(){
      const pw = document.getElementById('auth-pwd').value;
      const parsed = await parsePayloadAsync(rawData, pw);
      if(parsed) {
        localStorage.setItem('hub_key', pw);
        globalArticles = parsed;
        onLoaded();
      } else {
        document.getElementById('auth-err').style.display = 'block';
      }
    }

    function onLoaded(){
      try {
        document.getElementById('auth-overlay').style.display = 'none';
        const valid = new Set(globalArticles.map(a => String(hStr(a.link||''))));
        ['read_news', 'seen_news', 'bookmarked_news'].forEach(k => setStorage(k, getStorage(k).filter(id => valid.has(id))));

        const now = Date.now(), c24 = new Date(now - 86400000), c48 = new Date(now - 172800000);
        liveArticles = globalArticles.filter(a => {
          if (!a.published) return !window.IS_ARCHIVE;
          const p = new Date(a.published);
          return isNaN(p.getTime()) ? !window.IS_ARCHIVE : (window.IS_ARCHIVE ? (p < c24 && p >= c48) : (p >= c24));
        });
        if(!window.IS_ARCHIVE && !liveArticles.length && globalArticles.length) liveArticles = globalArticles;

        renderUI(liveArticles);

        if(localStorage.getItem('gh_token') && navigator.onLine){
          pullCloudSync(false);
        }

        if(navigator.onLine){
          setTimeout(() => preloadOfflineArchive(false), 150);
        }

        // --- Observer: 100% Sichtbarkeit und 2 Sekunden Verweildauer ---
        const timers = new Map(), obs = new IntersectionObserver(ents => {
          ents.forEach(e => {
            const id = e.target.dataset.id;
            if(!id) return;
            if(e.isIntersecting){
              timers.set(id, setTimeout(() => {
                const s = getStorage('seen_news');
                if(!s.includes(id)){
                  s.push(id);
                  unmarkRemoved(id, 's');
                  setStorage('seen_news', s);
                  updateUnreadCount();
                  scheduleCloudPush();
                }
                e.target.classList.add('seen');
                obs.unobserve(e.target);
              }, 2000));
            } else if(timers.has(id)){
              clearTimeout(timers.get(id));
              timers.delete(id);
            }
          });
        }, {root: document.querySelector('.main'), threshold: 1.0});

        document.querySelectorAll('.feed-card:not(.seen)').forEach(c => obs.observe(c));

        let lastY = 0; const mEl = document.querySelector('.main'), hEl = document.querySelector('.stream-header');
        mEl.addEventListener('scroll', () => {
          const y = mEl.scrollTop;
          if(Math.abs(lastY-y) > 6 && document.activeElement !== document.getElementById('search-box')) {
            hEl.classList.toggle('header-hidden', y > lastY && y > 50);
            lastY = y;
          }
        }, {passive:true});

        const failedFeedsList = feedHealth.filter(f => f.status !== 'ok' && f.code !== 304 && f.code !== 200);
        const failedCount = failedFeedsList.length;
        const modalTitleEl = document.getElementById('health-modal-title');
        if(modalTitleEl) modalTitleEl.textContent = failedCount > 0 ? `📡 Feed-Status (${failedCount} gestört)` : `📡 Feed-Status`;

        const hl = document.getElementById('health-list');
        if(hl) {
          hl.innerHTML = feedHealth.map(f => {
            const ok = f.status==='ok'||f.code===304||f.code===200;
            return `<div class="modal-row"><span>${ok?'🟢':'🔴'} ${escAttr(f.title)}</span><span style="color:${ok?'var(--muted)':'#ef4444'};font-family:monospace">${f.code||f.status}</span></div>`;
          }).join('');
        }
      } catch(err) {
        console.error(err);
      }
    }

    document.addEventListener('visibilitychange', () => {
      if(document.visibilityState==='visible'){
        if(Date.now() - lastFetchTs > 900000 && navigator.onLine){
          reloadDataSilent(true);
        } else {
          if(navigator.onLine) pullCloudSync(false);
          document.querySelectorAll('.feed-card').forEach(c => {
            const art = liveArticles.find(a => String(hStr(a.link||'')) === c.dataset.id);
            if(art && art.published) c.querySelector('.feed-time').textContent = relTime(art.published);
          });
        }
      }
    });

    document.addEventListener('keydown', e => {
      if(['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) {
        if(e.key==='Escape'){
          if(document.activeElement.id === 'search-box' && document.activeElement.value) clearSearch();
          document.activeElement.blur();
        }
        return;
      }

      const readerOpen = document.getElementById('reader-modal').style.display === 'flex';
      if(readerOpen){
        if(e.key==='ArrowRight' || e.key==='j'){ e.preventDefault(); navigateReader(1); return; }
        if(e.key==='ArrowLeft' || e.key==='k'){ e.preventDefault(); navigateReader(-1); return; }
        if(e.key==='+' || e.key==='='){ e.preventDefault(); changeReaderFontSize(1); return; }
        if(e.key==='-'){ e.preventDefault(); changeReaderFontSize(-1); return; }
        if(e.key==='b' && currentReaderId){ toggleCurrentReaderBookmark(); return; }
        if(e.key==='o' && currentReaderUrl){ window.open(currentReaderUrl, '_blank'); return; }
        if(e.key==='v' || e.key==='Escape'){ e.preventDefault(); toggleModal('reader-modal',false); return; }
      }

      if(e.key==='[') toggleSidebar();
      if(e.key==='r') triggerWorkflow();
      if(e.key==='u') toggleUnreadFilter();
      if(e.key==='s') toggleSortUnseen();
      if(e.key==='/'){ e.preventDefault(); document.getElementById('search-box').focus(); }
      if(e.key==='Escape'){ toggleModal('reader-modal',false); toggleModal('health-modal',false); toggleModal('dup-modal',false); hideToast(); }

      const visibleCards = Array.from(document.querySelectorAll('.feed-card')).filter(c => c.style.display !== 'none');
      if(!visibleCards.length) return;

      if(e.key==='j' || e.key==='k'){
        e.preventDefault();
        visibleCards.forEach(c => c.classList.remove('kb-focus'));
        kbIndex = e.key==='j' ? Math.min(kbIndex + 1, visibleCards.length - 1) : Math.max(kbIndex - 1, 0);
        const active = visibleCards[kbIndex];
        if(active){
          active.classList.add('kb-focus');
          active.scrollIntoView({behavior:'smooth', block:'nearest'});
        }
      } else if(kbIndex >= 0 && kbIndex < visibleCards.length){
        const active = visibleCards[kbIndex];
        const id = active.dataset.id;
        if(e.key==='o'){ window.open(active.dataset.link, '_blank'); if(!getStorage('read_news').includes(id)) toggleRead(id); }
        if(e.key==='v'){ e.preventDefault(); openReaderModal(id); }
        if(e.key==='m') toggleRead(id);
        if(e.key==='b') toggleBookmark(id);
      }
    });

    document.addEventListener('DOMContentLoaded', init);


  /* === News-Hub v74 Unified JS Start === */
  (function(){
    const CUR_V = 'v79';
    const SVG_H = '<svg class="v74-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
    const SVG_T = '</svg>';
    const ICONS = {
      refresh:  '<path d="M21 12a9 9 0 1 1-2.64-6.36L21 8"/><path d="M21 3v5h-5"/>',
      spin:     '<path d="M21 12a9 9 0 1 1-6.219-8.56"/>',
      checkall: '<path d="M18 6 7 17l-5-5"/><path d="m22 10-7.5 7.5L13 16"/>',
      ok:       '<circle cx="12" cy="12" r="9"/><path d="m9 12 2 2 4-4"/>',
      check:    '<path d="M20 6 9 17l-5-5"/>',
      err:      '<circle cx="12" cy="12" r="9"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
      warn:     '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
      rocket:   '<path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09Z"/><path d="m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2Z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/>',
      offline:  '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
      sync:     '<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>',
      unread:   '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/>',
      bookmark: '<path d="m19 21-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/>',
      reader:   '<path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/>',
      ban:      '<circle cx="12" cy="12" r="9"/><path d="m4.9 4.9 14.2 14.2"/>',
      image:    '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/>',
      setup:    '<line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/><circle cx="9" cy="6" r="2" fill="var(--card)"/><circle cx="15" cy="12" r="2" fill="var(--card)"/><circle cx="10" cy="18" r="2" fill="var(--card)"/>',
      menu:     '<line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/>',
      compact:  '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1" fill="currentColor"/><circle cx="4" cy="12" r="1" fill="currentColor"/><circle cx="4" cy="18" r="1" fill="currentColor"/>',
      tag:      '<path d="M12 2H2v10l9.29 9.29a2.4 2.4 0 0 0 3.42 0l6.58-6.58a2.4 2.4 0 0 0 0-3.42L12 2Z"/><circle cx="7" cy="7" r="1.2" fill="currentColor"/>',
      palette:  '<circle cx="13.5" cy="6.5" r=".8" fill="currentColor"/><circle cx="17.5" cy="10.5" r=".8" fill="currentColor"/><circle cx="8.5" cy="7.5" r=".8" fill="currentColor"/><circle cx="6.5" cy="12.5" r=".8" fill="currentColor"/><path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.926 0 1.648-.746 1.648-1.688 0-.437-.18-.835-.437-1.125-.29-.289-.438-.652-.438-1.125a1.64 1.64 0 0 1 1.668-1.668h1.996c3.051 0 5.555-2.503 5.555-5.554C21.965 6.012 17.461 2 12 2Z"/>',
      radio:    '<path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"/><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"/><circle cx="12" cy="12" r="2"/><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"/><path d="M19.1 4.9C23 8.8 23 15.1 19.1 19"/>',
      clock:    '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
      bolt:     '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
      news:     '<path d="M4 22h16a2 2 0 0 0 2-2V4a2 2 0 0 0-2-2H8a2 2 0 0 0-2 2v16a2 2 0 0 1-2 2Zm0 0a2 2 0 0 1-2-2v-9c0-1.1.9-2 2-2h2"/><path d="M18 14h-8"/><path d="M15 18h-5"/><path d="M10 6h8v4h-8V6Z"/>',
      key:      '<circle cx="7.5" cy="15.5" r="5.5"/><path d="m21 2-9.6 9.6"/><path d="m15.5 7.5 3 3L22 7l-3-3"/>',
      search:   '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
      trash:    '<path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
      info:     '<circle cx="12" cy="12" r="9"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
      system:   '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8"/><path d="M12 17v4"/>',
      light:    '<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>',
      dark:     '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>',
      amoled:   '<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 0 0 18Z" fill="currentColor"/>',
      gear:     '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1Z"/>',
      close:    '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
      tts:      '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/>',
      stop:     '<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"/>',
      external: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
      sepia:    '<path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H20v20H6.5a2.5 2.5 0 0 1 0-5H20"/>',
      deal:     '<line x1=\"19\" y1=\"5\" x2=\"5\" y2=\"19\"/><circle cx=\"6.5\" cy=\"6.5\" r=\"2.5\"/><circle cx=\"17.5\" cy=\"17.5\" r=\"2.5\"/>',
      lang:     '<path d=\"m5 8 6 6\"/><path d=\"m4 14 6-6 2-3\"/><path d=\"M2 5h12\"/><path d=\"M7 2h1\"/><path d=\"m22 22-5-10-5 10\"/><path d=\"M14 18h6\"/>'
    };
    const svg = (k) => SVG_H + (ICONS[k] || ICONS.info) + SVG_T;
    const onReady = (fn) => document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', fn, {once: true}) : fn();

    // A) Veraltete localStorage-Cache-Keys aufräumen
    try {
      const pfx = ['offline_articles_48h_v', 'cached_articles_48h_v', 'cached_articles_ts_v'];
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && pfx.some(p => k.startsWith(p)) && !k.endsWith('_' + CUR_V)) localStorage.removeItem(k);
      }
    } catch(e){}

    // B) Theme (System -> Hell -> Dunkel -> AMOLED) & 4-Farben-Akzent
    const THEMES = ['system', 'light', 'dark', 'amoled'];
    const THEME_META = {system:{k:'system',p:'System'}, light:{k:'light',p:'Hell'}, dark:{k:'dark',p:'Dunkel'}, amoled:{k:'amoled',p:'AMOLED'}};

    const getTheme = () => {
      const s = localStorage.getItem('v63_theme_mode') || localStorage.getItem('hub_theme');
      return THEMES.includes(s) ? s : 'system';
    };
    function applyTheme(mode){
      localStorage.setItem('v63_theme_mode', mode);
      const isSys = mode === 'system';
      if (isSys) localStorage.removeItem('hub_theme');
      else localStorage.setItem('hub_theme', mode === 'light' ? 'light' : 'dark');
      const light = isSys ? (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) : mode === 'light';
      document.documentElement.setAttribute('data-theme', light ? 'light' : 'dark');
      if (mode === 'amoled') document.documentElement.setAttribute('data-v74-amoled', '1');
      else document.documentElement.removeAttribute('data-v74-amoled');
      const m = THEME_META[mode] || THEME_META.system;
      const mIco = document.getElementById('v74-theme-ico'), mPill = document.getElementById('v74-theme-pill');
      const dBtn = document.getElementById('v74-desk-theme');
      if (mIco) mIco.innerHTML = svg(m.k);
      if (mPill) mPill.textContent = m.p;
      if (dBtn) { dBtn.innerHTML = svg(m.k); dBtn.title = 'Design: ' + m.p + ' (klicken zum Wechseln)'; }
    }
    applyTheme(getTheme());
    if (window.matchMedia) window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => { if (getTheme() === 'system') applyTheme('system'); });
    document.documentElement.removeAttribute('data-m3-accent');
    try { localStorage.removeItem('v66_accent'); } catch(e){}

    // C) Skeleton-Loader & Selbstheilung
    function manageSkeleton(){
      const existing = document.getElementById('v74-skel-wrap');
      if (document.querySelector('.feed-card')) { if (existing) existing.remove(); return; }
      const t = document.getElementById('current-title');
      if (t && (t.textContent || '').toLowerCase().includes('meldungen laden') && !existing) {
        const w = document.createElement('div');
        w.id = 'v74-skel-wrap'; w.className = 'v74-skel-wrap';
        w.innerHTML = '<div class="v74-skel"></div>'.repeat(6);
        (document.querySelector('.main') || document.body).appendChild(w);
      }
    }
    setTimeout(() => {
      const t = document.getElementById('current-title');
      if (t && (t.textContent || '').toLowerCase().includes('meldungen laden') && !document.querySelector('.feed-card') && !sessionStorage.getItem('v74_healed')) {
        sessionStorage.setItem('v74_healed', '1');
        try { Object.keys(localStorage).forEach(k => { if (k.includes('offline_articles') || k.includes('cached_articles')) localStorage.removeItem(k); }); } catch(e){}
        location.reload();
      }
    }, 9000);

    // D) Reader (Pinch-Zoom, Fortschritt, Serif/Sepia, TTS, Bottom-Bar)
    let fontSize = parseInt(localStorage.getItem('v63_reader_fs') || '16', 10);
    let ttsActive = false, ttsQueue = [], ttsIdx = 0, lastSig = '', pinchBound = false;

    function applyFontSize(sz){
      fontSize = Math.max(13, Math.min(28, Math.round(sz)));
      localStorage.setItem('v63_reader_fs', String(fontSize));
      const b = document.getElementById('reader-body') || document.querySelector('.reader-body, .reader-content');
      if (b) b.style.fontSize = fontSize + 'px';
    }
    function stopTTS(){
      ttsActive = false; ttsQueue = []; ttsIdx = 0;
      if ('speechSynthesis' in window) window.speechSynthesis.cancel();
      ['v74-tts-btn', 'v74-bot-tts'].forEach(id => {
        const el = document.getElementById(id);
        if (el) { el.innerHTML = svg('tts'); el.classList.remove('active'); }
      });
    }
    function speakNext(){
      if (!ttsActive || ttsIdx >= ttsQueue.length) { stopTTS(); return; }
      const u = new SpeechSynthesisUtterance(ttsQueue[ttsIdx++]);
      u.lang = 'de-DE';
      u.onend = () => { if (ttsActive) speakNext(); };
      u.onerror = stopTTS;
      window.speechSynthesis.speak(u);
    }
    function toggleTTS(){
      if (!('speechSynthesis' in window)) return;
      if (ttsActive) { stopTTS(); return; }
      const body = document.getElementById('reader-body') || document.querySelector('.reader-body, .reader-content');
      const txt = body ? (body.innerText || '').trim() : '';
      if (!txt) return;
      window.speechSynthesis.cancel();
      ttsQueue = [];
      txt.replace(/\r/g, '').split('\n').map(s => s.trim()).filter(Boolean).forEach(p => {
        while (p.length > 200) {
          let c = Math.max(p.lastIndexOf('. ', 200), p.lastIndexOf('! ', 200), p.lastIndexOf('? ', 200));
          if (c < 60) c = p.lastIndexOf(' ', 200);
          if (c < 40) c = 200;
          ttsQueue.push(p.slice(0, c + 1).trim());
          p = p.slice(c + 1).trim();
        }
        if (p) ttsQueue.push(p);
      });
      ttsIdx = 0; ttsActive = true;
      ['v74-tts-btn', 'v74-bot-tts'].forEach(id => {
        const el = document.getElementById(id);
        if (el) { el.innerHTML = svg('stop'); el.classList.add('active'); }
      });
      speakNext();
    }
    function bindPinch(el){
      if (pinchBound || !el) return;
      pinchBound = true;
      let startDist = 0, startSize = fontSize, lastTap = 0;
      el.addEventListener('touchstart', e => {
        if (e.touches.length === 2) {
          startDist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
          startSize = fontSize;
        } else if (e.touches.length === 1) {
          const now = Date.now();
          if (now - lastTap < 280) { applyFontSize(16); lastTap = 0; } else lastTap = now;
        }
      }, {passive: true});
      el.addEventListener('touchmove', e => {
        if (e.touches.length === 2 && startDist > 10) {
          e.preventDefault();
          const d = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
          const next = Math.max(13, Math.min(28, Math.round(startSize * (d / startDist))));
          if (next !== fontSize) { fontSize = next; el.style.fontSize = fontSize + 'px'; }
        }
      }, {passive: false});
      el.addEventListener('touchend', () => { if (startDist > 0) { startDist = 0; localStorage.setItem('v63_reader_fs', String(fontSize)); } }, {passive: true});
    }
    function enhanceReader(){
      const modal = document.getElementById('reader-modal') || document.querySelector('.reader-modal');
      const card = document.getElementById('reader-card') || (modal && modal.querySelector('.modal-card'));
      const body = document.getElementById('reader-body') || document.querySelector('.reader-body, .reader-content');
      if (!modal || !body) return;

      // Altlasten entfernen, falls vorhanden
      const oldBb = document.getElementById('v74-bottom-bar'); if (oldBb) oldBb.remove();
      const oldPr = document.getElementById('v74-progress'); if (oldPr) oldPr.remove();

      body.style.fontSize = fontSize + 'px';
      bindPinch(body);
      const serifOn = localStorage.getItem('v63_serif') === '1';
      const sepiaOn = localStorage.getItem('v63_sepia') === '1';
      modal.classList.toggle('v74-serif', serifOn);
      modal.classList.toggle('v74-sepia', sepiaOn);
      if (card) {
        card.classList.toggle('v74-serif', serifOn);
        card.classList.toggle('v74-sepia', sepiaOn);
      }

      const raw = (body.innerText || '').trim();
      const sig = raw.slice(0, 120) + ':' + raw.length;
      if (sig !== lastSig) {
        if (ttsActive) stopTTS();
        lastSig = sig;
        const tb = document.getElementById('v76-tr-btn');
        if (tb && body.dataset.v76Translated !== '1') {
          tb.classList.remove('active');
          tb.innerHTML = svg('lang') + '<span style="margin-left:3px">DE</span>';
        }
      }
      const mins = Math.max(1, Math.round((raw ? raw.split(/\s+/).length : 0) / 200));

      if (!document.getElementById('v74-reader-bar')) {
        const bar = document.createElement('div');
        bar.id = 'v74-reader-bar'; bar.className = 'v74-reader-bar';
        bar.innerHTML =
          '<button class="v74-btn" id="v74-fs-dec" title="Kleiner">A-</button>' +
          '<button class="v74-btn" id="v74-fs-inc" title="Größer">A+</button>' +
          '<button class="v74-btn' + (serifOn ? ' active' : '') + '" id="v74-serif-btn" title="Serifenschrift">Aa</button>' +
          '<button class="v74-btn' + (sepiaOn ? ' active' : '') + '" id="v74-sepia-btn" title="Sepia-Modus">' + svg('sepia') + '</button>' +
          '<button class="v74-btn" id="v74-tts-btn" title="Vorlesen">' + svg('tts') + '</button>' +
          '<button class="v74-btn" id="v76-tr-btn" title="Artikel im Lesemodus auf Deutsch übersetzen">' + svg('lang') + '<span style="margin-left:3px">DE</span></button>' +
          '<span class="v74-meta" id="v74-read-time"></span>';
        body.parentNode.insertBefore(bar, body);
        document.getElementById('v74-fs-dec').onclick = () => applyFontSize(fontSize - 2);
        document.getElementById('v74-fs-inc').onclick = () => applyFontSize(fontSize + 2);
        document.getElementById('v74-serif-btn').onclick = function(){
          const on = modal.classList.toggle('v74-serif');
          if (card) card.classList.toggle('v74-serif', on);
          this.classList.toggle('active', on);
          localStorage.setItem('v63_serif', on ? '1' : '0');
        };
        document.getElementById('v74-sepia-btn').onclick = function(){
          const on = modal.classList.toggle('v74-sepia');
          if (card) card.classList.toggle('v74-sepia', on);
          this.classList.toggle('active', on);
          localStorage.setItem('v63_sepia', on ? '1' : '0');
        };
        document.getElementById('v74-tts-btn').onclick = toggleTTS;
        document.getElementById('v76-tr-btn').onclick = () => window.__nhTranslateReader();
      }
      const metaEl = document.getElementById('v74-read-time');
      if (metaEl) metaEl.innerHTML = svg('clock') + '<span>' + mins + ' Min.</span>';
    }

    // E) Dauerhafte Lesezeichen inkl. Offline-Volltext
    const PERM_BM_KEY = 'hub_perm_bookmarks_v2';
    function syncPermanentBookmarks(allowRestore){
      try {
        if (typeof globalArticles === 'undefined' || !Array.isArray(globalArticles)) return;
        const bmIds = JSON.parse(localStorage.getItem('hub_bookmarks') || '[]');
        const saved = JSON.parse(localStorage.getItem(PERM_BM_KEY) || '{}');
        const oMap = (typeof offlineMap !== 'undefined' && offlineMap) ? offlineMap : {};
        let changed = false, restored = false;
        globalArticles.forEach(a => {
          if (bmIds.includes(a.id) || bmIds.includes(a.link)) {
            const offHtml = oMap[a.link] || (saved[a.link] && saved[a.link].offlineHtml) || '';
            if (!saved[a.link] || (offHtml && !saved[a.link].offlineHtml)) { saved[a.link] = {article: a, offlineHtml: offHtml}; changed = true; }
          }
        });
        Object.keys(saved).forEach(link => {
          const e = saved[link], art = e && e.article ? e.article : e;
          if (!art || (!bmIds.includes(art.id) && !bmIds.includes(link))) { delete saved[link]; changed = true; }
          else {
            if (e.offlineHtml && !oMap[link]) oMap[link] = e.offlineHtml;
            if (allowRestore && !globalArticles.some(g => g.link === link)) { globalArticles.push(art); restored = true; }
          }
        });
        if (changed) localStorage.setItem(PERM_BM_KEY, JSON.stringify(saved));
        if (restored) { if (typeof renderFeed === 'function') renderFeed(); else if (typeof applyFilters === 'function') applyFilters(); }
      } catch(e){}
    }

    // F) Schlagwort-Highlighting (TreeWalker)
    const getHlTerms = () => (localStorage.getItem('hub_highlights') || '').split(',').map(s => s.trim()).filter(s => s.length >= 2);
    function updateHlUI(){
      const cnt = getHlTerms().length;
      const p = document.getElementById('v74-hl-pill'), d = document.getElementById('v74-desk-hl');
      if (p) p.textContent = cnt > 0 ? cnt + ' aktiv' : 'Aus';
      if (d) { d.classList.toggle('active', cnt > 0); d.title = cnt > 0 ? 'Schlagwörter (' + cnt + ' aktiv)' : 'Schlagwörter hervorheben'; }
    }
    function applyHighlights(force){
      const raw = (localStorage.getItem('hub_highlights') || '').trim();
      const terms = getHlTerms().map(s => s.toLowerCase());
      document.querySelectorAll('.feed-card h3, .feed-card .card-title, .feed-card a.title').forEach(el => {
        if (force) {
          el.querySelectorAll('mark.v74-hl').forEach(m => { m.replaceWith(document.createTextNode(m.textContent || '')); });
          el.normalize(); delete el.dataset.v74Hl;
        }
        if (!terms.length || el.dataset.v74Hl === raw) return;
        const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null), nodes = [];
        let n; while ((n = w.nextNode())) if (n.nodeValue && n.parentNode && n.parentNode.tagName !== 'MARK') nodes.push(n);
        nodes.forEach(node => {
          const text = node.nodeValue, low = text.toLowerCase();
          let pos = 0, frag = null;
          while (pos < text.length) {
            let bi = -1, bl = 0;
            for (let i = 0; i < terms.length; i++) {
              const idx = low.indexOf(terms[i], pos);
              if (idx !== -1 && (bi === -1 || idx < bi || (idx === bi && terms[i].length > bl))) { bi = idx; bl = terms[i].length; }
            }
            if (bi === -1) break;
            if (!frag) frag = document.createDocumentFragment();
            if (bi > pos) frag.appendChild(document.createTextNode(text.slice(pos, bi)));
            const m = document.createElement('mark'); m.className = 'v74-hl'; m.textContent = text.slice(bi, bi + bl);
            frag.appendChild(m); pos = bi + bl;
          }
          if (frag) { if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos))); node.parentNode.replaceChild(frag, node); }
        });
        el.dataset.v74Hl = raw;
      });
      updateHlUI();
    }

    // G) Basis-App-Icons gezielt auf SVG umstellen (Karten-Aktionen, Zähler-Buttons, Header, Sidebar, Modals, Popups)
    const CARD_MAP = [['👁️','unread'],['👁','unread'],['👀','unread'],['📌','bookmark'],['🔖','bookmark'],['⭐','bookmark'],['★','bookmark'],['☆','bookmark'],['📖','reader'],['📘','reader'],['📗','reader'],['📕','reader'],['📙','reader']];
    const UI_MAP = CARD_MAP.concat([
      ['🚀','rocket'],['⏳','spin'],['⌛','spin'],['🔄','spin'],['✅','ok'],['✔️','check'],['✔','check'],['❌','err'],['⚠️','warn'],['⚠','warn'],
      ['📡','radio'],['⏱️','clock'],['⏱','clock'],['⚡','bolt'],['📰','news'],['💾','offline'],['📥','offline'],['📦','offline'],
      ['☁️','sync'],['☁','sync'],['⚙️','gear'],['⚙','gear'],['🔧','setup'],['🔑','key'],['🔍','search'],['🗑️','trash'],['ℹ️','info'],['☰','menu'],
      ['🟢','dot:green'],['🟡','dot:yellow'],['🟠','dot:orange'],['🔴','dot:red'],['⚪','dot:gray']
    ]);
    function upgradeEmojisIn(root, map){
      if (!root) return;
      const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null), nodes = [];
      let n;
      while ((n = w.nextNode())) {
        if (!n.nodeValue || !n.parentNode) continue;
        if (n.parentNode.closest && n.parentNode.closest('svg,.v74-ico,.v74-dot,#reader-body,.reader-body,.reader-content,#v74-desktop-bar,#v74-fab-wrap,input,textarea,code,pre,script,style')) continue;
        for (let i = 0; i < map.length; i++) if (n.nodeValue.indexOf(map[i][0]) !== -1) { nodes.push(n); break; }
      }
      nodes.forEach(node => {
        const text = node.nodeValue; let pos = 0, frag = null;
        while (pos < text.length) {
          let bi = -1, be = '', bk = '';
          for (let i = 0; i < map.length; i++) {
            const idx = text.indexOf(map[i][0], pos);
            if (idx !== -1 && (bi === -1 || idx < bi || (idx === bi && map[i][0].length > be.length))) { bi = idx; be = map[i][0]; bk = map[i][1]; }
          }
          if (bi === -1) break;
          if (!frag) frag = document.createDocumentFragment();
          if (bi > pos) frag.appendChild(document.createTextNode(text.slice(pos, bi)));
          const el = document.createElement('span');
          el.setAttribute('aria-hidden', 'true');
          if (bk.startsWith('dot:')) el.className = 'v74-dot v74-dot-' + bk.slice(4);
          else { el.className = 'v74-ico v74-ico-' + bk; el.innerHTML = svg(bk); }
          frag.appendChild(el); pos = bi + be.length;
        }
        if (frag) { if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos))); node.parentNode.replaceChild(frag, node); }
      });
    }
    const CARD_ACT_SEL = '.feed-card button,.feed-card [class*="reader"],.feed-card [class*="read-btn"],.feed-card [class*="bm"],.feed-card [class*="bookmark"],.feed-card [onclick*="Reader"],.feed-card [onclick*="reader"],.feed-card [onclick*="Bookmark"],.feed-card [onclick*="bookmark"]';
    const UI_CHROME_SEL = '.v74-search-row,.v74-header-flex,header,.header,.topbar,.top-bar,#sidebar,.sidebar,aside,#drawer,.drawer,nav,[id*="modal"],[class*="modal"],[id*="toast"],[class*="toast"]';
    function upgradeBaseUI(){
      document.querySelectorAll(UI_CHROME_SEL).forEach(el => upgradeEmojisIn(el, UI_MAP));
      document.querySelectorAll(CARD_ACT_SEL).forEach(el => upgradeEmojisIn(el, CARD_MAP));
    }

    // H) Bilder & Alle gelesen + Undo
    function optimizeImages(){
      document.querySelectorAll('.feed-card img').forEach((img, i) => {
        if (img.dataset.v74Img) return;
        img.dataset.v74Img = '1'; img.decoding = 'async';
        if (i < 4) { img.removeAttribute('loading'); img.setAttribute('fetchpriority', 'high'); }
      });
    }
    function markAllVisibleRead(){
      const cards = Array.from(document.querySelectorAll('.feed-card')).filter(c => !c.classList.contains('read') && !c.classList.contains('is-read') && c.offsetParent !== null);
      if (!cards.length) return;
      const readKey = ['hub_read', 'read_articles', 'news_read'].find(k => localStorage.getItem(k) !== null) || 'hub_read';
      const prev = localStorage.getItem(readKey), btns = [];
      cards.forEach(c => {
        const b = c.querySelector('.read-btn, [title*="gelesen"], [onclick*="Read"]');
        if (b) { b.click(); btns.push(b); } else c.classList.add('read');
      });
      const old = document.getElementById('v74-undo-toast'); if (old) old.remove();
      const toast = document.createElement('div'); toast.id = 'v74-undo-toast';
      toast.innerHTML = '<span>' + cards.length + ' als gelesen markiert</span><button id="v74-undo-btn">Rückgängig</button>';
      document.body.appendChild(toast);
      const timer = setTimeout(() => toast.remove(), 5000);
      document.getElementById('v74-undo-btn').onclick = () => {
        clearTimeout(timer);
        if (prev === null) localStorage.removeItem(readKey); else localStorage.setItem(readKey, prev);
        btns.forEach(b => b.click()); cards.forEach(c => c.classList.remove('read', 'is-read')); toast.remove();
      };
    }

    // I) Responsive Navigation (Desktop-Leiste + Mobil-FAB mit nativen SVGs)
    function findSearchInput(){
      const cands = Array.from(document.querySelectorAll('input[type="search"], input[type="text"], input:not([type])'));
      return cands.find(i => !i.closest('#reader-modal,.reader-modal,.modal,#sidebar,.sidebar,aside,#drawer,.drawer') && /filter|such|search/i.test((i.placeholder || '') + ' ' + (i.id || '')))
        || cands.find(i => !i.closest('#reader-modal,.reader-modal,.modal,#sidebar,.sidebar,aside')) || null;
    }
    const isThemeBtn = b => /theme|dark|lightmode|color-scheme/i.test((b.id||'')+' '+(b.className||'')+' '+(b.getAttribute('onclick')||'')+' '+(b.title||'')) || ['🌙','☀️','☀','🌗','🌓','🌔','🌖','◐','◑','🌞','🌚','💡'].includes((b.textContent||'').trim());
    const isHamburger = b => /menu|sidebar|drawer|hamburger/i.test((b.id||'')+' '+(b.className||'')+' '+(b.getAttribute('onclick')||'')+' '+(b.title||'')) || (b.textContent||'').trim() === '☰';
    const hasNum = b => Boolean(b.querySelector('.count,.badge,[id*="count"],[id*="cnt"]')) || /\d/.test(b.textContent || '');
    const isFilterMode = (b, sInp) => {
      const t = (b.textContent || '').trim();
      return ['+','-','−','±','✕','×'].includes(t) || /clear/i.test((b.id||'')+' '+(b.className||'')) || (sInp && b.parentElement === sInp.parentElement && t.length <= 2 && !isHamburger(b));
    };
    function inferMeta(btn){
      const raw = (btn.textContent || '').trim(), title = (btn.title || btn.getAttribute('aria-label') || '').trim();
      const all = (title + ' ' + raw + ' ' + (btn.id||'') + ' ' + (btn.className||'') + ' ' + (btn.getAttribute('onclick')||'')).toLowerCase();
      if (/offline|preload|download|⬇|💾/.test(all)) return {k:'offline', label:'Offline speichern'};
      if (/refresh|reload|aktualis|🔄|↻/.test(all)) return {k:'refresh', label:'Aktualisieren'};
      if (/sync|github|☁/.test(all)) return {k:'sync', label:'Sync'};
      if (/unread|ungelesen|hide-read|hideread|👁/.test(all)) return {k:'unread', label:'Nur Ungelesene'};
      if (/bookmark|merken|saved|⭐|★|🔖|📌/.test(all)) return {k:'bookmark', label:'Gemerkte'};
      if (/mute|hide|ban|block|ausblend|🚫|🔇/.test(all)) return {k:'ban', label:title || 'Ausgeblendet'};
      if (/img|image|bild|pic|🖼/.test(all)) return {k:'image', label:title || 'Bilder'};
      if (/setting|config|token|⚙/.test(all)) return {k:'setup', label:'Einstellungen'};
      return {k:'setup', label:(title || raw || 'Aktion').slice(0, 22)};
    }

    function mountUI(){
      if (document.getElementById('v74-fab-wrap')) return;
      if (localStorage.getItem('v63_compact') === '1') document.body.classList.add('v74-compact');

      const sInp = findSearchInput(), titleEl = document.getElementById('current-title');
      let searchBox = sInp ? sInp.parentElement : null, searchRow = searchBox;
      if (sInp) {
        sInp.classList.add('v74-search-inp');
        let cur = sInp.parentElement;
        while (cur && cur !== document.body && !cur.classList.contains('main')) {
          if (cur.querySelector('.feed-card,#feed-container,.feed-grid,.cards-grid') || (titleEl && cur.contains(titleEl))) break;
          searchRow = cur; cur = cur.parentElement;
        }
        if (searchBox && searchBox !== searchRow) searchBox.classList.add('v74-search-box');
        if (searchRow) {
          searchRow.classList.add('v74-search-row');
          const parent = searchRow.parentElement;
          if (parent && titleEl && parent.contains(titleEl)) {
            parent.classList.add('v74-header-flex');
            let tb = titleEl; while (tb.parentElement && tb.parentElement !== parent) tb = tb.parentElement;
            if (tb && tb !== searchRow) tb.classList.add('v74-title-block');
          }
        }
      }

      // Alten 2-Optionen-Theme-Button ausblenden
      document.querySelectorAll('button').forEach(b => {
        if (!b.id.startsWith('v74-') && !b.closest('.feed-card,#reader-modal,.reader-modal') && isThemeBtn(b)) {
          b.style.setProperty('display', 'none', 'important');
        }
      });

      const backdrop = document.createElement('div'); backdrop.id = 'v74-fab-backdrop';
      const wrap = document.createElement('div'); wrap.id = 'v74-fab-wrap';
      const menu = document.createElement('div'); menu.id = 'v74-fab-menu';
      const fab = document.createElement('button'); fab.id = 'v74-fab-btn'; fab.type = 'button'; fab.title = 'Aktionen & Ansicht'; fab.innerHTML = svg('gear');
      const deskBar = document.createElement('div'); deskBar.id = 'v74-desktop-bar';
      const proxies = [];

      const syncProxies = () => proxies.forEach(({orig, mob, desk}) => {
        const act = orig.classList.contains('active') || orig.getAttribute('aria-pressed') === 'true';
        mob.classList.toggle('active', act); desk.classList.toggle('active', act);
      });
      const closeMenu = () => { wrap.classList.remove('open'); backdrop.classList.remove('open'); fab.innerHTML = svg('gear'); };
      fab.onclick = () => {
        const open = !wrap.classList.contains('open');
        wrap.classList.toggle('open', open); backdrop.classList.toggle('open', open);
        fab.innerHTML = svg(open ? 'close' : 'gear');
        if (open) syncProxies();
      };
      backdrop.onclick = closeMenu;

      const addMob = (iconKey, label, pill, id, fn) => {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'v74-menu-item'; if (id) b.id = id;
        b.innerHTML = '<span class="v74-menu-ico"' + (id === 'v74-theme-cycle' ? ' id="v74-theme-ico"' : '') + '>' + svg(iconKey) + '</span>' +
          '<span class="v74-menu-lbl">' + label + '</span>' +
          (pill !== null ? '<span class="v74-menu-pill"' + (id === 'v74-theme-cycle' ? ' id="v74-theme-pill"' : id === 'v74-compact-toggle' ? ' id="v74-compact-pill"' : id === 'v74-hl-edit' ? ' id="v74-hl-pill"' : '') + '>' + pill + '</span>' : '');
        b.onclick = fn; menu.appendChild(b); return b;
      };
      const addDesk = (iconKey, title, id, fn) => {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'v74-desk-btn'; if (id) b.id = id;
        b.title = title; b.innerHTML = svg(iconKey); b.onclick = fn; deskBar.appendChild(b); return b;
      };

      // Sektion 1: Aktionen
      menu.insertAdjacentHTML('beforeend', '<div class="v74-menu-sec">Aktionen</div>');
      addMob('checkall', 'Alle gelesen', null, 'v74-readall', () => { closeMenu(); markAllVisibleRead(); });
      addDesk('checkall', 'Alle sichtbaren als gelesen markieren', 'v74-desk-readall', markAllVisibleRead);

      const hiddenParents = new Set();
      (searchRow ? Array.from(searchRow.querySelectorAll('button')) : []).forEach(orig => {
        if (orig.id.startsWith('v74-') || isHamburger(orig) || isFilterMode(orig, sInp) || hasNum(orig)) return;
        if (isThemeBtn(orig)) { orig.style.setProperty('display', 'none', 'important'); return; }
        if (getComputedStyle(orig).display === 'none') return;
        const m = inferMeta(orig);
        const run = (fromMob) => {
          if (m.k === 'refresh' && window.__nhBuildState === 'ready') { if (fromMob) closeMenu(); window.__nhApplyReadyUpdate(); return; }
          if (m.k === 'refresh' && window.__nhBuildState === 'running') {
            if (fromMob) closeMenu();
            window.open(window.__nhRunUrl || 'https://github.com/schoerb/news-hub/actions', '_blank', 'noopener');
            return;
          }
          if (fromMob) closeMenu(); orig.click(); setTimeout(syncProxies, 80);
        };
        const mobBtn = addMob(m.k, m.label, m.k === 'refresh' ? '' : null, null, () => run(true));
        const deskBtn = addDesk(m.k, m.label, null, () => run(false));
        mobBtn.dataset.v75Act = m.k; deskBtn.dataset.v75Act = m.k;
        if (m.k === 'refresh') {
          const mp = mobBtn.querySelector('.v74-menu-pill');
          if (mp) { mp.classList.add('v75-mob-pill'); mp.style.display = 'none'; }

          const dTxt = document.createElement('span');
          dTxt.className = 'v79-desk-txt';
          deskBtn.appendChild(dTxt);

          const dWrap = document.createElement('span');
          dWrap.className = 'v79-refresh-wrap';
          deskBtn.parentNode.insertBefore(dWrap, deskBtn);
          dWrap.appendChild(deskBtn);
          const dLog = document.createElement('a');
          dLog.className = 'v79-log-link';
          dLog.href = window.__nhRunUrl || 'https://github.com/schoerb/news-hub/actions';
          dLog.target = '_blank';
          dLog.rel = 'noopener';
          dLog.textContent = '↗';
          dLog.title = 'GitHub Action öffnen';
          dWrap.appendChild(dLog);

          const mRow = document.createElement('div');
          mRow.className = 'v79-mob-row';
          mobBtn.parentNode.insertBefore(mRow, mobBtn);
          mRow.appendChild(mobBtn);
          const mLog = document.createElement('a');
          mLog.className = 'v79-mob-log';
          mLog.href = window.__nhRunUrl || 'https://github.com/schoerb/news-hub/actions';
          mLog.target = '_blank';
          mLog.rel = 'noopener';
          mLog.textContent = '↗';
          mLog.title = 'GitHub Action öffnen';
          mLog.onclick = closeMenu;
          mRow.appendChild(mLog);
        }
        proxies.push({orig, mob: mobBtn, desk: deskBtn});
        orig.style.setProperty('display', 'none', 'important');
        if (orig.parentElement && orig.parentElement !== searchRow && orig.parentElement !== searchBox) hiddenParents.add(orig.parentElement);
      });
      hiddenParents.forEach(p => { if ((!sInp || !p.contains(sInp)) && !Array.from(p.children).some(c => getComputedStyle(c).display !== 'none')) p.style.setProperty('display', 'none', 'important'); });

      // Sektion 2: Ansicht & Tools
      menu.insertAdjacentHTML('beforeend', '<div class="v74-menu-sep"></div><div class="v74-menu-sec">Ansicht &amp; Tools</div>');
      const curT = THEME_META[getTheme()] || THEME_META.system;
      const cycleTheme = () => applyTheme(THEMES[(THEMES.indexOf(getTheme()) + 1) % THEMES.length]);
      addMob(curT.k, 'Design', curT.p, 'v74-theme-cycle', cycleTheme);
      addDesk(curT.k, 'Design: ' + curT.p + ' (klicken zum Wechseln)', 'v74-desk-theme', cycleTheme);

      const cOn = document.body.classList.contains('v74-compact');
      let cMob, cDesk;
      const toggleCompact = () => {
        const on = document.body.classList.toggle('v74-compact');
        localStorage.setItem('v63_compact', on ? '1' : '0');
        cMob.classList.toggle('active', on); cDesk.classList.toggle('active', on);
        const p = document.getElementById('v74-compact-pill'); if (p) p.textContent = on ? 'An' : 'Aus';
      };
      cMob = addMob('compact', 'Kompaktliste', cOn ? 'An' : 'Aus', 'v74-compact-toggle', toggleCompact);
      cDesk = addDesk('compact', 'Kompaktliste umschalten', 'v74-desk-compact', toggleCompact);
      if (cOn) { cMob.classList.add('active'); cDesk.classList.add('active'); }

      const editHl = (fromMob) => {
        if (fromMob) closeMenu();
        const res = prompt('Schlagwörter zum Hervorheben (kommagetrennt, z. B. Linux, KI, E-Auto):', localStorage.getItem('hub_highlights') || '');
        if (res !== null) { localStorage.setItem('hub_highlights', res.trim()); applyHighlights(true); }
      };
      addMob('tag', 'Schlagwörter', 'Aus', 'v74-hl-edit', () => editHl(true));
      addDesk('tag', 'Schlagwörter hervorheben', 'v74-desk-hl', () => editHl(false));

      const dOn = localStorage.getItem('v76_hide_deals') === '1';
      let dMob, dDesk;
      const toggleDeals = () => {
        const next = localStorage.getItem('v76_hide_deals') !== '1';
        localStorage.setItem('v76_hide_deals', next ? '1' : '0');
        dMob.classList.toggle('active', next); dDesk.classList.toggle('active', next);
        const dp = document.getElementById('v76-deal-pill'); if (dp) dp.textContent = next ? 'Ausgebl.' : 'Alle';
        if (typeof applyFilters === 'function') applyFilters();
      };
      dMob = addMob('deal', 'Deals ausblenden', dOn ? 'Ausgebl.' : 'Alle', 'v76-deal-toggle', toggleDeals);
      dDesk = addDesk('deal', 'Schnäppchen & Deals ausblenden', 'v76-desk-deal', toggleDeals);
      const dpEl = dMob.querySelector('.v74-menu-pill'); if (dpEl) dpEl.id = 'v76-deal-pill';
      if (dOn) { dMob.classList.add('active'); dDesk.classList.add('active'); }

      (searchRow || document.querySelector('header,.header,.topbar,.top-bar') || document.body).appendChild(deskBar);
      wrap.append(menu, fab); document.body.append(backdrop, wrap);
      updateHlUI(); syncProxies();
      document.addEventListener('keydown', e => { if (e.key === 'Escape' && wrap.classList.contains('open')) closeMenu(); });

      // Direkte Body-Popups (z. B. Build-Toast): links neben Zahnrad halten + SVG-Icons
      const handleBodyPopups = () => {
        document.querySelectorAll('body > div').forEach(el => {
          if (el.id.startsWith('v74-')) return;
          const cs = getComputedStyle(el);
          if (cs.position === 'fixed' && cs.display !== 'none') {
            upgradeEmojisIn(el, UI_MAP);
            if (window.innerWidth <= 768 && el.dataset.v74Pos !== '1') {
              const bot = parseFloat(cs.bottom), r = el.getBoundingClientRect();
              if (!isNaN(bot) && bot >= 0 && bot < 90 && r.height > 16 && r.height < 180) {
                el.dataset.v74Pos = '1';
                el.style.setProperty('bottom', 'calc(16px + env(safe-area-inset-bottom, 0px))', 'important');
                el.style.setProperty('left', '16px', 'important');
                el.style.setProperty('right', 'auto', 'important');
                el.style.setProperty('transform', 'none', 'important');
                el.style.setProperty('width', 'auto', 'important');
                el.style.setProperty('max-width', 'calc(100vw - 92px)', 'important');
                el.style.setProperty('box-sizing', 'border-box', 'important');
              }
            }
          }
        });
      };
      new MutationObserver(handleBodyPopups).observe(document.body, {childList: true});
      document.querySelectorAll('[id*="toast"],[class*="toast"]').forEach(t => {
        new MutationObserver(() => upgradeEmojisIn(t, UI_MAP)).observe(t, {childList: true, subtree: true, characterData: true});
      });
      handleBodyPopups();
    }

    // J) Tastatur-Shortcuts (J/K/Enter/M/B/+/-/Esc)
    let kbdIdx = -1;
    function focusCard(d){
      const cards = Array.from(document.querySelectorAll('.feed-card')).filter(c => c.offsetParent !== null);
      if (!cards.length) return;
      cards.forEach(c => c.classList.remove('v74-kbd-focus'));
      kbdIdx = Math.max(0, Math.min(cards.length - 1, kbdIdx + d));
      cards[kbdIdx].classList.add('v74-kbd-focus');
      cards[kbdIdx].scrollIntoView({block: 'nearest', behavior: 'smooth'});
    }
    document.addEventListener('keydown', e => {
      const tag = (e.target && e.target.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || (e.target && e.target.isContentEditable)) return;
      const modal = document.getElementById('reader-modal') || document.querySelector('.reader-modal');
      const open = modal && getComputedStyle(modal).display !== 'none' && (modal.classList.contains('open') || modal.style.display === 'flex' || modal.style.display === 'block');
      if (open) {
        if (e.key === 'Escape') { if (typeof toggleModal === 'function') toggleModal('reader-modal', false); }
        else if (e.key === '+' || e.key === '=') applyFontSize(fontSize + 2);
        else if (e.key === '-') applyFontSize(fontSize - 2);
        return;
      }
      const k = e.key.toLowerCase();
      if (k === 'j') focusCard(1);
      else if (k === 'k') focusCard(-1);
      else if (kbdIdx >= 0) {
        const c = document.querySelector('.feed-card.v74-kbd-focus'); if (!c) return;
        if (e.key === 'Enter') { const b = c.querySelector('.reader-btn') || c.querySelector('a'); if (b) { e.preventDefault(); b.click(); } }
        else if (k === 'm') { const b = c.querySelector('.read-btn,[title*="gelesen"],[onclick*="Read"]'); if (b) b.click(); }
        else if (k === 'b') { const b = c.querySelector('.bm-btn,.bookmark-btn,[title*="Merken"],[onclick*="Bookmark"]'); if (b) b.click(); }
      }
    });

    onReady(() => {
      mountUI();
      manageSkeleton();
      upgradeBaseUI();

      // Suchfeld-Debounce (150ms)
      const sInp = findSearchInput();
      if (sInp && typeof sInp.oninput === 'function' && !sInp.dataset.v74Deb) {
        sInp.dataset.v74Deb = '1';
        const origFn = sInp.oninput; let st = null;
        sInp.oninput = function(ev){ clearTimeout(st); st = setTimeout(() => origFn.call(this, ev), 150); };
      }

      const modal = document.getElementById('reader-modal') || document.querySelector('.reader-modal');
      const rBody = document.getElementById('reader-body') || document.querySelector('.reader-body, .reader-content');
      if (modal) {
        const isOpen = () => getComputedStyle(modal).display !== 'none' && (modal.classList.contains('open') || modal.style.display === 'flex' || modal.style.display === 'block');
        new MutationObserver(() => { if (isOpen()) setTimeout(enhanceReader, 40); else stopTTS(); }).observe(modal, {attributes: true, attributeFilter: ['class', 'style']});
      }
      if (rBody) new MutationObserver(enhanceReader).observe(rBody, {childList: true});

      let fTimer = null;
      const onFeedChange = () => {
        clearTimeout(fTimer);
        fTimer = setTimeout(() => { manageSkeleton(); optimizeImages(); applyHighlights(false); upgradeBaseUI(); syncPermanentBookmarks(false); }, 120);
      };
      new MutationObserver(onFeedChange).observe(document.querySelector('.main') || document.body, {childList: true, subtree: true});
      document.querySelectorAll('[id*="modal"],[class*="modal"]').forEach(m => {
        if (m !== modal) new MutationObserver(() => upgradeEmojisIn(m, UI_MAP)).observe(m, {childList: true, subtree: true});
      });
      document.addEventListener('click', () => setTimeout(() => { upgradeBaseUI(); syncPermanentBookmarks(false); }, 120));

      let tries = 0;
      const wait = setInterval(() => {
        tries++; manageSkeleton();
        if ((typeof globalArticles !== 'undefined' && globalArticles.length > 0) || tries > 20) {
          clearInterval(wait); optimizeImages(); syncPermanentBookmarks(true); applyHighlights(false); upgradeBaseUI();
        }
      }, 400);
    });
  })();
  /* === News-Hub v74 Unified JS End === */

</script>
</body>
</html>
"""

SW_SCRIPT = """const CACHE_NAME = 'news-hub-v79';
const ASSETS = ['./manifest.json', 'https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap', 'https://cdnjs.cloudflare.com/ajax/libs/crypto-js/4.2.0/crypto-js.min.js'];
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(ASSETS))); self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => (k !== CACHE_NAME && k !== 'news-hub-imgs-v79')).map(k => caches.delete(k))))); self.clients.claim(); });
self.addEventListener('fetch', e => {
  const url = e.request.url;
  const cleanUrl = url.split('?')[0];
  if (url.includes('data.json') || url.includes('offline.json') || e.request.mode === 'navigate' || cleanUrl.endsWith('.html')) {
    e.respondWith(
      fetch(e.request)
        .then(res => { const cl = res.clone(); caches.open(CACHE_NAME).then(c => c.put(cleanUrl, cl)); return res; })
        .catch(() => caches.match(cleanUrl).then(m => m || caches.match(e.request, {ignoreSearch: true})))
    );
    return;
  }
  e.respondWith(
    caches.match(e.request, {ignoreSearch: true}).then(cached => {
      if (cached) return cached;
      return fetch(e.request).then(res => {
                                                                                        if (e.request.destination === 'image') {
          const cl = res.clone();
          caches.open('news-hub-imgs-v79').then(async c => {
            await c.put(e.request, cl);
            const keys = await c.keys();
            if (keys.length > 150) {
              for (const k of keys.slice(0, keys.length - 150)) await c.delete(k);
            }
          }).catch(()=>{});
        } else if (res && res.ok) {
          const cl = res.clone();
          caches.open(CACHE_NAME).then(c => c.put(e.request, cl)).catch(()=>{});
        }
        return res;
      }).catch(() => new Response('', {status: 404}));
    })
  );
});
"""

APP_MANIFEST = {
    "name": "News-Hub", "short_name": "NewsHub", "start_url": "./index.html", "display": "standalone",
    "background_color": "#121418", "theme_color": "#121418",
    "icons": [{"src": "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>⚡</text></svg>", "sizes": "192x192 512x512", "type": "image/svg+xml"}]
}


def render_page(feed_health, feeds, is_archive=False):
    now_str = datetime.datetime.now(datetime.timezone.utc).astimezone(BERLIN_TZ).strftime("%d.%m.%Y %H:%M")
    ok = sum(1 for h in feed_health if h["status"] == "ok" or h["code"] in (200, 304))
    failed = len(feed_health) - ok
    h_text = f'<span style="color:#eab308;cursor:pointer" onclick="toggleModal(\'health-modal\',true)">🟡 {ok}/{len(feed_health)} Feeds</span>' if failed > 0 else f'<span class="meta-clickable" onclick="toggleModal(\'health-modal\',true)">🟢 {ok}/{len(feed_health)} Feeds online</span>'

    return PAGE_TEMPLATE.replace("__PAGE_TITLE__", "Archiv" if is_archive else "News-Hub") \
                         .replace("__SIDEBAR_TITLE__", "Archiv (24–48h)" if is_archive else "News-Hub") \
                         .replace("__NAV_TARGET_URL__", "index.html" if is_archive else "archive.html") \
                         .replace("__NAV_TARGET_TEXT__", "← Zum Live-Feed" if is_archive else "📑 Zum Archiv (24–48h)") \
                         .replace("__MARK_ALL_BTN__", '<button class="source-btn" style="text-align:center;background:var(--border)" onclick="markAllRead()">✓ Alle gelesen</button>') \
                         .replace("__DESKTOP_REFRESH_BTN__", '<button class="btn" id="refresh-btn" onclick="triggerWorkflow()" title="GitHub Workflow starten (Taste: r)">🔄</button>') \
                         .replace("__NOW_STR__", now_str) \
                         .replace("__HEALTH_BLOCK__", h_text) \
                         .replace("__HEALTH_DATA__", json.dumps(feed_health, ensure_ascii=False)) \
                         .replace("__CONFIGURED_SOURCES__", json.dumps([f["title"] for f in feeds], ensure_ascii=False)) \
                         .replace("__IS_ARCHIVE__", "true" if is_archive else "false")


if __name__ == "__main__":
    os.makedirs("public", exist_ok=True)
    pw = os.environ.get("PAGE_PASSWORD", "")
    force = os.environ.get("FORCE_REFRESH", "").lower() in ("true", "1")
    cutoff_ts = int((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=MAX_RETENTION_HOURS)).timestamp())

    cached, meta, existing_offline = load_cached_state()
    cached = [a for a in cached if a.get("_ts", 0) > cutoff_ts]
    trans_cache = load_translation_cache()
    feeds = parse_opml()

    raw_items, new_meta, feed_health = fetch_all_feeds(feeds, meta)

    with open("public/cache_meta.json", "w", encoding="utf-8") as f:
        json.dump(new_meta, f, separators=(',', ':'))

    # Neue Artikel zuerst filtern (exakter Link), dann kostenlos übersetzen & Teaser bereinigen,
    # damit der Duplikat-Check auch sprachübergreifend (EN <-> DE) sauber greift.
    cached_links = {c["link"] for c in cached}
    fresh_raw = [r for r in raw_items if r["link"] not in cached_links]
    fresh_processed = process_delta_free(fresh_raw, trans_cache) if fresh_raw else []

    # Cache auf die neuesten 1500 Einträge begrenzen und mit ausliefern
    if len(trans_cache) > 1500:
        kept = sorted(trans_cache.items(), key=lambda kv: kv[1].get("ts", 0) if isinstance(kv[1], dict) else 0, reverse=True)[:1500]
        trans_cache = dict(kept)
    with open("public/translation_cache.json", "w", encoding="utf-8") as f:
        json.dump(trans_cache, f, ensure_ascii=False, separators=(',', ':'))

    new_items = []
    merged_updates = False
    for r in fresh_processed:
        r_feat = extract_features(r["title"])
        r_orig_feat = extract_features(r["orig_title"]) if r.get("orig_title") else None
        m = None
        for c in cached:
            c_feat = extract_features(c["title"])
            if is_dup(r["title"], c["title"], r_feat, c_feat):
                m = c
                break
            if r_orig_feat and is_dup(r["orig_title"], c["title"], r_orig_feat, c_feat):
                m = c
                break
        if m:
            if r["source"] != m["source"] and r["source"] not in m.setdefault("other_sources", []):
                m["other_sources"].append(r["source"])
                merged_updates = True
            seen_links = {d.get("link") for d in m.setdefault("merged_details", [])}
            if r.get("link") and r["link"] not in seen_links and r["link"] != m.get("link"):
                m["merged_details"].append({
                    "source": r["source"],
                    "title": r["title"],
                    "link": r["link"],
                    "matched_with": m["title"]
                })
                merged_updates = True
        else:
            new_items.append(r)

    print(f"📦 Neue Unikate: {len(new_items)} (Cache: {len(cached)}, Übersetzungs-Cache: {len(trans_cache)})")
    bundled = consolidate_articles(new_items, allow_image_adopt=True)
    combined = (bundled + cached) if bundled else cached
    final = sorted(consolidate_articles(combined, allow_image_adopt=False), key=lambda a: a.get("_ts", 0), reverse=True)

    offline_data = build_offline_archive(final, existing_offline)

    frontend_data = [{
        "title": a["title"], "link": a["link"], "source": a["source"], "summary": a["summary"],
        "published": a.get("published"), "_ts": a.get("_ts", 0),
        **({"orig_title": a["orig_title"]} if a.get("orig_title") else {}),
        **({"translated": True} if a.get("translated") else {}),
        **({"image": a["image"]} if a.get("image") else {}),
        **({"other_sources": a["other_sources"]} if a.get("other_sources") else {}),
        **({"merged_details": a["merged_details"]} if a.get("merged_details") else {})
    } for a in final]

    should_deploy = True or bool(new_items or merged_updates or force or not os.path.exists("public/index.html"))
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as gh:
            gh.write(f"deploy={'true' if should_deploy else 'false'}\n")

    json_payload = json.dumps(frontend_data, ensure_ascii=False, separators=(',', ':'))
    with open("public/data.json", "w", encoding="utf-8") as f:
        f.write(encrypt_payload(json_payload, pw, compress=True) if pw else compress_text(json_payload))

    offline_payload = json.dumps(offline_data, ensure_ascii=False, separators=(',', ':'))
    with open("public/offline.json", "w", encoding="utf-8") as f:
        f.write(encrypt_payload(offline_payload, pw, compress=True) if pw else compress_text(offline_payload))

    with open("public/sw.js", "w", encoding="utf-8") as f:
        f.write(SW_SCRIPT)
    with open("public/manifest.json", "w", encoding="utf-8") as f:
        json.dump(APP_MANIFEST, f)
    with open("public/index.html", "w", encoding="utf-8") as f:
        f.write(render_page(feed_health, feeds, is_archive=False))
    with open("public/archive.html", "w", encoding="utf-8") as f:
        f.write(render_page(feed_health, feeds, is_archive=True))
