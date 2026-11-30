"""HTML / PDF / text -> Markdown, with WeChat-specific extraction."""

import io
import os
import re
import time
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Comment
from markdownify import MarkdownConverter

from .netguard import FetchError

LAZY_ATTRS = ("data-src", "data-original", "data-lazy-src", "data-actualsrc", "data-url")
NOISE_TAGS = ["script", "style", "noscript", "svg", "iframe", "form", "button", "dialog",
              "nav", "footer", "header", "aside", "template", "canvas", "video", "audio"]
# cookie / consent banners and similar overlays
NOISE_SELECTORS = [
    '[id*="cookie" i]', '[class*="cookie" i]', '[id*="consent" i]', '[class*="consent" i]',
    '[aria-label*="cookie" i]', '[id^="onetrust" i]', '[id^="awsccc" i]', '[class*="gdpr" i]',
    '[role="dialog"]', '[aria-modal="true"]',
]
# lxml builds the tree several times faster than html.parser on large pages; html.parser is the fallback
try:
    import lxml  # noqa: F401
    PARSER = os.environ.get("HTML_PARSER", "lxml")
except ImportError:
    PARSER = "html.parser"
WECHAT_NOISE = ["#js_pc_qr_code", ".qr_code_pc", "#js_tags", ".rich_media_tool", "#js_sponsor_ad_area",
                ".wx_follow_context", "#js_novel_card", ".js_novel_card"]


def _charset(content_type, body):
    m = re.search(r"charset=([\w-]+)", content_type, re.I)
    if m:
        return m.group(1)
    m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
    if m:
        return m.group(1).decode("ascii", "ignore")
    return "utf-8"


def _fix_images(root, base_url):
    images = []
    for img in root.find_all("img"):
        src = None
        for attr in LAZY_ATTRS + ("src",):
            v = img.get(attr)
            if v and not v.startswith("data:"):
                src = v
                break
        if not src and img.get("srcset"):
            src = img["srcset"].split(",")[0].strip().split(" ")[0]
        if not src:
            img.decompose()
            continue
        src = urljoin(base_url, src)
        img.attrs = {"src": src, "alt": (img.get("alt") or "").strip()}
        images.append({"index": len(images) + 1, "url": src, "alt": img["alt"]})
    return images


def _absolutize_links(root, base_url):
    for a in root.find_all("a", href=True):
        href = a["href"]
        a.attrs = {} if href.startswith(("javascript:", "#")) else {"href": urljoin(base_url, href)}


def _strip_noise(root, extra_selectors=()):
    for t in root.find_all(NOISE_TAGS):
        t.decompose()
    # one pass over the tree for all selectors instead of one pass per selector
    for t in root.select(", ".join(list(NOISE_SELECTORS) + list(extra_selectors))):
        # skip descendants of an element already removed in this pass, and never delete
        # the whole page because <body class="cookie-consent-open">
        if not t.decomposed and t.name not in ("html", "body", "main", "article"):
            t.decompose()
    for c in root.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()


def _to_markdown(node):
    md = MarkdownConverter(
        heading_style="ATX", bullets="-", strip=["span"], table_infer_header=True,
        keep_inline_images_in=["td", "th", "a", "li", "p", "strong", "em", "section",
                               "h1", "h2", "h3", "h4", "h5", "h6", "figure"],
    ).convert_soup(node)
    md = re.sub(r"\n{3,}", "\n\n", md)
    md = re.sub(r"[ \t]+\n", "\n", md)
    return md.strip()


def _pick_main(soup):
    for sel in ["article", "main", "[role=main]", "#content", ".content",
                ".article", ".post", ".entry-content"]:
        node = soup.select_one(sel)
        if node and len(node.get_text(strip=True)) > 200:
            return node
    return soup.body or soup


