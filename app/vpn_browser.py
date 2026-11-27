"""
Secure Browser ("VPN-style" proxied browsing).

Every request a page makes - the HTML, its images, scripts, CSS, XHR/fetch calls,
form posts and WebSockets - is routed through this server, so the destination
website only ever sees the server's IP (or the IP of a configured exit node),
never the visitor's.

URL scheme
----------
    /vpn/s/<token>/<absolute-target-url>

<token> is a random per-tab browsing session. It owns its own cookie jar and the
exit location chosen by the user. Keeping the token in the path (rather than in a
cookie) means it keeps working inside the sandboxed, opaque-origin iframe that
proxied pages run in.

Isolation
---------
Proxied documents are served with `Content-Security-Policy: sandbox ...` (no
allow-same-origin), so third-party JavaScript runs in an opaque origin and cannot
read this app's localStorage, cookies, or call its APIs as the user.

Exit locations
--------------
By default traffic exits from the server itself (Render: Oregon, US). Extra
locations can be added with the VPN_EXITS environment variable, e.g.

    VPN_EXITS=[{"id":"de","label":"Germany","proxy":"socks5://user:pass@de.example.net:1080"},
               {"id":"in","label":"India","proxy":"http://user:pass@in.example.net:3128"}]

Proxy credentials never leave the server.
"""

import os
import re
import json
import time
import html
import socket
import asyncio
import logging
import secrets
import ipaddress
import urllib.parse
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse, JSONResponse, RedirectResponse, FileResponse
from pydantic import BaseModel

logger = logging.getLogger("downloader.vpn")
router = APIRouter()

STATIC_DIR = Path(__file__).resolve().parent / "static"
PREFIX = "/vpn/s/"
WS_PREFIX = "/vpn/ws/"

SESSION_TTL = 60 * 60          # idle sessions expire after 1 hour
MAX_SESSIONS = 300
MAX_REWRITE_BYTES = 8 * 1024 * 1024   # HTML/CSS larger than this is passed through untouched
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
UPSTREAM_TIMEOUT = httpx.Timeout(25.0, connect=10.0)

# Applied to every proxied document: runs third-party code in an opaque origin.
SANDBOX_CSP = (
    "sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox "
    "allow-modals allow-downloads allow-presentation allow-pointer-lock"
)


# ---------------------------------------------------------------------------
# Exit locations
# ---------------------------------------------------------------------------

def _load_exits() -> dict:
    exits = {
        "direct": {
            "id": "direct",
            "label": os.environ.get("VPN_DIRECT_LABEL", "Server location"),
            "proxy": None,
        }
    }
    raw = os.environ.get("VPN_EXITS", "").strip()
    if raw:
        try:
            for item in json.loads(raw):
                if item.get("id") and item.get("proxy"):
                    exits[str(item["id"])] = {
                        "id": str(item["id"]),
                        "label": str(item.get("label") or item["id"]),
                        "proxy": str(item["proxy"]),
                    }
        except Exception as e:
            logger.error(f"Invalid VPN_EXITS configuration ignored: {e}")
    return exits


EXITS = _load_exits()


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

class BrowseSession:
    def __init__(self, exit_id: str):
        self.exit_id = exit_id
        self.last_used = time.time()
        proxy = EXITS[exit_id]["proxy"]
        self.client = httpx.AsyncClient(
            proxy=proxy,
            timeout=UPSTREAM_TIMEOUT,
            follow_redirects=False,   # redirects are handed back to the browser and re-validated
            http2=False,
            trust_env=False,
        )


sessions: dict[str, BrowseSession] = {}


async def cleanup_sessions():
    now = time.time()
    expired = [t for t, s in sessions.items() if now - s.last_used > SESSION_TTL]
    for t in expired:
        s = sessions.pop(t, None)
        if s:
            await s.client.aclose()


