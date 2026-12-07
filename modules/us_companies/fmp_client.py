"""FMP (Financial Modeling Prep) API client for the US Companies module.

Synchronous wrapper around httpx — caching, rate-limiting and exponential
backoff.  The API key is injected here and never reaches the browser.
"""
import json
import os
import random
import time
import threading
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import httpx

import config

# Persisted company-universe cache (survives restarts / FMP slowness).
_UNIVERSE_CACHE_FILE = os.path.join(config.BASE_DIR, '.cache', 'us_universe.json')

# ── In-memory TTL cache ──────────────────────────────────────────────

_cache_store: Dict[str, tuple] = {}   # key → (value, expire_ts)
_cache_lock = threading.Lock()


def _cache_get(key: str):
    with _cache_lock:
        hit = _cache_store.get(key)
        if hit and hit[1] > time.time():
            return True, hit[0]
    return False, None


def _cache_set(key: str, value: Any, ttl: int):
    with _cache_lock:
        _cache_store[key] = (value, time.time() + ttl)


# ── Simple token-bucket rate limiter ─────────────────────────────────

class _RateLimiter:
    def __init__(self, per_minute: int):
        self.capacity = per_minute
        self.tokens = float(per_minute)
        self.refill_per_sec = per_minute / 60.0
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity,
                              self.tokens + (now - self.last) * self.refill_per_sec)
            self.last = now
            if self.tokens >= 1:
                self.tokens -= 1
                return
        # Wait for a token
        wait = (1 - self.tokens) / self.refill_per_sec
        time.sleep(min(wait, 2.0))
        self.acquire()


_limiter = _RateLimiter(config.FMP_RATE_LIMIT_PER_MIN)
_http = httpx.Client(timeout=30.0, headers={"Accept": "application/json"})


class FmpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _clean(params: Dict[str, Any]) -> Dict[str, str]:
    return {k: str(v) for k, v in params.items() if v is not None and v != ""}


def _raw_fetch(url: str, attempt: int = 0) -> Any:
    _limiter.acquire()
    res = _http.get(url)
    if (res.status_code == 429 or res.status_code >= 500) and attempt < 4:
        delay = min(2 ** attempt * 0.5 + random.random() * 0.3, 8.0)
        time.sleep(delay)
        return _raw_fetch(url, attempt + 1)
    if res.status_code >= 400:
        body = (res.text or "")[:200]
        raise FmpError(res.status_code, f"FMP {res.status_code}: {body}")
    return res.json()


def fmp(endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        ttl_seconds: Optional[int] = None) -> Any:
    """Fetch an FMP stable endpoint with caching, rate-limiting, backoff."""
    params = params or {}
    ttl = config.FMP_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    clean = _clean(params)
    cache_key = f"{endpoint}?{urlencode(clean)}"

    ok, cached_val = _cache_get(cache_key)
    if ok:
        return cached_val

    url = (f"{config.FMP_BASE_URL}/{endpoint}"
           f"?{urlencode({**clean, 'apikey': config.FMP_API_KEY})}")
    value = _raw_fetch(url)
    _cache_set(cache_key, value, ttl)
    return value


def _first(x):
    """Return first element if list, else x."""
    if isinstance(x, list):
        return x[0] if x else None
    return x


def _safe(fn, fallback=None):
    """Call fn(); swallow exceptions and return fallback."""
    try:
        return fn()
    except Exception:
        return fallback


# ── Company universe (preloaded for instant in-memory search) ────────
#
# The full FMP stock list (~90k symbols on the global/Ultimate plan) is
# fetched once and held in memory.  Every keystroke then filters this list
# locally — no network round-trip — so search is instant.

_UNIVERSE_TTL = 24 * 3600          # refresh the list at most once a day
_universe_lock = threading.Lock()
_universe: list = []               # [{"symbol","name","exchange","country","_s","_n"}]
_universe_loaded_at = 0.0
_universe_loading = False
_universe_ready = threading.Event()   # set whenever a build attempt finishes
_sym_index: Dict[str, dict] = {}      # symbol -> universe item (O(1) lookups)


def _exchange_suffix_map() -> dict:
    """Map a symbol suffix (e.g. '.NS') -> (exchange, countryCode).

    Built once from FMP's available-exchanges and cached.  Lets us label
    global tickers (RELIANCE.NS -> NSE / IN) without per-symbol lookups.
    """
    data = _safe(lambda: fmp("available-exchanges", {}, _UNIVERSE_TTL), []) or []
    m = {}
    for e in data:
        if not isinstance(e, dict):
            continue
        suf = (e.get("symbolSuffix") or "").strip()
        if suf and suf.upper() != "N/A":
            m[suf.upper()] = (e.get("exchange"), e.get("countryCode") or "")
    return m


