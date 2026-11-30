"""Diagnostics (cloud only): render a page with each optimisation switched off in turn."""
import asyncio
import sys
import time

from app import render
from app.render import Renderer

URL = sys.argv[1] if len(sys.argv) > 1 else "https://mp.weixin.qq.com/s/jiCe8SHTgN0Dl1I1qONiaQ"


async def attempt(label, **patch):
    saved = {k: getattr(render, k) for k in patch}
    for k, v in patch.items():
        setattr(render, k, v)
    r = Renderer()
    t = time.perf_counter()
    try:
        out = await r.render(URL)
        print(f"{label:<14} OK   {time.perf_counter() - t:5.1f}s html={len(out['html'])} js_content={'js_content' in out['html']}")
    except Exception as e:
        print(f"{label:<14} FAIL {time.perf_counter() - t:5.1f}s {type(e).__name__}: {e}")
    finally:
        await r.close()
        for k, v in saved.items():
            setattr(render, k, v)


async def noop_hook(page, **_):
    return page


async def main():
    await attempt("current")
    await attempt("no-media-block", _before_goto=noop_hook)
    await attempt("no-ads-block", AVOID_ADS=False)
    await attempt("neither", _before_goto=noop_hook, AVOID_ADS=False)
    await attempt("current-again")


asyncio.run(main())