async def _create_session(exit_id: str) -> str:
    await cleanup_sessions()
    if len(sessions) >= MAX_SESSIONS:
        oldest = min(sessions, key=lambda t: sessions[t].last_used)
        s = sessions.pop(oldest)
        await s.client.aclose()
    token = secrets.token_urlsafe(12)
    sessions[token] = BrowseSession(exit_id)
    return token


def _get_session(token: str) -> BrowseSession:
    s = sessions.get(token)
    if not s:
        raise HTTPException(status_code=410, detail="Browsing session expired. Reload the Secure Browser.")
    s.last_used = time.time()
    return s


# ---------------------------------------------------------------------------
# SSRF protection (resolves DNS, so hostnames pointing at private ranges are caught)
# ---------------------------------------------------------------------------

_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".corp", ".lan", ".home.arpa")


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
    )


async def assert_public_url(url: str, own_host: Optional[str] = None) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https", "ws", "wss"):
        raise HTTPException(status_code=400, detail="Only http(s) websites can be opened.")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise HTTPException(status_code=403, detail="This destination is not allowed.")
    if own_host and host == own_host.lower():
        raise HTTPException(status_code=403, detail="This destination is not allowed.")
    try:
        ip = ipaddress.ip_address(host)
        if not _ip_is_public(ip):
            raise HTTPException(status_code=403, detail="Private network addresses are not allowed.")
        return
    except ValueError:
        pass
    try:
        port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise HTTPException(status_code=502, detail=f"Could not resolve {host}.")
    for info in infos:
        if not _ip_is_public(ipaddress.ip_address(info[4][0])):
            raise HTTPException(status_code=403, detail="This destination resolves to a private network.")


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

_SCHEME_FIX = re.compile(r"^(https?|wss?):/+", re.I)
_SKIP_SCHEMES = re.compile(r"^\s*(data:|blob:|javascript:|about:|mailto:|tel:|sms:|#)", re.I)


def normalize_target(raw: str) -> str:
    raw = raw.strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*:", raw, re.I):
        raw = "https://" + raw
    return _SCHEME_FIX.sub(lambda m: m.group(1).lower() + "://", raw)


def proxify(token: str, url: str, base: str) -> str:
    """Turn any URL found in a page into a URL routed through this proxy."""
    if not url or _SKIP_SCHEMES.match(url):
        return url
    url = url.strip()
    if url.startswith(PREFIX) or url.startswith("/vpn/"):
        return url
    try:
        absolute = urllib.parse.urljoin(base, url)
    except ValueError:
        return url
    if not absolute.lower().startswith(("http://", "https://")):
        return url
    return f"{PREFIX}{token}/{absolute}"


def unproxify(url: str) -> Optional[str]:
    """Extract the real target URL from a proxied URL (absolute or path)."""
    if not url or PREFIX not in url:
        return None
    m = re.match(r"^/vpn/s/[^/]+/(.+)$", url[url.find(PREFIX):])
    return normalize_target(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# HTML / CSS rewriting
# ---------------------------------------------------------------------------

_URL_ATTRS = r"href|src|action|formaction|poster|data-src|data-href|background|longdesc|cite|manifest"
_ATTR_QUOTED = re.compile(rf"(\s(?:{_URL_ATTRS})\s*=\s*)([\"'])(.*?)\2", re.I | re.S)
_ATTR_UNQUOTED = re.compile(rf"(\s(?:{_URL_ATTRS})\s*=\s*)([^\s>\"'\\`][^\s>\"'\\`]*)", re.I)
_SRCSET = re.compile(r"(\s(?:srcset|imagesrcset|data-srcset)\s*=\s*)([\"'])(.*?)\2", re.I | re.S)
_STYLE_ATTR = re.compile(r"(\sstyle\s*=\s*)([\"'])(.*?)\2", re.I | re.S)
_STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)(</style>)", re.I | re.S)
# Splits a document into markup and inline-script bodies; capture groups keep the pieces.
_SCRIPT_SPLIT = re.compile(r"(<script\b[^>]*>)(.*?)(</script\s*>)", re.I | re.S)
_INTEGRITY = re.compile(r"\s(?:integrity|nonce)\s*=\s*([\"']).*?\1", re.I | re.S)
_META_CSP = re.compile(r"<meta[^>]+http-equiv\s*=\s*[\"']?content-security-policy[^>]*>", re.I)
_META_REFRESH = re.compile(
    r"(<meta[^>]+http-equiv\s*=\s*[\"']?refresh[\"']?[^>]*content\s*=\s*[\"']\s*\d+\s*;\s*url\s*=\s*)([^\"'>]+)", re.I
)
_BASE_HREF = re.compile(r"<base\b[^>]*\shref\s*=\s*[\"']([^\"']+)[\"']", re.I)
_HEAD_OPEN = re.compile(r"<head\b[^>]*>", re.I)
_HTML_OPEN = re.compile(r"<html\b[^>]*>", re.I)
_CSS_URL = re.compile(r"url\(\s*([\"']?)(.*?)\1\s*\)", re.I | re.S)
_CSS_IMPORT = re.compile(r"(@import\s+)([\"'])(.*?)\2", re.I)


