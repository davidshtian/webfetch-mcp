"""Headless-browser rendering with Crawl4AI, forced through the GuardProxy.

AgentCore Runtime V2 starts every session from a snapshot (see server.py /warmup):

* the heavy imports below happen once, before the snapshot;
* ``snapshot_warm`` starts a browser that sessions never use, only so that Chromium's files are
  in memory in the snapshot and a session's own browser launches in a fraction of a second;
* every session launches its OWN browser (``_ensure``), because a browser that was running when
  the snapshot was taken would start every session with the same random state (TLS keys);
* ``prewarm`` launches that browser in the background on a session's first page request, in
  parallel with the static fetch, so a page that needs JavaScript does not wait for the launch.
"""

import asyncio
import logging
import math
import os
import re

from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
from crawl4ai.async_logger import AsyncLogger, LogLevel

from .netguard import ACCEPT_LANGUAGE, UA, FetchError, GuardProxy, log_host, validate_url

log = logging.getLogger("render")

BROWSER_CONCURRENCY = 3
PAGE_TIMEOUT_MS = 30000
VIEWPORT_W, VIEWPORT_H = 1280, 900
AVOID_ADS = True                       # skip requests to common ad / tracker domains
# Text renders don't need images, media or fonts: lazy-loaded image URLs are still in the DOM
# (data-src etc.), so skipping the downloads loses nothing and saves time and bandwidth.
# Screenshots load everything.
_HEAVY = re.compile(r"\.(png|jpe?g|gif|webp|avif|bmp|ico|svg|woff2?|ttf|otf|eot|mp4|webm|m4v|mov|mp3|m4a|ogg|wav)"
                    r"(\?.*)?$", re.I)
_SAFE_ARGS = [
    "--proxy-bypass-list=<-loopback>",      # even localhost must go through the guard
    "--disable-quic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-background-networking",
    "--disable-dev-shm-usage",
    "--disable-gpu",                         # no GPU in the microVM
    # BROWSER_EXTRA_ARGS: only for local QEMU arm64 tests, e.g.
    # "--single-process --no-zygote --in-process-gpu". Not set in production.
] + os.environ.get("BROWSER_EXTRA_ARGS", "").split()


async def _abort(route):
    try:
        await route.abort()
    except Exception:
        pass


async def _before_goto(page, context=None, url=None, config=None, **_):
    if config is not None and not config.screenshot and not getattr(page, "_wf_light", False):
        await page.route(_HEAVY, _abort)
        page._wf_light = True
    return page


