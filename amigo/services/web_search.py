r"""
web_search.py - Adaptive, Tiered, Zero-Hardcoding Web Retrieval Engine.

Drop-in replacement built from scratch for low-latency, leak-free,
multi-provider web search, deep DOM evidence extraction, media lookup,
and live financial quotes.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import email.utils
from enum import Enum
import html
from html.parser import HTMLParser
import json
import locale
import logging
import math
import os
import re
import threading
import time
from typing import Any, Awaitable, Callable, Iterable, Optional
import unicodedata
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET

try:
    import httpx
    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False

try:
    import trafilatura  # type: ignore[import-untyped]
    _HAS_TRAFILATURA = True
except ImportError:
    trafilatura = None  # type: ignore[assignment]
    _HAS_TRAFILATURA = False

logger = logging.getLogger("amigo.web_search")
for _noisy in ("ddgs", "ddgs.ddgs", "duckduckgo_search", "httpx", "httpcore", "primp", "urllib3"):
    logging.getLogger(_noisy).setLevel(logging.ERROR)

__all__ = [
    "ProviderTier",
    "SearchConfig",
    "SearchProvider",
    "SearchEngine",
    "SearchResult",
    "SearchResponse",
    "YTVideo",
    "Quote",
    "register_provider",
    "unregister_provider",
    "get_default_engine",
    "search_web",
    "async_search_web",
    "async_search_images",
    "search_images",
    "async_search_videos",
    "search_videos",
    "format_for_llm",
    "scrape_web_info",
    "searchGoogle",
    "resolve_youtube_video",
    "searchYoutube",
    "get_stock_quote",
    "async_get_stock_quote",
    "format_quote",
    "clean_search_query",
    "detect_query_type",
    "warmup",
    "shutdown",
    "async_shutdown",
]


# ──────────────────────────────────────────────────────────────────────────────
# 1. Dynamic Runtime Environment Discovery & Configuration
# ──────────────────────────────────────────────────────────────────────────────

def _discover_os_locale() -> tuple[str, str, str]:
    """Derives (language_code, country_code, region_tag) dynamically from host OS."""
    lang_code = ""
    country_code = ""

    if os.name == "nt":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85) > 0:
                parts = [p for p in buf.value.replace("_", "-").split("-") if p]
                if parts and len(parts[0]) in (2, 3) and parts[0].isalpha():
                    lang_code = parts[0].lower()
                for part in reversed(parts):
                    if len(part) == 2 and part.isalpha():
                        country_code = part.upper()
                        break
        except Exception:
            pass

        if not country_code:
            try:
                import ctypes
                buf = ctypes.create_unicode_buffer(16)
                if ctypes.windll.kernel32.GetUserDefaultGeoName(buf, 16) > 0:
                    val = buf.value.strip().upper()
                    if len(val) == 2 and val.isalpha():
                        country_code = val
            except Exception:
                pass

    if not country_code or not lang_code:
        for var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
            env_val = os.getenv(var, "").split(".")[0].replace("-", "_")
            if "_" in env_val:
                l_part, c_part = env_val.split("_", 1)
                if not lang_code and len(l_part) in (2, 3) and l_part.isalpha():
                    lang_code = l_part.lower()
                c_clean = c_part.split("_")[0].upper()
                if not country_code and len(c_clean) == 2 and c_clean.isalpha():
                    country_code = c_clean
                break

    if not country_code or not lang_code:
        try:
            sys_loc = (locale.getlocale()[0] or "").replace("-", "_")
            if "_" in sys_loc:
                l_part, c_part = sys_loc.split("_", 1)
                if not lang_code and l_part.isalpha():
                    lang_code = l_part.lower()
                if not country_code and len(c_part) == 2 and c_part.isalpha():
                    country_code = c_part.upper()
        except Exception:
            pass

    region_tag = f"{country_code.lower()}-{lang_code}" if (country_code and lang_code) else ""
    return lang_code, country_code, region_tag


OS_LANG, PC_COUNTRY_CODE, _OS_REGION_TAG = _discover_os_locale()


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class SearchConfig:
    """Dynamic runtime configuration driven by environment variables or caller overrides."""
    lang: str = ""
    country: str = ""
    region: str = ""
    yt_region: str = ""
    user_agent: str = ""
    proxy: Optional[str] = None

    connect_timeout_s: float = 2.5
    provider_timeout_s: float = 4.2
    fast_provider_timeout_s: float = 2.6
    race_budget_s: float = 4.8
    fast_race_budget_s: float = 2.9
    grace_window_s: float = 0.55
    fast_grace_window_s: float = 0.30
    fetch_budget_s: float = 2.6
    fast_fetch_budget_s: float = 1.4
    per_page_fetch_timeout_s: float = 2.2
    max_fetch_bytes: int = 393_216  # 384 KiB streaming cap
    max_deep_fetch_pages: int = 4
    min_primary_quorum: int = 2
    max_per_domain: int = 2

    cache_capacity: int = 512
    result_cache_ttl_s: float = 300.0
    media_cache_ttl_s: float = 1800.0
    quote_cache_ttl_s: float = 30.0
    max_workers: int = 16

    # Optional provider credentials / endpoints (auto-discovered from env)
    searxng_urls: tuple[str, ...] = ()
    tavily_api_key: str = ""
    brave_api_key: str = ""
    serper_api_key: str = ""
    exa_api_key: str = ""
    google_cse_key: str = ""
    google_cse_cx: str = ""

    @classmethod
    def from_env(cls) -> SearchConfig:
        lang = os.getenv("AMIGO_SEARCH_LANG", "").strip().lower() or OS_LANG
        country = os.getenv("AMIGO_SEARCH_COUNTRY", "").strip().upper() or PC_COUNTRY_CODE
        region = os.getenv("AMIGO_SEARCH_REGION", "").strip() or (
            f"{country.lower()}-{lang}" if (country and lang) else _OS_REGION_TAG
        )
        yt_region = os.getenv("AMIGO_YT_REGION", "").strip().upper() or country

        raw_searx = os.getenv("AMIGO_SEARXNG_URLS", "") or os.getenv("AMIGO_SEARXNG_URL", "")
        searx_urls = tuple(u.strip().rstrip("/") for u in raw_searx.split(",") if u.strip())

        ua = os.getenv("AMIGO_USER_AGENT", "").strip() or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        )
        proxy = os.getenv("AMIGO_SEARCH_PROXY", "").strip() or None

        return cls(
            lang=lang,
            country=country,
            region=region,
            yt_region=yt_region,
            user_agent=ua,
            proxy=proxy,
            connect_timeout_s=_env_float("AMIGO_SEARCH_CONNECT_TIMEOUT", 2.5),
            provider_timeout_s=_env_float("AMIGO_SEARCH_PROVIDER_TIMEOUT", 4.2),
            fast_provider_timeout_s=_env_float("AMIGO_SEARCH_FAST_PROVIDER_TIMEOUT", 2.6),
            race_budget_s=_env_float("AMIGO_SEARCH_RACE_BUDGET", 4.8),
            fast_race_budget_s=_env_float("AMIGO_SEARCH_FAST_RACE_BUDGET", 2.9),
            grace_window_s=_env_float("AMIGO_SEARCH_GRACE_WINDOW", 0.55),
            fast_grace_window_s=_env_float("AMIGO_SEARCH_FAST_GRACE_WINDOW", 0.30),
            fetch_budget_s=_env_float("AMIGO_SEARCH_FETCH_BUDGET", 2.6),
            fast_fetch_budget_s=_env_float("AMIGO_SEARCH_FAST_FETCH_BUDGET", 1.4),
            per_page_fetch_timeout_s=_env_float("AMIGO_SEARCH_PAGE_TIMEOUT", 2.2),
            max_fetch_bytes=_env_int("AMIGO_SEARCH_MAX_FETCH_BYTES", 393_216),
            max_deep_fetch_pages=_env_int("AMIGO_SEARCH_MAX_FETCH_PAGES", 4),
            min_primary_quorum=_env_int("AMIGO_SEARCH_PRIMARY_QUORUM", 2),
            max_per_domain=_env_int("AMIGO_SEARCH_MAX_PER_DOMAIN", 2),
            cache_capacity=_env_int("AMIGO_SEARCH_CACHE_CAP", 512),
            result_cache_ttl_s=_env_float("AMIGO_SEARCH_CACHE_TTL", 300.0),
            searxng_urls=searx_urls,
            tavily_api_key=os.getenv("TAVILY_API_KEY", "").strip(),
            brave_api_key=os.getenv("BRAVE_API_KEY", "").strip(),
            serper_api_key=os.getenv("SERPER_API_KEY", "").strip(),
            exa_api_key=os.getenv("EXA_API_KEY", "").strip(),
            google_cse_key=os.getenv("GOOGLE_CSE_KEY", "").strip(),
            google_cse_cx=os.getenv("GOOGLE_CSE_CX", "").strip(),
        )


def _normalize_timelimit(freshness: Optional[str]) -> Optional[str]:
    if not freshness:
        return None
    val = freshness.strip().lower()
    mapping = {
        "d": "d", "day": "d", "today": "d", "24h": "d", "1d": "d",
        "w": "w", "week": "w", "7d": "w",
        "m": "m", "month": "m", "30d": "m",
        "y": "y", "year": "y", "365d": "y",
    }
    return mapping.get(val)


# ──────────────────────────────────────────────────────────────────────────────
# 2. Data Structures
# ──────────────────────────────────────────────────────────────────────────────

class ProviderTier(Enum):
    PRIMARY = "primary"      # General web search engines (required for quorum)
    NEWS = "news"            # Real-time news feeds
    KNOWLEDGE = "knowledge"  # Structured encyclopedic / reference stores


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str
    source: str
    domain: str
    published: str = ""
    age_days: Optional[float] = None
    score: float = 0.0
    rrf_score: float = 0.0
    fetched_content: str = ""
    authority_score: float = 0.0
    consensus_score: float = 0.0
    corroborated_by: list[str] = field(default_factory=list)
    trust_tier: str = "UNVERIFIED"
    is_redirect_wrapper: bool = False

    @property
    def relevance_score(self) -> float:
        return self.score

    @property
    def credibility(self) -> float:
        return round(min(1.0, max(0.1, self.authority_score * 0.45 + self.consensus_score * 0.55)), 3)

    def clone(self) -> SearchResult:
        return replace(self, corroborated_by=list(self.corroborated_by))


@dataclass
class SearchResponse:
    query: str
    results: list[SearchResult]
    query_type: str = "adaptive_consensus"
    structured_data: dict[str, Any] = field(default_factory=dict)
    cache_hit: bool = False
    search_time_ms: int = 0
    engines_used: list[str] = field(default_factory=list)

    def clone(self, *, cache_hit: Optional[bool] = None, search_time_ms: Optional[int] = None) -> SearchResponse:
        return SearchResponse(
            query=self.query,
            results=[r.clone() for r in self.results],
            query_type=self.query_type,
            structured_data={
                k: ([dict(item) if isinstance(item, dict) else item for item in v] if isinstance(v, list) else v)
                for k, v in self.structured_data.items()
            },
            cache_hit=self.cache_hit if cache_hit is None else cache_hit,
            search_time_ms=self.search_time_ms if search_time_ms is None else search_time_ms,
            engines_used=list(self.engines_used),
        )


@dataclass
class YTVideo:
    video_id: str
    title: str = ""
    channel: str = "YouTube"
    is_live: bool = False
    duration_s: Optional[int] = None
    source: str = ""


@dataclass
class Quote:
    symbol: str
    name: str
    price: float
    currency: str = ""
    previous_close: Optional[float] = None
    exchange: str = ""
    as_of: Optional[datetime] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    volume: Optional[int] = None
    fifty_two_week_high: Optional[float] = None
    fifty_two_week_low: Optional[float] = None
    history: list[float] = field(default_factory=list)
    timestamps: list[int] = field(default_factory=list)

    @property
    def change(self) -> Optional[float]:
        return None if self.previous_close in (None, 0) else self.price - self.previous_close

    @property
    def change_pct(self) -> Optional[float]:
        return None if self.change is None else (self.change / self.previous_close) * 100.0

    @property
    def url(self) -> str:
        return "https://finance.yahoo.com/quote/" + urllib.parse.quote(self.symbol, safe="")


# ──────────────────────────────────────────────────────────────────────────────
# 3. Leak-Free Background Event Loop, Bounded HTTP Transport & Telemetry
# ──────────────────────────────────────────────────────────────────────────────

class _BackgroundLoop:
    """
    Persistent daemon event loop for synchronous callers.
    Keeps HTTP/2 pools, TLS sessions, and DNS warm across sync calls
    with zero leaked clients and full re-entrancy safety.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            ready = threading.Event()
            created: list[asyncio.AbstractEventLoop] = []

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                created.append(loop)
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

            self._thread = threading.Thread(target=_runner, name="amigo-search-loop", daemon=True)
            self._thread.start()
            ready.wait(timeout=3.0)
            self._loop = created[0]
            return self._loop

    def run(self, coro: Awaitable[Any], timeout: Optional[float] = 20.0) -> Any:
        loop = self._ensure_started()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def stop(self, cleanup_coro_factory: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None

        if loop is None or loop.is_closed():
            return
        try:
            if cleanup_coro_factory is not None and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(cleanup_coro_factory(), loop)
                try:
                    fut.result(timeout=2.0)
                except Exception:
                    pass
            if loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        except Exception:
            pass


@dataclass
class _HttpResponse:
    status_code: int
    url: str
    headers: dict[str, str]
    text: str

    def json(self) -> Any:
        return json.loads(self.text)


class _HttpTransport:
    """
    Loop-safe pooled HTTP/2 async transport with bounded streaming reads
    and stdlib urllib fallback if httpx is unavailable.
    """

    def __init__(self, config: SearchConfig, pool: ThreadPoolExecutor) -> None:
        self._config = config
        self._pool = pool
        self._headers = self._build_headers(config)
        self._clients: dict[int, tuple[asyncio.AbstractEventLoop, Any]] = {}
        self._lock = threading.Lock()
        self._http2_ok: Optional[bool] = None

    @staticmethod
    def _build_headers(cfg: SearchConfig) -> dict[str, str]:
        if cfg.lang and cfg.country:
            accept_lang = f"{cfg.lang}-{cfg.country},{cfg.lang};q=0.9,*;q=0.5"
        elif cfg.lang:
            accept_lang = f"{cfg.lang};q=0.9,*;q=0.5"
        else:
            accept_lang = "*;q=0.8"
        return {
            "User-Agent": cfg.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
            "Accept-Language": accept_lang,
            "Accept-Encoding": "gzip, deflate, br",
            "DNT": "1",
        }

    def _supports_http2(self) -> bool:
        if self._http2_ok is None:
            try:
                import h2  # noqa: F401
                self._http2_ok = True
            except ImportError:
                self._http2_ok = False
        return self._http2_ok

    async def _get_client(self):
        if not _HAS_HTTPX:
            return None
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        with self._lock:
            entry = self._clients.get(loop_id)
            if entry is not None:
                stored_loop, client = entry
                if stored_loop is loop and not client.is_closed:
                    return client
            kwargs: dict[str, Any] = {
                "http2": self._supports_http2(),
                "headers": self._headers,
                "follow_redirects": True,
                "timeout": httpx.Timeout(
                    self._config.provider_timeout_s,
                    connect=self._config.connect_timeout_s,
                ),
                "limits": httpx.Limits(
                    max_connections=128,
                    max_keepalive_connections=64,
                    keepalive_expiry=30.0,
                ),
            }
            if self._config.proxy:
                kwargs["proxy"] = self._config.proxy
            client = httpx.AsyncClient(**kwargs)
            self._clients[loop_id] = (loop, client)
            return client

    def _stdlib_request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        data: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        cookies: Optional[dict[str, str]] = None,
        timeout: float = 4.0,
        max_bytes: Optional[int] = None,
        skip_binary: bool = False,
    ) -> _HttpResponse:
        full_url = url
        if params:
            sep = "&" if "?" in full_url else "?"
            full_url = f"{full_url}{sep}{urllib.parse.urlencode(params)}"

        req_headers = dict(self._headers)
        req_headers.pop("Accept-Encoding", None)  # stdlib urllib does not auto-decode br/gzip
        if headers:
            req_headers.update(headers)
        if cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())

        body_bytes: Optional[bytes] = None
        if json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif data is not None:
            body_bytes = urllib.parse.urlencode(data).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

        req = urllib.request.Request(full_url, data=body_bytes, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            ctype = resp_headers.get("content-type", "").lower()
            if skip_binary and any(b in ctype for b in ("pdf", "image/", "audio/", "video/", "octet-stream", "zip")):
                return _HttpResponse(resp.status, resp.geturl(), resp_headers, "")
            raw = resp.read(max_bytes) if max_bytes else resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return _HttpResponse(resp.status, resp.geturl(), resp_headers, raw.decode(charset, errors="replace"))

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        data: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        cookies: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        max_bytes: Optional[int] = None,
        skip_binary: bool = False,
    ) -> _HttpResponse:
        eff_timeout = timeout or self._config.provider_timeout_s
        client = await self._get_client()
        if client is None:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._pool,
                lambda: self._stdlib_request(
                    method,
                    url,
                    params=params,
                    data=data,
                    json_body=json_body,
                    headers=headers,
                    cookies=cookies,
                    timeout=eff_timeout,
                    max_bytes=max_bytes,
                    skip_binary=skip_binary,
                ),
            )

        req_timeout = httpx.Timeout(eff_timeout, connect=min(self._config.connect_timeout_s, eff_timeout))
        if max_bytes is not None or skip_binary:
            async with client.stream(
                method,
                url,
                params=params,
                data=data,
                json=json_body,
                headers=headers,
                cookies=cookies,
                timeout=req_timeout,
            ) as resp:
                resp.raise_for_status()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                ctype = resp_headers.get("content-type", "").lower()
                if skip_binary and any(b in ctype for b in ("pdf", "image/", "audio/", "video/", "octet-stream", "zip")):
                    return _HttpResponse(resp.status_code, str(resp.url), resp_headers, "")
                chunks: list[bytes] = []
                total = 0
                limit = max_bytes or self._config.max_fetch_bytes
                async for chunk in resp.aiter_bytes(chunk_size=16_384):
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= limit:
                        break
                raw = b"".join(chunks)[:limit]
                enc = resp.encoding or "utf-8"
                return _HttpResponse(resp.status_code, str(resp.url), resp_headers, raw.decode(enc, errors="replace"))

        resp = await client.request(
            method,
            url,
            params=params,
            data=data,
            json=json_body,
            headers=headers,
            cookies=cookies,
            timeout=req_timeout,
        )
        resp.raise_for_status()
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return _HttpResponse(resp.status_code, str(resp.url), resp_headers, resp.text)

    async def get(self, url: str, **kwargs: Any) -> _HttpResponse:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> _HttpResponse:
        return await self.request("POST", url, **kwargs)

    async def close_for_current_loop(self) -> None:
        loop = asyncio.get_running_loop()
        loop_id = id(loop)
        with self._lock:
            entry = self._clients.pop(loop_id, None)
        if entry is not None:
            _, client = entry
            if client is not None and not client.is_closed:
                try:
                    await client.aclose()
                except Exception:
                    pass

    def close_all_sync(self) -> None:
        with self._lock:
            items = list(self._clients.values())
            self._clients.clear()
        for loop, client in items:
            if client is None or client.is_closed or loop.is_closed():
                continue
            try:
                if loop.is_running():
                    asyncio.run_coroutine_threadsafe(client.aclose(), loop)
            except Exception:
                pass


