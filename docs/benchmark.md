# Benchmark

The same pages fetched with `fetch_url` before the optimisation (JSON-wrapped result, character-based cut-off at
40,000 characters) and after (plain text, token budgets, `query` retrieval, cache).

- What is counted: the MCP text the client actually receives. Tokens are measured with Claude's tokenizer —
  `tests/compare.py` calls Bedrock Converse and reads `usage.inputTokens`
- "Hit the answer": the output contains a known correct answer string (regexes in `tests/compare.py`)
- Run: 2026-11, egress from AWS us-east-1

| Page | Before · full page | After · full page | After · with query | Query hit the answer | Repeat access |
|---|---|---|---|---|---|
| WeChat article (zh) | 6,601 | 5,462 | **1,011** (`彩礼 定义`) | ✅ | 3.09s → 0.0s |
| AWS Lambda quotas (en) | 10,006 | 9,373 | **1,924** (`function timeout`) | ✅ | 0.19s → 0.0s |
| AWS Lambda quotas (zh) | 8,149 | 7,712 | **640** (`函数超时`) | ✅ | 0.07s → 0.0s |
| Wikipedia tallest buildings (en) | 29,624 ⚠️ over 25k | 16,189 | **3,419** (`Shanghai Tower`) | ✅ | 0.79s → 0.04s |
| Python asyncio docs (en) | 16,446 | 16,080 | **2,037** (`gather return_exceptions`) | ✅ | 0.3s → 0.03s |
| Wikipedia Shanghai Tower (zh) | 40,035 ⚠️ over 25k | 16,712 | **3,336** (`高度`) | ✅ | 0.31s → 0.03s |

Takeaways:

- **With `query`**, output is 75%–92% smaller than the full page (≈87% on average), and every page returned the
  correct answer. On the Python asyncio page the answer is not in the first page of full-page output at all — only
  `query` finds it
- **Full page**: before, 2 of 6 pages exceeded the common 25k-token client limit; after, the largest is ~16.7k
  tokens, and the footer gives the `start_index` to continue reading
- **Cache**: repeat access to a page (paging or another query) takes under 0.04 s instead of re-fetching
- Dropping the JSON wrapper alone saves 5%–17% (no escaped newlines or indentation, no image URLs listed twice)

Reproduce:
```bash
python tests/compare.py <dir containing the old app/> before.json
python tests/compare.py .                             after.json --query
```

## Latency (AgentCore Runtime V1 per-call sessions → V2 snapshot + sessions)

Run 2026-11-23, client in the same Region as the endpoint (CodeBuild, us-east-1), `tests/bench.py`; seconds per
tool call as the client sees it. "old" is the previous deployment (V1 runtime, gateway without sessions: every
tool call started a new microVM); "gateway" and "direct" are this version through the gateway (MCP sessions on)
and straight to the runtime. The `old` column predates the shared rendering and extraction optimizations now in
`main`. To compare client routes on the same code and runtime platform, compare `gateway` with `direct`.

| Call | old | gateway | direct |
|---|---|---|---|
| Connect (initialize + tools/list) | 0.24 | 0.23 | 1.88 (the session starts here) |
| First call of a new client (AWS docs page, static) | 19.05 | 4.17 | 0.31 |
| Wikipedia list page (static) | 21.37 | 2.44 | 1.35 |
| Python docs + `query` | 18.29 | 0.95 | 0.62 |
| WeChat article | 66.62 (browser) | 3.75 | 3.21 |
| JS-rendered page (browser) | 26.72 | 4.05 | 3.04 |
| PDF | 20.10 | 0.63 | 0.20 |
| Screenshot (1 tile) | 26.52 | 3.29 | 2.87 |
| Same page again (cache) | 17.94 (no cache hit) | 0.45 | 0.14 |

For comparison, a plain HTTPS GET of the same pages from the client took 0.02–0.5 s (WeChat 2 s from us-east-1).

Ad-hoc use through the real stdio proxy (`tests/idle_check.py`, mcp-proxy-for-aws 2.0.0): first call 5 s after
start 0.45 s direct / 4.1 s gateway; after 16 minutes idle (the microVM is gone) the next call succeeded in
2.1 s direct / 2.5 s gateway, then 0.17 s / 0.69 s again.

Cost per tool call (CloudWatch usage, same day): old ≈ 1.65 GB·h memory per session with about one call per
session (≈ $0.017 per call); V2 ≈ 0.59 GB·h per session with about 8 calls (≈ $0.0015 per call).