def _exchange_for(symbol: str, suffix_map: dict):
    """Return (exchange, countryCode) for a symbol from its suffix.

    No suffix → treated as a U.S. listing.  Unknown suffix → (None, None).
    """
    if "." in symbol:
        suf = "." + symbol.rsplit(".", 1)[1]
        hit = suffix_map.get(suf.upper())
        if hit:
            return hit
        return (None, None)
    return ("US", "US")


def _fetch_stock_list() -> list:
    """Fetch the full symbol list with a long timeout (it can be ~7MB and FMP
    sometimes serves it slowly). Bypasses the small-response shared timeout."""
    _limiter.acquire()
    url = (f"{config.FMP_BASE_URL}/stock-list"
           f"?{urlencode({'apikey': config.FMP_API_KEY})}")
    res = _http.get(url, timeout=180.0)
    if res.status_code >= 400:
        raise FmpError(res.status_code, (res.text or "")[:200])
    return res.json()


def _build_universe() -> list:
    raw = _fetch_stock_list()
    suffix_map = _exchange_suffix_map()
    items = []
    for r in (raw or []):
        if not isinstance(r, dict):
            continue
        sym = r.get("symbol")
        if not sym:
            continue
        name = r.get("companyName") or r.get("name") or ""
        exchange, country = _exchange_for(sym, suffix_map)
        items.append({
            "symbol": sym,
            "name": name,
            "exchange": exchange,
            "country": country,
            "_s": sym.lower(),
            "_n": name.lower(),
        })
    return items


def _save_universe_disk(items: list) -> None:
    """Persist a slim universe to disk so restarts don't re-download 7MB."""
    try:
        os.makedirs(os.path.dirname(_UNIVERSE_CACHE_FILE), exist_ok=True)
        slim = [{"symbol": it["symbol"], "name": it["name"],
                 "exchange": it["exchange"], "country": it["country"]}
                for it in items]
        tmp = _UNIVERSE_CACHE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(slim, f)
        os.replace(tmp, _UNIVERSE_CACHE_FILE)
    except Exception:
        pass


def _load_universe_disk():
    """Return (items, mtime) from the on-disk cache, or (None, 0)."""
    try:
        with open(_UNIVERSE_CACHE_FILE) as f:
            slim = json.load(f)
        if not slim:
            return None, 0.0
        items = [{**r, "_s": r["symbol"].lower(), "_n": (r.get("name") or "").lower()}
                 for r in slim]
        return items, os.path.getmtime(_UNIVERSE_CACHE_FILE)
    except Exception:
        return None, 0.0


def ensure_universe(force: bool = False, wait: float = 0.0) -> list:
    """Ensure the company universe is loaded; return it.

    Resilient: serves instantly from memory, else from the on-disk cache, and
    only blocks on a (possibly slow) FMP download as a last resort. A single
    thread refreshes from FMP in the background and updates the disk cache.
    """
    global _universe, _universe_loaded_at, _universe_loading, _sym_index

    with _universe_lock:
        if _universe and not force and (time.time() - _universe_loaded_at) < _UNIVERSE_TTL:
            return _universe

    # Memory empty → load the disk cache immediately so search never waits on FMP.
    if not _universe:
        items, ts = _load_universe_disk()
        if items:
            with _universe_lock:
                if not _universe:
                    _universe = items
                    _universe_loaded_at = ts
                    _sym_index = {it["symbol"]: it for it in items}

    # Decide whether to (re)build from FMP.
    with _universe_lock:
        stale = (not _universe) or (time.time() - _universe_loaded_at) >= _UNIVERSE_TTL
        if _universe_loading or (not force and not stale):
            should_build = False
        else:
            _universe_loading = True
            should_build = True
            _universe_ready.clear()

    if should_build:
        try:
            items = _build_universe()
            if items:
                with _universe_lock:
                    _universe = items
                    _universe_loaded_at = time.time()
                    _sym_index = {it["symbol"]: it for it in items}
                _save_universe_disk(items)
        finally:
            with _universe_lock:
                _universe_loading = False
            _universe_ready.set()
    elif wait > 0 and not _universe:
        _universe_ready.wait(wait)

    with _universe_lock:
        return _universe


def preload_universe_async() -> None:
    """Kick off a background load so the list is ready before the user types."""
    if _universe_ready.is_set() and _universe:
        return
    threading.Thread(
        target=lambda: _safe(ensure_universe),
        daemon=True,
    ).start()


