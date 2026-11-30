"""Tool implementations (transport-independent, so they can be tested directly)."""

import asyncio
import copy
import logging
import os
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from . import extract, images, textutil
from .netguard import FetchError, fetch, log_host, resolve, validate_url
from .render import Renderer

log = logging.getLogger("tools")

DEFAULT_MAX_TOKENS = 20000      # stays under Claude Code's default 25k-token MCP output limit
QUERY_MAX_TOKENS = 6000
HARD_MAX_TOKENS = 60000
CACHE_TTL = 900                 # seconds; keyed on (url, render), NOT on query / paging
CACHE_ENTRIES = 32
REFERER_RULES = {"qpic.cn": "https://mp.weixin.qq.com/", "qlogo.cn": "https://mp.weixin.qq.com/"}
# launch the session's browser in the background on its first page request, in parallel with the
# static fetch (costs one idle Chromium per session; set PREWARM_BROWSER=0 to launch only on demand)
PREWARM_BROWSER = os.environ.get("PREWARM_BROWSER", "1") != "0"

renderer = Renderer()
_cache = OrderedDict()


async def _normalize(url):
    url = (url or "").strip()
    if not url:
        raise FetchError("missing 'url'")
    if "://" not in url:
        url = "https://" + url
    p, port = validate_url(url)
    # fail fast with a clear message before any fetch / browser start
    await asyncio.to_thread(resolve, p.hostname, port)
    return url


# ---------------------------------------------------------------- page retrieval + cache

async def _retrieve(url, render):
    """Static first; escalate to the browser when the page needs JavaScript."""
    out, html, static_err, via, note, status, final = None, None, None, "static", None, None, url
    timing = {}
    t0 = time.perf_counter()
    try:
        fetched = await asyncio.to_thread(fetch, url)
        timing["fetch_ms"] = round((time.perf_counter() - t0) * 1000)
        if fetched["status"] >= 400:
            raise FetchError(f"HTTP {fetched['status']}")
        t1 = time.perf_counter()
        out = await asyncio.to_thread(extract.convert, fetched)      # CPU-bound: keep the event loop free
        timing["convert_ms"] = round((time.perf_counter() - t1) * 1000)
        status, final = fetched["status"], fetched["final_url"]
        if out["kind"] == "html":
            body = fetched["body"]
            html = body.decode(extract._charset(fetched["content_type"].lower(), body), errors="replace")
    except FetchError as e:
        static_err = str(e)
        if render == "never" or "blocked" in static_err or "not allowed" in static_err:
            raise
        out = None
    if out is None or render == "always" or (render == "auto" and extract.needs_browser(out)):
        try:
            t1 = time.perf_counter()
            r = await renderer.render(url)
            timing["render_ms"] = round((time.perf_counter() - t1) * 1000)
            rout = await asyncio.to_thread(extract.html_to_markdown, r["html"], r["final_url"])
            if out is None or render == "always" or len(rout["markdown"]) > len(out["markdown"]) * 1.1:
                out, html, via, status, final = rout, r["html"], "browser", r["status"], r["final_url"]
        except FetchError as e:
            if out is None:
                raise FetchError(f"{e}" + (f" (static fetch: {static_err})" if static_err else ""))
            note = f"browser render failed ({e}); returned the static fetch instead"
            log.warning("browser fallback host=%s error=%s", log_host(url), type(e).__name__)
    for k in ("_raw_html_len", "_js_hint", "_dynamic"):
        out.pop(k, None)
    if static_err:
        timing["static_error"] = static_err[:120]
    return {"url": url, "final_url": final, "http_status": status, "via": via, "note": note,
            "html": html, "out": out, "sections": None, "fetched_at": time.time(), "timing": timing}


async def get_page(url, render="auto"):
    if render not in ("auto", "always", "never"):
        raise FetchError("render must be auto, always or never")
    key = (url, render)
    hit = _cache.get(key)
    if hit and time.time() - hit["fetched_at"] < CACHE_TTL:
        _cache.move_to_end(key)
        return hit, True
    if PREWARM_BROWSER and render != "never":
        renderer.prewarm()
    page = await _retrieve(url, render)
    _cache[key] = page
    while len(_cache) > CACHE_ENTRIES:
        _cache.popitem(last=False)
    return page, False


# ---------------------------------------------------------------- fetch_url

