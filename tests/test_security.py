"""SSRF tests for both enforcement points (static fetch + browser guard proxy)."""
import asyncio
import http.server
import threading

import pytest

from app import netguard, tools
from app.netguard import FetchError
from app.render import Renderer

STATIC_BLOCKED = [
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1/",
    "http://localhost/",
    "http://10.0.0.1/",
    "http://[::1]/",
    "http://[::ffff:169.254.169.254]/",
    "http://2852039166/",                       # 169.254.169.254 as an integer
    "http://0x7f000001/",                       # 127.0.0.1 in hex
    "ftp://example.com/",
    "file:///etc/passwd",
    "http://user:pw@example.com/",
    "http://example.com:22/",
]


@pytest.mark.parametrize("url", STATIC_BLOCKED)
async def test_fetch_url_blocks(url):
    with pytest.raises(FetchError):
        await tools.fetch_url(url, render="auto")


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1/",
                                 "http://10.0.0.1/", "http://localhost/"])
async def test_screenshot_blocks(url):
    with pytest.raises(FetchError):
        await tools.screenshot(url)


# ------------------------------------------------------------ browser-level tests

HITS = []
PAGE = b"""<html><body><h1>evil page</h1>
<img src="http://169.254.169.254/latest/meta-data/iam.png">
<img src="http://127.0.0.1:%(port)d/secret-direct.png">
<img src="http://10.1.2.3/internal.png">
<script>fetch('http://169.254.169.254/latest/api/token',{method:'PUT'}).catch(()=>{});
try{new WebSocket('ws://127.0.0.1:%(port)d/ws')}catch(e){}</script>
<p>%(filler)s</p></body></html>"""


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        HITS.append(self.path)
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = PAGE % {b"port": PORT, b"filler": b"x " * 300}
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()


def fake_resolver(host, port):
    # only the fake public host "testsite.example" may reach the local test server
    if host == "testsite.example":
        return ["127.0.0.1"]
    return netguard.resolve(host, port)


@pytest.fixture
async def renderer(monkeypatch):
    # let the *entry URL* use the test port; the guard proxy gets the same extra port
    monkeypatch.setattr(netguard, "ALLOWED_PORTS", {80, 443, PORT})
    r = Renderer(proxy_resolver=fake_resolver, proxy_ports={80, 443, PORT})
    yield r
    await r.close()


async def test_browser_subresources_blocked(renderer):
    # screenshot mode loads every sub-resource (text mode skips images), so all of them meet the guard
    HITS.clear()
    r = await renderer.render(f"http://testsite.example:{PORT}/page", screenshot=True)
    assert "evil page" in r["html"]
    await asyncio.sleep(1)
    blocked = set(renderer.proxy.blocked)
    print("blocked:", blocked, "hits:", HITS)
    assert "169.254.169.254:80" in blocked
    assert "10.1.2.3:80" in blocked
    assert f"127.0.0.1:{PORT}" in blocked
    # the local server only ever saw the page itself, never the direct-loopback requests
    assert "/secret-direct.png" not in HITS and "/ws" not in HITS


async def test_text_mode_skips_images_but_guards_scripts(renderer):
    HITS.clear()
    before = set(renderer.proxy.blocked) if renderer.proxy else set()
    r = await renderer.render(f"http://testsite.example:{PORT}/page")
    assert "evil page" in r["html"]
    await asyncio.sleep(1)
    new = set(renderer.proxy.blocked) - before
    print("blocked:", new, "hits:", HITS)
    assert "10.1.2.3:80" not in new                     # <img> only: never requested in text mode
    assert "169.254.169.254:80" in new                  # fetch() from the page still meets the guard
    assert not any(h.endswith(".png") for h in HITS) and "/ws" not in HITS


async def test_browser_redirect_to_metadata_blocked(renderer):
    with pytest.raises(FetchError) as e:
        await renderer.render(f"http://testsite.example:{PORT}/redir")
    print("redirect error:", e.value)
    assert "169.254.169.254:80" in renderer.proxy.blocked


async def test_browser_direct_private_blocked(renderer):
    for url in ["http://169.254.169.254/", f"http://127.0.0.1:{PORT}/page", "http://localhost/"]:
        with pytest.raises(FetchError):
            await renderer.render(url)


def test_accept_language_neutral_default_and_override():
    import importlib
    import os
    os.environ.pop("ACCEPT_LANGUAGE", None)
    importlib.reload(netguard)
    assert netguard.ACCEPT_LANGUAGE == "en,*;q=0.5"
    os.environ["ACCEPT_LANGUAGE"] = "zh-CN,zh;q=0.9,en;q=0.8"
    try:
        importlib.reload(netguard)
        assert netguard.ACCEPT_LANGUAGE == "zh-CN,zh;q=0.9,en;q=0.8"
    finally:
        os.environ.pop("ACCEPT_LANGUAGE", None)
        importlib.reload(netguard)


# netguard is reloaded by an earlier test, so refer to netguard.FetchError (not the imported name)
@pytest.mark.parametrize("ip", ["64:ff9b::a9fe:a9fe", "64:ff9b::7f00:1", "64:ff9b::a00:1",
                                "64:ff9b:1::a9fe:a9fe", "::169.254.169.254", "::127.0.0.1"])
def test_ipv4_embedding_ipv6_blocked(ip):
    with pytest.raises(netguard.FetchError):
        netguard.check_ip(ip)


def test_nat64_public_allowed():
    assert netguard.check_ip("64:ff9b::808:808") == "8.8.8.8"


def test_gzip_bomb_capped():
    import zlib
    c = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    bomb = c.compress(b"\0" * (64 * 1024 * 1024)) + c.flush()     # ~64 KB on the wire
    with pytest.raises(netguard.FetchError):
        netguard._decode_body(bomb, "gzip", 1024 * 1024)
    assert netguard._decode_body(zlib.compress(b"hi"), "deflate", 10) == b"hi"
    with pytest.raises(netguard.FetchError):
        netguard._decode_body(b"not compressed", "gzip", 10)
