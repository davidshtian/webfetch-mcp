"""Offline unit tests (no network, no browser)."""
import socket

import pytest

from app import extract, netguard


def _out(html, url="https://site.example/"):
    return extract.convert({"content_type": "text/html", "body": html.encode(), "final_url": url})


def test_short_static_page_without_scripts_stays_static():
    assert not extract.needs_browser(_out("<html><body><p>short page</p></body></html>"))


def test_short_page_with_scripts_or_refresh_needs_browser():
    assert extract.needs_browser(_out("<html><body><div id=x></div><script>render()</script></body></html>"))
    assert extract.needs_browser(_out('<html><head><meta http-equiv="refresh" content="0;url=/a"></head></html>'))


def test_long_static_page_stays_static():
    assert not extract.needs_browser(_out("<html><body><main>" + "<p>word " * 300 + "</main></body></html>"))


def test_noise_removed_in_one_pass_with_nested_matches():
    html = ('<html><body class="cookie-open"><main><div id="cookie-banner"><div class="consent-x">'
            '<p>accept cookies</p></div></div>' + "<p>real content here</p>" * 30 + "</main></body></html>")
    md = extract.html_to_markdown(html, "https://site.example/")["markdown"]
    assert "accept cookies" not in md and "real content here" in md


def test_dns_cache_keeps_only_validated_answers(monkeypatch):
    netguard._dns_cache.clear()
    calls = []

    def fake_getaddrinfo(host, port, type=0):
        calls.append(host)
        ip = "93.184.215.14" if host == "public.example" else "10.0.0.5"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(netguard.socket, "getaddrinfo", fake_getaddrinfo)
    assert netguard.resolve("public.example", 443) == ["93.184.215.14"]
    assert netguard.resolve("public.example", 443) == ["93.184.215.14"]
    assert calls.count("public.example") == 1                       # second answer came from the cache
    for _ in range(2):
        with pytest.raises(netguard.FetchError):
            netguard.resolve("private.example", 443)
    assert calls.count("private.example") == 2                      # rejections are never cached
    netguard._dns_cache.clear()


def test_warmup_route_requires_platform_header():
    from starlette.testclient import TestClient

    from app import server
    client = TestClient(server.mcp.streamable_http_app())
    assert client.post("/warmup").status_code == 404
    assert client.post("/warmup", headers={"X-Amzn-Bedrock-AgentCore-Runtime-Warmup-Type": "other"}).status_code == 404
    assert client.get("/ping").json() == {"status": "Healthy"}