@dataclass
class _ProviderStats:
    ewma_ms: float = 900.0
    success_rate: float = 0.85
    yield_rate: float = 0.80
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    probe_inflight: bool = False
    disabled_permanently: bool = False


class _AdaptiveTelemetry:
    """
    Self-tuning provider health, dynamic fusion weight, and half-open circuit breaker.
    Eliminates static hardcoded engine weights and permanent lockouts from transient glitches.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats: dict[str, _ProviderStats] = defaultdict(_ProviderStats)

    def can_query(self, provider: str) -> bool:
        now = time.monotonic()
        with self._lock:
            st = self._stats[provider]
            if st.disabled_permanently:
                return False
            if now >= st.cooldown_until:
                if st.consecutive_failures >= 3:
                    # Half-open state: allow a single probe request
                    if st.probe_inflight:
                        return False
                    st.probe_inflight = True
                return True
            return False

    def record_success(self, provider: str, elapsed_ms: float, result_count: int) -> None:
        with self._lock:
            st = self._stats[provider]
            st.consecutive_failures = 0
            st.cooldown_until = 0.0
            st.probe_inflight = False
            st.ewma_ms = 0.72 * st.ewma_ms + 0.28 * max(50.0, elapsed_ms)
            st.success_rate = 0.80 * st.success_rate + 0.20 * 1.0
            st.yield_rate = 0.75 * st.yield_rate + 0.25 * (1.0 if result_count > 0 else 0.0)

    def record_failure(self, provider: str, *, permanent: bool = False) -> None:
        with self._lock:
            st = self._stats[provider]
            st.probe_inflight = False
            if permanent:
                st.disabled_permanently = True
                st.success_rate = 0.0
                return
            st.consecutive_failures += 1
            st.success_rate = 0.80 * st.success_rate + 0.20 * 0.0
            if st.consecutive_failures >= 3:
                backoff = min(60.0, 5.0 * (2 ** min(4, st.consecutive_failures - 3)))
                st.cooldown_until = time.monotonic() + backoff

    def dynamic_weight(self, provider: str) -> float:
        """Computes adaptive RRF weight purely from live reliability, yield, and speed."""
        with self._lock:
            st = self._stats[provider]
            speed_factor = 1.0 / (1.0 + (st.ewma_ms / 4000.0))
            return max(0.50, min(1.60, 0.55 + 0.55 * st.success_rate + 0.35 * st.yield_rate + 0.15 * speed_factor))

    def sort_key(self, provider: str) -> float:
        with self._lock:
            st = self._stats[provider]
            return st.ewma_ms / max(0.25, st.success_rate * (0.4 + 0.6 * st.yield_rate))

    def reset(self) -> None:
        with self._lock:
            self._stats.clear()


class _LRUTTLCache:
    def __init__(self, capacity: int = 512) -> None:
        self._capacity = capacity
        self._store: OrderedDict[Any, tuple[Any, float]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any:
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            val, exp = entry
            if time.monotonic() > exp:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return val

    def put(self, key: Any, val: Any, ttl_s: float) -> None:
        with self._lock:
            self._store[key] = (val, time.monotonic() + ttl_s)
            self._store.move_to_end(key)
            while len(self._store) > self._capacity:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


class _AsyncSingleFlight:
    """Coalesces identical concurrent async lookups without blocking the event loop."""

    def __init__(self) -> None:
        self._per_loop: dict[int, dict[Any, asyncio.Future[Any]]] = {}

    async def run(self, key: Any, factory: Callable[[], Awaitable[Any]]) -> Any:
        loop = asyncio.get_running_loop()
        inflight = self._per_loop.setdefault(id(loop), {})
        existing = inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)

        fut: asyncio.Future[Any] = loop.create_future()
        inflight[key] = fut
        try:
            res = await factory()
            if not fut.done():
                fut.set_result(res)
            return res
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            if inflight.get(key) is fut:
                inflight.pop(key, None)


# ──────────────────────────────────────────────────────────────────────────────
# 4. Script-Agnostic Text, URL & Statistical IR Primitives (Zero Hardcoded Lists)
# ──────────────────────────────────────────────────────────────────────────────

_RE_WHITESPACE = re.compile(r"\s+")
_RE_TOKEN = re.compile(r"[^\W_]+(?:[._/-][^\W_]+)*", re.UNICODE)
_RE_FACT_ATOM = re.compile(
    r"(?:"
    r"\d+(?:[.,]\d+)*(?:\s*%)?"
    r"|[^\W\d_]{2,}(?:[-_][^\W\d_]+)*"
    r"|[^\W\d_]+\d+[^\W_]*"
    r")",
    re.UNICODE,
)


def _is_dense_script_char(ch: str) -> bool:
    """Detects ideographic/syllabic/abugida scripts via Unicode metadata."""
    if ord(ch) < 0x0590:
        return False
    return unicodedata.category(ch) == "Lo"


def _normalize_text(raw: str) -> str:
    if not raw:
        return ""
    cleaned = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return _RE_WHITESPACE.sub(" ", cleaned).strip()


def clean_search_query(raw_query: str) -> str:
    q = (raw_query or "").strip().strip("\"'`?!.,;:")
    q = _RE_WHITESPACE.sub(" ", q)
    return q if q else (raw_query or "").strip()


def detect_query_type(query: str) -> str:
    return "adaptive_consensus"


def _extract_host(url: str) -> str:
    try:
        netloc = urllib.parse.urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
        return netloc[4:] if netloc.startswith("www.") else netloc
    except Exception:
        return ""


def _registered_root_domain(host: str) -> str:
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return host
    if len(parts[-1]) == 2 and len(parts[-2]) <= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _unwrap_redirect_url(raw_url: str) -> str:
    """Unwraps common search-engine redirect wrappers to reveal canonical target URLs."""
    u = html.unescape((raw_url or "").strip())
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith(("http://", "https://")):
        return u

    try:
        parsed = urllib.parse.urlparse(u)
        host = _extract_host(u)
        qs = urllib.parse.parse_qs(parsed.query)

        # DuckDuckGo redirect wrapper (?uddg=...)
        if "uddg" in qs and qs["uddg"]:
            cand = urllib.parse.unquote(qs["uddg"][0])
            if cand.startswith(("http://", "https://")):
                return cand

        # Bing click-tracker wrapper (?u=a1<base64url>)
        if host.endswith("bing.com") and "u" in qs and qs["u"]:
            encoded = qs["u"][0]
            if encoded.startswith("a1") and len(encoded) > 6:
                b64 = encoded[2:]
                b64 += "=" * (-len(b64) % 4)
                decoded = base64.urlsafe_b64decode(b64).decode("utf-8", errors="ignore")
                if decoded.startswith(("http://", "https://")):
                    return decoded

        # Generic ?url= / ?q= redirect wrappers on search hosts
        for param in ("url", "q"):
            if param in qs and qs[param] and parsed.path.startswith(("/url", "/l/", "/r/")):
                cand = qs[param][0]
                if cand.startswith(("http://", "https://")):
                    return cand
    except Exception:
        pass
    return u


def _canonical_url_key(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url.strip())
        host = _extract_host(url)
        path = parsed.path.rstrip("/")
        clean_params = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query)
            if not k.lower().startswith(("utm_", "fbclid", "gclid", "msclkid", "ref", "mc_", "spm", "ocid"))
        ]
        qs = urllib.parse.urlencode(sorted(clean_params))
        return f"{host}{path}" + (f"?{qs}" if qs else "")
    except Exception:
        return url.strip().lower()


def _parse_timestamp(raw_date: str) -> tuple[str, Optional[float]]:
    if not raw_date:
        return "", None
    cleaned = raw_date.strip()
    dt: Optional[datetime] = None
    for parser in (
        lambda s: email.utils.parsedate_to_datetime(s),
        lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")),
    ):
        try:
            dt = parser(cleaned)
            if dt is not None:
                break
        except Exception:
            continue

    if dt is not None:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
        return dt.strftime("%Y-%m-%d"), delta_days

    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", cleaned)
    if m:
        try:
            dt_iso = datetime.fromisoformat(m.group(1)).replace(tzinfo=timezone.utc)
            delta_days = max(0.0, (datetime.now(timezone.utc) - dt_iso).total_seconds() / 86400.0)
            return m.group(1), delta_days
        except Exception:
            return m.group(1), None
    return "", None


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in _RE_TOKEN.findall(text)]


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    compact = _RE_WHITESPACE.sub(" ", text.lower()).strip()
    if len(compact) < n:
        return {compact} if compact else set()
    return {compact[i : i + n] for i in range(len(compact) - n + 1)}


def _token_info_weight(token: str) -> float:
    """Information-theoretic prior weight without hardcoded stopword tables."""
    if not token:
        return 0.0
    char_len = len(token)
    has_dense = any(_is_dense_script_char(c) for c in token)
    eff_len = char_len * 2.2 if has_dense else char_len
    if eff_len <= 2 and not any(c.isdigit() for c in token):
        return 0.18

    length_bonus = 0.55 * math.log1p(eff_len)
    has_digit = any(c.isdigit() for c in token)
    has_alpha = any(c.isalpha() for c in token)
    alnum_bonus = 1.60 if (has_digit and has_alpha) else (1.05 if has_digit else 0.0)
    casing_bonus = 0.45 if any(c.isupper() for c in token[1:]) else (0.20 if token[0].isupper() else 0.0)
    struct_bonus = 0.45 if any(ch in token for ch in ("-", ".", "/")) else 0.0
    return 0.45 + length_bonus + alnum_bonus + casing_bonus + struct_bonus


def _distill_query(raw_query: str) -> str:
    """Statistically extracts highest-information terms for fallback queries."""
    base = clean_search_query(raw_query)
    tokens = _RE_TOKEN.findall(base)
    if len(tokens) <= 4:
        return base
    weighted = [(tok, _token_info_weight(tok)) for tok in tokens]
    cutoff = sorted(w for _, w in weighted)[len(weighted) // 3]
    kept = [tok for tok, w in weighted if w >= cutoff and len(tok) > 1]
    return " ".join(kept) if len(kept) >= 2 else base


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _structural_url_hygiene(url: str, domain: str, title: str, snippet: str) -> float:
    """Purely structural URL & presentation quality score (zero hardcoded domains)."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return 0.30

    score = 0.65
    score += 0.08 if parsed.scheme == "https" else -0.15

    host = domain or _extract_host(url)
    if not host:
        return 0.25

    labels = [p for p in host.split(".") if p]
    main_label = labels[0] if len(labels) == 2 else (labels[-2] if len(labels) >= 2 else host)

    if main_label.count("-") >= 2:
        score -= 0.10 * (main_label.count("-") - 1)
    if sum(1 for c in main_label if c.isdigit()) >= 3:
        score -= 0.10
    if len(main_label) > 14 and _shannon_entropy(main_label) > 3.8:
        score -= 0.10
    if len(labels) > 4:
        score -= 0.05 * (len(labels) - 4)

    q_params = urllib.parse.parse_qsl(parsed.query)
    if len(q_params) > 4:
        score -= 0.04 * (len(q_params) - 4)

    if title and len(title) > 14:
        upper_ratio = sum(1 for c in title if c.isupper()) / len(title)
        if upper_ratio > 0.55:
            score -= 0.10
    if len(snippet) < 30:
        score -= 0.07

    return max(0.15, min(0.95, score))