def _legacy_search(query: str) -> list:
    """Live FMP search — fallback used only if the universe can't load."""
    by_symbol = _safe(lambda: fmp("search-symbol", {"query": query, "limit": 10}, 600), [])
    by_name = _safe(lambda: fmp("search-name", {"query": query, "limit": 10}, 600), [])
    seen = set()
    merged = []
    for r in [*(by_symbol or []), *(by_name or [])]:
        sym = r.get("symbol") if isinstance(r, dict) else None
        if not sym or sym in seen:
            continue
        seen.add(sym)
        merged.append({
            "symbol": sym,
            "name": r.get("name"),
            "exchange": r.get("exchangeFullName") or r.get("exchange"),
            "currency": r.get("currency"),
        })
        if len(merged) >= 12:
            break
    return merged


# ── High-level API functions (mirror the FastAPI routers) ────────────

def search(query: str, limit: int = 12) -> list:
    q = query.strip().lower()
    if not q:
        return []

    # Wait briefly for the (usually already-finished) preload rather than
    # falling back to the slow live search while it's still loading.
    # Short wait only: with the disk cache the universe is normally already in
    # memory. If it isn't (first-ever run, or FMP is down) fail fast to the
    # small live-search endpoints rather than hanging on the 7MB download.
    universe = ensure_universe(wait=4.0) or []
    if not universe:
        return _legacy_search(query)

    # Rank: exact symbol > symbol prefix > name prefix > substring match.
    sym_exact, sym_prefix, name_prefix, substr = [], [], [], []
    for it in universe:
        s, n = it["_s"], it["_n"]
        if s == q:
            sym_exact.append(it)
        elif s.startswith(q):
            sym_prefix.append(it)
        elif n.startswith(q):
            name_prefix.append(it)
        elif q in s or q in n:
            substr.append(it)

    sym_prefix.sort(key=lambda it: it["_s"])
    name_prefix.sort(key=lambda it: it["_n"])
    ranked = sym_exact + sym_prefix + name_prefix + substr
    return [
        {
            "symbol": it["symbol"],
            "name": it["name"],
            "exchange": it.get("exchange"),
            "country": it.get("country"),
            "currency": None,
        }
        for it in ranked[:limit]
    ]


# ── US-listing (ADR) resolution ──────────────────────────────────────
#
# FMP's analyst, news, transcript, filing and 13F datasets are keyed to the
# US listing. Many non-US companies also trade as a US ADR (Toyota 7203.T ->
# TM, Infosys -> INFY, …) under which FMP DOES carry all of that data. So for
# a non-US symbol we resolve its US ADR by company-name search and pull the
# US-coverage datasets from it.

_adr_cache: Dict[str, Any] = {}      # local symbol -> ADR symbol or None
_MAJOR_US = {"NYSE", "NASDAQ", "AMEX"}


def _name_tokens(s: str) -> set:
    import re
    s = (s or "").lower()
    for w in (" corporation", " corp", " limited", " ltd", " incorporated",
              " inc", " plc", " ag", " sa", " nv", " co", " company",
              " group", " holdings", " holding"):
        s = s.replace(w, " ")
    return set(re.sub(r"[^a-z0-9 ]", " ", s).split())


def us_listing(symbol: str):
    """Return the US-listed symbol for a company.

    US symbol (no suffix) -> itself. Non-US symbol -> its US ADR if one exists
    (matched by company name on a major US exchange), else None. Cached.
    """
    sym = (symbol or "").upper()
    if not sym:
        return None
    if "." not in sym:
        return sym
    if sym in _adr_cache:
        return _adr_cache[sym]
    item = _sym_index.get(sym)
    name = (item or {}).get("name") or sym.split(".")[0]
    toks = _name_tokens(name)
    res = _safe(lambda: fmp("search-name", {"query": name, "limit": 20}, 86400), []) or []
    adr = None
    for r in res:
        if not isinstance(r, dict):
            continue
        s = (r.get("symbol") or "").upper()
        ex = (r.get("exchange") or "").upper()
        if ex in _MAJOR_US and "." not in s:
            if toks and (toks & _name_tokens(r.get("name"))):
                adr = s
                break
    _adr_cache[sym] = adr
    return adr