def _footer(page, cached, extra):
    out = page["out"]
    lines = []
    if out.get("title"):
        lines.append(f"title: {out['title']}")
    meta = {k: v for k, v in (out.get("meta") or {}).items() if v}
    if meta:
        lines.append(" | ".join(f"{k}: {v}" for k, v in meta.items()))
    lines.append(f"url: {page['final_url']}")
    lines.append(f"retrieved_via: {page['via']}" + (" (cached)" if cached else ""))
    lines += extra
    n_img = len(out.get("images") or [])
    if n_img:
        lines.append(f"images: {n_img} (inline as ![alt](url); call read_image(url) to view one)")
    if out.get("note"):
        lines.append(f"note: {out['note']}")
    if page.get("note"):
        lines.append(f"warning: {page['note']}")
    return "\n\n---\n" + "\n".join(lines)


async def fetch_url(url, query="", render="auto", max_tokens=0, start_index=0):
    """Return (text, info). Text is Markdown with a short metadata footer."""
    url = await _normalize(url)
    page, cached = await get_page(url, render)
    md = page["out"]["markdown"]
    total_tokens = textutil.estimate_tokens(md)
    query = (query or "").strip()

    if query:
        budget = max(500, min(int(max_tokens or QUERY_MAX_TOKENS), HARD_MAX_TOKENS))
        if page["sections"] is None:
            page["sections"] = textutil.split_sections(md)
        sections = page["sections"]
        ranked = textutil.search(sections, query)
        chosen, used = [], 0
        if ranked:
            floor = ranked[0][0] * 0.25
            for score, s in ranked[:12]:
                if score < floor:
                    break
                cost = textutil.estimate_tokens(s["text"]) + 20
                if chosen and used + cost > budget:
                    continue
                chosen.append(s)
                used += cost
                if len(chosen) >= 8:
                    break
        if chosen:
            chosen.sort(key=lambda s: s["index"])            # page order reads better
            parts = [f"Query: {query}\nShowing {len(chosen)} of {len(sections)} sections that match "
                     f"(verbatim, in page order; whole page is ~{total_tokens} tokens)."]
            for s in chosen:
                text = textutil.cut_to_tokens(s["text"], budget) if len(chosen) == 1 else s["text"]
                parts.append(f"[§{s['index']}] {s['heading'] or '(top of page)'}\n\n{text}")
            body = "\n\n".join(parts)
        else:
            outline = [s["heading"] for s in sections if s["heading"]]
            outline = list(dict.fromkeys(outline))[:60]
            body = (f"Query: {query}\nNo section of this page matches the query terms. "
                    f"Try other wording, or read the page without query.\n\nPage outline:\n"
                    + "\n".join(f"- {h}" for h in outline))
        extra = [f"mode: query (keyword match, no model); sections matched: {len(chosen)}"]
        info = {"mode": "query", "matched": len(chosen), "sections": len(sections),
                "total_tokens": total_tokens, "via": page["via"], "cached": cached,
                "timing": {} if cached else page["timing"]}
        return body + _footer(page, cached, extra), info

    budget = max(1000, min(int(max_tokens or DEFAULT_MAX_TOKENS), HARD_MAX_TOKENS))
    start = max(int(start_index or 0), 0)
    piece = textutil.cut_to_tokens(md[start:], budget)
    end = start + len(piece)
    extra = [f"size: ~{textutil.estimate_tokens(piece)} of ~{total_tokens} tokens "
             f"(chars {start}-{end} of {len(md)})"]
    if page["out"].get("tables"):
        extra.append(f"tables: {page['out']['tables']}")
    if end < len(md):
        extra.append(f"truncated: call again with start_index={end}, "
                     f"or pass query=... to get only the relevant sections")
    info = {"mode": "page", "start": start, "end": end, "total_chars": len(md),
            "total_tokens": total_tokens, "truncated": end < len(md), "via": page["via"], "cached": cached,
            "timing": {} if cached else page["timing"]}
    return piece + _footer(page, cached, extra), info


# ---------------------------------------------------------------- links / scrape

def _need_html(page):
    if not page["html"]:
        raise FetchError(f"this URL returned {page['out']['kind']}, not an HTML page")
    return page["html"]