def rewrite_css(css: str, token: str, base: str) -> str:
    css = _CSS_URL.sub(lambda m: f"url({m.group(1)}{proxify(token, m.group(2), base)}{m.group(1)})", css)
    css = _CSS_IMPORT.sub(lambda m: f"{m.group(1)}{m.group(2)}{proxify(token, m.group(3), base)}{m.group(2)}", css)
    return css


def _rewrite_srcset(value: str, token: str, base: str) -> str:
    parts = []
    for candidate in value.split(","):
        bits = candidate.strip().split(None, 1)
        if not bits:
            continue
        bits[0] = proxify(token, html.unescape(bits[0]), base)
        parts.append(" ".join(bits))
    return ", ".join(parts)


def rewrite_html(doc: str, token: str, page_url: str) -> str:
    base = page_url
    m = _BASE_HREF.search(doc)
    if m:
        base = urllib.parse.urljoin(page_url, html.unescape(m.group(1)))

    def attr_q(m):
        new = proxify(token, html.unescape(m.group(3)), base)
        return f"{m.group(1)}{m.group(2)}{html.escape(new, quote=True)}{m.group(2)}"

    def attr_u(m):
        new = proxify(token, html.unescape(m.group(2)), base)
        return f'{m.group(1)}"{html.escape(new, quote=True)}"'

    def rewrite_markup(part: str) -> str:
        part = _META_CSP.sub("", part)
        part = _INTEGRITY.sub("", part)
        part = _STYLE_BLOCK.sub(lambda m: m.group(1) + rewrite_css(m.group(2), token, base) + m.group(3), part)
        part = _ATTR_QUOTED.sub(attr_q, part)
        part = _ATTR_UNQUOTED.sub(attr_u, part)
        part = _SRCSET.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{html.escape(_rewrite_srcset(m.group(3), token, base), quote=True)}{m.group(2)}",
            part,
        )
        part = _STYLE_ATTR.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{rewrite_css(m.group(3), token, base)}{m.group(2)}", part
        )
        part = _META_REFRESH.sub(lambda m: m.group(1) + proxify(token, html.unescape(m.group(2).strip()), base), part)
        return part

    # Only rewrite HTML markup. Inline JavaScript is left byte-for-byte intact (code such as
    # `const icon = x` must not be mistaken for an attribute); URLs that scripts build at
    # runtime are handled by the injected shim instead.
    pieces = _SCRIPT_SPLIT.split(doc)
    out = []
    for i, piece in enumerate(pieces):
        kind = i % 4          # 0 = markup, 1 = <script ...> tag, 2 = script body, 3 = </script>
        out.append(piece if kind in (2, 3) else rewrite_markup(piece))
    doc = "".join(out)

    inject = '<meta name="referrer" content="unsafe-url"><script src="/vpn/shim.js"></script>'
    if _HEAD_OPEN.search(doc):
        doc = _HEAD_OPEN.sub(lambda m: m.group(0) + inject, doc, count=1)
    elif _HTML_OPEN.search(doc):
        doc = _HTML_OPEN.sub(lambda m: m.group(0) + "<head>" + inject + "</head>", doc, count=1)
    else:
        doc = inject + doc
    return doc


