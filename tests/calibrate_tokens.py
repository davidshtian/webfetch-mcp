"""Fit the token estimator to Claude's real tokenizer (via Bedrock Converse inputTokens).

Model: tokens ~ a*CJK + b*alnum + c*punct/symbol + d*whitespace, fitted with least squares on
~3k-char chunks of real tool output (Markdown with tables, links, Chinese and English prose).
"""
import asyncio, json, re, sys
import numpy as np

sys.path.insert(0, ".")
from app import tools  # noqa: E402
from compare import PAGES, claude_tokens  # noqa: E402

CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef\u3000-\u303f]")


def features(t):
    cjk = len(CJK.findall(t))
    alnum = sum(1 for ch in t if ch.isascii() and ch.isalnum())
    space = sum(1 for ch in t if ch.isspace())
    other = len(t) - cjk - alnum - space
    return [cjk, alnum, other, space]


async def main():
    X, y = [], []
    for name, url, _, _ in PAGES:
        text, _ = await tools.fetch_url(url, max_tokens=60000)
        chunks = [text[i:i + 3000] for i in range(0, min(len(text), 30000), 3000)]
        for c in chunks:
            X.append(features(c))
            y.append(claude_tokens(c))
        print(name, len(chunks), "chunks", flush=True)
    X, y = np.array(X, float), np.array(y, float)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    pred = X @ coef
    err = (pred - y) / y
    print("coef cjk, alnum, other, space =", [round(c, 3) for c in coef])
    print("relative error: mean %.3f  max under-estimate %.3f  max over %.3f" % (err.mean(), err.min(), err.max()))
    json.dump({"coef": coef.tolist(), "n": len(y)}, open("/tmp/token_coef.json", "w"))
    await tools.renderer.close()

asyncio.run(main())
