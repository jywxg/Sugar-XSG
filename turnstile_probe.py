# -*- coding: utf-8 -*-
import os, sys, time, json, re
from pathlib import Path
from DrissionPage import ChromiumOptions, ChromiumPage

URL = "https://secure.xserver.ne.jp/xapanel/login/xmgame"

def log(msg):
    # Windows runner console may use cp1252; escape non-ASCII to avoid UnicodeEncodeError
    msg = str(msg).encode("ascii", "backslashreplace").decode("ascii")
    print(f"[probe] {msg}", flush=True)

def find_browser():
    env = os.getenv("BROWSER_PATH", "")
    if env and os.path.exists(env):
        return env
    candidates = []
    if sys.platform.startswith("win"):
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:
        candidates = ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"]
    for c in candidates:
        if os.path.exists(c):
            return c
    return env or (candidates[0] if candidates else "")

def build_options():
    co = ChromiumOptions()
    browser = find_browser()
    log(f"browser={browser}")
    if browser:
        co.set_browser_path(browser)
    co.set_user_data_path(str(Path("probe-profile").resolve()))
    co.set_argument("--window-size=1920,1080")
    co.set_argument("--lang=ja-JP,ja,en-US,en")
    co.set_argument("--disable-blink-features=AutomationControlled")
    co.set_argument("--no-first-run")
    co.set_argument("--no-default-browser-check")
    if sys.platform.startswith("linux"):
        co.set_argument("--no-sandbox")
        co.set_argument("--disable-dev-shm-usage")
        co.set_argument("--enable-unsafe-swiftshader")
        co.set_argument("--use-angle=swiftshader")
        co.set_argument("--ignore-gpu-blocklist")
        co.set_argument("--enable-webgl")
    return co

def run_js(page, js):
    try:
        return page.run_js(js)
    except Exception as e:
        return {"error": str(e)}

def get_token(page):
    try:
        t = page.run_js("var i=document.querySelector('input[name=\"cf-turnstile-response\"]'); return (i&&i.value)||'';")
        return t if isinstance(t, str) and len(t) > 20 else ""
    except Exception:
        return ""

def find_rect(page):
    js = r"""
    var el = document.querySelector('.cf-turnstile iframe[src*="challenges.cloudflare.com"]');
    if (!el || el.getClientRects().length === 0) el = document.querySelector('.cf-turnstile iframe');
    if (!el || el.getClientRects().length === 0) el = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
    if (!el || el.getClientRects().length === 0) el = document.querySelector('.cf-turnstile');
    if (!el || el.getClientRects().length === 0) el = document.querySelector('.turnstile-wrapper');
    if (!el || el.getClientRects().length === 0) el = document.querySelector('[data-sitekey]');
    if (!el) return null;
    var r = el.getBoundingClientRect();
    if (!r || r.width === 0 || r.height === 0) return null;
    return [r.left, r.top, r.width, r.height];
    """
    try:
        r = page.run_js(js)
        if r and len(r) == 4:
            return [float(v) for v in r]
    except Exception:
        pass
    return None

def click_turnstile(page, rect):
    x, y, w, h = rect
    cx = x + min(max(20, h * 0.42), 34)
    cy = y + h / 2
    log(f"click ({int(cx)},{int(cy)}) rect=({int(x)},{int(y)},{int(w)},{int(h)})")
    try:
        page.actions.move_to((cx - 80, cy - 30)); time.sleep(0.25)
        page.actions.move_to((cx - 25, cy - 8)); time.sleep(0.2)
        page.actions.move_to((cx, cy)); time.sleep(0.2)
        page.actions.click()
    except Exception as e:
        log(f"click error: {e}")

def main():
    os.makedirs("debug", exist_ok=True)
    page = None
    try:
        page = ChromiumPage(build_options())
        log("opened browser")
        page.get(URL)
        time.sleep(5)
        info = run_js(page, r"""
        return (function(){
          var out = {ua: navigator.userAgent || '', webdriver: !!navigator.webdriver, tz: '', webgl: 'none', title: document.title || ''};
          try { out.tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch(e) {}
          try {
            var c = document.createElement('canvas');
            var g = c.getContext('webgl') || c.getContext('experimental-webgl');
            if (g) { var d = g.getExtension('WEBGL_debug_renderer_info'); out.webgl = d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : (g.getParameter(g.RENDERER) || 'ok'); }
          } catch(e) { out.webgl = 'error:' + e; }
          return JSON.stringify(out);
        })();
        """)
        log(f"probe={info}")
        token = get_token(page)
        for attempt in range(4):
            if token:
                break
            rect = find_rect(page)
            if rect:
                click_turnstile(page, rect)
            else:
                log(f"attempt {attempt+1}: no turnstile rect")
            for _ in range(12):
                time.sleep(1)
                token = get_token(page)
                if token:
                    break
            log(f"attempt {attempt+1}: token={'yes' if token else 'no'}")
        body = ""
        try:
            body = page.run_js("return (document.body && document.body.innerText) ? document.body.innerText.slice(0, 800) : '';") or ""
        except Exception:
            pass
        log(f"body={body!r}")
        try:
            page.get_screenshot(path=os.path.join("debug", f"probe-{sys.platform}.png"))
        except Exception as e:
            log(f"screenshot error: {e}")
        log(f"TURNSTILE_RESULT={'PASS' if token else 'FAIL'}")
        log(f"TOKEN_LEN={len(token)}")
    except Exception as e:
        log(f"FATAL: {e}")
        log("TURNSTILE_RESULT=ERROR")
        try:
            if page:
                page.get_screenshot(path=os.path.join("debug", f"probe-{sys.platform}-error.png"))
        except Exception:
            pass
    finally:
        try:
            if page:
                page.quit()
        except Exception:
            pass

if __name__ == "__main__":
    main()