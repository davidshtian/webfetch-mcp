"""Tool responses retain their details, while logs contain only safe fields."""
import logging
from functools import partial
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app import render, server, tools


HOST = "docs.example"
MARKER = "privacy-test-marker"
URL = f"https://{HOST}/private/{MARKER}?signature={MARKER}"


async def test_image_failure_keeps_caller_detail_out_of_logs(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(tools, "_normalize", AsyncMock(return_value=URL))
    monkeypatch.setattr(tools, "fetch", lambda *args: {"final_url": URL, "status": 403})
    with pytest.raises(ToolError, match="HTTP 403") as error:
        await server.read_image(URL)
    assert URL in str(error.value)
    assert HOST in caplog.text and "FetchError" in caplog.text
    assert MARKER not in caplog.text


async def test_unexpected_error_does_not_log_exception_text(caplog):
    caplog.set_level(logging.INFO)
    with pytest.raises(ToolError, match="internal error: ValueError"):
        await server._run("scrape", URL, AsyncMock(side_effect=ValueError(URL))())
    assert HOST in caplog.text and "ValueError" in caplog.text and MARKER not in caplog.text


async def test_success_logs_keep_metrics_and_omit_request_data(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    info = dict(mode="page", via="browser", cached=False, total_tokens=120,
                timing={"render_ms": 15, "static_error": URL})
    monkeypatch.setattr(tools, "fetch_url", AsyncMock(return_value=(URL, info)))
    monkeypatch.setattr(tools, "scrape", AsyncMock(return_value=(MARKER, {"counts": {MARKER: 3}})))
    assert await server.fetch_url(URL) == URL
    assert await server.scrape(URL, [MARKER]) == MARKER
    assert '"render_ms": 15' in caplog.text and '"matches": 3' in caplog.text
    assert MARKER not in caplog.text


async def test_crawler_keeps_request_urls_out_of_files_and_console(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(render, "AsyncWebCrawler", partial(render.AsyncWebCrawler, base_directory=str(tmp_path)))
    renderer = render.Renderer()
    try:
        await renderer._ensure()
        logger = renderer._crawler.logger
        logger.error_status(URL, MARKER)
        logger.url_status(URL, True, 0.1)
        out = capsys.readouterr()
        assert MARKER not in out.err + out.out
        assert not (tmp_path / ".crawl4ai" / "crawler.log").exists()
    finally:
        await renderer.close()