def _make_result(
    title: str,
    url: str,
    snippet: str,
    source: str,
    *,
    published: str = "",
    override_domain: str = "",
    is_redirect_wrapper: bool = False,
) -> Optional[SearchResult]:
    t = _normalize_text(title)
    s = _normalize_text(snippet)
    u = _unwrap_redirect_url(url)
    if not u.startswith(("http://", "https://")) or not t:
        return None
    dom = override_domain.lower().removeprefix("www.") if override_domain else _extract_host(u)
    if not dom:
        return None
    pub_str, age_days = _parse_timestamp(published)
    auth = _structural_url_hygiene(u, dom, t, s)
    return SearchResult(
        title=t,
        url=u,
        snippet=s[:560] if s else t,
        source=source,
        domain=dom,
        published=pub_str,
        age_days=age_days,
        authority_score=auth,
        is_redirect_wrapper=is_redirect_wrapper,
    )


# ──────────────────────────────────────────────────────────────────────────────
# 5. Structural HTML Parsers (Readability Evidence + Search Result Extraction)
# ──────────────────────────────────────────────────────────────────────────────

class _DOMReadabilityParser(HTMLParser):
    """
    Proper DOM-depth-aware HTML parser that skips boilerplate subtrees,
    captures JSON-LD + meta tags + dates, and emits clean content blocks.
    """

    _SKIP_TAGS = frozenset({
        "script", "style", "noscript", "svg", "nav", "footer",
        "header", "aside", "form", "iframe", "template", "button",
    })
    _BLOCK_TAGS = frozenset({
        "h1", "h2", "h3", "h4", "p", "li", "td", "th", "dd",
        "blockquote", "figcaption", "pre", "dt",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta_descriptions: list[str] = []
        self.published_date: str = ""
        self.json_ld_raw: list[str] = []
        self.blocks: list[str] = []

        self._skip_depth = 0
        self._in_ld_json = False
        self._ld_buf: list[str] = []
        self._block_depth = 0
        self._block_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if t == "meta":
            key = (attr_map.get("name") or attr_map.get("property") or "").lower()
            content = _RE_WHITESPACE.sub(" ", attr_map.get("content", "")).strip()
            if key in ("description", "og:description", "twitter:description") and len(content) > 40:
                self.meta_descriptions.append(content[:480])
            elif not self.published_date and key in (
                "article:published_time", "og:updated_time", "date",
                "pubdate", "dc.date", "publish-date", "parsely-pub-date",
            ):
                pub, _ = _parse_timestamp(content)
                if pub:
                    self.published_date = pub
            return

        if t == "time" and not self.published_date:
            dt_attr = attr_map.get("datetime", "")
            if dt_attr:
                pub, _ = _parse_timestamp(dt_attr)
                if pub:
                    self.published_date = pub

        if t == "script" and "ld+json" in attr_map.get("type", "").lower():
            self._in_ld_json = True
            self._ld_buf = []
            self._skip_depth += 1
            return

        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return

        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            if self._block_depth == 0:
                self._block_buf = []
            self._block_depth += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script" and self._in_ld_json:
            self._in_ld_json = False
            self.json_ld_raw.append("".join(self._ld_buf))
            self._ld_buf = []
            self._skip_depth = max(0, self._skip_depth - 1)
            return

        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return

        if self._skip_depth == 0 and t in self._BLOCK_TAGS and self._block_depth > 0:
            self._block_depth -= 1
            if self._block_depth == 0:
                text = _RE_WHITESPACE.sub(" ", " ".join(self._block_buf)).strip()
                if 35 <= len(text) <= 1400:
                    self.blocks.append(text)
                self._block_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_ld_json:
            self._ld_buf.append(data)
        elif self._skip_depth == 0 and self._block_depth > 0:
            if data.strip():
                self._block_buf.append(data)


def _extract_jsonld_facts(raw_scripts: list[str]) -> tuple[list[str], str]:
    facts: list[str] = []
    pub_date = ""
    for raw in raw_scripts[:6]:
        try:
            payload = json.loads(raw.strip())
        except Exception:
            continue
        stack = [payload]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if not pub_date:
                    for k in ("datePublished", "dateModified", "uploadDate"):
                        if isinstance(node.get(k), str):
                            p, _ = _parse_timestamp(node[k])
                            if p:
                                pub_date = p
                                break
                headline = node.get("headline") or node.get("name")
                desc = node.get("description") or node.get("articleBody")
                if isinstance(headline, str) and isinstance(desc, str) and len(desc) > 35:
                    facts.append(_normalize_text(f"{headline}: {desc[:480]}"))
                offers = node.get("offers")
                if isinstance(headline, str) and offers:
                    olist = offers if isinstance(offers, list) else [offers]
                    for off in olist[:3]:
                        if isinstance(off, dict) and (off.get("price") or off.get("lowPrice")):
                            p_val = off.get("price") or off.get("lowPrice")
                            cur = off.get("priceCurrency", "")
                            facts.append(_normalize_text(f"{headline} — {cur} {p_val}"))
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(node, list):
                stack.extend(node)
    return facts[:5], pub_date


def _extract_page_evidence(html_doc: str, query: str, max_chars: int = 1600) -> tuple[str, str]:
    """Extracts query-aligned factual evidence using DOM readability + optional trafilatura."""
    parser = _DOMReadabilityParser()
    try:
        parser.feed(html_doc)
        parser.close()
    except Exception:
        pass

    ld_facts, ld_pub = _extract_jsonld_facts(parser.json_ld_raw)
    detected_pub = parser.published_date or ld_pub
    candidates: list[str] = list(ld_facts) + list(parser.meta_descriptions[:2])

    if _HAS_TRAFILATURA:
        try:
            extracted = trafilatura.extract(
                html_doc,
                include_comments=False,
                include_tables=True,
                no_fallback=False,
            )
            if extracted:
                for para in extracted.splitlines():
                    p_clean = _RE_WHITESPACE.sub(" ", para).strip()
                    if 35 <= len(p_clean) <= 1200:
                        candidates.append(p_clean)
        except Exception:
            pass

    candidates.extend(parser.blocks)
    if not candidates:
        return "", detected_pub

    clean_q = clean_search_query(query)
    q_weights = {
        tok.lower(): _token_info_weight(tok)
        for tok in _RE_TOKEN.findall(clean_q)
        if _token_info_weight(tok) > 0.20
    }
    q_grams = _char_ngrams(clean_q, 3)

    scored: list[tuple[float, int, str]] = []
    seen_sigs: set[str] = set()
    structured_count = len(ld_facts) + min(2, len(parser.meta_descriptions))

    for idx, text in enumerate(candidates):
        sig = text[:80].lower()
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        p_tokens = set(_tokenize(text))
        if not p_tokens:
            continue

        q_hit = sum(w for tok, w in q_weights.items() if tok in p_tokens)
        gram_overlap = 0.0
        if q_grams:
            p_grams = _char_ngrams(text[:300], 3)
            gram_overlap = len(q_grams & p_grams) / max(1, len(q_grams))

        fact_density = min(2.4, len(_RE_FACT_ATOM.findall(text)) * 0.18)
        lead_bonus = 0.65 if idx < structured_count else (0.20 if idx < structured_count + 4 else 0.0)
        total = q_hit * 1.50 + gram_overlap * 2.20 + fact_density + lead_bonus

        if q_hit > 0 or gram_overlap >= 0.25 or idx < structured_count:
            scored.append((total, idx, text))

    if not scored:
        return "", detected_pub

    scored.sort(key=lambda x: x[0], reverse=True)
    chosen: list[tuple[int, str]] = []
    used = 0
    for _, idx, txt in scored[:6]:
        chosen.append((idx, txt))
        used += len(txt) + 4
        if used >= max_chars:
            break

    chosen.sort(key=lambda x: x[0])
    return " … ".join(txt for _, txt in chosen)[:max_chars], detected_pub


class _DDGLiteHTMLParser(HTMLParser):
    """Structural parser for DuckDuckGo Lite HTML tables (no fragile regex)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str, str]] = []  # (title, href, snippet)
        self._in_link = False
        self._in_snippet = False
        self._cur_href = ""
        self._cur_title: list[str] = []
        self._cur_snippet: list[str] = []
        self._pending_link: Optional[tuple[str, str]] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        cls = amap.get("class", "")

        if t == "a" and "result-link" in cls:
            if self._pending_link is not None:
                self.items.append((self._pending_link[0], self._pending_link[1], ""))
                self._pending_link = None
            self._in_link = True
            self._cur_href = amap.get("href", "")
            self._cur_title = []
        elif t == "td" and "result-snippet" in cls:
            self._in_snippet = True
            self._cur_snippet = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "a" and self._in_link:
            self._in_link = False
            title = _RE_WHITESPACE.sub(" ", "".join(self._cur_title)).strip()
            if title and self._cur_href:
                self._pending_link = (title, self._cur_href)
        elif t == "td" and self._in_snippet:
            self._in_snippet = False
            snippet = _RE_WHITESPACE.sub(" ", "".join(self._cur_snippet)).strip()
            if self._pending_link is not None:
                self.items.append((self._pending_link[0], self._pending_link[1], snippet))
                self._pending_link = None

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)

    def close(self) -> None:
        super().close()
        if self._pending_link is not None:
            self.items.append((self._pending_link[0], self._pending_link[1], ""))
            self._pending_link = None


# ──────────────────────────────────────────────────────────────────────────────
# 6. Pluggable Search Providers (Zero-Key Reliable + Auto-Discovered APIs)
# ──────────────────────────────────────────────────────────────────────────────

class SearchProvider:
    """Base protocol for pluggable async search providers."""
    name: str = "base"
    tier: ProviderTier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return True

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        raise NotImplementedError


class BingRSSProvider(SearchProvider):
    """Official Bing Search XML RSS endpoint — fast, structured, zero-key primary web search."""
    name = "bing_rss"
    tier = ProviderTier.PRIMARY

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        params: dict[str, Any] = {
            "q": clean_search_query(query),
            "format": "rss",
            "count": min(max(limit, 8), 20),
        }
        if config.country:
            params["cc"] = config.country
        if config.lang:
            params["setlang"] = config.lang
        if timelimit:
            # Bing freshness filters via qft parameter
            qft_map = {"d": "ez1", "w": "ez2", "m": "ez3"}
            if timelimit in qft_map:
                params["filters"] = f'ex1:"{qft_map[timelimit]}"'

        resp = await transport.get(
            "https://www.bing.com/search",
            params=params,
            headers={"Accept": "application/rss+xml, application/xml, text/xml;q=0.9"},
            timeout=timeout,
        )
        root = ET.fromstring(resp.text)
        out: list[SearchResult] = []
        for item in root.findall(".//item"):
            title = item.findtext("title") or ""
            link = item.findtext("link") or ""
            desc = item.findtext("description") or ""
            pub = item.findtext("pubDate") or ""
            sr = _make_result(title, link, desc, self.name, published=pub)
            if sr and not sr.domain.endswith("bing.com"):
                out.append(sr)
            if len(out) >= limit:
                break
        return out


class DDGLiteProvider(SearchProvider):
    """DuckDuckGo Lite POST endpoint parsed via structural HTMLParser."""
    name = "ddg_lite"
    tier = ProviderTier.PRIMARY

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        form: dict[str, str] = {"q": clean_search_query(query)}
        if config.region:
            form["kl"] = config.region
        if timelimit:
            form["df"] = timelimit

        resp = await transport.post(
            "https://lite.duckduckgo.com/lite/",
            data=form,
            headers={
                "Referer": "https://lite.duckduckgo.com/",
                "Origin": "https://lite.duckduckgo.com",
            },
            timeout=timeout,
        )
        parser = _DDGLiteHTMLParser()
        parser.feed(resp.text)
        parser.close()

        out: list[SearchResult] = []
        for title, raw_href, snippet in parser.items:
            sr = _make_result(title, raw_href, snippet, self.name)
            if sr and "duckduckgo.com" not in sr.domain:
                out.append(sr)
            if len(out) >= limit:
                break
        return out


class DDGSProvider(SearchProvider):
    """Isolated ddgs / duckduckgo_search provider (auto-enabled if installed)."""
    name = "ddgs"
    tier = ProviderTier.PRIMARY

    def __init__(self) -> None:
        self._ddgs_cls: Any = None
        self._checked = False

    def _resolve_cls(self) -> Any:
        if not self._checked:
            self._checked = True
            try:
                from ddgs import DDGS
                self._ddgs_cls = DDGS
            except ImportError:
                try:
                    from duckduckgo_search import DDGS
                    self._ddgs_cls = DDGS
                except ImportError:
                    self._ddgs_cls = None
        return self._ddgs_cls

    def is_configured(self, config: SearchConfig) -> bool:
        return self._resolve_cls() is not None

    def _run_sync(self, query: str, limit: int, timelimit: Optional[str], config: SearchConfig, timeout: float) -> list[SearchResult]:
        cls = self._resolve_cls()
        if cls is None:
            raise ImportError("ddgs / duckduckgo_search not installed")

        q = clean_search_query(query)
        kw: dict[str, Any] = {"max_results": limit}
        if config.region:
            kw["region"] = config.region
        if timelimit:
            kw["timelimit"] = timelimit

        try:
            client = cls(timeout=max(2, int(timeout)))
        except TypeError:
            client = cls()

        try:
            rows = list(client.text(q, **kw) or [])
        except TypeError:
            rows = list(client.text(q, max_results=limit) or [])

        out: list[SearchResult] = []
        for r in rows:
            sr = _make_result(
                r.get("title", ""),
                r.get("href") or r.get("url") or "",
                r.get("body", ""),
                self.name,
            )
            if sr:
                out.append(sr)
        return out[:limit]

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        loop = asyncio.get_running_loop()
        return await asyncio.wait_for(
            loop.run_in_executor(pool, lambda: self._run_sync(query, limit, timelimit, config, timeout)),
            timeout=timeout,
        )


class GoogleNewsRSSProvider(SearchProvider):
    """Google News RSS with real publisher domain attribution."""
    name = "gnews_rss"
    tier = ProviderTier.NEWS

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        q = clean_search_query(query)
        q_eff = f"{q} when:{timelimit}" if timelimit else q
        params: dict[str, str] = {"q": q_eff}
        if config.lang and config.country:
            params["hl"] = f"{config.lang}-{config.country}"
            params["gl"] = config.country
            params["ceid"] = f"{config.country}:{config.lang}"
        elif config.lang:
            params["hl"] = config.lang

        resp = await transport.get("https://news.google.com/rss/search", params=params, timeout=timeout)
        root = ET.fromstring(resp.text)
        out: list[SearchResult] = []
        for item in root.findall(".//item")[:limit]:
            title = item.findtext("title") or ""
            link = item.findtext("link") or ""
            pub = item.findtext("pubDate") or ""
            desc = item.findtext("description") or ""
            src_el = item.find("source")
            publisher_name = (src_el.text or "").strip() if src_el is not None else ""
            publisher_url = (src_el.attrib.get("url") or "").strip() if src_el is not None else ""
            real_domain = _extract_host(publisher_url) if publisher_url else ""

            if publisher_name and f" - {publisher_name}" in title:
                title = title.rsplit(f" - {publisher_name}", 1)[0]

            sr = _make_result(
                title,
                link,
                desc or title,
                f"gnews:{publisher_name or 'rss'}",
                published=pub,
                override_domain=real_domain,
                is_redirect_wrapper=("news.google.com/rss/articles" in link),
            )
            if sr:
                out.append(sr)
        return out


class WikipediaProvider(SearchProvider):
    """Official MediaWiki Action API (locale-aware encyclopedic enrichment)."""
    name = "wikipedia"
    tier = ProviderTier.KNOWLEDGE

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        q = clean_search_query(query)
        langs: list[str] = []
        if config.lang and len(config.lang) == 2:
            langs.append(config.lang)
        if "en" not in langs:
            langs.append("en")

        out: list[SearchResult] = []
        for lang in langs:
            params = {
                "action": "query",
                "generator": "search",
                "gsrsearch": q,
                "gsrlimit": min(limit, 3),
                "prop": "extracts|info",
                "exintro": 1,
                "explaintext": 1,
                "exchars": 520,
                "inprop": "url",
                "format": "json",
                "utf8": 1,
            }
            try:
                resp = await transport.get(f"https://{lang}.wikipedia.org/w/api.php", params=params, timeout=timeout)
                pages = ((resp.json().get("query") or {}).get("pages") or {}).values()
                for page in sorted(pages, key=lambda p: p.get("index", 99)):
                    title = page.get("title", "")
                    extract = page.get("extract", "")
                    fullurl = page.get("fullurl") or (
                        f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                    )
                    sr = _make_result(title, fullurl, extract, f"wikipedia:{lang}", published=page.get("touched", ""))
                    if sr:
                        out.append(sr)
                if out:
                    break
            except Exception:
                continue
        return out


class SearXNGProvider(SearchProvider):
    """Self-hosted or configured SearXNG metasearch instance(s) with automatic failover."""
    name = "searxng"
    tier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return bool(config.searxng_urls)

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        params: dict[str, Any] = {"q": clean_search_query(query), "format": "json"}
        if timelimit:
            params["time_range"] = {"d": "day", "w": "week", "m": "month", "y": "year"}.get(timelimit, "")
        if config.lang:
            params["language"] = config.lang

        last_exc: Optional[Exception] = None
        for base_url in config.searxng_urls:
            try:
                resp = await transport.get(f"{base_url}/search", params=params, timeout=timeout)
                out: list[SearchResult] = []
                for r in resp.json().get("results", [])[:limit]:
                    sr = _make_result(
                        r.get("title", ""),
                        r.get("url", ""),
                        r.get("content", ""),
                        self.name,
                        published=r.get("publishedDate") or "",
                    )
                    if sr:
                        out.append(sr)
                if out:
                    return out
            except Exception as exc:
                last_exc = exc
        if last_exc:
            raise last_exc
        return []


class TavilyProvider(SearchProvider):
    name = "tavily"
    tier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return bool(config.tavily_api_key)

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        body: dict[str, Any] = {
            "api_key": config.tavily_api_key,
            "query": clean_search_query(query),
            "max_results": limit,
            "search_depth": "basic",
        }
        if timelimit:
            body["days"] = {"d": 1, "w": 7, "m": 30, "y": 365}.get(timelimit, 30)
        resp = await transport.post("https://api.tavily.com/search", json_body=body, timeout=timeout)
        out: list[SearchResult] = []
        for r in resp.json().get("results", []):
            sr = _make_result(
                r.get("title", ""),
                r.get("url", ""),
                r.get("content", ""),
                self.name,
                published=r.get("published_date") or "",
            )
            if sr:
                out.append(sr)
        return out


class BraveAPIProvider(SearchProvider):
    name = "brave_api"
    tier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return bool(config.brave_api_key)

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        params: dict[str, Any] = {"q": clean_search_query(query), "count": min(limit, 20)}
        if config.country:
            params["country"] = config.country.lower()
        if timelimit:
            params["freshness"] = {"d": "pd", "w": "pw", "m": "pm", "y": "py"}.get(timelimit, timelimit)
        resp = await transport.get(
            "https://api.search.brave.com/res/v1/web/search",
            params=params,
            headers={"X-Subscription-Token": config.brave_api_key, "Accept": "application/json"},
            timeout=timeout,
        )
        out: list[SearchResult] = []
        for r in (resp.json().get("web") or {}).get("results", []):
            sr = _make_result(
                r.get("title", ""),
                r.get("url", ""),
                r.get("description", ""),
                self.name,
                published=r.get("page_age") or "",
            )
            if sr:
                out.append(sr)
        return out


class SerperProvider(SearchProvider):
    name = "serper"
    tier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return bool(config.serper_api_key)

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        body: dict[str, Any] = {"q": clean_search_query(query), "num": min(limit, 20)}
        if config.country:
            body["gl"] = config.country.lower()
        if config.lang:
            body["hl"] = config.lang
        if timelimit:
            body["tbs"] = f"qdr:{timelimit}"
        resp = await transport.post(
            "https://google.serper.dev/search",
            json_body=body,
            headers={"X-API-KEY": config.serper_api_key, "Content-Type": "application/json"},
            timeout=timeout,
        )
        out: list[SearchResult] = []
        for r in resp.json().get("organic", []):
            sr = _make_result(
                r.get("title", ""),
                r.get("link", ""),
                r.get("snippet", ""),
                self.name,
                published=r.get("date") or "",
            )
            if sr:
                out.append(sr)
        return out


class ExaProvider(SearchProvider):
    name = "exa"
    tier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return bool(config.exa_api_key)

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        body: dict[str, Any] = {
            "query": clean_search_query(query),
            "numResults": min(limit, 15),
            "contents": {"highlights": {"numSentences": 3}},
        }
        resp = await transport.post(
            "https://api.exa.ai/search",
            json_body=body,
            headers={"x-api-key": config.exa_api_key, "Content-Type": "application/json"},
            timeout=timeout,
        )
        out: list[SearchResult] = []
        for r in resp.json().get("results", []):
            highlights = r.get("highlights") or []
            snippet = " … ".join(highlights) if highlights else (r.get("text") or "")[:500]
            sr = _make_result(
                r.get("title", ""),
                r.get("url", ""),
                snippet,
                self.name,
                published=r.get("publishedDate") or "",
            )
            if sr:
                out.append(sr)
        return out


class GoogleCSEProvider(SearchProvider):
    name = "google_cse"
    tier = ProviderTier.PRIMARY

    def is_configured(self, config: SearchConfig) -> bool:
        return bool(config.google_cse_key and config.google_cse_cx)

    async def search(
        self,
        query: str,
        limit: int,
        timelimit: Optional[str],
        *,
        transport: _HttpTransport,
        config: SearchConfig,
        pool: ThreadPoolExecutor,
        timeout: float,
    ) -> list[SearchResult]:
        params: dict[str, Any] = {
            "key": config.google_cse_key,
            "cx": config.google_cse_cx,
            "q": clean_search_query(query),
            "num": min(limit, 10),
        }
        if timelimit:
            params["dateRestrict"] = f"{timelimit}1"
        resp = await transport.get("https://www.googleapis.com/customsearch/v1", params=params, timeout=timeout)
        out: list[SearchResult] = []
        for item in resp.json().get("items", []):
            sr = _make_result(
                item.get("title", ""),
                item.get("link", ""),
                item.get("snippet", ""),
                self.name,
            )
            if sr:
                out.append(sr)
        return out


# ──────────────────────────────────────────────────────────────────────────────
# 7. Unbiased Hybrid IR Ranker + Epistemic Cross-Domain Corroboration + MMR
# ──────────────────────────────────────────────────────────────────────────────

def _extract_factual_atoms(text: str, query_tokens: set[str]) -> set[str]:
    atoms: set[str] = set()
    for match in _RE_FACT_ATOM.findall(text):
        norm = match.strip(".,;:()[]{}").lower()
        if norm in query_tokens:
            continue
        if any(_is_dense_script_char(c) for c in norm):
            if len(norm) >= 2:
                atoms.add(norm)
        elif len(norm) >= 3 or any(c.isdigit() for c in norm):
            atoms.add(norm)
    return atoms


class EpistemicRanker:
    """
    Combines absolute IDF-weighted query coverage, Okapi BM25, phrase proximity,
    character n-gram similarity, dynamic-weighted RRF, cross-domain corroboration,
    and MMR diversity filtering.
    """

    def rank(
        self,
        candidates: dict[str, SearchResult],
        oracle_support: dict[str, set[str]],
        query: str,
        *,
        max_per_domain: int = 2,
    ) -> list[SearchResult]:
        if not candidates:
            return []

        clean_q = clean_search_query(query)
        raw_q_tokens = _RE_TOKEN.findall(clean_q)
        q_weights = {t.lower(): _token_info_weight(t) for t in raw_q_tokens if t}
        total_q_weight = sum(q_weights.values()) or 1.0
        q_token_set = set(q_weights.keys())
        q_lower = clean_q.lower()
        q_grams = _char_ngrams(clean_q, 3)

        doc_tokens: dict[str, list[str]] = {}
        doc_sets: dict[str, set[str]] = {}
        title_sets: dict[str, set[str]] = {}
        doc_freq: Counter[str] = Counter()

        for ukey, item in candidates.items():
            t_toks = _tokenize(item.title)
            b_toks = _tokenize(f"{item.snippet} {item.fetched_content}")
            all_toks = t_toks + t_toks + b_toks  # 2x title field weighting
            doc_tokens[ukey] = all_toks
            tset = set(all_toks)
            doc_sets[ukey] = tset
            title_sets[ukey] = set(t_toks)
            for tok in tset:
                doc_freq[tok] += 1

        num_docs = len(candidates)
        avg_dl = sum(len(t) for t in doc_tokens.values()) / max(1, num_docs)
        k1, b = 1.5, 0.75

        raw_bm25: dict[str, float] = {}
        abs_coverage: dict[str, float] = {}
        alignment_scores: dict[str, float] = {}

        for ukey, item in candidates.items():
            toks = doc_tokens[ukey]
            dl = len(toks)
            tf_counts = Counter(toks)
            bm25_val = 0.0
            matched_weight = 0.0
            title_matched_weight = 0.0

            for q_tok, prior_w in q_weights.items():
                tf = tf_counts.get(q_tok, 0)
                if tf > 0:
                    matched_weight += prior_w
                    if q_tok in title_sets[ukey]:
                        title_matched_weight += prior_w
                    df = doc_freq.get(q_tok, 0)
                    idf = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
                    tf_norm = (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl))))
                    bm25_val += (0.45 + idf) * prior_w * tf_norm

            raw_bm25[ukey] = bm25_val
            cov = matched_weight / total_q_weight
            title_cov = title_matched_weight / total_q_weight
            abs_coverage[ukey] = cov

            # Script-agnostic character 3-gram similarity + exact phrase signal
            blob_low = f"{item.title} {item.snippet}".lower()
            gram_sim = 0.0
            if q_grams:
                d_grams = _char_ngrams(blob_low[:400], 3)
                gram_sim = len(q_grams & d_grams) / max(1, len(q_grams))
            phrase_boost = 0.14 if (len(q_lower) >= 5 and q_lower in blob_low) else 0.0

            # Smooth saturating BM25 normalization (avoids dividing by tiny max_bm25)
            bm25_sat = bm25_val / (bm25_val + 4.0) if bm25_val > 0 else 0.0
            alignment_scores[ukey] = min(
                1.0,
                0.42 * cov + 0.24 * bm25_sat + 0.16 * title_cov + 0.18 * gram_sim + phrase_boost,
            )

        # Cross-domain factual atom corroboration (gated on absolute alignment)
        atom_to_roots: dict[str, set[str]] = defaultdict(set)
        cand_atoms: dict[str, set[str]] = {}

        for ukey, item in candidates.items():
            if alignment_scores[ukey] >= 0.30:
                root_dom = _registered_root_domain(item.domain)
                blob = f"{item.title} {item.snippet} {item.fetched_content}"
                atoms = _extract_factual_atoms(blob, q_token_set)
                cand_atoms[ukey] = atoms
                for atom in atoms:
                    atom_to_roots[atom].add(root_dom)
            else:
                cand_atoms[ukey] = set()

        max_rrf = max((it.rrf_score for it in candidates.values()), default=0.0) or 1.0

        for ukey, item in candidates.items():
            root_dom = _registered_root_domain(item.domain)
            atoms = cand_atoms.get(ukey, set())
            corroborators: set[str] = set()
            shared_weight = 0.0

            for atom in atoms:
                supporters = atom_to_roots.get(atom, set()) - {root_dom}
                if supporters:
                    corroborators.update(supporters)
                    atom_mult = 1.40 if any(c.isdigit() for c in atom) else 1.0
                    shared_weight += atom_mult * math.log1p(len(supporters))

            n_corr = len(corroborators)
            n_oracles = len(oracle_support.get(ukey, ()))
            consensus_norm = min(
                1.0,
                (shared_weight / 5.5) + (0.18 * n_corr) + (0.14 * max(0, n_oracles - 1)),
            )

            item.consensus_score = round(consensus_norm, 3)
            item.corroborated_by = sorted(corroborators)[:5]

            if n_corr >= 2 or (n_corr >= 1 and n_oracles >= 2):
                item.trust_tier = "VERIFIED_CONSENSUS"
            elif n_corr == 1 or n_oracles >= 2:
                item.trust_tier = "CORROBORATED"
            else:
                item.trust_tier = "SINGLE_SOURCE"

            align = alignment_scores[ukey]
            rrf_norm = item.rrf_score / max_rrf
            recency_boost = 0.07 * math.exp(-item.age_days / 45.0) if item.age_days is not None else 0.0
            evidence_bonus = 0.05 if item.fetched_content else 0.0

            item.score = (
                (align ** 1.1) * 0.44
                + item.consensus_score * 0.22
                + rrf_norm * 0.16
                + item.authority_score * 0.11
                + recency_boost
                + evidence_bonus
            )

        # MMR-inspired diversity selection: domain cap + syndicated near-duplicate suppression
        ordered_keys = sorted(candidates.keys(), key=lambda k: candidates[k].score, reverse=True)
        selected: list[SearchResult] = []
        selected_sets: list[set[str]] = []
        domain_counts: Counter[str] = Counter()

        for ukey in ordered_keys:
            res = candidates[ukey]
            root = _registered_root_domain(res.domain)
            if domain_counts[root] >= max_per_domain:
                continue
            tset = doc_sets.get(ukey, set())
            if tset and any(
                (len(tset & prev) / max(1, len(tset | prev))) > 0.80
                for prev in selected_sets
            ):
                continue
            domain_counts[root] += 1
            selected_sets.append(tset)
            selected.append(res)

        return selected


# ──────────────────────────────────────────────────────────────────────────────
# 8. Core Search Engine (Tier-Aware Quorum Racing, Failover & Deep Verification)
# ──────────────────────────────────────────────────────────────────────────────

class SearchEngine:
    """Orchestrates providers, caching, singleflight, ranking, and deep evidence verification."""

    def __init__(self, config: Optional[SearchConfig] = None) -> None:
        self.config = config or SearchConfig.from_env()
        self.pool = ThreadPoolExecutor(max_workers=self.config.max_workers, thread_name_prefix="amigo-search")
        self.transport = _HttpTransport(self.config, self.pool)
        self.telemetry = _AdaptiveTelemetry()
        self.ranker = EpistemicRanker()
        self.result_cache = _LRUTTLCache(self.config.cache_capacity)
        self.media_cache = _LRUTTLCache(max(128, self.config.cache_capacity // 2))
        self.quote_cache = _LRUTTLCache(128)
        self.singleflight = _AsyncSingleFlight()
        self._bg_loop = _BackgroundLoop()
        self._providers: dict[str, SearchProvider] = {}
        self._register_builtin_providers()

    def _register_builtin_providers(self) -> None:
        builtins: list[SearchProvider] = [
            SearXNGProvider(),
            TavilyProvider(),
            BraveAPIProvider(),
            SerperProvider(),
            ExaProvider(),
            GoogleCSEProvider(),
            BingRSSProvider(),
            DDGSProvider(),
            DDGLiteProvider(),
            GoogleNewsRSSProvider(),
            WikipediaProvider(),
        ]
        for prov in builtins:
            self._providers[prov.name] = prov

    def register_provider(self, provider: SearchProvider) -> None:
        self._providers[provider.name] = provider

    def unregister_provider(self, name: str) -> None:
        self._providers.pop(name, None)

    def _select_providers(self, requested: Optional[list[str]] = None) -> list[SearchProvider]:
        if requested:
            return [self._providers[n] for n in requested if n in self._providers]
        configured = [p for p in self._providers.values() if p.is_configured(self.config)]
        healthy = [p for p in configured if self.telemetry.can_query(p.name)]
        # Never starve primary search: if all primary providers are in cooldown, force-probe them
        if not any(p.tier == ProviderTier.PRIMARY for p in healthy):
            primaries = [p for p in configured if p.tier == ProviderTier.PRIMARY]
            healthy = list({p.name: p for p in (healthy + primaries)}.values())
        return sorted(healthy or configured, key=lambda p: self.telemetry.sort_key(p.name))

    async def _race_providers(
        self,
        query: str,
        providers: list[SearchProvider],
        per_provider_limit: int,
        timelimit: Optional[str],
        fast_mode: bool,
    ) -> dict[str, list[SearchResult]]:
        race_budget = self.config.fast_race_budget_s if fast_mode else self.config.race_budget_s
        grace_window = self.config.fast_grace_window_s if fast_mode else self.config.grace_window_s
        per_timeout = self.config.fast_provider_timeout_s if fast_mode else self.config.provider_timeout_s

        primary_count = sum(1 for p in providers if p.tier == ProviderTier.PRIMARY)
        primary_quorum = min(self.config.min_primary_quorum, max(1, primary_count))

        task_meta: dict[asyncio.Task[list[SearchResult]], tuple[SearchProvider, float]] = {}
        for prov in providers:
            coro = prov.search(
                query,
                per_provider_limit,
                timelimit,
                transport=self.transport,
                config=self.config,
                pool=self.pool,
                timeout=per_timeout,
            )
            task = asyncio.create_task(coro)
            task_meta[task] = (prov, time.monotonic())

        pending = set(task_meta.keys())
        harvested: dict[str, list[SearchResult]] = {}
        primary_hits = 0
        grace_deadline: Optional[float] = None
        hard_deadline = time.monotonic() + race_budget

        try:
            while pending:
                now = time.monotonic()
                cutoff = hard_deadline if grace_deadline is None else min(hard_deadline, grace_deadline)
                rem = cutoff - now
                if rem <= 0:
                    break
                done, pending = await asyncio.wait(pending, timeout=rem, return_when=asyncio.FIRST_COMPLETED)
                for fut in done:
                    prov, t0 = task_meta[fut]
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    try:
                        rows = fut.result() or []
                        self.telemetry.record_success(prov.name, elapsed_ms, len(rows))
                        if rows:
                            harvested[prov.name] = rows
                            if prov.tier == ProviderTier.PRIMARY:
                                primary_hits += 1
                                # Only activate early-exit grace once PRIMARY web quorum is met
                                if grace_deadline is None and primary_hits >= primary_quorum:
                                    grace_deadline = time.monotonic() + grace_window
                    except Exception as exc:
                        self.telemetry.record_failure(prov.name, permanent=isinstance(exc, ImportError))
                        logger.debug("[SearchEngine] Provider %s failed: %s", prov.name, exc)
        finally:
            for fut in pending:
                fut.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        return harvested

    def _merge_candidates(
        self,
        harvested: dict[str, list[SearchResult]],
    ) -> tuple[dict[str, SearchResult], dict[str, set[str]]]:
        candidates: dict[str, SearchResult] = {}
        oracle_support: dict[str, set[str]] = defaultdict(set)

        for prov_name, rows in harvested.items():
            prov_weight = self.telemetry.dynamic_weight(prov_name)
            for rank_idx, item in enumerate(rows):
                ukey = _canonical_url_key(item.url)
                rrf_contrib = prov_weight / (60.0 + rank_idx + 1.0)
                oracle_support[ukey].add(prov_name)
                if ukey not in candidates:
                    item.rrf_score = rrf_contrib
                    candidates[ukey] = item
                else:
                    existing = candidates[ukey]
                    existing.rrf_score += rrf_contrib
                    if len(item.snippet) > len(existing.snippet):
                        existing.snippet = item.snippet
                    if item.published and not existing.published:
                        existing.published = item.published
                        existing.age_days = item.age_days
                    if item.authority_score > existing.authority_score:
                        existing.authority_score = item.authority_score
                    if existing.is_redirect_wrapper and not item.is_redirect_wrapper:
                        existing.url = item.url
                        existing.is_redirect_wrapper = False

        return candidates, oracle_support

    async def _deep_verify(self, results: list[SearchResult], query: str, deadline_s: float) -> None:
        targets = [
            r for r in results
            if not r.is_redirect_wrapper
            and not r.url.startswith("https://www.youtube.com/watch")
        ][: self.config.max_deep_fetch_pages]
        if not targets:
            return

        per_page_timeout = min(self.config.per_page_fetch_timeout_s, max(0.8, deadline_s * 0.90))

        async def _fetch_one(res: SearchResult) -> None:
            try:
                resp = await self.transport.get(
                    res.url,
                    timeout=per_page_timeout,
                    max_bytes=self.config.max_fetch_bytes,
                    skip_binary=True,
                )
                if not resp.text:
                    return
                excerpt, detected_pub = _extract_page_evidence(resp.text, query)
                if excerpt:
                    res.fetched_content = excerpt
                if detected_pub and not res.published:
                    pub_str, age_days = _parse_timestamp(detected_pub)
                    if pub_str:
                        res.published = pub_str
                        res.age_days = age_days
            except Exception:
                pass

        try:
            await asyncio.wait_for(
                asyncio.gather(*(_fetch_one(r) for r in targets), return_exceptions=True),
                timeout=deadline_s,
            )
        except (asyncio.TimeoutError, TimeoutError):
            pass

    async def _execute_pipeline(
        self,
        raw_q: str,
        max_results: int,
        engines: Optional[list[str]],
        fetch_content: Optional[bool],
        fast_mode: bool,
        freshness: Optional[str],
    ) -> SearchResponse:
        t_start = time.monotonic()
        providers = self._select_providers(engines)
        timelimit = _normalize_timelimit(freshness)
        per_limit = max(6, max_results + 2)

        harvested = await self._race_providers(raw_q, providers, per_limit, timelimit, fast_mode)

        # Automatic distilled-query retry if zero primary/total hits returned
        if not harvested:
            distilled = _distill_query(raw_q)
            if distilled.lower() != clean_search_query(raw_q).lower():
                harvested = await self._race_providers(distilled, providers, per_limit, None, fast_mode=True)

        candidates, oracle_support = self._merge_candidates(harvested)
        ranked = self.ranker.rank(candidates, oracle_support, raw_q, max_per_domain=self.config.max_per_domain)
        top_results = ranked[:max_results]

        should_fetch = fetch_content if fetch_content is not None else (not fast_mode and bool(top_results))
        if should_fetch and top_results:
            fetch_budget = self.config.fast_fetch_budget_s if fast_mode else self.config.fetch_budget_s
            await self._deep_verify(top_results, raw_q, deadline_s=fetch_budget)
            if any(r.fetched_content for r in top_results):
                # Idempotent re-rank preserving original RRF & oracle support
                top_results = self.ranker.rank(
                    candidates, oracle_support, raw_q, max_per_domain=self.config.max_per_domain
                )[:max_results]

        total_ms = int((time.monotonic() - t_start) * 1000)
        logger.info(
            "[SearchEngine] %r -> %d results in %dms (providers=%s)",
            raw_q[:64],
            len(top_results),
            total_ms,
            ",".join(harvested.keys()) or "none",
        )
        return SearchResponse(
            query=raw_q,
            results=top_results,
            query_type="adaptive_consensus",
            search_time_ms=total_ms,
            engines_used=list(harvested.keys()),
        )

    async def async_search(
        self,
        query: str,
        max_results: int = 6,
        engines: Optional[list[str]] = None,
        fetch_content: Optional[bool] = None,
        use_cache: bool = True,
        fast_mode: bool = False,
        freshness: Optional[str] = None,
        include_images: bool = False,
    ) -> SearchResponse:
        raw_q = (query or "").strip()
        if not raw_q:
            return SearchResponse(query="", results=[], query_type="empty")

        cache_key = (
            raw_q.lower(),
            max_results,
            fetch_content,
            bool(fast_mode),
            _normalize_timelimit(freshness),
            tuple(sorted(engines or ())),
        )
        if use_cache:
            cached = self.result_cache.get(cache_key)
            if cached is not None:
                resp = cached.clone(cache_hit=True, search_time_ms=0)
                if include_images and resp.results and not resp.structured_data.get("images"):
                    imgs = await self.async_search_images(raw_q, max_results=2)
                    if imgs:
                        resp.structured_data["images"] = imgs
                return resp

        resp = await self.singleflight.run(
            cache_key,
            lambda: self._execute_pipeline(raw_q, max_results, engines, fetch_content, fast_mode, freshness),
        )

        if use_cache and resp and resp.results:
            self.result_cache.put(cache_key, resp.clone(), ttl_s=self.config.result_cache_ttl_s)

        out = resp.clone()
        if include_images and out.results and not out.structured_data.get("images"):
            try:
                imgs = await self.async_search_images(raw_q, max_results=2)
                if imgs:
                    out.structured_data["images"] = imgs
            except Exception:
                pass
        return out

    def search(self, *args: Any, **kwargs: Any) -> SearchResponse:
        return self._bg_loop.run(self.async_search(*args, **kwargs))

    # ── Image Search ─────────────────────────────────────────────────────────

    async def _search_images_wikimedia(self, query: str, max_results: int) -> list[dict[str, str]]:
        langs = [self.config.lang] if (self.config.lang and len(self.config.lang) == 2) else []
        if "en" not in langs:
            langs.append("en")

        for lang in langs:
            params = {
                "action": "query",
                "generator": "search",
                "gsrsearch": query.strip(),
                "gsrlimit": max_results * 2,
                "prop": "pageimages",
                "piprop": "thumbnail",
                "pithumbsize": 640,
                "format": "json",
                "origin": "*",
            }
            try:
                resp = await self.transport.get(
                    f"https://{lang}.wikipedia.org/w/api.php",
                    params=params,
                    timeout=3.0,
                )
                pages = ((resp.json().get("query") or {}).get("pages") or {}).values()
                results: list[dict[str, str]] = []
                for p in pages:
                    thumb = (p.get("thumbnail") or {}).get("source")
                    if not thumb:
                        continue
                    title = str(p.get("title") or query)
                    pageid = p.get("pageid")
                    source_url = (
                        f"https://{lang}.wikipedia.org/?curid={pageid}"
                        if pageid
                        else f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                    )
                    results.append({
                        "title": title,
                        "image_url": thumb,
                        "thumbnail_url": thumb,
                        "source_url": source_url,
                        "domain": f"{lang}.wikipedia.org",
                    })
                    if len(results) >= max_results:
                        break
                if results:
                    return results
            except Exception:
                continue
        return []

    async def async_search_images(self, query: str, max_results: int = 4) -> list[dict[str, str]]:
        raw_q = (query or "").strip()
        if not raw_q:
            return []

        cache_key = ("img", raw_q.lower(), max_results)
        cached = self.media_cache.get(cache_key)
        if cached is not None:
            return [dict(h) for h in cached]

        async def _fetch() -> list[dict[str, str]]:
            results: list[dict[str, str]] = []
            ddgs_prov = self._providers.get("ddgs")
            if isinstance(ddgs_prov, DDGSProvider) and ddgs_prov.is_configured(self.config):
                def _run_ddgs_imgs() -> list[dict[str, str]]:
                    cls = ddgs_prov._resolve_cls()
                    client = cls()
                    hits = list(client.images(raw_q, safesearch="moderate", max_results=max_results) or [])
                    out: list[dict[str, str]] = []
                    for item in hits:
                        img_url = (item.get("image") or "").strip()
                        if not img_url.startswith(("http://", "https://")):
                            continue
                        src_url = (item.get("url") or img_url).strip()
                        out.append({
                            "title": (item.get("title") or raw_q).strip(),
                            "image_url": img_url,
                            "thumbnail_url": (item.get("thumbnail") or img_url).strip(),
                            "source_url": src_url,
                            "domain": _extract_host(src_url) or _extract_host(img_url) or "web",
                        })
                        if len(out) >= max_results:
                            break
                    return out

                try:
                    loop = asyncio.get_running_loop()
                    results = await asyncio.wait_for(loop.run_in_executor(self.pool, _run_ddgs_imgs), timeout=3.5)
                except Exception:
                    results = []

            if not results:
                results = await self._search_images_wikimedia(raw_q, max_results)
            return results

        results = await self.singleflight.run(cache_key, _fetch)
        if results:
            self.media_cache.put(cache_key, [dict(h) for h in results], ttl_s=self.config.media_cache_ttl_s)
        return results

    def search_images(self, query: str, max_results: int = 4) -> list[dict[str, str]]:
        return self._bg_loop.run(self.async_search_images(query, max_results=max_results))

    # ── YouTube Subsystem (InnerTube + ytInitialData HTML Fallback) ──────────

    @staticmethod
    def _yt_text(node: Any) -> str:
        if not isinstance(node, dict):
            return ""
        if "simpleText" in node:
            return str(node["simpleText"])
        return "".join(r.get("text", "") for r in node.get("runs", []) if isinstance(r, dict))

    @staticmethod
    def _yt_duration_seconds(raw: str) -> Optional[int]:
        parts = (raw or "").strip().split(":")
        if not parts or not all(p.isdigit() for p in parts):
            return None
        total = 0
        for p in parts:
            total = total * 60 + int(p)
        return total

    @staticmethod
    def _iter_yt_renderers(tree: Any) -> Iterable[dict[str, Any]]:
        stack = [tree]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                vr = node.get("videoRenderer")
                if isinstance(vr, dict) and vr.get("videoId"):
                    yield vr
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)

    def _parse_yt_tree(self, tree: Any, source: str) -> list[YTVideo]:
        videos: list[YTVideo] = []
        seen: set[str] = set()
        for vr in self._iter_yt_renderers(tree):
            vid = vr["videoId"]
            if vid in seen:
                continue
            seen.add(vid)
            badges = [b.get("metadataBadgeRenderer", {}) for b in vr.get("badges", []) if isinstance(b, dict)]
            overlays = [
                o.get("thumbnailOverlayTimeStatusRenderer", {})
                for o in vr.get("thumbnailOverlays", [])
                if isinstance(o, dict)
            ]
            is_live = (
                any(b.get("style") == "BADGE_STYLE_TYPE_LIVE_NOW" for b in badges)
                or any(o.get("style") == "LIVE" for o in overlays)
            )
            videos.append(
                YTVideo(
                    video_id=vid,
                    title=self._yt_text(vr.get("title")),
                    channel=self._yt_text(vr.get("ownerText")) or self._yt_text(vr.get("longBylineText")) or "YouTube",
                    is_live=is_live,
                    duration_s=self._yt_duration_seconds(self._yt_text(vr.get("lengthText"))),
                    source=source,
                )
            )
        return videos

    async def _query_youtube(self, query: str, sp_params: Optional[str] = None, timeout: float = 4.0) -> list[YTVideo]:
        cookies = {"CONSENT": "YES+1", "SOCS": "CAI"}
        client_ver = os.getenv("AMIGO_YT_CLIENT_VERSION", "").strip() or (
            f"2.{datetime.now(timezone.utc).strftime('%Y%m%d')}.01.00"
        )
        client_ctx: dict[str, Any] = {"clientName": "WEB", "clientVersion": client_ver}
        if self.config.lang:
            client_ctx["hl"] = self.config.lang
        if self.config.yt_region:
            client_ctx["gl"] = self.config.yt_region
        payload: dict[str, Any] = {"context": {"client": client_ctx}, "query": query}
        if sp_params:
            payload["params"] = sp_params

        try:
            resp = await self.transport.post(
                "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
                json_body=payload,
                cookies=cookies,
                timeout=timeout,
                headers={
                    "X-YouTube-Client-Name": "1",
                    "X-YouTube-Client-Version": client_ver,
                    "Origin": "https://www.youtube.com",
                    "Content-Type": "application/json",
                },
            )
            vids = self._parse_yt_tree(resp.json(), "innertube")
            if vids:
                return vids
        except Exception as exc:
            logger.debug("[YouTube:InnerTube] Falling back to HTML initial data: %s", exc)

        # Resilient fallback: extract ytInitialData JSON from YouTube search page
        params: dict[str, str] = {"search_query": query}
        if sp_params:
            params["sp"] = urllib.parse.unquote(sp_params)
        resp = await self.transport.get(
            "https://www.youtube.com/results",
            params=params,
            cookies=cookies,
            timeout=timeout,
            max_bytes=1_048_576,
        )
        m = re.search(r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>", resp.text, re.S)
        if not m:
            return []
        try:
            return self._parse_yt_tree(json.loads(m.group(1)), "yt_initial_data")
        except Exception:
            return []

    async def async_resolve_youtube_video(
        self,
        query: str,
        kind: str = "auto",
        live: Optional[bool] = None,
        latest: Optional[bool] = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        clean_q = clean_search_query(query)
        is_live = bool(live) if live is not None else (kind == "live")
        is_latest = bool(latest)

        fallback = {
            "url": "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(clean_q),
            "title": clean_q,
            "channel": "YouTube",
            "video_id": "",
            "query": clean_q,
            "is_live": False,
            "not_live_fallback": False,
            "resolved": False,
            "source": "search_page",
        }

        cache_key = ("yt", clean_q.lower(), kind, is_live, is_latest)
        if not is_live and not is_latest:
            cached = self.media_cache.get(cache_key)
            if cached:
                return dict(cached)

        sp = "EgJAAQ%3D%3D" if is_live else ("CAISAhAB" if is_latest else "EgIQAQ%3D%3D")
        try:
            candidates = await self._query_youtube(clean_q, sp_params=sp, timeout=timeout)
            if not candidates and (is_live or is_latest):
                candidates = await self._query_youtube(clean_q, timeout=timeout)
        except Exception:
            candidates = []

        chosen: Optional[YTVideo] = None
        if is_live:
            chosen = next((v for v in candidates if v.is_live), candidates[0] if candidates else None)
        elif kind == "song":
            chosen = next(
                (v for v in candidates if v.duration_s is None or 55 <= v.duration_s <= 720),
                candidates[0] if candidates else None,
            )
        elif candidates:
            chosen = candidates[0]

        if chosen:
            fallback.update(
                video_id=chosen.video_id,
                title=chosen.title or fallback["title"],
                channel=chosen.channel or "YouTube",
                url=f"https://www.youtube.com/watch?v={chosen.video_id}&autoplay=1",
                is_live=bool(chosen.is_live),
                not_live_fallback=bool(is_live and not chosen.is_live),
                resolved=True,
                source=chosen.source,
            )
            if not is_live and not is_latest:
                self.media_cache.put(cache_key, dict(fallback), ttl_s=21600.0)

        return fallback

    def resolve_youtube_video(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._bg_loop.run(self.async_resolve_youtube_video(*args, **kwargs))

    async def async_search_videos(self, query: str, max_results: int = 4) -> list[dict[str, Any]]:
        raw_q = clean_search_query(query or "")
        if not raw_q:
            return []

        cache_key = ("yt_list", raw_q.lower(), max_results)
        cached = self.media_cache.get(cache_key)
        if cached is not None:
            return [dict(v) for v in cached]

        candidates = await self._query_youtube(raw_q, sp_params="EgIQAQ%3D%3D")
        videos: list[dict[str, Any]] = []
        for v in candidates:
            if not v.video_id:
                continue
            videos.append({
                "video_id": v.video_id,
                "title": v.title or raw_q,
                "channel": v.channel or "YouTube",
                "url": f"https://www.youtube.com/watch?v={v.video_id}",
                "embed_url": f"https://www.youtube.com/embed/{v.video_id}",
                "thumbnail_url": f"https://i.ytimg.com/vi/{v.video_id}/hqdefault.jpg",
                "duration_s": v.duration_s,
                "is_live": bool(v.is_live),
            })
            if len(videos) >= max_results:
                break

        if videos:
            self.media_cache.put(cache_key, [dict(v) for v in videos], ttl_s=3600.0)
        return videos

    def search_videos(self, query: str, max_results: int = 4) -> list[dict[str, Any]]:
        return self._bg_loop.run(self.async_search_videos(query, max_results=max_results))

    # ── Financial Quote Engine ───────────────────────────────────────────────

    _VALID_ASSET_CLASSES = frozenset({
        "EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY", "CURRENCY", "MUTUALFUND", "FUTURE"
    })

    @staticmethod
    def _parse_quote_payload(symbol: str, name: str, c_resp: dict[str, Any]) -> Optional[Quote]:
        chart_res = ((c_resp.get("chart") or {}).get("result") or [None])[0] or {}
        meta = chart_res.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None:
            return None

        q_ind = ((chart_res.get("indicators") or {}).get("quote") or [{}])[0]
        closes = [round(float(c), 2) for c in (q_ind.get("close") or []) if c is not None]
        stamps = [int(ts) for ts in (chart_res.get("timestamp") or []) if ts is not None]

        as_of_dt: Optional[datetime] = None
        if meta.get("regularMarketTime"):
            try:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
                as_of_dt = datetime.fromtimestamp(meta["regularMarketTime"], tz)
            except Exception:
                as_of_dt = datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc)

        return Quote(
            symbol=symbol,
            name=name,
            price=float(price),
            currency=meta.get("currency") or "",
            previous_close=meta.get("previousClose") or meta.get("chartPreviousClose"),
            exchange=meta.get("fullExchangeName") or meta.get("exchangeName") or "",
            as_of=as_of_dt,
            day_high=meta.get("regularMarketDayHigh"),
            day_low=meta.get("regularMarketDayLow"),
            volume=meta.get("regularMarketVolume"),
            fifty_two_week_high=meta.get("fiftyTwoWeekHigh"),
            fifty_two_week_low=meta.get("fiftyTwoWeekLow"),
            history=closes,
            timestamps=stamps,
        )

    async def async_get_stock_quote(self, query: str, range_val: str = "1d") -> Optional[Quote]:
        q = (query or "").strip()
        if not q:
            return None
        ckey = ("quote", q.lower(), range_val)
        cached = self.quote_cache.get(ckey)
        if cached is not None:
            return cached

        async def _fetch() -> Optional[Quote]:
            try:
                s_resp = (
                    await self.transport.get(
                        "https://query2.finance.yahoo.com/v1/finance/search",
                        params={"q": q, "quotesCount": 6, "newsCount": 0},
                        headers={"Accept": "application/json"},
                        timeout=3.5,
                    )
                ).json()
                match = next(
                    (
                        item for item in (s_resp.get("quotes") or [])
                        if item.get("symbol") and item.get("quoteType") in self._VALID_ASSET_CLASSES
                    ),
                    None,
                )
                if not match:
                    return None

                symbol = match["symbol"]
                name = match.get("shortname") or match.get("longname") or symbol
                interval = {"1d": "5m", "5d": "15m", "1mo": "1d", "3mo": "1d", "1y": "1wk"}.get(range_val, "5m")

                c_resp = (
                    await self.transport.get(
                        "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol, safe=""),
                        params={"range": range_val, "interval": interval},
                        headers={"Accept": "application/json"},
                        timeout=3.5,
                    )
                ).json()
                return self._parse_quote_payload(symbol, name, c_resp)
            except Exception as exc:
                logger.debug("[QuoteEngine] Failed for %r: %s", q, exc)
                return None

        quote_obj = await self.singleflight.run(ckey, _fetch)
        if quote_obj is not None:
            self.quote_cache.put(ckey, quote_obj, ttl_s=self.config.quote_cache_ttl_s)
        return quote_obj

    def get_stock_quote(self, query: str, range_val: str = "1d") -> Optional[Quote]:
        return self._bg_loop.run(self.async_get_stock_quote(query, range_val=range_val))

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def warmup(self) -> None:
        """Explicitly pre-warms the background event loop and HTTP transport."""
        async def _init() -> None:
            await self.transport._get_client()
        try:
            self._bg_loop.run(_init(), timeout=3.0)
        except Exception:
            pass

    async def async_shutdown(self) -> None:
        await self.transport.close_for_current_loop()
        self.shutdown()

    def shutdown(self) -> None:
        self._bg_loop.stop(cleanup_coro_factory=self.transport.close_for_current_loop)
        self.transport.close_all_sync()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.result_cache.clear()
        self.media_cache.clear()
        self.quote_cache.clear()
        self.telemetry.reset()


# ──────────────────────────────────────────────────────────────────────────────
# 9. Module-Level Drop-In API Facade & LLM Formatting
# ──────────────────────────────────────────────────────────────────────────────

_DEFAULT_LOCK = threading.Lock()
_DEFAULT_ENGINE: Optional[SearchEngine] = None


def get_default_engine() -> SearchEngine:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        with _DEFAULT_LOCK:
            if _DEFAULT_ENGINE is None:
                _DEFAULT_ENGINE = SearchEngine()
    return _DEFAULT_ENGINE


def register_provider(provider: SearchProvider) -> None:
    get_default_engine().register_provider(provider)


def unregister_provider(name: str) -> None:
    get_default_engine().unregister_provider(name)


async def async_search_web(
    query: str,
    max_results: int = 6,
    engines: Optional[list[str]] = None,
    fetch_content: Optional[bool] = None,
    use_cache: bool = True,
    fast_mode: bool = False,
    freshness: Optional[str] = None,
    include_images: bool = False,
) -> SearchResponse:
    return await get_default_engine().async_search(
        query=query,
        max_results=max_results,
        engines=engines,
        fetch_content=fetch_content,
        use_cache=use_cache,
        fast_mode=fast_mode,
        freshness=freshness,
        include_images=include_images,
    )


def search_web(
    query: str,
    max_results: int = 6,
    engines: Optional[list[str]] = None,
    fetch_content: Optional[bool] = None,
    use_cache: bool = True,
    fast_mode: bool = False,
    freshness: Optional[str] = None,
    include_images: bool = False,
) -> SearchResponse:
    return get_default_engine().search(
        query=query,
        max_results=max_results,
        engines=engines,
        fetch_content=fetch_content,
        use_cache=use_cache,
        fast_mode=fast_mode,
        freshness=freshness,
        include_images=include_images,
    )


def format_for_llm(response: SearchResponse, max_chars: int = 5200) -> str:
    if not response.results:
        return "No verified web sources found for this query."

    now_iso = datetime.now().strftime("%Y-%m-%d")
    loc_tag = f" | Locale: {PC_COUNTRY_CODE}" if PC_COUNTRY_CODE else ""
    header = (
        f"=== WEB SEARCH RESULTS FOR: {response.query!r} (Date: {now_iso}{loc_tag}) ===\n"
        "INSTRUCTION: Prioritize [VERIFIED_CONSENSUS] and [CORROBORATED] sources. "
        "Cross-check dates and treat [SINGLE_SOURCE] claims cautiously if sources conflict."
    )

    out_parts = [header]
    used = len(header)

    for idx, r in enumerate(response.results, 1):
        pub_tag = f" | Published: {r.published}" if r.published else ""
        corr_tag = f" | Corroborated by: {', '.join(r.corroborated_by[:3])}" if r.corroborated_by else ""
        lines = [
            f"{idx}. [{r.trust_tier}] {r.title} (Source: {r.domain} | Credibility: {r.credibility:.2f}{pub_tag}{corr_tag})",
            f"   URL: {r.url}",
            f"   Summary: {r.snippet}",
        ]
        if r.fetched_content:
            lines.append(f"   Page Evidence: {r.fetched_content[:1800]}")
        block = "\n".join(lines)
        if used + len(block) + 2 > max_chars:
            remaining = max_chars - used - 2
            if remaining > 140:
                out_parts.append(block[:remaining].rstrip() + "…")
            break
        out_parts.append(block)
        used += len(block) + 2

    return "\n\n".join(out_parts)[:max_chars]


def scrape_web_info(query: str, max_results: int = 5) -> str:
    resp = search_web(query, max_results=max_results)
    chunks: list[str] = []
    for r in resp.results:
        item = f"[{r.trust_tier} | {r.domain}] {r.title}: {r.snippet}"
        if r.fetched_content:
            item += f" (Evidence: {r.fetched_content[:450]})"
        chunks.append(item)
    return " || ".join(chunks)[:3800]


def searchGoogle(query: str) -> None:
    q = (query or "").strip()
    if q:
        webbrowser.open("https://www.google.com/search?q=" + urllib.parse.quote_plus(q))


async def async_search_images(query: str, max_results: int = 4) -> list[dict[str, str]]:
    return await get_default_engine().async_search_images(query, max_results=max_results)


def search_images(query: str, max_results: int = 4) -> list[dict[str, str]]:
    return get_default_engine().search_images(query, max_results=max_results)


def resolve_youtube_video(
    query: str,
    kind: str = "auto",
    live: Optional[bool] = None,
    latest: Optional[bool] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    return get_default_engine().resolve_youtube_video(
        query, kind=kind, live=live, latest=latest, timeout=timeout
    )


def searchYoutube(query: str, **kwargs: Any) -> str:
    res = resolve_youtube_video(query, **kwargs)
    webbrowser.open(res["url"])
    return res["url"]


async def async_search_videos(query: str, max_results: int = 4) -> list[dict[str, Any]]:
    return await get_default_engine().async_search_videos(query, max_results=max_results)


def search_videos(query: str, max_results: int = 4) -> list[dict[str, Any]]:
    return get_default_engine().search_videos(query, max_results=max_results)


async def async_get_stock_quote(query: str, range_val: str = "1d") -> Optional[Quote]:
    return await get_default_engine().async_get_stock_quote(query, range_val=range_val)


def get_stock_quote(query: str, range_val: str = "1d") -> Optional[Quote]:
    return get_default_engine().get_stock_quote(query, range_val=range_val)


def format_quote(q: Quote) -> str:
    ccy = f"{q.currency} " if q.currency else ""
    out = f"{q.name} ({q.symbol}) is trading at {ccy}{q.price:,.2f}"
    if q.change_pct is not None and q.change is not None:
        direction = "up" if q.change >= 0 else "down"
        out += f", {direction} {abs(q.change_pct):.2f}% from the previous close"
    if q.as_of:
        out += f" as of {q.as_of.strftime('%I:%M %p').lstrip('0')} on {q.as_of.strftime('%b %d')}"
    return out + "."


def warmup() -> None:
    get_default_engine().warmup()


async def async_shutdown() -> None:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is not None:
        eng = _DEFAULT_ENGINE
        _DEFAULT_ENGINE = None
        await eng.async_shutdown()


def shutdown() -> None:
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is not None:
        eng = _DEFAULT_ENGINE
        _DEFAULT_ENGINE = None
        eng.shutdown()


atexit.register(shutdown)