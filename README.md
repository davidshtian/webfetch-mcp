# webfetch-mcp

A read-only web fetching MCP server for AI agents. It turns web pages, PDFs and WeChat Official Account
articles into clean, token-efficient Markdown, lists a page's links, extracts elements by CSS selector,
and returns images and screenshots for the calling model to look at. The server itself calls no AI models.

It works with MCP clients such as Claude Code, Codex, Cursor and Kiro over Streamable HTTP. Run it locally or on
Amazon Bedrock AgentCore Runtime. On AWS, the client can call the runtime directly for lower latency or go
through AgentCore Gateway to share an endpoint with other tools. Both paths use IAM (SigV4) and fetch pages
from the same runtime.

```mermaid
flowchart TB
    subgraph Client["Client machine"]
        C["MCP client"] -->|stdio| P["mcp-proxy-for-aws"]
    end
    subgraph AWS["AWS"]
        G["AgentCore Gateway"]
        R["AgentCore Runtime<br/>webfetch-mcp container"]
        G -->|Gateway role · SigV4| R
    end
    P -->|Direct · SigV4| R
    P -->|Via Gateway · SigV4| G
    R -->|HTTP / HTTPS| W["Public websites"]
```

The arrows show a request. Tool results return along the same path. Inside the container, the static fetcher
connects to validated public IPs. JavaScript rendering and screenshots use Chromium through an in-container
guard proxy. The browser and page cache live in the runtime.

## Tools

| Tool | What it does |
|---|---|
| `fetch_url(url, query="", render="auto", max_tokens, start_index)` | Page / PDF → Markdown (plain text, metadata in a short footer). With `query`, returns **only the matching sections** — BM25 keyword retrieval (CJK character bigrams), verbatim and in page order; returns the page outline when nothing matches. Token budget: 20k by default, 6k with `query`. A 15-minute in-process cache serves follow-up queries and paging in the same runtime session |
| `list_links(url, contains="")` | Deduplicated links with anchor text, split into same-site and external, optionally filtered |
| `scrape(url, selectors)` | Only the elements matching CSS selectors, each converted to Markdown (up to 10 selectors) |
| `read_image(url, max_edge=1568)` | Returns the image as MCP image content for the caller to view; resized/converted, first frame of animations; WeChat hotlink protection handled |
| `screenshot(url, max_tiles=3)` | Renders the page and returns the top of it as 1280×1280 JPEG tiles |

All tools carry `readOnlyHint`; failures return the standard MCP `isError=true` with a message the model can act on.

## Highlights

- **Static first, browser when needed** — a plain HTTP fetch is tried first; a headless browser is used only when
  the result is thin or asks for JavaScript; if the browser fails, the static result is returned with a note
- **Token-efficient** — plain Markdown instead of JSON; token estimates calibrated against a real tokenizer
  (CJK, link- and table-heavy pages included); `query` cuts long pages to 1/5–1/10
- **Extraction** — cookie/consent banners, navigation and footers removed; tables kept as Markdown tables;
  lazy-loaded images resolved; WeChat articles get title / account / publish time
- **SSRF protection** — every redirect hop re-validated; TCP pinned to the validated public IP; **all** browser
  traffic (sub-resources, XHR, WebSocket, redirects) forced through an in-container guard proxy, loopback
  included; QUIC disabled, WebRTC proxy-only. See [docs/design.md](docs/design.md)
