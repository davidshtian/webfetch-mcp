# AWS deployment: Lambda or AgentCore Runtime?

The AWS deployment hosts the MCP server on Amazon Bedrock AgentCore Runtime. Clients can call the runtime directly
or reach it through the gateway that `deploy/` creates or attaches. Both routes run the same tools. See the
[client configurations and measured latency](../README.md#choose-a-client-connection).

## Comparison

| | AgentCore Runtime (MCP) | Lambda as a Gateway Lambda target | Lambda container + Function URL serving MCP |
|---|---|---|---|
| Returning images (`read_image` / `screenshot`) | ✅ MCP image content | ❌ the gateway requires a parseable JSON response — text only | ✅ same MCP server |
| Headless browser | ✅ one Firecracker microVM per session, 2 vCPU / 8 GB by default | needs a container-image Lambda; every invocation pays the full duration | same |
| Isolation for untrusted pages | per-session microVM | execution environments are reused | execution environments are reused |
| Response size | payloads up to 100 MB | 6 MB request + response (synchronous) | 6 MB |
| Billing | per-second, actively consumed CPU and memory; I/O wait is not billed as CPU | billed for duration, including network wait | same |
| Image size limit | 2 GB compressed (V1) / 10 GB (V2) | 10 GB | 10 GB |
| Tool definitions | synced from the MCP server by the gateway | hand-written schema on the target; strip the tool-name prefix in code | synced |
| Gateway outbound auth | IAM (SigV4, `bedrock-agentcore`) | IAM (gateway role) | IAM (SigV4, `lambda`) |
| Effort | works as-is from this repo | replace the MCP layer; image tools lost | add Lambda Web Adapter; not tested here |

## Why not Lambda

1. **Images can't pass through.** The Gateway Lambda target accepts JSON only, so the MCP image content returned
   by `read_image` and `screenshot` cannot be relayed. A text-only Lambda target works (an early prototype of this
   project was a static-only Lambda), but without browser rendering or image viewing.
2. **The workload is mostly waiting.** Most of the time goes to remote servers: 4–20 s for a WeChat article,
   5–15 s for a browser render. Lambda bills that wait; Runtime bills consumed CPU and memory.
3. **Better isolation.** The server opens untrusted pages and runs their JavaScript. Runtime gives each session
   its own microVM; Lambda reuses execution environments across invocations.
4. **Less glue code.** Runtime hosts MCP natively and the gateway syncs the tool list — no hand-written schemas
   and no tool-name prefix handling.

## When Lambda is the better fit

- Static text pages only — no browser, no images — at very low volume, minimising cost. A pure-Python Lambda target
  (static fetch + the same SSRF checks and Markdown conversion, a ~200 KB zip) is enough.
- Your operations are built entirely around Lambda. You can run this repo's MCP server on a Lambda container with
  a Function URL (IAM auth) and Lambda Web Adapter, attached to the gateway with SigV4 service name `lambda`.
  That path is not tested in this repo.

## Sources

- Gateway Lambda target limitations (JSON response): AgentCore Developer Guide, "AWS Lambda function targets"
- Runtime MCP hosting contract (Streamable HTTP, 0.0.0.0:8000/mcp), per-session microVMs and billing:
  AgentCore Developer Guide, "Deploy MCP servers in AgentCore Runtime" and "microVMs"
- SigV4 service names for runtime / Function URL targets: AgentCore Developer Guide,
  "Set up outbound authorization for your gateway"
- Image and payload limits: AgentCore quotas; Lambda quotas
