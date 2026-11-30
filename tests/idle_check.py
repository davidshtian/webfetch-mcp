"""Ad-hoc usage check (cloud): through the real stdio proxy, as an MCP client like Claude Code runs it.

  python tests/idle_check.py <name>=<mcp url> [...] [--idle 960]

For each URL: start `mcp-proxy-for-aws`, initialize, call fetch_url, stay idle for --idle seconds (longer than the
runtime's idle timeout, so the microVM is gone), then call again. The second call must still succeed (the proxy
or the gateway has to start a new session) - and its latency is what a user sees after a coffee break.
"""
import asyncio
import os
import re
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PAGE = {"url": "https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html", "max_tokens": 1000}


async def call(s, prefix, label):
    t = time.perf_counter()
    try:
        res = await s.call_tool(prefix + "fetch_url", PAGE)
        err = bool(getattr(res, "is_error", getattr(res, "isError", False)))
        text = next((c.text for c in res.content if c.type == "text"), "")
        print(f"  {label:<14} {time.perf_counter() - t:6.2f}s  {'ERROR ' + text[:150] if err else 'ok'}", flush=True)
    except Exception as e:
        print(f"  {label:<14} {time.perf_counter() - t:6.2f}s  EXCEPTION {type(e).__name__}: {str(e)[:200]}", flush=True)


async def check(name, url, idle):
    region = re.search(r"bedrock-agentcore\.([a-z0-9-]+)\.amazonaws\.com", url).group(1)
    prefix = "webfetch___" if ".gateway." in url else ""
    params = StdioServerParameters(command="mcp-proxy-for-aws",
                                   args=[url, "--service", "bedrock-agentcore", "--region", region],
                                   env=dict(os.environ))       # pass the AWS credentials through
    print(f"== {name}", flush=True)
    t = time.perf_counter()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            await s.list_tools()
            print(f"  {'startup':<14} {time.perf_counter() - t:6.2f}s", flush=True)
            await asyncio.sleep(5)                       # the user types a question
            await call(s, prefix, "first call")
            await call(s, prefix, "second call")
            await asyncio.sleep(idle)
            await call(s, prefix, f"after {idle}s idle")
            await call(s, prefix, "next call")


async def main():
    args = sys.argv[1:]
    idle = int(args[args.index("--idle") + 1]) if "--idle" in args else 960
    targets = [a.split("=", 1) for a in args if "=" in a and a.startswith(tuple("abcdefghijklmnopqrstuvwxyz"))]
    await asyncio.gather(*(check(n, u, idle) for n, u in targets))


asyncio.run(main())
