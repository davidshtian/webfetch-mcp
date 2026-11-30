"""Before/after comparison: exact MCP wire text of fetch_url, measured with Claude's tokenizer.

usage: python tests/compare.py <app_parent_dir> <out.json> [--query]
  run once with the baseline copy and once with the current code (each in its own process,
  because both are importable as `app`).
"""
import asyncio
import json
import os
import re
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
from app import server  # noqa: E402

PAGES = [
    ("WeChat article (zh)", "https://mp.weixin.qq.com/s/jiCe8SHTgN0Dl1I1qONiaQ", "彩礼 定义", r"如果把彩礼定义为礼俗象征"),
    ("AWS Lambda quotas (en)", "https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html",
     "function timeout", r"Function timeout \| 1,800 seconds"),
    ("AWS Lambda quotas (zh)", "https://docs.aws.amazon.com/zh_cn/lambda/latest/dg/gettingstarted-limits.html",
     "函数超时", r"函数超时[^|]*\|[^|\n]*(1,?800|900)"),
    ("Wikipedia tallest buildings (en)", "https://en.wikipedia.org/wiki/List_of_tallest_buildings",
     "Shanghai Tower", r"Shanghai Tower\]\([^)]*\)\*{0,2} \| 632"),
    ("Python asyncio docs (en)", "https://docs.python.org/3/library/asyncio-task.html",
     "gather return_exceptions", r"return_exceptions"),
    ("Wikipedia Shanghai Tower (zh)", "https://zh.wikipedia.org/wiki/%E4%B8%8A%E6%B5%B7%E4%B8%AD%E5%BF%83%E5%A4%A7%E5%8E%A6",
     "高度", r"632"),
]

_bedrock = None


def claude_tokens(text):
    """Exact input-token count from a Claude model on Bedrock (Converse usage.inputTokens),
    minus the empty-message overhead. Dev-only; needs bedrock:InvokeModel. Model via TOKEN_COUNT_MODEL."""
    global _bedrock
    import boto3
    _bedrock = _bedrock or boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    def count(t):
        r = _bedrock.converse(modelId=os.environ.get("TOKEN_COUNT_MODEL", "us.anthropic.claude-haiku-5-5"),
                              messages=[{"role": "user", "content": [{"text": t}]}],
                              inferenceConfig={"maxTokens": 1})
        return r["usage"]["inputTokens"]
    return count(text) - count(".") + 1


async def call(args):
    t = time.time()
    res = await server.mcp.call_tool("fetch_url", args)
    blocks = res[0] if isinstance(res, tuple) else res
    text = "\n".join(b.text for b in blocks if getattr(b, "type", "") == "text")
    return text, round(time.time() - t, 2)


async def main():
    with_query = "--query" in sys.argv
    rows = []
    for name, url, q, answer in PAGES:
        row = {"page": name}
        text, secs = await call({"url": url})
        row.update(default_tokens=claude_tokens(text), default_secs=secs,
                   default_has_answer=bool(re.search(answer, text)))
        if with_query:
            qtext, qsecs = await call({"url": url, "query": q})
            row.update(query=q, query_tokens=claude_tokens(qtext), query_secs=qsecs,
                       query_has_answer=bool(re.search(answer, qtext)))
            # paging the same page again: should be a cache hit
            _, again = await call({"url": url, "start_index": 1000})
            row["second_call_secs"] = again
        print(json.dumps(row, ensure_ascii=False), flush=True)
        rows.append(row)
    json.dump(rows, open(sys.argv[2], "w"), ensure_ascii=False, indent=1)
    from app import tools
    await tools.renderer.close()

if __name__ == "__main__":
    asyncio.run(main())
