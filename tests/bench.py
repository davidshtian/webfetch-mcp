"""Latency benchmark over MCP, run from the cloud (e.g. CodeBuild in the same Region as the target).

  python tests/bench.py <name>=<mcp url> [<name>=<mcp url> ...] [--rounds 3] [--out bench.json]

Each URL is a gateway MCP URL (tool names prefixed "webfetch___") or a runtime invocation URL
(.../runtimes/<arn>/invocations?qualifier=DEFAULT, unprefixed tools). All requests are SigV4-signed
(mcp-proxy-for-aws), service bedrock-agentcore, Region taken from the URL.

Per target and round:
  cold   - new MCP session: connect (initialize + tools/list), then the first tool call
  warm   - more calls in the same session on other pages (static, browser, PDF, WeChat, screenshot)
  cached - the same page again (paging)
A "floor" row times a plain HTTPS GET of each page from this machine, for comparison.
"""
import asyncio
import json
import re
import statistics
import sys
import time
import urllib.request

from mcp import ClientSession
from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client

FIRST = ("fetch_url", {"url": "https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html"})
WARM = [
    ("fetch_url", {"url": "https://en.wikipedia.org/wiki/List_of_tallest_buildings"}),
    ("fetch_url", {"url": "https://docs.python.org/3/library/asyncio-task.html", "query": "gather return_exceptions"}),
    ("fetch_url", {"url": "https://mp.weixin.qq.com/s/jiCe8SHTgN0Dl1I1qONiaQ"}),
    ("fetch_url", {"url": "https://quotes.toscrape.com/js/"}),                      # needs the browser
    ("fetch_url", {"url": "https://pdfobject.com/pdf/sample.pdf"}),
    ("screenshot", {"url": "https://example.com/", "max_tiles": 1}),
]
CACHED = ("fetch_url", {"url": FIRST[1]["url"], "start_index": 2000})


def region_of(url):
    return re.search(r"bedrock-agentcore\.([a-z0-9-]+)\.amazonaws\.com", url).group(1)


async def timed_call(session, prefix, tool, args):
    t = time.perf_counter()
    res = await session.call_tool(prefix + tool, args)
    secs = time.perf_counter() - t
    text = next((c.text for c in res.content if c.type == "text"), "")
    via = re.search(r"retrieved_via: (\w+( \(cached\))?)", text)
    return {"tool": tool, "url": args["url"], "secs": round(secs, 2), "error": bool(res.isError),
            "via": via.group(1) if via else ("image" if any(c.type == "image" for c in res.content) else ""),
            "detail": text[:160] if res.isError else ""}


async def one_round(url, warm):
    prefix = "webfetch___" if ".gateway." in url else ""
    rows = []
    t = time.perf_counter()
    async with aws_iam_streamablehttp_client(url, aws_service="bedrock-agentcore", aws_region=region_of(url),
                                             timeout=180) as (read, write, *_):
        async with ClientSession(read, write) as s:
            await s.initialize()
            await s.list_tools()
            rows.append({"phase": "connect", "secs": round(time.perf_counter() - t, 2)})
            r = await timed_call(s, prefix, *FIRST)
            rows.append({"phase": "cold", **r})
            if warm:
                for tool, args in WARM:
                    rows.append({"phase": "warm", **(await timed_call(s, prefix, tool, args))})
                rows.append({"phase": "cached", **(await timed_call(s, prefix, *CACHED))})
    return rows


def floor():
    rows = []
    for _, args in [FIRST] + WARM:
        t = time.perf_counter()
        try:
            req = urllib.request.Request(args["url"], headers={"User-Agent": "Mozilla/5.0"})
            urllib.request.urlopen(req, timeout=30).read()
            ok = True
        except Exception:
            ok = False
        rows.append({"phase": "floor", "url": args["url"], "secs": round(time.perf_counter() - t, 2), "ok": ok})
    return rows


async def main():
    args = sys.argv[1:]
    rounds = int(args[args.index("--rounds") + 1]) if "--rounds" in args else 3
    out = args[args.index("--out") + 1] if "--out" in args else "bench.json"
    targets = [a.split("=", 1) for a in args if "=" in a and a.startswith(tuple("abcdefghijklmnopqrstuvwxyz"))]
    report = {"floor": floor()}
    for name, url in targets:
        rows = []
        for i in range(rounds):
            try:
                rows += [{"round": i, **r} for r in await one_round(url, warm=(i == 0))]
            except Exception as e:
                rows.append({"round": i, "phase": "error", "detail": f"{type(e).__name__}: {e}"[:300]})
            await asyncio.sleep(2)
        report[name] = rows
    json.dump(report, open(out, "w"), indent=1)

    print("\n== floor (plain HTTPS GET from this host)")
    for r in report["floor"]:
        print(f"  {r['secs']:>6}s  {r['url'][:70]}")
    for name, _ in targets:
        rows = report[name]
        print(f"\n== {name}")
        for phase in ("connect", "cold"):
            v = [r["secs"] for r in rows if r.get("phase") == phase]
            if v:
                print(f"  {phase:<8} median {statistics.median(v):>6.2f}s  all {v}")
        for r in rows:
            if r.get("phase") in ("warm", "cached", "error"):
                print(f"  {r['phase']:<8} {r.get('secs', ''):>6}s  {r.get('tool', '')} {r.get('url', '')[:55]} "
                      f"{r.get('via', '')} {'ERROR ' + r.get('detail', '') if r.get('error') or r['phase'] == 'error' else ''}")


asyncio.run(main())