def overview(symbol: str) -> dict:
    sym = symbol.upper()
    adr = us_listing(sym)
    asym = adr or sym                       # ADR for analyst data when available
    profile = _safe(lambda: fmp("profile", {"symbol": sym}))
    quote = _safe(lambda: fmp("quote", {"symbol": sym}, 60))
    key_metrics = _safe(lambda: fmp("key-metrics-ttm", {"symbol": sym}))
    ratios = _safe(lambda: fmp("ratios-ttm", {"symbol": sym}))
    scores = _safe(lambda: fmp("financial-scores", {"symbol": sym}))
    ptc = _safe(lambda: fmp("price-target-consensus", {"symbol": asym}))
    grade_consensus = _safe(lambda: fmp("grades-consensus", {"symbol": asym}))
    return {
        "symbol": sym,
        # ADR symbol if this is a non-US company with a US listing, else None.
        "usListing": adr if (adr and adr != sym) else None,
        "profile": _first(profile),
        "quote": _first(quote),
        "keyMetrics": _first(key_metrics),
        "ratios": _first(ratios),
        "scores": _first(scores),
        "priceTarget": _first(ptc),
        "gradeConsensus": _first(grade_consensus),
    }


def statements(symbol: str, stmt_type: str, period: str = "annual", limit: int = 10) -> list:
    mapping = {
        "income": "income-statement",
        "balance": "balance-sheet-statement",
        "cashflow": "cash-flow-statement",
    }
    endpoint = mapping.get(stmt_type)
    if not endpoint:
        return []
    limit = min(limit, 10)
    return fmp(endpoint, {"symbol": symbol.upper(), "period": period, "limit": limit})


def key_metrics(symbol: str, period: str = "annual") -> list:
    return fmp("key-metrics", {"symbol": symbol.upper(), "period": period, "limit": 10})


def ratios(symbol: str, period: str = "annual") -> list:
    return fmp("ratios", {"symbol": symbol.upper(), "period": period, "limit": 10})


def estimates(symbol: str, period: str = "annual") -> list:
    sym = symbol.upper()
    try:
        return fmp("analyst-estimates", {"symbol": sym, "period": period, "limit": 10})
    except Exception:
        return fmp("analyst-estimates", {"symbol": sym, "period": "annual", "limit": 10})


def analyst_activity(symbol: str) -> dict:
    sym = us_listing(symbol) or symbol.upper()   # analyst coverage is on the US listing
    targets = _safe(lambda: fmp("price-target-news", {"symbol": sym, "limit": 20}, 1800), [])
    grades = _safe(lambda: fmp("grades", {"symbol": sym, "limit": 20}, 1800), [])
    return {"targets": targets, "grades": grades}


def prices(symbol: str) -> list:
    data = fmp("historical-price-eod/full", {"symbol": symbol.upper()}, 3600)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("historical", [])
    return []


def peers(symbol: str):
    return fmp("stock-peers", {"symbol": symbol.upper()}, 86400)


def segments(symbol: str, kind: str, period: str = "annual") -> list:
    endpoint = ("revenue-geographic-segmentation"
                if kind == "geographic"
                else "revenue-product-segmentation")
    sym = us_listing(symbol) or symbol.upper()
    return fmp(endpoint, {"symbol": sym, "period": period, "structure": "flat"}, 86400)


def dividends(symbol: str) -> list:
    return fmp("dividends", {"symbol": symbol.upper(), "limit": 40}, 86400)


def splits(symbol: str) -> list:
    return fmp("splits", {"symbol": symbol.upper(), "limit": 20}, 86400)


def filings(symbol: str) -> list:
    # For non-US companies this resolves to the US ADR, whose SEC filings
    # include 6-K / 20-F — i.e. the company's corporate announcements.
    from datetime import datetime, timezone, timedelta
    sym = us_listing(symbol) or symbol.upper()
    to = datetime.now(timezone.utc).date()
    frm = to - timedelta(days=730)
    return fmp(
        "sec-filings-search/symbol",
        {"symbol": sym, "from": frm.isoformat(), "to": to.isoformat(), "limit": 100},
        3600,
    )


# Country code -> Google News locale (hl, gl, ceid). Default falls back to US/EN.
_NEWS_LOCALE = {
    'US': ('en-US', 'US', 'US:en'), 'IN': ('en-IN', 'IN', 'IN:en'),
    'JP': ('ja', 'JP', 'JP:ja'),    'KR': ('ko', 'KR', 'KR:ko'),
    'CN': ('zh-CN', 'CN', 'CN:zh-Hans'), 'HK': ('en-HK', 'HK', 'HK:en'),
    'IL': ('en-IL', 'IL', 'IL:en'), 'GB': ('en-GB', 'GB', 'GB:en'),
    'DE': ('de', 'DE', 'DE:de'),    'FR': ('fr', 'FR', 'FR:fr'),
    'CA': ('en-CA', 'CA', 'CA:en'), 'AU': ('en-AU', 'AU', 'AU:en'),
}