def _wechat(soup, html_text):
    content = soup.select_one("#js_content")
    if content is None:
        text = soup.get_text(" ", strip=True)
        # WeChat captcha page ("environment abnormal" / "complete verification")
        if "环境异常" in text or "完成验证" in text or "secitptpage" in html_text:
            raise FetchError("WeChat returned a verification (captcha) page instead of the article")
        # article deleted by the author / removed for a policy violation
        if "已被发布者删除" in text or "该内容已被" in text or "违规" in text[:500]:
            raise FetchError("WeChat article has been deleted or blocked")
        return None
    meta = {}
    t = soup.select_one("#activity-name")
    og = soup.find("meta", property="og:title")
    meta["title"] = t.get_text(strip=True) if t else (og.get("content", "") if og else "")
    acc = soup.select_one("#js_name")
    meta["account"] = acc.get_text(strip=True) if acc else ""
    au = soup.find("meta", attrs={"name": "author"})
    meta["author"] = au.get("content", "") if au else ""
    m = (re.search(r"var\s+ct\s*=\s*\"(\d{9,11})\"", html_text)
         or re.search(r"create_time\s*[:=]\s*['\"]?(\d{9,11})", html_text))
    if m:
        meta["publish_time"] = time.strftime("%Y-%m-%d %H:%M:%S +0800",
                                             time.gmtime(int(m.group(1)) + 8 * 3600))
    return content, meta


def html_to_markdown(html_text, base_url):
    soup = BeautifulSoup(html_text, PARSER)
    meta, node = {}, None
    if (urlsplit(base_url).hostname or "").endswith("mp.weixin.qq.com"):
        r = _wechat(soup, html_text)
        if r:
            node, meta = r
            _strip_noise(node, WECHAT_NOISE)
    if node is None:
        meta["title"] = soup.title.get_text(strip=True) if soup.title else ""
        _strip_noise(soup)
        node = _pick_main(soup)
    images = _fix_images(node, base_url)
    _absolutize_links(node, base_url)
    return {"kind": "html", "title": meta.pop("title", ""), "meta": meta,
            "markdown": _to_markdown(node), "images": images,
            "tables": len(node.find_all("table"))}


def pdf_to_markdown(data):
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:
        raise FetchError(f"cannot parse PDF: {type(e).__name__}")
    pages = []
    for i, page in enumerate(reader.pages[:200], 1):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        pages.append(f"## Page {i}\n\n{text.strip()}")
    title = ""
    try:
        title = (reader.metadata or {}).get("/Title") or ""
    except Exception:
        pass
    md = "\n\n".join(pages).strip()
    return {"kind": "pdf", "title": str(title), "meta": {"pages": len(reader.pages)},
            "markdown": md, "images": [], "tables": 0,
            "note": "text layer only; scanned PDFs have no text - use screenshot/read_image"}


def convert(fetched):
    ctype = fetched["content_type"].lower()
    body, base = fetched["body"], fetched["final_url"]
    if ctype.startswith("image/"):
        return {"kind": "image", "title": "", "markdown": f"![image]({base})",
                "images": [{"index": 1, "url": base, "alt": ""}],
                "note": "URL points to an image; use read_image to read it."}
    if "pdf" in ctype or body[:5] == b"%PDF-":
        return pdf_to_markdown(body)
    text = body.decode(_charset(ctype, body), errors="replace")
    if "json" in ctype or ctype.startswith("text/plain") or "markdown" in ctype:
        return {"kind": "text", "title": "", "markdown": text, "images": []}
    if "html" not in ctype and "xml" not in ctype and \
            not text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        raise FetchError(f"unsupported content type: {ctype or 'unknown'}")
    out = html_to_markdown(text, base)
    out["_raw_html_len"] = len(text)
    out["_js_hint"] = bool(re.search(
        r"enable javascript|requires javascript|<div id=\"(root|app|__next)\">\s*</div>|"
        r"<noscript>[^<]{0,200}javascript", text, re.I))
    # a page without scripts or a meta refresh renders the same in a browser
    out["_dynamic"] = bool(re.search(r"<script|http-equiv=[\"']?refresh", text, re.I))
    return out


def needs_browser(out):
    """Heuristic: does a statically fetched page need JavaScript rendering?"""
    if out.get("kind") != "html":
        return False
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)|\[([^\]]*)\]\([^)]*\)", r"\1", out["markdown"])
    visible = len(re.sub(r"\s+", "", text))
    if visible < 400:
        return out.get("_dynamic", True)
    if out.get("_js_hint") and visible < 2000:
        return True
    return False
