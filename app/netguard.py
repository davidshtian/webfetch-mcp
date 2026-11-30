"""Outbound network guard (SSRF protection).

Two enforcement points, sharing one address policy:

* ``fetch()`` - static HTTP(S) fetch. The TCP connection is pinned to the IP that
  was validated, and every redirect hop is re-validated.
* ``GuardProxy`` - a local forward proxy that the headless browser is forced to
  use for *all* traffic (navigation, redirects, sub-resources, XHR, WebSocket).
  Each CONNECT / proxied request is resolved, checked and pinned the same way,
  so a page cannot make the browser reach loopback, private networks or the
  instance metadata endpoint, and DNS rebinding has no window.
"""

import asyncio
import http.client
import ipaddress
import logging
import os
import re
import socket
import ssl
import time
import zlib
from urllib.parse import urljoin, urlsplit

log = logging.getLogger("netguard")

ALLOWED_PORTS = {80, 443}
MAX_REDIRECTS = 5
MAX_DOWNLOAD_BYTES = 12 * 1024 * 1024
CONNECT_TIMEOUT = 8
TOTAL_DEADLINE = 25
# Preferred content language sent to sites (static fetch and browser). Neutral by default;
# set e.g. ACCEPT_LANGUAGE="zh-CN,zh;q=0.9,en;q=0.8" to prefer Chinese versions of multilingual sites.
ACCEPT_LANGUAGE = os.environ.get("ACCEPT_LANGUAGE", "").strip() or "en,*;q=0.5"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")


class FetchError(Exception):
    pass


def log_host(url):
    """Extract a hostname for logging without reflecting malformed input."""
    try:
        host = urlsplit(url if "://" in url else "//" + url).hostname or ""
        return host if re.fullmatch(r"[\w.:-]+", host, re.ASCII) else None
    except ValueError:
        return None


# ---------------------------------------------------------------- address policy

_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


def check_ip(ip_str):
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_WKP:
            # NAT64 (RFC 6052): is_global is True for the whole prefix, so judge by the embedded IPv4
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _NAT64_LOCAL or int(ip) >> 32 == 0:
            # local-use NAT64 / deprecated IPv4-compatible (::a.b.c.d, which is_global calls public)
            raise FetchError(f"blocked IPv4-embedding address {ip}")
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise FetchError(f"blocked non-public address {ip}")
    return str(ip)


DNS_TTL = 60                 # seconds; only answers that passed validation are cached
_dns_cache = {}              # (host, port) -> (expires_at, [ips])


def resolve(host, port):
    """Resolve and return public IPs (IPv4 first). Raises if ANY address is non-public.

    Validated answers are cached briefly: the browser opens many connections to the same hosts,
    and each connection is still pinned to an IP that passed the check. Rejected answers are never
    cached. The TTL uses wall-clock time, which keeps advancing across an AgentCore Runtime V2
    snapshot restore (time.monotonic does not).
    """
    host = host.strip("[]")
    try:
        ipaddress.ip_address(host)
        return [check_ip(host)]
    except ValueError:
        pass
    key = (host.lower(), port)
    hit = _dns_cache.get(key)
    if hit and hit[0] > time.time():
        return list(hit[1])
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchError(f"DNS resolution failed for {host}: {e}")
    ips = sorted({i[4][0] for i in infos}, key=lambda a: (":" in a, a))
    if not ips:
        raise FetchError(f"no address for {host}")
    ips = [check_ip(ip) for ip in ips]
    if len(_dns_cache) >= 1024:
        _dns_cache.clear()
    _dns_cache[key] = (time.time() + DNS_TTL, ips)
    return list(ips)


def validate_url(url):
    p = urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise FetchError("only http/https URLs are allowed")
    if not p.hostname:
        raise FetchError("URL has no host")
    if p.username or p.password:
        raise FetchError("credentials in URL are not allowed")
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        raise FetchError("invalid port")
    if port not in ALLOWED_PORTS:
        raise FetchError(f"port {port} not allowed")
    return p, port


# ---------------------------------------------------------------- static fetch

# One TLS context for every static fetch (loading the CA bundle per fetch costs tens of ms).
# It is created before an AgentCore Runtime V2 snapshot, which is safe because the image uses
# the snapshot-safe OpenSSL (see Dockerfile).
_TLS = ssl.create_default_context()


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout, context=_TLS)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


def _decode_body(raw, encoding, limit):
    """Decompress with an output cap, so a small gzip bomb cannot exhaust memory."""
    encoding = (encoding or "").lower()
    if encoding == "gzip":
        modes = [16 + zlib.MAX_WBITS]
    elif encoding == "deflate":
        modes = [zlib.MAX_WBITS, -zlib.MAX_WBITS]     # zlib-wrapped, then raw deflate
    else:
        return raw
    for wbits in modes:
        try:
            out = zlib.decompressobj(wbits).decompress(raw, limit + 1)
        except zlib.error:
            continue
        if len(out) > limit:
            raise FetchError("decompressed response too large")
        return out
    raise FetchError(f"invalid {encoding} response body")


