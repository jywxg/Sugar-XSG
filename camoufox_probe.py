# -*- coding: utf-8 -*-
import os, sys, time, json
from pathlib import Path

URL = "https://secure.xserver.ne.jp/xapanel/login/xmgame"

def log(msg):
    msg = str(msg).encode("ascii", "backslashreplace").decode("ascii")
    print(f"[camoufox-probe] {msg}", flush=True)

def main():
    os.makedirs("debug", exist_ok=True)
    browser = None
    try:
        from camoufox.sync_api import Camoufox
        log("starting Camoufox...")
        proxy_server = os.getenv("PROXY_HTTP_SERVER") or os.getenv("BROWSER_PROXY") or ""
        proxy = {"server": proxy_server} if proxy_server else None
        log(f"proxy={proxy_server or 'direct'}")
        with Camoufox(headless=False, humanize=True, proxy=proxy) as browser:
            page = browser.new_page()
            page.goto(URL, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(5000)
            info = page.evaluate(r"""() => {
              const out = {ua: navigator.userAgent || '', webdriver: !!navigator.webdriver, tz: '', webgl: 'none', title: document.title || ''};
              try { out.tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch(e) {}
              try {
                const c = document.createElement('canvas');
                const g = c.getContext('webgl') || c.getContext('experimental-webgl');
                if (g) { const d = g.getExtension('WEBGL_debug_renderer_info'); out.webgl = d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : (g.getParameter(g.RENDERER) || 'ok'); }
              } catch(e) { out.webgl = 'error:' + e; }
              return out;
            }""")
            log("probe=" + json.dumps(info, ensure_ascii=True))
            token = ""
            for attempt in range(4):
                token = page.evaluate("() => { const i=document.querySelector('input[name=\"cf-turnstile-response\"]'); return (i && i.value) || ''; }") or ""
                if len(token) > 20:
                    break
                rect = page.evaluate(r"""() => {
                  let el = document.querySelector('.cf-turnstile iframe[src*="challenges.cloudflare.com"]');
                  if (!el || el.getClientRects().length === 0) el = document.querySelector('.cf-turnstile iframe');
                  if (!el || el.getClientRects().length === 0) el = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
                  if (!el || el.getClientRects().length === 0) el = document.querySelector('.cf-turnstile');
                  if (!el || el.getClientRects().length === 0) el = document.querySelector('.turnstile-wrapper');
                  if (!el || el.getClientRects().length === 0) el = document.querySelector('[data-sitekey]');
                  if (!el) return null;
                  const r = el.getBoundingClientRect();
                  if (!r || r.width === 0 || r.height === 0) return null;
                  return [r.left, r.top, r.width, r.height];
                }""")
                if rect:
                    x, y, w, h = [float(v) for v in rect]
                    cx = x + min(max(20, h * 0.42), 34)
                    cy = y + h / 2
                    log(f"click ({int(cx)},{int(cy)}) rect=({int(x)},{int(y)},{int(w)},{int(h)})")
                    try:
                        page.mouse.move(cx - 80, cy - 30, steps=8)
                        page.wait_for_timeout(250)
                        page.mouse.move(cx - 20, cy - 6, steps=6)
                        page.wait_for_timeout(200)
                        page.mouse.move(cx, cy, steps=4)
                        page.wait_for_timeout(200)
                        page.mouse.click(cx, cy)
                    except Exception as e:
                        log(f"click error: {e}")
                else:
                    log(f"attempt {attempt+1}: no turnstile rect")
                for _ in range(12):
                    page.wait_for_timeout(1000)
                    token = page.evaluate("() => { const i=document.querySelector('input[name=\"cf-turnstile-response\"]'); return (i && i.value) || ''; }") or ""
                    if len(token) > 20:
                        break
                log(f"attempt {attempt+1}: token={'yes' if token and len(token)>20 else 'no'}")
            try:
                body = page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 800) : ''") or ""
                log("body=" + body.encode('ascii', 'backslashreplace').decode('ascii'))
            except Exception:
                pass
            try:
                page.screenshot(path=os.path.join("debug", f"camoufox-{sys.platform}.png"))
            except Exception as e:
                log(f"screenshot error: {e}")
            log(f"TURNSTILE_RESULT={'PASS' if token and len(token)>20 else 'FAIL'}")
            log(f"TOKEN_LEN={len(token or '')}")
    except Exception as e:
        log(f"FATAL: {type(e).__name__}: {e}")
        log("TURNSTILE_RESULT=ERROR")
        try:
            if browser:
                browser.close()
        except Exception:
            pass

if __name__ == "__main__":
    main()