# ---------------------------------------------------------------------------
# Header handling
# ---------------------------------------------------------------------------

_FORWARD_REQ_HEADERS = {
    "accept", "accept-language", "content-type", "range", "if-none-match", "if-modified-since",
    "if-range", "user-agent", "cache-control", "pragma", "x-requested-with",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
}

_DROP_RESP_HEADERS = {
    "content-security-policy", "content-security-policy-report-only", "x-frame-options",
    "strict-transport-security", "set-cookie", "set-cookie2", "transfer-encoding", "connection",
    "keep-alive", "alt-svc", "cross-origin-opener-policy", "cross-origin-embedder-policy",
    "cross-origin-resource-policy", "permissions-policy", "report-to", "nel", "clear-site-data",
    "access-control-allow-origin", "access-control-allow-credentials", "access-control-allow-headers",
    "access-control-allow-methods", "access-control-expose-headers", "public-key-pins",
    "date", "server",
}


def _upstream_headers(request: Request, target: str) -> dict:
    headers = {k: v for k, v in request.headers.items() if k.lower() in _FORWARD_REQ_HEADERS}
    headers.setdefault(
        "user-agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    )
    headers["accept-encoding"] = "gzip, deflate, br" if _has_brotli() else "gzip, deflate"
    # Translate the proxied Referer / Origin back into the real site's values
    ref = unproxify(request.headers.get("referer", ""))
    if ref:
        headers["referer"] = ref
    if request.method not in ("GET", "HEAD"):
        t = urllib.parse.urlsplit(ref or target)
        headers["origin"] = f"{t.scheme}://{t.netloc}"
    return headers


_brotli: Optional[bool] = None


def _has_brotli() -> bool:
    global _brotli
    if _brotli is None:
        try:
            import brotli  # noqa: F401
            _brotli = True
        except ImportError:
            try:
                import brotlicffi  # noqa: F401
                _brotli = True
            except ImportError:
                _brotli = False
    return _brotli


def _response_headers(upstream: httpx.Response, token: str, target: str, passthrough: bool) -> dict:
    out = {}
    for k, v in upstream.headers.multi_items():
        lk = k.lower()
        if lk in _DROP_RESP_HEADERS:
            continue
        if not passthrough and lk in ("content-length", "content-encoding"):
            continue
        if lk == "location":
            v = proxify(token, v, target)
        elif lk == "link":
            v = re.sub(r"<([^>]+)>", lambda m: f"<{proxify(token, m.group(1), target)}>", v)
        out[k] = v
    out["Content-Security-Policy"] = SANDBOX_CSP
    out["Access-Control-Allow-Origin"] = "*"
    out["Access-Control-Expose-Headers"] = "*"
    out["Referrer-Policy"] = "unsafe-url"
    out["X-Robots-Tag"] = "noindex, nofollow"
    return out


_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([a-zA-Z0-9_-]+)", re.I)


def _detect_charset(upstream: httpx.Response, raw: bytes) -> str:
    if upstream.charset_encoding:
        return upstream.charset_encoding
    m = _META_CHARSET.search(raw[:4096])
    if m:
        try:
            enc = m.group(1).decode("ascii")
            "".encode(enc)
            return enc
        except (LookupError, UnicodeDecodeError):
            pass
    return "utf-8"


def _error_page(title: str, message: str, status: int = 502,
                action_url: Optional[str] = None, action_label: Optional[str] = None) -> Response:
    action = ""
    if action_url:
        action = (f'<a class="b" href="{html.escape(action_url, quote=True)}">'
                  f'{html.escape(action_label or "Continue")}</a>')
    body = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0b0f19;color:#94a3b8;
display:flex;align-items:center;justify-content:center;min-height:90vh;margin:0;padding:16px;text-align:center}}
h2{{color:#f1f5f9;font-size:18px;margin:0 0 8px}}p{{font-size:14px;max-width:420px;line-height:1.5;margin:0 auto}}
.i{{font-size:34px;margin-bottom:12px}}
.b{{display:inline-block;margin-top:18px;padding:10px 18px;border-radius:10px;background:#059669;color:#fff;
text-decoration:none;font-size:14px;font-weight:600}}</style></head>
<body><div><div class="i">&#128737;</div><h2>{html.escape(title)}</h2><p>{html.escape(message)}</p>{action}</div></body></html>"""
    # 200 so the page always renders inside the browser frame
    return Response(body, status_code=200 if status < 500 or action_url else status, media_type="text/html",
                    headers={"Content-Security-Policy": SANDBOX_CSP, "X-Proxy-Status": str(status)})


def _blank_error_page(target: str, status: int) -> Response:
    host = urllib.parse.urlsplit(target).hostname
    return _error_page(
        "Website refused the connection",
        f"{host} returned error {status} with no page to show. Some sites block traffic from "
        f"shared server IPs. Try again later or try a different site.",
        status,
    )


# Search engines that refuse shared/data-center IPs. Searches that hit their
# bot walls are offered on Bing, which serves results to server IPs.
FALLBACK_SEARCH = "https://www.bing.com/search?q="


def _query_from(url: str) -> Optional[str]:
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    for key in ("q", "p", "query", "text"):
        if qs.get(key):
            return qs[key][0]
    if qs.get("continue"):            # google.com/sorry/index?continue=<original search URL>
        return _query_from(qs["continue"][0])
    return None


def _search_block(target: str, upstream: httpx.Response, text: str = "") -> Optional[str]:
    """Return an engine name if this response is a search engine's bot wall."""
    host = (urllib.parse.urlsplit(target).hostname or "").lower()
    path = urllib.parse.urlsplit(target).path
    location = upstream.headers.get("location", "")
    if ".google." in f".{host}" and (path.startswith("/sorry/") or "/sorry/" in location):
        return "Google"
    if host.endswith("duckduckgo.com") and ("bots use DuckDuckGo" in text or "anomaly-modal" in text):
        return "DuckDuckGo"
    return None


def _search_block_page(token: str, engine: str, target: str) -> Response:
    query = _query_from(target)
    url = f"{PREFIX}{token}/{FALLBACK_SEARCH}{urllib.parse.quote_plus(query)}" if query else         f"{PREFIX}{token}/https://www.bing.com/"
    return _error_page(
        f"{engine} blocked this search",
        f"{engine} shows a robot check to shared server IPs like this one, and that check can't be "
        f"completed through the Secure Browser. Bing works normally here.",
        429,
        url,
        f'Search "{query}" on Bing' if query else "Open Bing",
    )


# ---------------------------------------------------------------------------
# Routes: UI + API
# ---------------------------------------------------------------------------

class SessionRequest(BaseModel):
    exit: str = "direct"


@router.get("/browser")
async def browser_page():
    return FileResponse(STATIC_DIR / "browser.html")


@router.get("/vpn/shim.js")
async def shim_js():
    return FileResponse(STATIC_DIR / "vpn-shim.js", media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=300"})


@router.get("/vpn/api/exits")
async def list_exits():
    return [{"id": e["id"], "label": e["label"]} for e in EXITS.values()]


@router.post("/vpn/api/session")
async def new_session(req: SessionRequest):
    if req.exit not in EXITS:
        raise HTTPException(status_code=400, detail="Unknown exit location.")
    token = await _create_session(req.exit)
    return {"token": token, "exit": req.exit, "prefix": f"{PREFIX}{token}/"}


@router.get("/vpn/api/session/{token}")
async def check_session(token: str):
    s = sessions.get(token)
    if not s:
        raise HTTPException(status_code=404, detail="Session expired.")
    s.last_used = time.time()
    return {"token": token, "exit": s.exit_id}


_ip_cache: dict[str, tuple[float, dict]] = {}


@router.get("/vpn/api/ip")
async def exit_ip(exit: str = "direct"):
    """Report the public IP / location websites will see for an exit (never the visitor's IP)."""
    if exit not in EXITS:
        raise HTTPException(status_code=400, detail="Unknown exit location.")
    cached = _ip_cache.get(exit)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    try:
        async with httpx.AsyncClient(proxy=EXITS[exit]["proxy"], timeout=8.0, trust_env=False) as c:
            r = await c.get("https://ipwho.is/")
            d = r.json()
        info = {
            "ip": d.get("ip"),
            "country": d.get("country"),
            "country_code": d.get("country_code"),
            "city": d.get("city"),
            "isp": (d.get("connection") or {}).get("isp"),
            "flag": (d.get("flag") or {}).get("emoji"),
        }
    except Exception as e:
        logger.warning(f"Exit IP lookup failed for {exit}: {e}")
        info = {"ip": None, "error": "Could not determine exit IP"}
    _ip_cache[exit] = (time.time(), info)
    return info


# ---------------------------------------------------------------------------
# Routes: the proxy itself
# ---------------------------------------------------------------------------

def _target_from_scope(request: Request, token: str) -> str:
    # Use the raw (still percent-encoded) path so the target URL is forwarded byte-for-byte.
    raw_path = request.scope.get("raw_path", b"").decode("latin-1") or request.url.path
    rest = raw_path[len(PREFIX) + len(token) + 1:]
    target = normalize_target(rest)
    if request.url.query:
        target += "?" + request.url.query
    return target


@router.api_route("/vpn/s/{token}/{rest:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def proxy(token: str, rest: str, request: Request):
    if request.method == "OPTIONS":
        # Answer CORS preflights locally: the sandboxed page has an opaque origin.
        return Response(status_code=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", "*"),
            "Access-Control-Max-Age": "600",
        })

    try:
        session = _get_session(token)
    except HTTPException as e:
        return _error_page("Session expired", e.detail, 410)

    target = _target_from_scope(request, token)
    try:
        await assert_public_url(target, own_host=request.url.hostname)
    except HTTPException as e:
        return _error_page("Blocked destination", e.detail, e.status_code)

    body = None
    if request.method not in ("GET", "HEAD"):
        body = await request.body()
        if len(body) > MAX_UPLOAD_BYTES:
            return _error_page("Upload too large", "Uploads through the Secure Browser are limited to 25 MB.", 413)

    upstream_req = session.client.build_request(
        request.method, target, headers=_upstream_headers(request, target), content=body
    )
    try:
        upstream = await session.client.send(upstream_req, stream=True)
    except httpx.TimeoutException:
        return _error_page("Website timed out", f"{urllib.parse.urlsplit(target).hostname} took too long to respond.", 504)
    except httpx.HTTPError as e:
        logger.info(f"Upstream error for {target}: {e!r}")
        return _error_page("Could not reach website", f"{urllib.parse.urlsplit(target).hostname} could not be reached.", 502)

    is_navigation = request.headers.get("sec-fetch-dest", "document") in ("document", "iframe", "frame")

    if is_navigation and _search_block(target, upstream):
        await upstream.aclose()
        return _search_block_page(token, _search_block(target, upstream), target)

    ctype = upstream.headers.get("content-type", "").lower()
    length = int(upstream.headers.get("content-length") or 0)
    rewritable = (
        ("text/html" in ctype or "application/xhtml" in ctype or "text/css" in ctype)
        and length <= MAX_REWRITE_BYTES
        and request.method != "HEAD"
        and upstream.status_code not in (204, 304)
    )

    if rewritable:
        try:
            raw = await upstream.aread()
        finally:
            await upstream.aclose()
        text = raw.decode(_detect_charset(upstream, raw), errors="replace")
        final_url = str(upstream.url)
        if is_navigation and "text/css" not in ctype:
            if upstream.status_code >= 400 and not text.strip():
                return _blank_error_page(target, upstream.status_code)
            engine = _search_block(final_url, upstream, text)
            if engine:
                return _search_block_page(token, engine, final_url)
        if "text/css" in ctype:
            text = rewrite_css(text, token, final_url)
            media = "text/css; charset=utf-8"
        else:
            text = rewrite_html(text, token, final_url)
            media = "text/html; charset=utf-8"
        headers = _response_headers(upstream, token, final_url, passthrough=False)
        headers.pop("content-type", None)
        headers.pop("Content-Type", None)
        return Response(text.encode("utf-8"), status_code=upstream.status_code, media_type=media, headers=headers)

    # A website error with no page to show would leave a blank screen - explain it instead.
    if is_navigation and upstream.status_code >= 400 and "html" not in ctype and length < 4096:
        raw = await upstream.aread()
        await upstream.aclose()
        if not raw.strip():
            return _blank_error_page(target, upstream.status_code)
        return Response(raw, status_code=upstream.status_code,
                        headers=_response_headers(upstream, token, str(upstream.url), passthrough=False))

    # Everything else (images, JS, video, downloads) is streamed as-is, preserving Range support.
    headers = _response_headers(upstream, token, str(upstream.url), passthrough=True)

    async def stream():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(stream(), status_code=upstream.status_code, headers=headers)


@router.websocket("/vpn/ws/{token}/{rest:path}")
async def proxy_websocket(websocket: WebSocket, token: str, rest: str):
    """Relay WebSockets through the server so they don't leak the visitor's IP."""
    session = sessions.get(token)
    if not session:
        await websocket.close(code=4401)
        return
    raw_path = websocket.scope.get("raw_path", b"").decode("latin-1") or websocket.url.path
    target = normalize_target(raw_path[len(WS_PREFIX) + len(token) + 1:])
    if websocket.url.query:
        target += "?" + websocket.url.query
    target = re.sub(r"^http", "ws", target)
    try:
        await assert_public_url(target, own_host=websocket.url.hostname)
    except HTTPException:
        await websocket.close(code=4403)
        return

    from websockets.asyncio.client import connect as ws_connect

    subprotocols = [p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    try:
        upstream = await ws_connect(
            target,
            subprotocols=subprotocols or None,
            proxy=EXITS[session.exit_id]["proxy"],
            open_timeout=10,
            max_size=8 * 1024 * 1024,
        )
    except Exception as e:
        logger.info(f"WebSocket upstream failed for {target}: {e!r}")
        await websocket.close(code=1011)
        return

    await websocket.accept(subprotocol=upstream.subprotocol)

    async def client_to_upstream():
        try:
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("text") is not None:
                    await upstream.send(msg["text"])
                elif msg.get("bytes") is not None:
                    await upstream.send(msg["bytes"])
        except (WebSocketDisconnect, Exception):
            pass

    async def upstream_to_client():
        try:
            async for data in upstream:
                if isinstance(data, str):
                    await websocket.send_text(data)
                else:
                    await websocket.send_bytes(data)
        except Exception:
            pass

    tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in tasks:
        t.cancel()
    await upstream.close()
    try:
        await websocket.close()
    except Exception:
        pass


async def redirect_escaped_request(request: Request) -> Optional[Response]:
    """
    Safety net for root-relative URLs a page built at runtime that slipped past the
    rewriter (e.g. `location.href = "/search"`). The browser sends them to *our*
    origin; the Referer tells us which proxied site they belong to, so bounce them back.
    """
    if request.url.path.startswith(("/api/", "/vpn/")):
        return None
    referer = request.headers.get("referer", "")
    m = re.search(r"/vpn/s/([^/]+)/(.+)$", referer)
    if not m or m.group(1) not in sessions:
        return None
    token, page_url = m.group(1), normalize_target(m.group(2))
    raw_path = request.scope.get("raw_path", b"").decode("latin-1") or request.url.path
    rel = raw_path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse(proxify(token, rel, page_url), status_code=307)