async def list_links(url, render="auto", contains="", limit=200):
    url = await _normalize(url)
    page, cached = await get_page(url, render)
    soup = await asyncio.to_thread(BeautifulSoup, _need_html(page), extract.PARSER)
    base_host = urlsplit(page["final_url"]).hostname or ""
    extract._absolutize_links(soup, page["final_url"])
    seen, internal, external = set(), [], []
    needle = (contains or "").lower()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        text = " ".join(a.get_text(" ", strip=True).split())[:120] or "(no text)"
        if needle and needle not in href.lower() and needle not in text.lower():
            continue
        seen.add(href)
        host = urlsplit(href).hostname or ""
        same = host == base_host or host.endswith("." + base_host) or base_host.endswith("." + host)
        (internal if same else external).append(f"- [{text}]({href})")
    limit = max(10, min(int(limit or 200), 1000))
    total = len(internal) + len(external)
    shown_int, shown_ext = internal[:limit], external[:max(0, limit - len(internal[:limit]))]
    body = (f"## Same-site links ({len(internal)})\n" + "\n".join(shown_int) +
            f"\n\n## External links ({len(external)})\n" + "\n".join(shown_ext))
    extra = [f"links: {total}" + (f" matching '{contains}'" if contains else "") +
             (f"; showing {len(shown_int) + len(shown_ext)} (raise limit for more)"
              if total > len(shown_int) + len(shown_ext) else "")]
    return body + _footer(page, cached, extra), {"links": total}


async def scrape(url, selectors, render="auto", max_matches=20, max_tokens=0):
    url = await _normalize(url)
    if isinstance(selectors, str):
        selectors = [selectors]
    selectors = [s for s in (selectors or []) if isinstance(s, str) and s.strip()][:10]
    if not selectors:
        raise FetchError("selectors must be a non-empty list of CSS selectors")
    page, cached = await get_page(url, render)
    soup = await asyncio.to_thread(BeautifulSoup, _need_html(page), extract.PARSER)
    max_matches = max(1, min(int(max_matches or 20), 100))
    parts, counts = [], {}
    for sel in selectors:
        try:
            nodes = soup.select(sel)
        except Exception as e:
            parts.append(f"## `{sel}`\n\ninvalid selector: {e}")
            continue
        counts[sel] = len(nodes)
        items = []
        for n in nodes[:max_matches]:
            n = copy.copy(n)
            extract._fix_images(n, page["final_url"])
            extract._absolutize_links(n, page["final_url"])
            items.append(extract._to_markdown(n))
        more = f" (showing {max_matches})" if len(nodes) > max_matches else ""
        parts.append(f"## `{sel}` — {len(nodes)} match(es){more}\n\n" + "\n\n---\n\n".join(items))
    budget = max(1000, min(int(max_tokens or DEFAULT_MAX_TOKENS), HARD_MAX_TOKENS))
    body = textutil.cut_to_tokens("\n\n".join(parts), budget)
    return body + _footer(page, cached, [f"selectors: {counts}"]), {"counts": counts}


# ---------------------------------------------------------------- images

async def read_image(url, max_edge=images.MAX_EDGE):
    """Download an image and return it (downscaled) for the calling model to look at."""
    url = await _normalize(url)
    host = urlsplit(url).hostname or ""
    referer = next((r for suffix, r in REFERER_RULES.items() if host.endswith(suffix)), None)
    fetched = await asyncio.to_thread(fetch, url, referer)
    if fetched["status"] >= 400:
        raise FetchError(f"HTTP {fetched['status']} from {fetched['final_url']}")
    max_edge = max(256, min(int(max_edge or images.MAX_EDGE), 2048))
    data, fmt, info = await asyncio.to_thread(images.prepare_image, fetched["body"], max_edge)
    info.update({"url": url, "final_url": fetched["final_url"]})
    return data, fmt, info


async def screenshot(url, max_tiles=3):
    """Render a page and return its top part as up to max_tiles 1280x1280 JPEG tiles."""
    url = await _normalize(url)
    max_tiles = max(1, min(int(max_tiles or 3), 6))
    r = await renderer.render(url, screenshot=True, max_tiles=max_tiles)
    if not r.get("screenshot"):
        raise FetchError("browser returned no screenshot")
    tiles, info = await asyncio.to_thread(images.screenshot_tiles, r["screenshot"], 1280, 1280, max_tiles)
    info.update({"url": url, "final_url": r["final_url"]})
    return tiles, info