class Renderer:
    def __init__(self, proxy_resolver=None, proxy_ports=None):
        self._proxy_resolver = proxy_resolver      # tests only
        self._proxy_ports = proxy_ports            # tests only
        self._crawler = None
        self.proxy = None
        self._lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(BROWSER_CONCURRENCY)
        self._prewarm_task = None
        self._snapshot_pw = None
        self._snapshot_browser = None

    # ------------------------------------------------------------ V2 snapshot support

    async def snapshot_warm(self):
        """Start a browser that sessions don't use, so Chromium's files are in the snapshot's memory.

        It never loads a page and its only proxy is a closed local port, so it cannot reach anything.
        """
        from playwright.async_api import async_playwright
        self._snapshot_pw = await async_playwright().start()
        self._snapshot_browser = await self._snapshot_pw.chromium.launch(
            headless=True, args=_SAFE_ARGS + ["--proxy-server=http://127.0.0.1:9"])

    async def _release_snapshot_browser(self):
        browser, pw = self._snapshot_browser, self._snapshot_pw
        self._snapshot_browser = self._snapshot_pw = None
        for closer in (browser and browser.close, pw and pw.stop):
            if closer:
                try:
                    await closer()
                except Exception:
                    pass

    def prewarm(self):
        """Launch this session's browser in the background (idempotent, never raises)."""
        if self._crawler or self._prewarm_task:
            return
        self._prewarm_task = asyncio.create_task(self._ensure())
        self._prewarm_task.add_done_callback(lambda t: t.cancelled() or t.exception())

    # ------------------------------------------------------------ browser lifecycle

    async def _ensure(self):
        async with self._lock:
            if self._crawler:
                return
            self.proxy = await GuardProxy(self._proxy_resolver, self._proxy_ports).start()
            cfg = BrowserConfig(
                headless=True,
                proxy_config={"server": self.proxy.url},
                viewport_width=VIEWPORT_W, viewport_height=VIEWPORT_H,
                user_agent=UA,                    # default UA says "HeadlessChrome" -> captcha pages
                enable_stealth=True,
                avoid_ads=AVOID_ADS,
                headers={"Accept-Language": ACCEPT_LANGUAGE},
                accept_downloads=False,
                verbose=False,
                extra_args=_SAFE_ARGS,
            )
            # Crawl4AI's default logger persists URLs even with verbose=False.
            crawler = AsyncWebCrawler(config=cfg, logger=AsyncLogger(verbose=False, log_level=LogLevel.FATAL))
            crawler.crawler_strategy.set_hook("before_goto", _before_goto)
            await crawler.start()
            self._crawler = crawler
            log.info("browser started, guard proxy on %s", self.proxy.url)
        # this session's browser is up; the snapshot's browser was only there to keep files in memory
        await self._release_snapshot_browser()

    async def close(self):
        if self._prewarm_task and not self._prewarm_task.done():
            self._prewarm_task.cancel()
        self._prewarm_task = None
        if self._crawler:
            await self._crawler.close()
            self._crawler = None
        if self.proxy:
            await self.proxy.close()
            self.proxy = None
        await self._release_snapshot_browser()

    # ------------------------------------------------------------ rendering

    async def render(self, url, screenshot=False, wait_for=None, max_tiles=3):
        validate_url(url)
        await self._ensure()
        if screenshot:
            # scroll only as far as the tiles reach, so lazy images in them are loaded
            extra = dict(scan_full_page=True, scroll_delay=0.15,
                         max_scroll_steps=math.ceil(max_tiles * 1280 / VIEWPORT_H),
                         delay_before_return_html=1.0)
        else:
            # prefetch: skip Crawl4AI's own HTML cleaning and Markdown generation - we only use r.html
            # and convert it ourselves. A short scroll triggers lazy content near the top.
            extra = dict(prefetch=True, scan_full_page=True, scroll_delay=0.1, max_scroll_steps=6,
                         delay_before_return_html=0.6)
        run = CrawlerRunConfig(
            cache_mode=CacheMode.BYPASS,
            # "networkidle" never settles on pages with long-polling (e.g. WeChat) and then
            # times out the whole render; wait for load + a short settle delay instead
            wait_until="load",
            page_timeout=PAGE_TIMEOUT_MS,
            wait_for=wait_for,
            remove_consent_popups=True,
            remove_overlay_elements=True,
            screenshot=screenshot,
            check_robots_txt=False,
            verbose=False,
            **extra,
        )
        async with self._sem:
            before = self.proxy.blocked_count
            r = await self._crawler.arun(url, config=run)
        if not r.success:
            msg = (r.error_message or "render failed")
            log.warning("render failed host=%s error=BrowserNavigationError", log_host(url))
            if self.proxy.blocked_count > before or \
                    "ERR_TUNNEL_CONNECTION_FAILED" in msg or "ERR_PROXY_CONNECTION_FAILED" in msg:
                raise FetchError("blocked by network guard (page or redirect targets a non-public address)")
            m = re.search(r"net::ERR_[A-Z_]+", msg)
            raise FetchError(f"browser navigation failed: {m.group(0)}" if m else "browser render failed")
        return {"status": r.status_code or 200, "final_url": r.redirected_url or r.url or url,
                "html": r.html or "", "screenshot": r.screenshot}
