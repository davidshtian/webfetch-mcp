"""Live content tests against real public pages."""
import re

import pytest

from app import textutil, tools

WECHAT = "https://mp.weixin.qq.com/s/jiCe8SHTgN0Dl1I1qONiaQ"


def rows(md):
    return len(re.findall(r"^\|.*\|\s*$", md, re.M))


async def test_wechat_static():
    text, info = await tools.fetch_url(WECHAT)
    print(info, text[-400:])
    assert "title: 如何用一个问题考察一个人的文科素养？" in text
    assert "account: 这很知乎" in text and "publish_time: 2026-07-01" in text
    assert text.count("mmbiz.qpic.cn") == 4 and "images: 4" in text
    assert "在小说阅读器读本章" not in text and info["via"] == "static"


async def test_wechat_browser_same_quality():
    text, info = await tools.fetch_url(WECHAT, render="always")
    assert info["via"] == "browser" and "account: 这很知乎" in text and text.count("mmbiz.qpic.cn") >= 4
    assert "在小说阅读器读本章" not in text


async def test_aws_docs_tables_no_cookie_banner():
    text, info = await tools.fetch_url("https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html")
    assert "tables: 1" in text and rows(text) > 50 and not info["truncated"]
    assert "cookie preferences" not in text.lower()


async def test_aws_docs_browser_no_cookie_banner():
    text, info = await tools.fetch_url("https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
                                       render="always")
    assert info["via"] == "browser" and rows(text) > 50
    assert "select your cookie preferences" not in text.lower()


async def test_token_budget_and_paging():
    url = "https://en.wikipedia.org/wiki/List_of_tallest_buildings"
    a_text, a = await tools.fetch_url(url)
    assert a["truncated"] and textutil.estimate_tokens(a_text) <= 20500   # default budget + footer
    assert f"start_index={a['end']}" in a_text
    b_text, b = await tools.fetch_url(url, start_index=a["end"])
    assert b["start"] == a["end"] and b["cached"]                      # paging hits the cache
    big_text, big = await tools.fetch_url(url, max_tokens=60000)
    assert rows(big_text) > 100 and "Burj Khalifa" in big_text


async def test_chinese_budget_counts_cjk():
    text, info = await tools.fetch_url(WECHAT, max_tokens=1000)
    assert info["truncated"] and textutil.estimate_tokens(text) < 1300


async def test_query_returns_relevant_sections_only():
    text, info = await tools.fetch_url("https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
                                       query="function timeout")
    print(info)
    assert info["mode"] == "query" and info["matched"] >= 1
    assert "| Function timeout |" in text and "cookie" not in text.lower()
    assert textutil.estimate_tokens(text) < info["total_tokens"]


async def test_query_chinese():
    text, info = await tools.fetch_url(WECHAT, query="彩礼 定义")
    assert "一、概念辨析" in text and "如果把彩礼定义为礼俗象征" in text
    assert textutil.estimate_tokens(text) < info["total_tokens"] / 2


async def test_query_no_match_gives_outline():
    text, info = await tools.fetch_url("https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
                                       query="zzqx flibbertigibbet")
    assert info["matched"] == 0 and "Page outline:" in text and "- Lambda quotas" in text


async def test_js_page_auto_renders():
    text, info = await tools.fetch_url("https://quotes.toscrape.com/js/")
    assert info["via"] == "browser" and "Albert Einstein" in text


async def test_js_page_never_render_is_empty():
    text, info = await tools.fetch_url("https://quotes.toscrape.com/js/", render="never")
    assert info["via"] == "static" and "Albert Einstein" not in text


async def test_pdf():
    text, info = await tools.fetch_url("https://pdfobject.com/pdf/sample.pdf")
    assert "This is a simple PDF" in text and "## Page 1" in text


async def test_list_links():
    text, info = await tools.list_links("https://en.wikipedia.org/wiki/List_of_tallest_buildings",
                                        contains="Shanghai")
    print(text[:500])
    assert info["links"] >= 1 and "[Shanghai Tower](https://en.wikipedia.org/wiki/Shanghai_Tower)" in text


async def test_scrape_selectors():
    text, info = await tools.scrape("https://en.wikipedia.org/wiki/List_of_tallest_buildings",
                                    ["h1", "table.wikitable caption", "#no-such-thing"])
    print(info)
    assert info["counts"]["h1"] == 1 and info["counts"]["#no-such-thing"] == 0
    assert "List of tallest buildings" in text


async def test_scrape_bad_selector_reported():
    text, info = await tools.scrape("https://example.com/", ["h1", "p:::bad"])
    assert "invalid selector" in text and "Example Domain" in text


WX_IMG = ("https://mmbiz.qpic.cn/sz_mmbiz_png/MmejohT0ViclfWTywhM5u4PqF2EXibdW11xpueCR0tMSicibaJjnm4nnErI8afG"
          "AUZuWcr8RLiciadrn1gr2IjWnMhibT1DYp7dLkExZCMmF8bgDmA/640?wx_fmt=png")


async def test_read_image_wechat_real_image_not_placeholder():
    data, fmt, info = await tools.read_image(WX_IMG)
    print(fmt, info)
    # the hotlink placeholder is a 140x140 jpeg; the real banner is 900x100 png
    assert fmt == "png" and info["returned_size"] == [900, 100] and data[:4] == b"\x89PNG"


async def test_read_image_downscales_large():
    data, fmt, info = await tools.read_image(
        "https://upload.wikimedia.org/wikipedia/commons/2/28/Tallest_buildings_2022.png", max_edge=800)
    print(fmt, info)
    assert max(info["returned_size"]) <= 800 and fmt == "jpeg" and data[:3] == b"\xff\xd8\xff"


async def test_read_image_rejects_non_image():
    with pytest.raises(Exception) as e:
        await tools.read_image("https://example.com/")
    assert "not a decodable image" in str(e.value)


async def test_screenshot_tiles():
    tiles, info = await tools.screenshot("https://en.wikipedia.org/wiki/List_of_tallest_buildings", max_tiles=2)
    print(info)
    assert len(tiles) == 2 and info["truncated"] and all(t[:3] == b"\xff\xd8\xff" for t in tiles)


async def test_screenshot_short_page_single_tile():
    tiles, info = await tools.screenshot("https://example.com/", max_tiles=3)
    assert len(tiles) == 1 and not info["truncated"]
