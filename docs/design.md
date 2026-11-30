# Design notes

## Pipeline (`fetch_url`)

1. **Entry checks** — http/https only, ports 80/443, no credentials in the URL. **Every** address the host resolves
   to must be public: loopback, private, link-local (incl. 169.254.169.254), CGNAT, multicast, reserved and
   IPv4-mapped IPv6 are rejected, including decimal/hex IP spellings
2. **Static fetch** — the TCP connection is pinned to the validated IP (no DNS-rebinding window); redirects are
   followed manually with every hop re-validated (max 5); 12 MB download cap, 25 s deadline
3. **Conversion** — HTML → Markdown (BeautifulSoup + markdownify):
   - drops scripts, navigation, footers, forms, cookie/consent banners and dialogs
   - prefers `<article>` / `<main>` as the main content
   - resolves lazy-loaded images (`data-src` etc.), absolutises links, keeps tables as Markdown tables
   - WeChat articles: only `#js_content`, plus title, account name and publish time; captcha and deleted-article
     pages are reported explicitly
   - PDFs: text layer via pypdf
4. **Browser decision** — fewer than 400 visible characters (unless the page has no scripts and no meta refresh,
   so a browser would render the same), or a "requires JavaScript" hint, triggers browser rendering; the static
   result is kept if the browser adds nothing substantial
5. **Browser rendering** — Crawl4AI + Chromium (below). Waits for `load`, a short scroll (6 steps, for lazy
   content) and 0.6 s rather than `networkidle`, which never settles on long-polling pages (e.g. WeChat) and would
   time out the render. Text renders skip image, media and font downloads (their URLs stay in the DOM) and ad /
   tracker requests, and skip Crawl4AI's own HTML cleaning and Markdown generation (`prefetch`), because the
   server converts the raw HTML itself. Screenshots load everything and scroll only as far as the tiles reach.
   HTML parsing (lxml) runs in a worker thread so concurrent calls are not blocked
6. **Budgeted output** — token-budgeted truncation, or query retrieval; metadata goes into a footer

## Sessions and startup (AgentCore Runtime V2)

The stack defaults to V2. With `RuntimePlatform=V1` it runs the same image with on-demand Chromium, skips the
snapshot hook and creates a stateless gateway. Each call through that gateway starts a separate runtime session.
When attaching to an existing gateway, its own MCP session settings determine whether calls share a runtime session.

- **Gateway MCP sessions** — the gateway issues an `Mcp-Session-Id` at initialization. The first call to webfetch
  establishes a runtime session for that target. Further calls in the same gateway session can reuse the browser,
  DNS answers and page cache while the microVM is alive. After `IdleSessionTimeout` the runtime discards that
  state. If the gateway reports an expired session, the client must initialize a fresh connection.
  See [AWS gateway session lifecycle](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-sessions.html).
- **Snapshot** — with `PlatformVersion: V2` the runtime is started once per deployment and snapshotted; each new
  session restores the snapshot instead of booting the container. `POST /warmup` (build hook) runs before the
  snapshot (`memory`: exercises the conversion code and starts a browser that sessions never use, so Chromium's
  files are in memory) and once on a test restore (`disk`: one static fetch, one render, one screenshot, so the
  files a session reads are fast). Session requests can't reach the hook route
- **Snapshot safety** — values created before the snapshot are shared by every session. The image uses Amazon
  Linux 2023's snapshot-safe OpenSSL (reseeds after restore) for Python's TLS; each session launches its own
  Chromium (a browser running at snapshot time would reuse its random state, including TLS keys) and the snapshot
  browser is closed once the session's browser is up; timers use wall-clock time, which advances across a restore
- **Prewarm** — a session's first page request launches its browser in the background while the static fetch
  runs (`PREWARM_BROWSER`)
- **DNS** — validated answers are cached for 60 s (rejections never are); every connection is still pinned to a
  checked IP

## SSRF protection inside the browser

The browser loads sub-resources, follows redirects and runs page scripts, so checking the entry URL is not enough.
All Chromium traffic goes through `GuardProxy`, a local forward proxy in the container:

- CONNECT (HTTPS/WSS) and plain HTTP. Every connection is pinned to a checked public IP. Hostname lookups
  reuse validated DNS answers for up to 60 seconds
- `--proxy-bypass-list=<-loopback>` so even loopback must go through the proxy
- `--disable-quic` and `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` close UDP side channels
- `tests/test_security.py` serves a local "evil page" with images pointing at 169.254.169.254, 10.x and 127.0.0.1,
  a `fetch()` to the metadata endpoint, a WebSocket and a redirect to the metadata endpoint — all are blocked, and
  the local server never sees the blocked requests (screenshot mode, which loads every sub-resource; text mode
  does not request the images at all, and its scripts still meet the guard)

## `query`: section retrieval without a model

- **Sections** — split at Markdown headings; a line that is entirely bold also counts as a sub-heading (WeChat and
  many CMSs use these). ~600 tokens max per section; long tables are split by rows with the header repeated
- **Scoring** — BM25. Latin text by words, CJK by character bigrams (no segmenter needed); heading terms count
  double; multiplied by a query-term coverage factor
- **Selection** — drop sections scoring below 25% of the best; at most 8 sections within the budget; output in
  page order, verbatim
- **No match** — return the page outline so the model can rephrase

## Token estimation

Clients usually cap MCP output (e.g. 25k tokens), so estimates must not run low. A "4 characters per token" rule
under-counts link- and table-heavy pages by more than half (measured: estimated 20k, actual 43k). The estimator is
fitted against a real tokenizer:

```
tokens ≈ 1.167·CJK + 0.185·ASCII alphanumeric + 2.132·symbols/other + 0.194·whitespace, × 1.2 safety factor
```

Fitted on 45 real output chunks of ~3,000 characters each, counted by Claude's tokenizer; mean error 0.1%.
Re-fit with `tests/calibrate_tokens.py` if your page mix differs.

## Cache

Keyed on `(url, render)` — not on query or paging. 15-minute TTL, 32 pages, in process memory. Re-querying or
paging a page fetches it once.

## Images

The server does not interpret images; it hands them to the calling model. Images are resized to a 1568 px long
edge (what vision models use natively); PNG/JPEG that already fit are returned unchanged; other formats become
JPEG; decompression bombs are capped at 80 megapixels. WeChat's image CDN (qpic.cn) serves a placeholder to
foreign referers, so requests send WeChat's own referer.
