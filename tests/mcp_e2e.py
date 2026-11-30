"""End-to-end test over MCP Streamable HTTP.

  local container : python tests/mcp_e2e.py http://127.0.0.1:8000/mcp
  through gateway : python tests/mcp_e2e.py --gateway https://<gateway-id>.gateway.bedrock-agentcore.<region>.amazonaws.com/mcp
                    (SigV4 via mcp-proxy-for-aws; tool names get the target prefix "webfetch___")
                    Set GATEWAY_SESSIONS=0 for a gateway configured without MCP sessions.
"""
import asyncio
import json
import os
import sys
import time

from mcp import ClientSession

GATEWAY = "--gateway" in sys.argv
EXPECT_CACHE_HIT = not GATEWAY or os.environ.get("GATEWAY_SESSIONS", "1") != "0"
_args = [a for a in sys.argv[1:] if a != "--gateway"]
if GATEWAY and not _args:
    sys.exit("usage: mcp_e2e.py --gateway <gateway MCP url>")
URL = _args[0] if _args else "http://127.0.0.1:8000/mcp"
PREFIX = os.environ.get("TOOL_PREFIX", "webfetch___") if GATEWAY else ""
REGION = os.environ.get("AWS_REGION", "us-east-1")
WECHAT = "https://mp.weixin.qq.com/s/jiCe8SHTgN0Dl1I1qONiaQ"
WX_IMG = ("https://mmbiz.qpic.cn/sz_mmbiz_png/MmejohT0ViclfWTywhM5u4PqF2EXibdW11xpueCR0tMSicibaJjnm4nnErI8afG"
          "AUZuWcr8RLiciadrn1gr2IjWnMhibT1DYp7dLkExZCMmF8bgDmA/640?wx_fmt=png")

# check: callable(text) -> bool for text results, "image" for image results, "error" for isError results
CASES = [
    ("fetch_url", {"url": WECHAT}, lambda t: "account: 这很知乎" in t and t.count("mmbiz.qpic.cn") == 4),
    ("fetch_url", {"url": WECHAT, "query": "彩礼 定义"}, lambda t: "一、概念辨析" in t and "mode: query" in t),
    ("fetch_url", {"url": "https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html"},
     lambda t: t.count("\n|") > 50 and "cookie preferences" not in t.lower()),
    ("fetch_url", {"url": "https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
                   "query": "function timeout"},
     lambda t: "| Function timeout |" in t and ("(cached)" in t) == EXPECT_CACHE_HIT),
    ("fetch_url", {"url": "https://en.wikipedia.org/wiki/List_of_tallest_buildings"},
     lambda t: "truncated: call again with start_index=" in t),
    ("fetch_url", {"url": "https://quotes.toscrape.com/js/"},
     lambda t: "retrieved_via: browser" in t and "Albert Einstein" in t),
    ("fetch_url", {"url": "https://pdfobject.com/pdf/sample.pdf"}, lambda t: "This is a simple PDF" in t),
    ("list_links", {"url": "https://en.wikipedia.org/wiki/List_of_tallest_buildings", "contains": "Shanghai"},
     lambda t: "Shanghai_Tower" in t),
    ("scrape", {"url": "https://example.com/", "selectors": ["h1", "p"]}, lambda t: "Example Domain" in t),
    ("read_image", {"url": WX_IMG}, "image"),
    ("screenshot", {"url": "https://en.wikipedia.org/wiki/List_of_tallest_buildings", "max_tiles": 2}, "image"),
    ("fetch_url", {"url": "http://169.254.169.254/latest/meta-data/"}, "error"),
    ("fetch_url", {"url": "http://localhost:8000/ping", "render": "always"}, "error"),
    ("screenshot", {"url": "http://127.0.0.1:8000/ping"}, "error"),
    ("fetch_url", {"url": "http://localhost/", "render": "always"}, "error"),
    ("screenshot", {"url": "http://169.254.169.254/latest/meta-data/"}, "error"),
    ("read_image", {"url": "http://169.254.169.254/latest/meta-data/"}, "error"),
    ("scrape", {"url": "http://10.0.0.1/", "selectors": ["a"]}, "error"),
    ("fetch_url", {"url": "file:///etc/passwd"}, "error"),
]


async def main():
    fails = 0
    if GATEWAY:
        from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client
        transport = aws_iam_streamablehttp_client(URL, aws_service="bedrock-agentcore",
                                                  aws_region=REGION, timeout=120)
    else:
        try:                                   # renamed in newer mcp releases
            from mcp.client.streamable_http import streamablehttp_client as client
        except ImportError:
            from mcp.client.streamable_http import streamable_http_client as client
        transport = client(URL, timeout=120)
    async with transport as (read, write, *_):
        async with ClientSession(read, write) as s:
            init = await s.initialize()
            print("server:", init.serverInfo.name, "protocol:", init.protocolVersion)
            names = [t.name for t in (await s.list_tools()).tools]
            print("tools:", names)
            missing = [PREFIX + t for t in ("fetch_url", "list_links", "scrape", "read_image", "screenshot") if PREFIX + t not in names]
            if missing:
                print("FAIL missing tools:", missing)
                sys.exit(1)
            for tool, args, check in CASES:
                t = time.time()
                res = await s.call_tool(PREFIX + tool, args)
                secs = round(time.time() - t, 1)
                kinds = [c.type for c in res.content]
                texts = [c.text for c in res.content if c.type == "text"]
                if check == "image":
                    imgs = [c for c in res.content if c.type == "image"]
                    ok = not res.isError and bool(imgs) and all(
                        i.mimeType in ("image/png", "image/jpeg") and len(i.data) > 1000 for i in imgs)
                    detail = f"{len(imgs)} image(s) {sum(len(i.data) for i in imgs)} b64 chars"
                elif check == "error":
                    ok = bool(res.isError)
                    detail = f"isError={res.isError}: {texts[0][:90] if texts else ''}"
                else:
                    t = texts[0] if texts else ""
                    try:
                        ok = not res.isError and bool(check(t))
                    except Exception:
                        ok = False
                    detail = f"{len(t)} chars" + (f" ERR {t[:120]}" if res.isError else "")
                fails += not ok
                print("PASS" if ok else "FAIL", f"{secs:>5}s", tool, args["url"][:60], kinds, detail)
    print("failures:", fails)
    sys.exit(1 if fails else 0)


asyncio.run(main())
