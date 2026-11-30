"""MCP server (stateless Streamable HTTP on 0.0.0.0:8000/mcp) for AgentCore Runtime.

0.0.0.0 is the AgentCore Runtime container contract: the microVM is reachable only through
InvokeAgentRuntime (SigV4/IAM), and for local runs the README publishes the port on 127.0.0.1 only.
"""

import time

_INIT_START = time.time()

import asyncio  # noqa: E402
import base64  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse, Response

from . import extract, images, textutil, tools
from .netguard import FetchError, log_host

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("server")

mcp = FastMCP("web-fetch", host="0.0.0.0", port=8000, stateless_http=True,
              instructions="Read public web pages from AWS (server side). fetch_url reads a page as Markdown "
                           "(pass query=... on long pages to get only the relevant sections); list_links and "
                           "scrape inspect a page's structure; read_image and screenshot return images for you "
                           "to view. This server calls no AI models.")

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


def _log(tool, url, t0=None, **kw):
    if t0 is not None:
        kw["ms"] = round((time.perf_counter() - t0) * 1000)
    log.info(json.dumps({"tool": tool, "host": log_host(url), **kw}, ensure_ascii=False))


async def _run(tool, url, coro):
    """Run a tool; failures become MCP errors (isError=true) with a safe message."""
    t0 = time.perf_counter()
    try:
        return await coro
    except FetchError as e:
        _log(tool, url, t0, error=type(e).__name__)
        raise ToolError(str(e))
    except Exception as e:
        _log(tool, url, t0, error=type(e).__name__)
        raise ToolError(f"internal error: {type(e).__name__}")


@mcp.tool(annotations=READ_ONLY)
async def fetch_url(url: str, query: str = "", render: str = "auto", max_tokens: int = 0,
                    start_index: int = 0) -> str:
    """Read a public web page (incl. WeChat mp.weixin.qq.com articles and PDFs) as Markdown.

    query: what you want from the page. When set, only the matching sections are returned,
      verbatim and in page order (keyword match, no AI - use the page's language and its terms;
      rephrase if nothing matches). Recommended for long pages.
    render: "auto" (default) fetches statically and uses a headless browser only when the page
      needs JavaScript; "always" forces the browser; "never" disables it.
    max_tokens: output budget (default 20000; 6000 with query).
    start_index: character offset for reading the next part of a long page (see the footer).
    Tables are kept as Markdown tables; images appear as ![alt](url) - use read_image to view one.
    Repeated calls for the same page (other query / start_index) are served from a cache.
    """
    t0 = time.perf_counter()
    text, info = await _run("fetch_url", url, tools.fetch_url(url, query, render, max_tokens, start_index))
    timings = {k: info["timing"][k] for k in ("fetch_ms", "convert_ms", "render_ms") if k in info["timing"]}
    _log("fetch_url", url, t0, timing=timings, **{k: info[k] for k in ("mode", "via", "cached", "total_tokens")})
    return text


@mcp.tool(annotations=READ_ONLY)
async def list_links(url: str, contains: str = "", render: str = "auto", limit: int = 200) -> str:
    """List the links on a page (deduplicated, with anchor text), split into same-site and external.
    contains: only keep links whose URL or text contains this string (case-insensitive)."""
    t0 = time.perf_counter()
    text, info = await _run("list_links", url, tools.list_links(url, render, contains, limit))
    _log("list_links", url, t0, links=info["links"])
    return text


@mcp.tool(annotations=READ_ONLY)
async def scrape(url: str, selectors: list[str], render: str = "auto", max_matches: int = 20) -> str:
    """Return only the page elements matching CSS selectors, each converted to Markdown,
    e.g. selectors=["table.wikitable", "#js_content img", ".price"]. Up to 10 selectors."""
    t0 = time.perf_counter()
    text, info = await _run("scrape", url, tools.scrape(url, selectors, render, max_matches))
    _log("scrape", url, t0, matches=sum(info["counts"].values()))
    return text