def fetch(url, referer=None, resolver=None):
    """Static GET with SSRF checks. ``resolver`` is for tests only."""
    resolver = resolver or resolve
    deadline = time.monotonic() + TOTAL_DEADLINE
    for _ in range(MAX_REDIRECTS + 1):
        p, port = validate_url(url)
        ip = resolver(p.hostname, port)[0]
        cls = _PinnedHTTPS if p.scheme == "https" else _PinnedHTTP
        timeout = max(1.0, min(CONNECT_TIMEOUT, deadline - time.monotonic()))
        conn = cls(p.hostname, ip, port, timeout)
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.8",
            "Accept-Language": ACCEPT_LANGUAGE,
            "Accept-Encoding": "gzip, deflate",
        }
        if referer:
            headers["Referer"] = referer
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                resp.close()
                if not loc:
                    raise FetchError(f"redirect {resp.status} without Location")
                url = urljoin(url, loc)
                continue
            declared = resp.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                raise FetchError(f"response too large ({declared} bytes)")
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise FetchError("download timed out")
                chunk = resp.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_DOWNLOAD_BYTES:
                    raise FetchError("response exceeded size limit")
                chunks.append(chunk)
            body = _decode_body(b"".join(chunks), resp.getheader("Content-Encoding"), MAX_DOWNLOAD_BYTES * 4)
            return {"status": resp.status, "final_url": url,
                    "content_type": resp.getheader("Content-Type") or "", "body": body}
        except (socket.timeout, TimeoutError):
            raise FetchError("connection timed out")
        except ssl.SSLError as e:
            raise FetchError(f"TLS error: {e}")
        except OSError as e:
            raise FetchError(f"network error: {e}")
        finally:
            conn.close()
    raise FetchError("too many redirects")


# ---------------------------------------------------------------- browser proxy

class GuardProxy:
    """Minimal forward proxy on 127.0.0.1 that only connects to public addresses.

    Supports CONNECT (HTTPS / WSS) and absolute-URI plain HTTP requests.
    ``resolver`` can be overridden by tests; production always uses ``resolve``.
    """

    def __init__(self, resolver=None, allowed_ports=None):
        self.resolver = resolver or resolve
        self.allowed_ports = allowed_ports or ALLOWED_PORTS
        self.blocked = []           # recent blocked targets (for tests / logs)
        self.blocked_count = 0
        self.server = None
        self.port = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _target(self, host, port):
        if port not in self.allowed_ports:
            raise FetchError(f"port {port} not allowed")
        ips = await asyncio.to_thread(self.resolver, host, port)
        return ips[0]

    def _block(self, writer, host, port, err):
        self.blocked_count += 1
        self.blocked.append(f"{host}:{port}")
        del self.blocked[:-200]
        error_type = type(err).__name__ if isinstance(err, Exception) else "InvalidProxyRequest"
        log.warning("proxy denied host=%s error=%s", log_host(host), error_type)
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    async def _handle(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
        except Exception:
            writer.close()
            return
        try:
            request_line, *header_lines = head.decode("latin-1").split("\r\n")
            method, target, version = request_line.split(" ", 2)
            if method.upper() == "CONNECT":
                host, _, port = target.rpartition(":")
                host, port = host.strip("[]"), int(port)
                try:
                    ip = await self._target(host, port)
                except FetchError as e:
                    self._block(writer, host, port, e)
                    await writer.drain()
                    writer.close()
                    return
                up_r, up_w = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await self._pipe(reader, writer, up_r, up_w)
                return
            # plain HTTP with absolute URI
            p = urlsplit(target)
            if p.scheme != "http" or not p.hostname:
                self._block(writer, target, 0, "bad proxy request")
                await writer.drain()
                writer.close()
                return
            port = p.port or 80
            try:
                ip = await self._target(p.hostname, port)
            except FetchError as e:
                self._block(writer, p.hostname, port, e)
                await writer.drain()
                writer.close()
                return
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
            path = (p.path or "/") + (f"?{p.query}" if p.query else "")
            kept = [h for h in header_lines if h and not h.lower().startswith(("proxy-", "connection:"))]
            up_w.write(f"{method} {path} {version}\r\n".encode("latin-1"))
            up_w.write(("\r\n".join(kept + ["Connection: close"]) + "\r\n\r\n").encode("latin-1"))
            await up_w.drain()
            await self._pipe(reader, writer, up_r, up_w)
        except Exception as e:  # never crash the proxy
            log.debug("proxy error=%s", type(e).__name__)
            try:
                writer.close()
            except Exception:
                pass

    @staticmethod
    async def _pipe(cr, cw, ur, uw):
        async def copy(r, w):
            try:
                while True:
                    data = await r.read(65536)
                    if not data:
                        break
                    w.write(data)
                    await w.drain()
            except Exception:
                pass
            finally:
                try:
                    w.close()
                except Exception:
                    pass
        await asyncio.gather(copy(cr, uw), copy(ur, cw))
