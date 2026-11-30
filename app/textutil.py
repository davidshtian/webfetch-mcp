"""Token budgeting and query-directed passage retrieval, without any model.

* estimate_tokens: fitted to Claude's real tokenizer (CJK, letters, symbols and whitespace
  weighted separately), so link/table-heavy and Chinese pages stay inside the client's limit.
* split_sections: Markdown -> sections at headings, with the heading path kept.
* search: BM25 over sections. Latin words + CJK character bigrams, so Chinese
  queries work without a word segmenter. Returns verbatim sections only.
"""

import math
import re
from collections import Counter

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_WORD = re.compile(r"[a-z0-9][a-z0-9_.\-]*[a-z0-9]|[a-z0-9]", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
# a line that is entirely bold acts as a sub-heading (WeChat and many CMSs use these)
_BOLD_LINE = re.compile(r"^\*\*([^*\n]{2,80})\*\*$")
STOP = set("a an the of to in on for and or is are was were be by with as at from this that it its "
           "what which how why when where who does do did can i you we they".split())


# Fitted against Claude's tokenizer (Bedrock Converse inputTokens) on real tool output:
# tokens ~ 1.167*CJK + 0.185*ASCII-alnum + 2.132*symbols/other + 0.194*whitespace
# (mean error 0.1%, worst under-estimate 17% on 3k-char chunks). SAFETY covers the worst case so the
# output never exceeds the requested budget. Re-fit with tests/calibrate_tokens.py.
_COEF = (1.167, 0.185, 2.132, 0.194)
SAFETY = 1.2
_CJK_ALL = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef\u3000-\u303f]")


def estimate_tokens(text):
    cjk = len(_CJK_ALL.findall(text))
    alnum = space = 0
    for ch in text:
        if ch.isascii():
            if ch.isalnum():
                alnum += 1
            elif ch.isspace():
                space += 1
        elif ch.isspace():
            space += 1
    other = len(text) - cjk - alnum - space
    a, b, c, d = _COEF
    return math.ceil(SAFETY * (a * cjk + b * alnum + c * other + d * space))


def cut_to_tokens(text, max_tokens):
    """Longest prefix of text within max_tokens, ending at a line break when possible."""
    if estimate_tokens(text) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:                                     # binary search on prefix length
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    nl = text.rfind("\n", 0, lo)
    return text[: nl + 1] if nl > lo * 0.8 else text[:lo]


def tokenize(text):
    text = text.lower()
    toks = [w for w in _WORD.findall(text) if w not in STOP]
    # CJK: character bigrams within each run of CJK characters
    for run in re.findall(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]+", text):
        if len(run) == 1:
            toks.append(run)
        toks.extend(run[i:i + 2] for i in range(len(run) - 1))
    return toks


def split_sections(md, max_section_tokens=600):
    """Split Markdown into sections at headings; long sections are split at paragraphs."""
    sections, path, buf = [], [], []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            for piece in _split_long(body, max_section_tokens):
                sections.append({"heading": " > ".join(h for _, h in path), "text": piece})
        buf.clear()

    for line in md.split("\n"):
        m = _HEADING.match(line)
        b = None if m else _BOLD_LINE.match(line.strip())
        if m or b:
            flush()
            level, title = (len(m.group(1)), m.group(2).strip()) if m else (7, b.group(1).strip())
            path[:] = [p for p in path if p[0] < level] + [(level, title)]
        buf.append(line)
    flush()
    for i, s in enumerate(sections):
        s["index"] = i
    return sections


def _split_table(table, max_tokens):
    """Split a long Markdown table by rows, repeating the header in every piece."""
    lines = table.split("\n")
    head, rows = lines[:2], lines[2:]
    out, cur = [], list(head)
    for row in rows:
        if len(cur) > 2 and estimate_tokens("\n".join(cur + [row])) > max_tokens:
            out.append("\n".join(cur))
            cur = list(head)
        cur.append(row)
    if len(cur) > 2:
        out.append("\n".join(cur))
    return out


def _is_table(para):
    lines = para.strip().split("\n")
    return len(lines) >= 3 and all(l.lstrip().startswith("|") for l in lines[:3]) and "---" in lines[1]


def _split_long(body, max_tokens):
    if estimate_tokens(body) <= max_tokens:
        return [body]
    out, cur = [], ""
    paras = []
    for para in re.split(r"\n{2,}", body):
        if _is_table(para) and estimate_tokens(para) > max_tokens:
            paras.extend(_split_table(para.strip(), max_tokens))
        else:
            paras.append(para)
    for para in paras:
        if cur and estimate_tokens(cur) + estimate_tokens(para) > max_tokens:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
        while estimate_tokens(cur) > max_tokens:         # a single huge paragraph / table
            head = cut_to_tokens(cur, max_tokens)
            if not head:
                break
            out.append(head)
            cur = cur[len(head):]
    if cur.strip():
        out.append(cur)
    return out


def search(sections, query, k1=1.5, b=0.75):
    """BM25 ranking of sections for query. Heading text counts double."""
    q = [t for t in tokenize(query)]
    if not q:
        return []
    docs = [tokenize(s["heading"]) * 2 + tokenize(s["text"]) for s in sections]
    n = len(docs)
    avgdl = sum(map(len, docs)) / max(n, 1)
    df = Counter(t for d in docs for t in set(d))
    qset = list(dict.fromkeys(q))
    scored = []
    for s, d in zip(sections, docs):
        tf = Counter(d)
        score = 0.0
        for t in qset:
            if t not in tf:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / avgdl))
        coverage = sum(1 for t in qset if t in tf) / len(qset)
        if score > 0:
            scored.append((score * (0.5 + coverage), s))
    scored.sort(key=lambda x: -x[0])
    return scored