@mcp.tool(annotations=READ_ONLY)
async def read_image(url: str, max_edge: int = 1568):
    """Download a public image and return it as an image you can look at directly
    (png/jpeg/gif/webp/bmp; downscaled so the long edge <= max_edge, default 1568 px;
    animated images return the first frame). Use it for images listed by fetch_url, e.g. to read
    text, tables or charts inside them. WeChat image hotlink protection is handled automatically."""
    t0 = time.perf_counter()
    data, fmt, info = await _run("read_image", url, tools.read_image(url, max_edge))
    _log("read_image", url, t0, bytes=info["bytes"], size=info["returned_size"])
    return [Image(data=data, format=fmt), json.dumps(info, ensure_ascii=False)]


@mcp.tool(annotations=READ_ONLY)
async def screenshot(url: str, max_tiles: int = 3):
    """Render a public page in a headless browser and return screenshots of the top of the page
    as up to max_tiles (1-6, default 3) images of 1280x1280 px, top to bottom.
    Use it when layout matters or content is only visible when rendered (charts, canvas, image-heavy pages)."""
    t0 = time.perf_counter()
    tiles, info = await _run("screenshot", url, tools.screenshot(url, max_tiles))
    _log("screenshot", url, t0, bytes=info["bytes"], tiles=info["tiles"])
    return [Image(data=t, format="jpeg") for t in tiles] + [json.dumps(info, ensure_ascii=False)]


@mcp.custom_route("/ping", methods=["GET"])
async def ping(_request):
    return JSONResponse({"status": "Healthy"})


# ---------------------------------------------------------------- AgentCore Runtime V2 warmup hook
#
# AgentCore Runtime calls POST /warmup twice while it builds the session snapshot (CreateAgentRuntime /
# UpdateAgentRuntime): "memory" before the snapshot, then "disk" on a test restore that is not
# snapshotted. Session requests never carry the warmup header (the platform drops it), and over the
# MCP protocol only POST /mcp is invocable, so this route is not reachable by callers. Both calls
# always answer 200 - a failed warmup only makes sessions start slower, it must not fail a deploy.

_SAMPLE_HTML = ("<html><head><title>t</title></head><body><nav>n</nav><main><h1>Title</h1>"
                "<p>Some <a href='/x'>link</a> text <img data-src='/i.png' alt='i'></p>"
                "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>"
                + "<p>filler text for the extractor</p>" * 20 + "</main></body></html>")
_PNG_1PX = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")


def _prime_in_process():
    """Exercise the conversion code paths so lazily loaded modules and plugins are in memory."""
    md = extract.html_to_markdown(_SAMPLE_HTML, "https://example.com/")["markdown"]
    textutil.search(textutil.split_sections(md), "title text")
    textutil.cut_to_tokens(md, 50)
    images.prepare_image(_PNG_1PX, 64)
    import pypdf  # noqa: F401


async def _warmup_memory():
    await asyncio.to_thread(_prime_in_process)
    await tools.renderer.snapshot_warm()


async def _warmup_disk():
    # do once what a session does, so the files it reads are fast in new sessions
    await tools.fetch_url("https://example.com/", render="never")
    await tools.renderer.render("https://example.com/")
    await tools.screenshot("https://example.com/", max_tiles=1)
    await tools.renderer.close()
    tools._cache.clear()


@mcp.custom_route("/warmup", methods=["POST"])
async def warmup(request):
    kind = request.headers.get("X-Amzn-Bedrock-AgentCore-Runtime-Warmup-Type", "").lower()
    job = {"memory": _warmup_memory, "disk": _warmup_disk}.get(kind)
    if job is None:
        return Response(status_code=404)
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(job(), 50)
        log.info("warmup %s done in %d ms", kind, (time.perf_counter() - t0) * 1000)
    except Exception as e:
        log.warning("warmup %s incomplete after %d ms: %s", kind, (time.perf_counter() - t0) * 1000,
                    type(e).__name__)
    return JSONResponse({"status": "ok"})


def main():
    log.info("init done in %d ms", (time.time() - _INIT_START) * 1000)
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