- **Fast sessions** — in the default V2 deployment, every session starts from a snapshot taken after a
  warmup hook (imports done, Chromium's files in memory) instead of booting the container; the gateway keeps a
  client's calls on the same session, so the browser and page cache are reused. See [docs/design.md](docs/design.md)
- **Runtime permissions** — the runtime role can pull its image, write logs and publish metrics. The server calls no AI models.

Measured results (6 pages, Chinese and English, counted with a real tokenizer): [docs/benchmark.md](docs/benchmark.md).
Why AgentCore Runtime rather than Lambda: [docs/deployment-options.md](docs/deployment-options.md).

## Run locally

```bash
docker build -t webfetch-mcp .
docker run --rm -p 127.0.0.1:8000:8000 --shm-size=1g webfetch-mcp      # MCP endpoint: http://127.0.0.1:8000/mcp
```

Point a local MCP client at `http://127.0.0.1:8000/mcp` (Streamable HTTP). Local mode has **no authentication** —
keep it on loopback or a trusted network.

## Security and privacy

- **Signed links and private content.** The fetcher sends the supplied URL to the destination site. Tool
  responses can include the original URL, redirect URL, page text or images. The calling MCP client and its
  model may retain these results. Use public URLs when sharing a client or conversation.
- **Logs and caching.** The service records tool names, destination hosts and operational metrics. Its tool error
  logs omit URL paths, query strings and raw exception messages. Crawl4AI's request log is disabled. A page
  and its full URL can still be cached in process memory for up to 15 minutes of reuse. Run separate local
  containers for users who need isolation. Client logs, gateway tracing and logs from earlier versions have
  their own retention settings.
- **Browser rendering.** The static HTTPS fetch verifies certificates. For a text fetch that must reject
  certificate errors, use `fetch_url(..., render="never")`. The browser path uses Crawl4AI's compatibility
  defaults, which allow certificate errors and normally launch Chromium without its internal sandbox. Browser
  rendering executes site JavaScript, including requests to other public sites. Use an isolated container or
  AgentCore microVM without host mounts or unrelated credentials. Treat fetched content as untrusted input to
  your model.

## Deploy to AWS

### Choose the AgentCore Runtime platform

**V1 and V2 are versions of the Amazon Bedrock AgentCore Runtime microVM platform.** The platform determines
how AWS starts the container for a new session. Both versions run the same webfetch-mcp image from `main`,
serve the same five MCP tools and accept either [client connection](#choose-a-client-connection).
AWS describes both startup mechanisms in its [microVM platform guide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-how-it-works.html).

| Mode | When to choose it | Startup and calls through a gateway created by this stack |
|---|---|---|
| **V2** (default for new stacks) | Interactive clients that fetch several pages, run follow-up queries or page through results | Each session starts from a warmed snapshot. Calls from the same client reuse the browser and page cache while its runtime session is active. |
| **V1** | Keep the original per-call deployment or use a Region that offers Runtime V1 and Gateway but lacks V2 | Each gateway tool call starts a fresh runtime session. Chromium starts on demand and follow-up calls fetch the page again. |

The per-call behavior in the V1 row comes from the stateless gateway configuration. A direct client can reuse
its own runtime session on either platform.

For a Region near your clients, check the rows for AgentCore Gateway and the runtime platform you need in the
[AWS Region table](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-regions.html).

**From your machine** — requires AWS CLI v2 and docker buildx with linux/arm64 support (an arm64 host, or x86
with QEMU binfmt):

```bash
./deploy/deploy.sh --print-policy > deployer-policy.generated.json   # account-specific deployer policy
./deploy/deploy.sh                                         # new stack: V2 with a session-enabled gateway
# RUNTIME_PLATFORM=V1 ./deploy/deploy.sh                   # choose V1 for this stack instead
# or attach to an existing gateway (inbound auth must be AWS_IAM):
# EXISTING_GATEWAY_ID=xxx EXISTING_GATEWAY_ROLE_NAME=yyy ./deploy/deploy.sh
```

On the first update of a stack created before the `RuntimePlatform` parameter existed, the template defaults
to V2. To keep an old V1 stack on V1, set `RUNTIME_PLATFORM=V1` on that update. Later updates reuse the saved
value when you omit the variable.
With an existing gateway, pass its ID and role on each deployment. That gateway controls its own MCP session
settings independently of the runtime platform. Enable sessions there for cross-call browser and cache reuse.

Optional variables: `AWS_REGION` (default us-east-1), `STACK_NAME`, `ECR_REPOSITORY`, `NAME_PREFIX`,
`ACCEPT_LANGUAGE` (passed to the runtime). IAM role names start with `NAME_PREFIX` and are global, so use a
different `NAME_PREFIX` for a second Region in the same account.

**In the cloud** — `deploy/buildspec.yml` + `deploy/ci.sh` build the arm64 image on CodeBuild (ARM, privileged,
`NO_SOURCE`), run the unit, security and live content tests inside the image, and push it to one or more ECR
repositories; `MODE=bench` runs `tests/mcp_e2e.py` and `tests/bench.py` against deployed endpoints. The source is
a `git archive --format=zip` in a private S3 bucket (`SRC_S3`). Then deploy `deploy/template.yaml` with the
pushed `ImageUri` and the same `RuntimePlatform` parameter (`V1` or `V2`).

For V2, `IdleSessionTimeout` sets how long the runtime keeps a session's microVM between calls (default 900 s).
`GatewaySessionTimeout` sets the MCP session lifetime on a stack-managed gateway (default 8 h).

Server settings (container environment variables):

| Variable | Default | Effect |
|---|---|---|
| `ACCEPT_LANGUAGE` | `en,*;q=0.5` | `Accept-Language` sent to sites by both the static fetch and the browser; e.g. `zh-CN,zh;q=0.9,en;q=0.8` to prefer Chinese versions of multilingual sites |
| `BROWSER_EXTRA_ARGS` | empty | extra Chromium flags; only for QEMU arm64 testing (see Tests) |
| `PREWARM_BROWSER` | `1` locally and on V2, `0` on V1 | `1` starts Chromium in the background on the first page request eligible for browser rendering. `0` starts it when a page needs it. |
| `HTML_PARSER` | `lxml` | BeautifulSoup parser; `html.parser` is the slower pure-Python fallback |

Image tags are a hash of the code, so every code change pushes a new image and updates the runtime.

### Choose a client connection

For one client using webfetch, choose **direct** for lower tool-call latency. Choose **Gateway** when several MCP
targets share an endpoint or when clients should start the runtime only if they call a webfetch tool. The supplied
stack creates or attaches a gateway in either platform mode. A direct client sends its requests straight to the
runtime even when that gateway exists.

The project benchmark on 2026-11-23 used the same V2 deployment for both routes, with the client in `us-east-1`
alongside the runtime.

| Client action | Direct | Through Gateway |
|---|---:|---:|
| Connect, initialize, and list tools | 1.88 s | 0.23 s |
| First tool call after connecting (static AWS docs page) | 0.31 s | 4.17 s |
| Connect to first result (sum of the two rows) | **≈2.19 s** | **≈4.40 s** |

Direct starts a runtime session during connection, even if the client never calls a tool. Gateway starts one on
the first tool call. The [benchmark](docs/benchmark.md)
also includes subsequent calls, browser renders and cache hits.

**Direct connection.** Give the client's AWS identity `bedrock-agentcore:InvokeAgentRuntime` on the runtime.
URL-encode the stack's `RuntimeArn` output for the invocation URL, including its colons (`%3A`) and slash (`%2F`).
Tool names are `fetch_url`, `list_links`, `scrape`, `read_image` and `screenshot`.

```json
{
  "mcpServers": {
    "webfetch": {
      "command": "uvx",
      "args": ["mcp-proxy-for-aws==2.0.0",
               "https://bedrock-agentcore.<region>.amazonaws.com/runtimes/<url-encoded runtime ARN>/invocations?qualifier=DEFAULT",
               "--service", "bedrock-agentcore", "--region", "<region>"]
    }
  }
}
```

**Gateway connection.** Give the client's AWS identity `bedrock-agentcore:InvokeGateway` on the gateway and
use its MCP URL. A new stack-managed gateway exposes this URL as `GatewayUrl`. Tool names have the `webfetch___`
prefix, for example `webfetch___fetch_url`.

```json
{
  "mcpServers": {
    "webfetch": {
      "command": "uvx",
      "args": ["mcp-proxy-for-aws==2.0.0",
               "https://<gateway-id>.gateway.bedrock-agentcore.<region>.amazonaws.com/mcp"],
      "env": { "AWS_REGION": "<region>" }
    }
  }
}
```

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt && python -m playwright install chromium
python -m pytest -q                                   # unit (offline) + security (incl. browser-level SSRF) + live content
python tests/mcp_e2e.py http://127.0.0.1:8000/mcp     # end-to-end against a running container (19 cases)
python tests/mcp_e2e.py --gateway <gateway-mcp-url>   # gateway with MCP sessions (V2 stack default)
GATEWAY_SESSIONS=0 python tests/mcp_e2e.py --gateway <gateway-mcp-url>  # stateless gateway (V1 stack default)
python tests/bench.py new=<gateway-mcp-url> [old=<url>]  # latency: new session, warm calls, cache
```

`tests/compare.py` and `tests/calibrate_tokens.py` are dev tools for before/after benchmarks and for re-fitting
the token estimator. They count tokens with a Claude model on Amazon Bedrock (reading `usage.inputTokens` only),
need `bedrock:InvokeModel`, and are **not** part of the image.

When testing the arm64 image under QEMU on an x86 host, Chromium needs single-process mode:
`-e BROWSER_EXTRA_ARGS="--single-process --no-zygote --in-process-gpu"`. Emulation only — do not set it in production.

## Limitations

- `query` is keyword matching: no semantics and no cross-language matching (use English terms for English pages).
  When nothing matches, the page outline is returned so the model can rephrase
- Pages behind a login are out of scope; scanned PDFs have no text layer; some sites show captchas to cloud
  egress IPs — the tool reports this explicitly
- The cache lives in process memory. On AWS, a new runtime session starts with an empty page cache.
- Screenshots are large; if a client reports MCP output too large, raise the client's limit or lower `max_tiles`