def _google_news(query: str, country: str = None, limit: int = 20) -> list:
    """Company news via Google News RSS — free, global, all exchanges."""
    import xml.etree.ElementTree as ET
    from html import unescape

    hl, gl, ceid = _NEWS_LOCALE.get((country or '').upper(), ('en-US', 'US', 'US:en'))
    url = ("https://news.google.com/rss/search?"
           + urlencode({'q': query, 'hl': hl, 'gl': gl, 'ceid': ceid}))
    cache_key = f"gnews?{url}"
    ok, cached = _cache_get(cache_key)
    if ok:
        return cached
    try:
        res = _http.get(url, timeout=10.0)
        if res.status_code >= 400:
            return []
        root = ET.fromstring(res.content)
        items = []
        for it in root.iter('item'):
            title = unescape(it.findtext('title') or '')
            src_el = it.find('source')
            src = src_el.text if src_el is not None else ''
            if src and title.endswith(' - ' + src):
                title = title[: -(len(src) + 3)]
            items.append({
                "title": title,
                "url": it.findtext('link') or '',
                "publishedDate": it.findtext('pubDate') or '',
                "site": src,
                "publisher": src,
            })
            if len(items) >= limit:
                break
        _cache_set(cache_key, items, 900)
        return items
    except Exception:
        return []


def news(symbol: str) -> list:
    sym = symbol.upper()
    # FMP covers US stock news well; use it first.
    data = _safe(lambda: fmp("news/stock", {"symbols": sym, "limit": 20}, 900), []) or []
    if data:
        return data
    # Non-US with a US ADR: FMP carries structured news under the ADR.
    adr = us_listing(sym)
    if adr and adr != sym:
        data = _safe(lambda: fmp("news/stock", {"symbols": adr, "limit": 20}, 900), []) or []
        if data:
            return data
    # Final fallback (no ADR): Google News by company name.
    item = _sym_index.get(sym)
    name = (item or {}).get('name')
    country = (item or {}).get('country')
    query = (name or sym.split('.')[0]) + ' stock'
    return _google_news(query, country)


def earnings(symbol: str) -> list:
    return fmp("earnings", {"symbol": symbol.upper(), "limit": 10}, 3600)


def transcript_dates(symbol: str) -> list:
    """Available earnings-call transcripts: [{quarter, fiscalYear, date}, ...].

    Resolves to the US ADR for non-US companies (transcripts are keyed there).
    """
    sym = us_listing(symbol) or symbol.upper()
    return fmp("earning-call-transcript-dates", {"symbol": sym}, 3600)


def transcript(symbol: str, year, quarter) -> dict:
    """Full transcript text for one call. Returns {date, period, content}."""
    sym = us_listing(symbol) or symbol.upper()
    data = fmp(
        "earning-call-transcript",
        {"symbol": sym, "year": year, "quarter": quarter},
        86400,
    )
    row = _first(data) or {}
    return {
        "symbol": sym,
        "year": row.get("year"),
        "quarter": row.get("period") or row.get("quarter"),
        "date": row.get("date"),
        "content": row.get("content") or "",
    }


def press_releases(symbol: str) -> list:
    sym = us_listing(symbol) or symbol.upper()
    return fmp("news/press-releases", {"symbols": sym, "limit": 20}, 900)


def _candidate_quarters(n: int = 6):
    """Most recent (year, quarter) pairs, newest first.

    13F filings lag the quarter end by ~45 days, so we probe the latest few
    quarters and use the first that has data.
    """
    from datetime import datetime, timezone
    d = datetime.now(timezone.utc)
    y, q = d.year, (d.month - 1) // 3 + 1
    out = []
    for _ in range(n):
        out.append((y, q))
        q -= 1
        if q == 0:
            q, y = 4, y - 1
    return out


def institutional_ownership(symbol: str, holders_limit: int = 25) -> dict:
    """13F institutional holdings: latest quarter summary + top holders."""
    sym = us_listing(symbol) or symbol.upper()   # 13F is filed on the US ADR
    period, summary = None, {}
    for (y, q) in _candidate_quarters():
        rows = _safe(lambda: fmp(
            "institutional-ownership/symbol-positions-summary",
            {"symbol": sym, "year": y, "quarter": q}, 86400), [])
        row = _first(rows)
        if row:
            period = {"year": y, "quarter": q, "date": row.get("date")}
            summary = row
            break
    holders = []
    if period:
        holders = _safe(lambda: fmp(
            "institutional-ownership/extract-analytics/holder",
            {"symbol": sym, "year": period["year"], "quarter": period["quarter"],
             "page": 0, "limit": holders_limit}, 86400), []) or []
    return {"period": period, "summary": summary, "holders": holders}
