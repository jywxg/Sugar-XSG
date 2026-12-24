#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import datetime
import json
from html.parser import HTMLParser
import os
import re
import sys
import time
from pathlib import Path

from curl_cffi import requests as curl_requests
from DrissionPage import ChromiumOptions, ChromiumPage

BASE_URL = "https://secure.xserver.ne.jp"
LOGIN_PAGE = f"{BASE_URL}/xapanel/login/xmgame"
XMGAME_INDEX_URL = f"{BASE_URL}/xapanel/xmgame/index"
ONETIMELOGIN_URL = f"{BASE_URL}/xmgame/onetimelogin"
INFO_URL = f"{BASE_URL}/xmgame/game/index"
EXTEND_URL = f"{BASE_URL}/xmgame/game/freeplan/extend/index"
RENEW_URL = f"{BASE_URL}/xmgame/game/freeplan/extend/input"
CONF_URL = f"{BASE_URL}/xmgame/game/freeplan/extend/conf"
DO_URL = f"{BASE_URL}/xmgame/game/freeplan/extend/do"
IP_CHECK_URL = "https://ipinfo.io/json"

RENEW_THRESHOLD_HOURS = 4
TG_BOT = os.environ.get("TG_BOT", "")
NEXT_RUN_MINUTES = []
SCRIPT_NAME = os.path.basename(__file__)

XSERVER_GAME_ACCOUNT = os.environ.get("XSERVER_GAME_ACCOUNT", "")
if not XSERVER_GAME_ACCOUNT:
    print("❌ 请设置 GitHub Secret: XSERVER_GAME_ACCOUNT（格式：名称,email,password）")
    sys.exit(1)

ACCOUNTS = []
for item in re.split(r"[\n;]+", XSERVER_GAME_ACCOUNT.strip()):
    item = item.strip()
    if not item:
        continue
    parts = item.split(",", 2)
    if len(parts) != 3:
        print("❌ XSERVER_GAME_ACCOUNT 格式错误，应为：名称,email,password")
        sys.exit(1)
    ACCOUNTS.append({
        "name": parts[0].strip(),
        "email": parts[1].strip(),
        "password": parts[2].strip(),
    })

def log(msg):
    print(f"[{get_cst_time().strftime('%H:%M:%S')}] {msg}", flush=True)

def divider(label):
    log(label)

def get_cst_time():
    return datetime.datetime.now(datetime.timezone.utc).astimezone(
        datetime.timezone(datetime.timedelta(hours=8))
    )

def now_str():
    return get_cst_time().strftime("%Y-%m-%d %H:%M:%S")


def _fmt_elapsed(seconds):
    s = int(seconds)
    return f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"

def get_exact_cst_time(h, m):
    if h < 0:
        return "未知"
    return (get_cst_time() + datetime.timedelta(hours=h, minutes=m)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

def parse_remaining(page_html):
    deadline = re.search(r'<span class="dateLimit">\(([^)]+)\)</span>', page_html)
    dl_str = deadline.group(1) if deadline else "未知"

    if "limitOverTxt" in page_html and "期限切れ" in page_html:
        return -1, -1, dl_str, True

    numbers = re.findall(r'<span class="numberTxt">(\d+)</span>', page_html)
    if len(numbers) >= 2:
        return int(numbers[0]), int(numbers[1]), dl_str, False

    return -2, -2, dl_str, False

def extract_form_data(html: str) -> dict:
    """用 HTMLParser 解析隐藏字段、提交按钮和 period，避免依赖属性排列顺序。"""
    class FormParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.data = {}
            self.period_options = []
            self.in_period_select = False
            self.current_button = None
            self.has_submit = False  # 页面是否存在任意提交按钮（不要求 action_ 前缀）

        def handle_starttag(self, tag, attrs):
            attrs = {str(k).lower(): (v or "") for k, v in attrs}
            tag = tag.lower()
            if tag == "input":
                name = attrs.get("name", "")
                kind = attrs.get("type", "").lower()
                if name and kind == "hidden":
                    self.data[name] = attrs.get("value", "")
                elif kind in ("submit", "image", "button"):
                    self.has_submit = True
                    if name:
                        self.data[name] = attrs.get("value", "1") or "1"
                if name == "period" and attrs.get("value", "").isdigit():
                    self.period_options.append(int(attrs["value"]))
            elif tag == "select":
                self.in_period_select = attrs.get("name", "") == "period"
            elif tag == "option" and self.in_period_select:
                value = attrs.get("value", "")
                if value.isdigit():
                    self.period_options.append(int(value))
            elif tag == "button":
                self.has_submit = True
                name = attrs.get("name", "")
                if name:
                    self.current_button = (name, attrs.get("value", "1") or "1")

        def handle_endtag(self, tag):
            tag = tag.lower()
            if tag == "select":
                self.in_period_select = False
            elif tag == "button" and self.current_button:
                name, value = self.current_button
                self.data[name] = value
                self.current_button = None

    parser = FormParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:
        log(f"⚠️ 表单 HTML 解析异常: {exc}")
        return {}
    if parser.period_options:
        parser.data["period"] = str(max(parser.period_options))
    parser.data["__has_submit__"] = parser.has_submit
    return parser.data

def can_renew(page_html):
    """返回 True=页面看起来可续期，False=明确尚不可续期，None=页面异常/无法判断。"""
    if not page_html or len(page_html.strip()) < 100:
        return None
    lower = page_html.lower()
    if any(marker in lower for marker in ("just a moment", "cf-chl-", "turnstile", "checking your browser")):
        return None
    if any(marker in page_html for marker in ("ログイン", "ログアウト", "login_token")) and "延長" not in page_html:
        return None
    if "残り契約時間が4時間を切るまで" in page_html:
        return False
    # 页面结构发生变化时，不要把“限制提示消失”直接当成可续期。
    # period 用精确匹配（name="period" / <select name="period">），
    # 避免 JS 或注释里的 "period" 字样把异常页面误判为可续期。
    if re.search(r'name=["\']period["\']', page_html, re.IGNORECASE) or \
            "延長" in page_html or "action_game_freeplan_extend" in page_html:
        return True
    return None

def _dump_extend_debug(page_html):
    """延长页被 can_renew 判 None 时输出调试信息，帮助定位页面结构变化。

    逐项列出 can_renew 的判定标记命中情况、页面可见文本摘录，
    页面原文默认不落盘（含 login_token），DEBUG_DUMP_HTML=1 时才存
    extend_page_debug.html；主要靠日志摘录定位。
    """
    try:
        html = page_html or ""
        checks = [
            ("period字段", bool(re.search(r'name=["\']period["\']', html, re.IGNORECASE))),
            ("延長字样", "延長" in html),
            ("extend动作名", "action_game_freeplan_extend" in html),
            ("未到窗口文案", "残り契約時間が4時間を切るまで" in html),
            ("登录字样", any(m in html for m in ("ログイン", "ログアウト", "login_token"))),
            ("CF挑战标记", any(m in html.lower() for m in ("just a moment", "cf-chl-", "turnstile", "checking your browser"))),
        ]
        log(f"🧪 [调试] 延长页长度 {len(html)} 字符（解码 {_LAST_PAGE_ENCODING or '未知'}）；标记命中: " +
            "、".join(f"{name}={'有' if hit else '无'}" for name, hit in checks))
        text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        log(f"🧪 [调试] 延长页可见文本摘录: {text[:1200]}")
        # 原文含 login_token/隐藏字段，默认不落盘；DEBUG_DUMP_HTML=1 才写
        if os.environ.get("DEBUG_DUMP_HTML") == "1":
            try:
                Path("extend_page_debug.html").write_text(html, encoding="utf-8")
                log("🧪 [调试] 延长页原文已存 extend_page_debug.html")
            except Exception as e:
                log(f"🧪 [调试] 延长页原文保存失败: {e}")
    except Exception as e:
        log(f"🧪 [调试] 延长页调试输出失败: {e}")


def get_proxy():
    proxy = os.getenv("BROWSER_PROXY") or os.getenv("PROXY_HTTP_SERVER") or ""
    return proxy.strip()


# 代理死亡全局标记：任一链路确认代理不可用后置 True，
# 后续所有请求/浏览器直接跳过代理（一次确认，不再反复撞墙）。
_PROXY_DEAD = False


def _proxy_alive():
    """探测代理是否可用：必须走代理成功才算活着（失败返回 False）。

    仅在账号失败且尚未标记代理死亡时调用，用于区分"代理挂了"与"其他原因失败"，
    避免对密码错误/页面改版等非代理问题盲目重开浏览器。

    注意：必须打真实目标站（登录页），不能打 ipinfo.io 之类的中立站——
    中立站通不代表目标站通（代理活着但出口 IP 被目标站/CF 拦截时，
    中立站照样 200，会误判为"非代理问题"而错过直连重试）。
    """
    proxy = get_proxy()
    if not proxy:
        return True
    try:
        r = curl_requests.get(LOGIN_PAGE,
                              proxies={"http": proxy, "https": proxy},
                              impersonate="chrome", timeout=10)
        log(f"🔍 代理探测: 登录页 → HTTP {r.status_code}")
        return bool(r.ok)
    except Exception as e:
        log(f"⚠️ 代理健康检查失败: {e}")
        return False

def build_options(profile=None, use_proxy=True):
    co = ChromiumOptions()
    browser_path = os.getenv("BROWSER_PATH", "/usr/bin/google-chrome")
    if os.path.exists(browser_path):
        co.set_browser_path(browser_path)

    profile = profile or os.getenv("CHROME_PROFILE", "./chrome-profile")
    co.set_user_data_path(str(Path(profile).resolve()))

    proxy = get_proxy()
    if proxy and use_proxy:
        co.set_proxy(proxy)
        log(f"🌐 Chrome 代理: {proxy}")
    elif proxy and not use_proxy:
        log("🌐 Chrome 无代理（直连重试）")

    # GitHub Actions + Xvfb 下运行有头 Chrome。
    co.set_argument("--window-size=1920,1080")
    co.set_argument("--disable-dev-shm-usage")
    co.set_argument("--no-sandbox")
    # 2026-12-19: Chrome 159 + Xvfb 下禁用 GPU 会导致 WebGL 为 none，Turnstile 直接报 600010；
    # 用 SwiftShader 提供软件 WebGL（同时不再传 --disable-gpu），Turnstile 即可通过。
    co.set_argument("--enable-unsafe-swiftshader")
    co.set_argument("--use-angle=swiftshader")
    co.set_argument("--ignore-gpu-blocklist")
    co.set_argument("--enable-webgl")
    co.set_argument("--lang=ja-JP,ja,en-US,en")
    # 反自动化：禁用 webdriver 标记、自动化信息栏、默认浏览器检查（首访更接近真实用户）
    co.set_argument("--disable-blink-features=AutomationControlled")
    co.set_argument("--disable-infobars")
    co.set_argument("--no-first-run")
    co.set_argument("--no-default-browser-check")
    co.set_argument("--disable-sync")
    # 2026-12-24 (ref eooce): 禁止 WebRTC 走非代理 UDP，避免真实出口 IP 和代理 IP 不一致被 CF 风控
    co.set_argument("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    ua = os.getenv("BROWSER_UA", "")
    if ua:
        co.set_argument(f"--user-agent={ua}")
        log(f"🌐 Chrome UA: {ua[:80]}...")

    # 2026-12-24 speed-up: use eager load mode -> page.get() returns at DOMContentLoaded,
    # not waiting for all slow images/fonts; downstream code polls DOM anyway.
    try:
        _lm = os.getenv("CHROME_LOAD_MODE", "normal")
        co.set_load_mode(_lm)
        log(f"Chrome load_mode: {_lm}")
    except Exception as e:
        log(f"set_load_mode failed (ignored): {e}")

    return co

def wait_page(page, seconds=2):
    # 2026-12-24: 旧实现 page.wait.load_start(timeout=3) 在页面已经加载完时 (_is_loading=False)
    # 会白等满 3 秒才返回; 调用方之后本来就有轮询/等待, 这里只做短暂喘息, 不再等 load_start。
    if seconds and seconds > 0:
        time.sleep(seconds)

def safe_get(page, url, timeout=None, retries=2):
    """导航重试封装：慢站/CDP 超时或渲染器断开时在本账号内重试，
    不直接抛到 main 判整账号失败。timeout 语义与原 page.get 调用一致
    （None=不传、用页面默认超时；传值=原样透传）。"""
    last_exc = None
    for attempt in range(retries + 1):
        try:
            # 2026-12-24: DrissionPage get() default retry=3 -> 4 attempts x timeout! pass retry=0 (safe_get has its own retry loop)
            res = page.get(url, retry=0) if timeout is None else page.get(url, retry=0, timeout=timeout)
            if res is False:
                raise RuntimeError(f"page.get returned False: {url}")
            return res
        except Exception as e:
            last_exc = e
            if attempt < retries:
                log(f"⚠️ 导航失败（第 {attempt + 1} 次），2 秒后重试: {e}")
                time.sleep(2)
    raise last_exc

def save_debug(page, account_name, reason):
    out = Path(os.getenv("DEBUG_DIR", "debug"))
    out.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", account_name)
    try:
        page.get_screenshot(str(out / f"{safe}.png"), full_page=True)
    except Exception as e:
        log(f"⚠️ 截图失败: {e}")
    # 不保存原始 HTML：其中可能包含登录令牌、隐藏表单字段或会话相关内容。
    # 只记录不敏感的结构化诊断字段，方便排查问题。
    diag = {
        "reason": reason,
        "url": page.url,
        "time": now_str(),
        "title": "",
        "has_login_url": False,
        "has_password_field": False,
        "has_cf_markers": False,
        "has_turnstile": False,
    }
    try:
        diag["title"] = (page.title or "")[:200]
    except Exception:
        pass
    try:
        diag["has_login_url"] = "/xapanel/login" in page.url.lower()
    except Exception:
        pass
    try:
        diag["has_password_field"] = bool(page.ele('css:input[name="user_password"]'))
    except Exception:
        pass
    try:
        html = (page.html or "").lower()
        diag["has_cf_markers"] = any(
            m in html for m in ("just a moment", "cf-chl-", "turnstile", "checking your browser")
        )
        diag["has_turnstile"] = bool(page.run_js(
            "return !!(document.querySelector('.cf-turnstile, [data-sitekey], "
            "iframe[src*=\"challenges.cloudflare.com\"]'));"
        ))
    except Exception:
        pass
    (out / f"{safe}.txt").write_text(
        "\n".join(f"{k}={v}" for k, v in diag.items()) + "\n",
        encoding="utf-8"
    )

def looks_like_cloudflare(page):
    try:
        text = (page.html or "").lower()
    except Exception:
        # 慢站下渲染器可能卡死，读 HTML 的 CDP 调用会超时抛错（2026-10-23 12:00 轮实测）：
        # 读不到不等于 CF 页，按无标记处理，别让探测把整个账号打成致命异常。
        text = ""
    title = ""
    try:
        title = (page.title or "").lower()
    except Exception:
        pass
    markers = [
        "just a moment",
        "checking your browser",
        "verify you are human",
        "turnstile",
        "cf-chl-",
        "cloudflare",
    ]
    return any(x in text or x in title for x in markers)


def has_cloudflare_iframe(page):
    """有些挑战内容在 iframe 里，顶层 HTML 匹配不到字符串，需单独查 iframe/元素。"""
    try:
        r = page.run_js(
            "var f=document.querySelector('iframe[src*=\"challenges.cloudflare.com\"]');"
            "return !!f;"
        )
        if r:
            return True
    except Exception:
        pass
    return False


def _cloudflare_clear(page):
    """轮询判定 CF 挑战是否已清除：文本标记消失 且 无 challenges iframe 且 有 token 或无 turnstile 容器。"""
    if has_cloudflare_iframe(page):
        return False
    if looks_like_cloudflare(page):
        return False
    # 有 Turnstile 容器但还没 token，说明验证未完成
    try:
        tok = page.run_js(
            "var i=document.querySelector('input[name=\"cf-turnstile-response\"]');"
            "return (i&&i.value)||'';"
        )
        if not (isinstance(tok, str) and len(tok) > 20):
            has_ct = page.run_js("return !!document.querySelector('.cf-turnstile');")
            if has_ct:
                return False
    except Exception:
        pass
    return True


def _find_turnstile_rect(page):
    """找到 Turnstile 可点击区域，返回视口坐标 [x, y, w, h]；找不到返回 None。

    优先 iframe（checkbox 实际所在），其次 .cf-turnstile 容器，最后带 data-sitekey 的元素。
    """
    js = """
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
        rect = page.run_js(js)
        if rect and len(rect) == 4:
            return [float(v) for v in rect]
    except Exception:
        pass
    # 2026-12-24: JS 找不到时用 CDP DOM.getDocument(pierce=True) 穿透 closed shadow root 再找
    return _find_turnstile_rect_cdp(page)


def _find_turnstile_rect_cdp(page):
    """CDP 穿透 shadow root 查找 challenges.cloudflare.com iframe，返回视口坐标 [x,y,w,h]。"""
    try:
        doc = page.run_cdp('DOM.getDocument', depth=-1, pierce=True)
    except Exception:
        return None
    boxes = []

    def walk(n):
        try:
            if n.get('nodeName') == 'IFRAME':
                attrs = n.get('attributes') or []
                src = ''
                for i in range(0, len(attrs) - 1, 2):
                    if attrs[i] == 'src':
                        src = attrs[i + 1]
                if 'challenges.cloudflare.com' in src:
                    try:
                        m = page.run_cdp('DOM.getBoxModel', nodeId=n.get('nodeId'))['model']['border']
                        w = m[2] - m[0]
                        h = m[5] - m[1]
                        if w > 50 and h > 20:
                            boxes.append([m[0], m[1], w, h])
                    except Exception:
                        pass
            for c in (n.get('children') or []):
                walk(c)
            for c in (n.get('shadowRoots') or []):
                walk(c)
        except Exception:
            pass

    walk((doc or {}).get('root', {}))
    if not boxes:
        return None
    boxes.sort(key=lambda b: b[2] * b[3])
    b = boxes[0]
    try:
        sc = page.run_js("return [window.scrollX || 0, window.scrollY || 0];")
        b[0] -= sc[0]
        b[1] -= sc[1]
    except Exception:
        pass
    return [float(v) for v in b]


def _get_turnstile_token(page):
    """读取 cf-turnstile-response 隐藏域 token（存在且足够长才算通过）"""
    try:
        token = page.run_js(
            "var i=document.querySelector('input[name=\"cf-turnstile-response\"]');"
            "return (i&&i.value)||'';"
        )
        return token if isinstance(token, str) and len(token) > 20 else ""
    except Exception:
        return ""


def _click_turnstile_via_cdp(page, cx, cy):
    """CDP Input.dispatchMouseEvent 原生可信鼠标点击。"""
    try:
        page.run_cdp('Input.dispatchMouseEvent', type='mouseMoved', x=cx, y=cy)
        time.sleep(0.12)
        page.run_cdp('Input.dispatchMouseEvent', type='mousePressed', x=cx, y=cy,
                     button='left', buttons=1, clickCount=1)
        time.sleep(0.06)
        page.run_cdp('Input.dispatchMouseEvent', type='mouseReleased', x=cx, y=cy,
                     button='left', buttons=0, clickCount=1)
        return True
    except Exception as e:
        log(f"⚠️ CDP 点击失败: {e}")
        return False


def _click_turnstile_via_xdotool(page, cx, cy):
    """OS 级真实鼠标点击 (xdotool)，视口坐标换算成屏幕坐标（含窗口边框高度）。"""
    import subprocess
    import shutil
    if not shutil.which("xdotool"):
        return False
    try:
        wi = page.run_js("return [window.screenX || 0, window.screenY || 0, window.outerHeight || 0, window.innerHeight || 0];")
        sx, sy, oh, ih = [int(v or 0) for v in wi]
        bar = max(0, oh - ih)
        ax = int(cx) + sx
        ay = int(cy) + sy + bar
        subprocess.run(["xdotool", "mousemove", "--sync", str(ax), str(ay)], timeout=3, stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        r = subprocess.run(["xdotool", "click", "1"], timeout=3, stderr=subprocess.DEVNULL)
        log(f"🖱️ xdotool OS级点击 Turnstile ({ax},{ay}) rc={r.returncode}")
        return r.returncode == 0
    except Exception as e:
        log(f"⚠️ xdotool 点击失败: {e}")
        return False


def _click_turnstile(page, rect, tier=0):
    """点击 Turnstile checkbox：取 iframe/容器中心点，而非固定偏移。
    多策略轮换 (2026-12-24 参考 eooce 新版): 0=DrissionPage actions, 1=CDP 原生鼠标事件, 2=xdotool OS 级点击。"""
    x, y, w, h = rect
    cx = x + min(max(24, w * 0.14), 56)  # Turnstile 复选框中心
    cy = y + max(20, h / 2)
    tier = int(tier) % 3
    names = {0: "actions", 1: "CDP Input", 2: "xdotool OS"}
    log(f"🎯 点击 Turnstile ({int(cx)},{int(cy)}) 方式={names[tier]}...")
    # 只点一次：连续双击会被 Turnstile 当成异常交互，触发“セキュリティチェックに失敗しました”
    ok = False
    if tier == 1:
        ok = _click_turnstile_via_cdp(page, cx, cy)
    elif tier == 2:
        ok = _click_turnstile_via_xdotool(page, cx, cy)
    if not ok:
        page.actions.move_to((cx, cy)).click()
    time.sleep(0.8)


_WEBGL_PROBE_DONE = False

def _log_browser_probe(page):
    """每次运行记一次浏览器探针：webgl=none 是 Turnstile 600010 的已知原因。"""
    global _WEBGL_PROBE_DONE
    if _WEBGL_PROBE_DONE:
        return
    _WEBGL_PROBE_DONE = True
    try:
        raw = page.run_js(r"""
        return (function(){
          var out = {webgl: 'none', webdriver: !!navigator.webdriver, ua: navigator.userAgent || '', tz: ''};
          try { out.tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch(e) {}
          try {
            var c = document.createElement('canvas');
            var g = c.getContext('webgl') || c.getContext('experimental-webgl');
            if (g) {
              var d = g.getExtension('WEBGL_debug_renderer_info');
              out.webgl = d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : (g.getParameter(g.RENDERER) || 'ok');
            }
          } catch(e) { out.webgl = 'error:' + e; }
          return JSON.stringify(out);
        })();
        """)
        info = json.loads(raw) if isinstance(raw, str) else (raw or {})
        webgl = str(info.get('webgl', 'unknown'))
        ua = str(info.get('ua', ''))
        m = re.search(r'Chrome/([0-9.]+)', ua)
        chrome_ver = m.group(1) if m else '?'
        log(f"🧪 浏览器探针: Chrome {chrome_ver} | webgl={webgl} | webdriver={info.get('webdriver')} | tz={info.get('tz', '')}")
        if not webgl or webgl.lower() in ('none', 'unknown') or webgl.lower().startswith('error'):
            log("⚠️ WebGL 不可用：Turnstile 可能报 600010，请检查 --enable-unsafe-swiftshader / --use-angle=swiftshader")
    except Exception as e:
        log(f"⚠️ 浏览器探针失败: {e}")

def handle_turnstile(page):
    """Turnstile 坐标点击（xmgame 需要）。

    流程：已有 token → 直接通过；否则定位可点击区域 → 轮询等待 widget
    真正就绪（Turnstile JS API + iframe）→ 点击 → 轮询等待 token 出现 /
    挑战消失（不再固定等待 3 秒）。
    """
    log("🤖 检查 Turnstile...")
    _log_browser_probe(page)
    if _get_turnstile_token(page):
        log("✅ Turnstile 已通过（有 token）")
        return True

    # 登录页未必每次都会出现 Turnstile。没有挑战控件时应继续正常登录，
    # 而不是把“找不到验证码”误判为验证失败。
    try:
        challenge_present = bool(page.run_js(
            "return !!(document.querySelector('.cf-turnstile, [data-sitekey], "
            "iframe[src*=\"challenges.cloudflare.com\"]') || "
            "document.title.toLowerCase().includes('just a moment') || "
            "document.body.innerText.toLowerCase().includes('checking your browser'));"
        ))
    except Exception:
        challenge_present = has_cloudflare_iframe(page) or looks_like_cloudflare(page)
    if not challenge_present:
        log("ℹ️ 当前页面未发现 Turnstile 控件，继续正常流程")
        return True

    miss_streak = 0  # 连续找不到容器的次数；连续 2 次直接走失败路径（省最坏 45s/账号）
    for attempt in range(3):
        if attempt > 0 and _get_turnstile_token(page):
            # 上一轮点击可能已生效只是 token 来得慢：先确认，避免对已验证的 widget 重复点击
            log("✅ Turnstile 验证通过")
            return True
        rect = None
        for _ in range(15):
            rect = _find_turnstile_rect(page)
            if rect:
                break
            time.sleep(1)
        if not rect:
            miss_streak += 1
            log(f"⚠️ 第 {attempt+1} 次没找到 Turnstile 容器")
            if miss_streak >= 2:
                log("⚠️ 连续 2 次找不到 Turnstile 容器，提前放弃")
                break
            continue
        miss_streak = 0

        # 容器出现在 DOM 里 ≠ widget 可交互：iframe 的 JS 可能还在初始化，
        # 此时点击会被吞掉（表现为"第一次必失败、第二次必成功"）。
        # 就绪检测必须与点击同语义：直接复用 _find_turnstile_rect（完整 fallback
        # 链 + 尺寸检查），能拿到可点 rect 才算就绪；最多等 10 秒。
        # （教训：之前只查 iframe 的探针与点击走的不是同一条链，在此站点永远
        # false，白等 10 秒。）
        widget_ready = False
        for _ in range(20):
            try:
                widget_ready = bool(_find_turnstile_rect(page))
            except Exception:
                widget_ready = False
            if widget_ready:
                break
            time.sleep(0.5)
        if widget_ready:
            time.sleep(2)  # 就绪后再稳 2 秒
        else:
            log("⚠️ Turnstile widget 10 秒未就绪，仍尝试点击")
        rect_fresh = _find_turnstile_rect(page)
        if rect_fresh:
            rect = rect_fresh

        _click_turnstile(page, rect, tier=attempt)

        # 轮询：默认最多 30 秒（TURNSTILE_TOKEN_POLL_SECONDS 可调），每 1 秒查一次 token；
        # token 出现即成功；challenges iframe 消失（挑战结束）时多等 2 秒确认 token。
        # （2026-10-11 教训：曾尝试首轮短轮询 10 秒"快速失败"，但若第一次点击启动
        # 的是个慢挑战，10 秒掐断重点击可能打断它，导致连挂；已回滚为统一 30 秒。
        # 不对称风险：短轮询最多省 20 秒，打断的代价是 5 连挂。）
        # 前两次若 10 秒没出 token，快速补点一次；最后一次沿用较长轮询
        poll_seconds = int(os.getenv("TURNSTILE_TOKEN_POLL_SECONDS", "30")) if attempt >= 2 else 10
        token = ""
        for _ in range(poll_seconds):
            token = _get_turnstile_token(page)
            if token:
                break
            # 挑战 iframe 消失且 Turnstile 容器消失 → 挑战大概率已结束
            if not has_cloudflare_iframe(page):
                has_ct = False
                try:
                    has_ct = bool(page.run_js("return !!document.querySelector('.cf-turnstile');"))
                except Exception:
                    pass
                if not has_ct:
                    time.sleep(2)
                    token = _get_turnstile_token(page)
                    if token:
                        break
            time.sleep(1)
        if token:
            # 刚拿到 token 时可能被 CF 重置，再确认一次稳定
            time.sleep(1)
            if _get_turnstile_token(page):
                log("✅ Turnstile 验证通过")
                return True

        log(f"⏳ 第 {attempt+1} 次轮询未通过，重试...")

    log("❌ Turnstile 3 次均未通过")
    try:
        debug_dir = os.getenv("DEBUG_DIR", "./debug")
        os.makedirs(debug_dir, exist_ok=True)
        page.get_screenshot(path=os.path.join(debug_dir, "turnstile_fail.png"))
        log("📸 已保存 turnstile_fail.png")
    except Exception as e:
        log(f"⚠️ 截图失败: {e}")
    return False

def wait_for_challenge(page, account_name):
    """等待 Cloudflare 挑战自动完成 / 人工处理。

    改进点：
    1) 不只查顶层文本，还查 challenges.cloudflare.com iframe；
    2) 轮询间隔 2s，按 TURNSTILE_WAIT_SECONDS 控制总时长；
    3) 挑战期间若出现 Turnstile 容器，自动点击（处理"先 JS 挑战、后 Turnstile"的两段式流程）。
    """
    if not (looks_like_cloudflare(page) or has_cloudflare_iframe(page)):
        return True

    log("🛡️ 检测到 Cloudflare/Turnstile 页面。")
    log("ℹ️ 本程序不会破解或绕过验证码。")
    log("ℹ️ 如果挑战能由正常浏览器自动完成，将继续等待。")

    timeout = int(os.getenv("TURNSTILE_WAIT_SECONDS", "45"))
    end = time.time() + timeout
    clicks = 0            # 已点击次数（最多 3 次）
    last_click_at = 0.0   # 上次点击时间戳
    while time.time() < end:
        time.sleep(1)
        # 出现 Turnstile checkbox 且（尚未点击 / 点击后 10s token 仍未出现）→ 自动点击
        # 处理"点歪了 / token 被 CF 重置"的情况
        rect = _find_turnstile_rect(page)
        token_ok = bool(_get_turnstile_token(page))
        need_click = rect and (clicks == 0 or (not token_ok and time.time() - last_click_at >= 10))
        if need_click and clicks < 3:
            _click_turnstile(page, rect, tier=clicks)
            clicks += 1
            last_click_at = time.time()
            continue
        if _cloudflare_clear(page):
            log("✅ Cloudflare 页面已通过/消失")
            return True

    save_debug(page, account_name, "cloudflare_challenge_timeout")
    log(f"❌ Cloudflare 挑战在 {timeout}s 内未完成")
    return False

def find_input(page, name):
    try:
        return page.ele(f'css:input[name="{name}"]')
    except Exception:
        return None

def find_button(page, names):
    for name in names:
        try:
            ele = page.ele(f'css:input[name="{name}"]')
            if ele:
                return ele
        except Exception:
            pass
        try:
            ele = page.ele(f'css:button[name="{name}"]')
            if ele:
                return ele
        except Exception:
            pass
    return None

def click_first_action(page):
    try:
        ele = page.ele('css:input[name^="action_"]')
        if ele:
            ele.click()
            return True
    except Exception:
        pass
    try:
        ele = page.ele('css:button[name^="action_"]')
        if ele:
            ele.click()
            return True
    except Exception:
        pass
    return False

def is_busy_page(page):
    """官网拥挤页（busy.php）：访问集中时管理画面会被顶替成这张页，
    页面本身即要求稍后再试。URL 或标题/正文命中「アクセスが集中」即判定。"""
    try:
        if "busy.php" in (page.url or "").lower():
            return True
    except Exception:
        pass
    try:
        return bool(page.run_js(
            "return document.title.includes('アクセスが集中') || "
            "(document.body && document.body.innerText.includes('アクセスが集中'));"
        ))
    except Exception:
        return False


def wait_login_ready(page, budget=None):
    """慢站适配：导航返回不等于登录表单已渲染（2026-10-23 晨实测页面数分钟仍空白）。
    轮询等 memberid 输入框出现，最长 budget 秒（LOGIN_READY_WAIT_SECONDS 可调，默认 240），
    每 30 秒报一次已等时长。若文档已 complete 且持续 45 秒无表单、无挑战痕迹，
    判定为坏页（维护页等）提前结束，不空烧整个预算。"""
    if budget is None:
        budget = int(os.environ.get("LOGIN_READY_WAIT_SECONDS", "240"))
    start = time.time()
    empty_complete_since = None
    last_heartbeat = 0
    busy_since = None
    while time.time() - start < budget:
        try:
            if page.ele('css:input[name="memberid"]', timeout=2):
                return True
        except Exception:
            pass
        if is_busy_page(page):
            # 拥挤页是官方限流，不是坏页：不走 complete 早停，持续 45 秒重载一次
            empty_complete_since = None
            if busy_since is None:
                busy_since = time.time()
                log("🚧 登录页被官网拥挤页（busy）顶替，等待后重载…")
            elif time.time() - busy_since >= 45:
                busy_since = None
                try:
                    safe_get(page, LOGIN_PAGE)
                    wait_page(page, 1)
                except Exception:
                    pass
            time.sleep(1)
            continue
        busy_since = None
        try:
            state = page.run_js(
                "return [document.readyState, !!document.querySelector("
                "'.cf-turnstile, [data-sitekey], iframe[src*=\"challenges.cloudflare.com\"]')];"
            )
            complete = bool(state) and state[0] == "complete"
            challenged = bool(state) and bool(state[1])
        except Exception:
            complete, challenged = False, False
        if complete and not challenged:
            if empty_complete_since is None:
                empty_complete_since = time.time()
            elif time.time() - empty_complete_since >= 45:
                log("⚠️ 页面已加载完成但持续无登录表单，判定为坏页")
                return False
        else:
            empty_complete_since = None
        waited = int(time.time() - start)
        if waited - last_heartbeat >= 30:
            last_heartbeat = waited
            log(f"⏳ 登录页仍在加载，已等 {waited} 秒…")
        time.sleep(1)
    try:
        return bool(page.ele('css:input[name="memberid"]', timeout=2))
    except Exception:
        return False


def browser_login(page, account):
    divider(f"🔐 登录 {account['name']} 服务器")
    _t_start = time.time()
    # 2026-12-24: 登录页慢的时候 30s 默认超时会 3 连挂 (run 51587050282); 放宽到 60s
    safe_get(page, LOGIN_PAGE, timeout=60)
    wait_page(page, 1)

    if not wait_login_ready(page):
        save_debug(page, account["name"], "login_page_not_ready")
        log("❌ 登录页长时间未渲染出表单")
        return False
    log(f"⏱ 首次加载登录页+等表单: {time.time()-_t_start:.1f}s")

    # 打开页面后先刷新一次：首访已把 CF cookie/会话种进 Chrome profile，
    # 二次加载以回访者身份进入、更容易过 Turnstile（2026-11-04 定）
    log("🔄 刷新登录页...")
    _t_refresh = time.time()
    try:
        safe_get(page, LOGIN_PAGE, timeout=60)
        wait_page(page, 1)
    except Exception as e:
        log(f"⚠️ 预刷新失败: {e}")
    if not wait_login_ready(page):
        save_debug(page, account["name"], "login_page_not_ready")
        log("❌ 登录页长时间未渲染出表单")
        return False
    log(f"⏱ 刷新登录页+等表单: {time.time()-_t_refresh:.1f}s")

    # xmgame 需要手动点 Turnstile（已处理，无需再 wait_for_challenge）。
    # 每轮最多 3 次；3 次不过多半是坏抽签会话，兜底刷新一次换会话再试一轮。
    try:
        page.actions.move_to((6, 6)).click()  # 先点空白处让页面获得焦点
        time.sleep(0.4)
    except Exception:
        pass
    if not handle_turnstile(page):
        log("❌ Turnstile 未通过")
        return False

    uniqid = find_input(page, "uniqid")
    memberid = find_input(page, "memberid")
    password = find_input(page, "user_password")

    if not memberid or not password:
        save_debug(page, account["name"], "login_form_not_found")
        log("❌ 未找到登录表单")
        return False

    if uniqid:
        log("✅ 找到 uniqid")
    memberid.input(account["email"])
    password.input(account["password"])

    submit = find_button(page, ["action_user_login", "service_login"])
    if not submit:
        # 某些页面提交按钮没有 name，尝试普通 submit。
        try:
            submit = page.ele('css:input[type="submit"]')
        except Exception:
            submit = None

    if not submit:
        save_debug(page, account["name"], "login_submit_not_found")
        log("❌ 未找到登录按钮")
        return False

    _t_submit = time.time()
    submit.click()
    wait_page(page, 1)

    if not wait_for_challenge(page, account["name"]):
        return False

    # 登录成功的标志：URL 离开 login 路径（进入 xapanel/myaccount 等），
    # 且页面不再有密码输入框。原逻辑要求 URL 同时含 login 和 myaccount，
    # 两个条件矛盾，实际上永远不会触发，形同虚设。
    # 慢站适配：提交后后端可能长时间不响应、页面卡住读不到（CDP 超时），
    # 瞬时判定会冤杀慢登录：轮询等页面落定，最长 LOGIN_SETTLE_WAIT_SECONDS
    # 秒（默认 150），期间读不到一律按未落定继续等，每 30 秒报一次进度。
    settle_budget = int(os.environ.get("LOGIN_SETTLE_WAIT_SECONDS", "150"))
    settle_start = time.time()
    settle_heartbeat = 0
    still_on_login = True
    has_password_field = True
    last_url = ""
    while True:
        try:
            last_url = page.url or ""
            still_on_login = "/xapanel/login" in last_url.lower()
        except Exception:
            still_on_login = True
        try:
            has_password_field = bool(page.ele('css:input[name="user_password"]', timeout=1))
        except Exception:
            has_password_field = True
        if not still_on_login and not has_password_field:
            break
        waited = time.time() - settle_start
        if waited >= settle_budget:
            break
        if waited - settle_heartbeat >= 30:
            settle_heartbeat = waited
            log(f"⏳ 登录提交后等待页面落定，已等 {int(waited)} 秒…")
        time.sleep(1)
    log(f"⏱ 提交登录→页面落定: {time.time()-_t_submit:.1f}s")
    if still_on_login or has_password_field:
        save_debug(page, account["name"], "login_may_have_failed")
        log(f"❌ 登录后仍停留在登录页面（URL: {last_url}）")
        return False

    log("✅ 浏览器登录完成")
    return True

def _get_server_id_http(page):
    """HTTP 快速读取面板 index 页中的 jumpvps 服务器 ID（cf_clearance 有效期内秒开）。"""
    _init_http_cookies(page)
    try:
        r = _http_request("GET", XMGAME_INDEX_URL)
        html = r.text or ""
        if _resp_blocked_by_cf(html):
            return None
        m = re.search(r"/xapanel/xmgame/jumpvps/\?id=(\d+)", html)
        if m:
            return m.group(1)
        m2 = re.search(r"jumpvps/\?id=(\d+)", html)
        return m2.group(1) if m2 else None
    except Exception as e:
        log(f"⚠️ HTTP 读取面板 index 异常: {e}")
        return None


def get_server_id(page):
    # 1. 当前页面直接找（浏览器登录后页面通常已含 jumpvps 链接，零等待）
    m = re.search(r"/xapanel/xmgame/jumpvps/\?id=(\d+)", page.html or "")
    if m:
        log(f"🔎 jumpvps id={m.group(1)} (当前页 HTML 直接命中)")
        return m.group(1)

    # 2. HTTP 快速模式：浏览器已登录+已过盾，直接请求面板 index
    _t_sid = time.time()
    sid = _get_server_id_http(page)
    if sid:
        log(f"🔎 jumpvps id={sid} (HTTP 面板 index, {time.time()-_t_sid:.1f}s)")
        return sid
    log(f"⚠️ HTTP 面板 index 未取到 jumpvps id ({time.time()-_t_sid:.1f}s)，回退浏览器加载")

    # 3. 回退：浏览器加载面板 index
    safe_get(page, XMGAME_INDEX_URL, timeout=45)
    wait_page(page, 1)

    if not wait_for_challenge(page, "xgame-index"):
        return None

    try:
        links = page.eles('css:a[href*="/xapanel/xmgame/jumpvps/"]')
        for link in links:
            href = link.attr("href") or ""
            m = re.search(r"[?&]id=(\d+)", href)
            if m:
                return m.group(1)
    except Exception:
        pass

    m = re.search(r"/xapanel/xmgame/jumpvps/\?id=(\d+)", page.html or "")
    return m.group(1) if m else None

def open_game(page, account_name):
    _t_open = time.time()
    server_id = get_server_id(page)
    if not server_id:
        save_debug(page, account_name, "jumpvps_not_found")
        log("❌ 未找到 jumpvps")
        return False
    log(f"⏱ 取 server id: {time.time()-_t_open:.1f}s")

    jump_url = f"{BASE_URL}/xapanel/xmgame/jumpvps/?id={server_id}"

    # 面板会话必须由真实浏览器执行 jumpvps 一次性表单才能建立（HTTP 模拟拿不到
    # 页面 JS 种的会话状态，会导致后续期限读取失败）。已过盾后加载只需数秒。
    _t_jump = time.time()
    # 2026-12-24: 试过对 jumpvps 用 eager 加载模式 → page.get 1.7s 就返回, 但表单还没渲染出来(要等 load),
    # 点不到提交、面板会话没建立 → read_info 解析失败。已回退 normal, 只能等页面 load 完(表单自动提交+跳面板都在 load 期间发生)。
    safe_get(page, jump_url, timeout=45)
    wait_page(page, 1)
    log(f"⏱ jumpvps 页面 page.get: {time.time()-_t_jump:.1f}s")

    if not wait_for_challenge(page, account_name):
        return False

    # 2026-12-24: jumpvps 常在 load 期间就自动提交并跳到面板了, 此时页面已无表单,
    # 再 page.ele('css:form input[type="submit"]', timeout=5) 会白等 5 秒。
    try:
        already_left = "jumpvps" not in (page.url or "").lower()
    except Exception:
        already_left = False

    clicked = False
    if already_left:
        log("ℹ️ jumpvps 已自动提交跳转到面板(当前不在 jumpvps 页), 跳过点表单")
    else:
        # jumpvps 页面通常会提交一次性登录表单。
        # 优先点击表单的 submit；如果页面自动跳转则直接继续。
        try:
            submit = page.ele('css:form input[type="submit"]', timeout=5)
            if submit:
                submit.click()
                clicked = True
        except Exception:
            pass

    if clicked:
        wait_page(page, 1)
        # 点击后等 URL 离开 jumpvps (最多 15 秒)
        try:
            for _ in range(30):
                if "jumpvps" not in (page.url or "").lower():
                    break
                time.sleep(0.5)
        except Exception:
            pass
        try:
            if "jumpvps" in (page.url or "").lower():
                log("⚠️ 点击提交后仍在 jumpvps 页上, 可能提交未成功")
        except Exception:
            pass

    log(f"⏱ jumpvps 提交→面板 URL: {time.time()-_t_jump:.1f}s (open_game 总 {time.time()-_t_open:.1f}s)")
    if "xmgame" not in page.url.lower() and "secure.xserver.ne.jp" not in page.url.lower():
        save_debug(page, account_name, "unexpected_game_redirect")
        log(f"⚠️ 游戏面板跳转地址异常: {page.url}")

    # 浏览器已真实加载面板（可能种了新 cookie），重置 HTTP 快速模式以便下次从浏览器取最新 cookie
    global _HTTP_INIT, _HTTP_COOKIES
    _HTTP_INIT = False
    _HTTP_COOKIES = {}
    log("✅ 游戏面板页面已打开")
    return True

def _read_info_http(page):
    _init_http_cookies(page)
    try:
        r = _http_request("GET", INFO_URL)
        _fix_response_encoding(r)
        html = r.text or ""
        if _resp_blocked_by_cf(html):
            return None
        info = parse_remaining(html)
        # 解析不出有效期限（非期限页/登录页/错误页）同样视为失败，让调用方回退浏览器
        if info is None or (info[0] < 0 and info[1] < 0 and not info[3]):
            return None
        return info
    except Exception as e:
        log(f"⚠️ HTTP 读取期限异常: {e}")
        return None


def read_info(page):
    # 优先 HTTP 快速模式（秒读期限）；被 CF 拦或解析失败再回退浏览器
    info = _read_info_http(page)
    if info is not None:
        return info

    # 回退浏览器前重置 HTTP cookie 字典，下次从浏览器取最新 cookie（浏览器会话更完整）
    global _HTTP_INIT, _HTTP_COOKIES
    _HTTP_INIT = False
    _HTTP_COOKIES = {}

    safe_get(page, INFO_URL)
    wait_page(page, 1)

    if not wait_for_challenge(page, "game-info"):
        return None

    try:
        html = page.html or ""
    except Exception:
        html = ""
    info = parse_remaining(html)
    # 期限页被拥挤页顶替时解析必然失败：按官网要求等 60 秒重载，最多 3 次
    busy_tries = 0
    while (info is None or (info[0] < 0 and info[1] < 0 and not info[3])) \
            and busy_tries < 3 and is_busy_page(page):
        busy_tries += 1
        log(f"🚧 期限页被官网拥挤页（busy）顶替，等待 60 秒后重载（第 {busy_tries} 次）…")
        time.sleep(60)
        safe_get(page, INFO_URL)
        wait_page(page, 1)
        if not wait_for_challenge(page, "game-info"):
            return None
        try:
            html = page.html or ""
        except Exception:
            html = ""
        info = parse_remaining(html)
    return info

def get_browser_ua(page):
    """从当前浏览器读取真实 UA，保证后续 requests 与浏览器指纹一致（避免 CF 二次验证）"""
    try:
        ua = page.run_js("return navigator.userAgent;")
        if isinstance(ua, str) and ua.strip():
            return ua.strip()
    except Exception:
        pass
    return ""


# 同一账号内 HTTP 快速模式共享的 cookie 字典：
# 浏览器登录后 cookie + 响应 Set-Cookie 全部自维护，避免 curl_cffi jar 覆盖显式 header 的行为。
# 每个账号开始时由 run_account 重置，避免账号间 cookie 交叉。
_HTTP_INIT = False
_HTTP_COOKIES = {}  # name -> value
_HTTP_UA = ""       # 浏览器真实 UA，随账号重置


def _proxies_dict():
    proxy = get_proxy()
    return {"http": proxy, "https": proxy} if proxy else {}


def _cookie_header():
    return "; ".join(f"{k}={v}" for k, v in _HTTP_COOKIES.items())


def _update_cookies_from_response(r):
    """把响应的 Set-Cookie 合并进自维护 cookie 字典（兼容多 Set-Cookie）。"""
    try:
        set_cookies = r.headers.get_list("set-cookie")
    except Exception:
        set_cookies = None
    if not set_cookies:
        raw = r.headers.get("set-cookie")
        set_cookies = [raw] if raw else []
    for sc in set_cookies:
        pair = sc.split(";", 1)[0].strip()
        if "=" in pair:
            k, v = pair.split("=", 1)
            _HTTP_COOKIES[k.strip()] = v.strip()


def _init_http_cookies(page):
    """首次（或账号重置后）从浏览器 cookie/UA 初始化自维护字典。"""
    global _HTTP_INIT, _HTTP_COOKIES, _HTTP_UA
    if not _HTTP_INIT:
        _HTTP_INIT = True
        _HTTP_COOKIES = {}
        _HTTP_UA = get_browser_ua(page) or ""
        try:
            for ck in page.cookies():
                if ck.get("name"):
                    _HTTP_COOKIES[ck["name"]] = ck["value"]
        except Exception:
            pass


def _http_request(method, url, *, data=None, headers=None, timeout=20):
    """函数式 curl_cffi 请求（每请求独立 TLS 指纹，无 jar 干扰）+ 自维护 cookie。

    代理失效回退：走代理时连接层抛异常 → 标记代理死亡 → 清除代理直连重试一次；
    已标记死亡后直接跳过代理（不再撞墙）。
    """
    global _PROXY_DEAD
    proxies = {} if _PROXY_DEAD else _proxies_dict()
    h = dict(headers or {})
    h["Cookie"] = _cookie_header()
    if _HTTP_UA:
        h.setdefault("User-Agent", _HTTP_UA)
    try:
        if method == "POST":
            r = curl_requests.post(url, headers=h, data=data, impersonate="chrome",
                                   timeout=timeout, proxies=proxies)
        else:
            r = curl_requests.get(url, headers=h, impersonate="chrome",
                                  timeout=timeout, proxies=proxies)
    except Exception as e:
        if proxies:
            _PROXY_DEAD = True
            log(f"⚠️ HTTP 快速模式代理失败（{e}），标记代理死亡，清除代理直连重试...")
            proxies = {}
            if method == "POST":
                r = curl_requests.post(url, headers=h, data=data, impersonate="chrome",
                                       timeout=timeout)
            else:
                r = curl_requests.get(url, headers=h, impersonate="chrome",
                                      timeout=timeout)
        else:
            raise
    _update_cookies_from_response(r)
    return r


def _resp_blocked_by_cf(text):
    """续期请求若被 CF 拦截，响应是挑战页而非表单页。识别后不要误判为'非续期窗口'。"""
    if not text:
        return False
    t = text.lower()
    return any(m in t for m in ("just a moment", "cf-chl-", "turnstile", "checking your browser"))


def _mask_url(url):
    """脱敏 URL 中的敏感片段（如 telegram bot token），避免打进日志。"""
    return re.sub(r"(api\.telegram\.org/bot)[^/]+", r"\1<masked>", str(url))


def _request_retry(session, method, url, *, retries=2, impersonate="chrome", **kwargs):
    """带简单重试的 HTTP 请求：对 5xx / 超时 / 连接错误自动重试 retries 次。

    统一使用 curl_cffi（模拟 Chrome 真实 TLS 指纹，降低被 Cloudflare 拦截概率）。
    session 传 curl_cffi Session 用会话（保留 cookie/UA）；传 None 用裸请求（同样带指纹）。
    """
    for attempt in range(retries + 1):
        try:
            if session is None:
                r = curl_requests.request(method, url, impersonate=impersonate, **kwargs)
            else:
                r = getattr(session, method.lower())(url, **kwargs)
            if r.ok or r.status_code < 500 or attempt >= retries:
                return r
            log(f"⚠️ {method} {_mask_url(url)} HTTP {r.status_code}，重试 {attempt + 1}/{retries}...")
        except Exception as e:
            if attempt >= retries:
                raise
            log(f"⚠️ {method} {_mask_url(url)} 异常: {e}，重试 {attempt + 1}/{retries}...")
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{method} {_mask_url(url)} 重试后仍失败")


def _request_proxy_fallback(session, method, url, *, retries=2, **kwargs):
    """带代理失效回退的请求：优先走配置代理（retries 次），连接层失败后清代理直连重试一次。

    已标记代理死亡（_PROXY_DEAD）时直接跳过代理直连。代理异常属于基础设施故障，
    直连重试不会破坏 cookie/UA 一致性（header 仍原样携带）。
    """
    global _PROXY_DEAD
    if not get_proxy() or _PROXY_DEAD:
        kwargs = dict(kwargs)
        kwargs.pop("proxies", None)
        return _request_retry(session, method, url, retries=retries, **kwargs)
    try:
        return _request_retry(session, method, url, retries=retries, **kwargs)
    except Exception as e:
        _PROXY_DEAD = True
        log(f"⚠️ {method} {_mask_url(url)} 代理请求失败（{e}），标记代理死亡，清除代理直连重试...")
        kwargs = dict(kwargs)
        kwargs.pop("proxies", None)
        return _request_retry(session, method, url, retries=1, **kwargs)


# 最近一次续期页面的实际解码编码（_fix_response_encoding 写入，调试输出用）
_LAST_PAGE_ENCODING = ""


def _fix_response_encoding(r):
    """按页面字节定解码编码，不再写死 EUC-JP。

    站点页面已改 UTF-8，写死 EUC-JP 会把日文解成乱码，can_renew 的日文标记
    （延長／残り契約時間／ログイン）随之全部失效（20261125a 实测：延长页判 None、
    调试摘录全是乱码）。依次用 utf-8 / euc-jp / shift_jis 严格解码 r.content，
    第一个能无错解出的就是页面真实编码；都失败时兜底 utf-8。
    """
    global _LAST_PAGE_ENCODING
    try:
        raw = r.content or b""
    except Exception:
        raw = b""
    for enc in ("utf-8", "euc-jp", "shift_jis"):
        try:
            raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        r.encoding = enc
        _LAST_PAGE_ENCODING = enc
        return
    r.encoding = "utf-8"
    _LAST_PAGE_ENCODING = "utf-8(兜底)"


def _renew_step(session, method, url, label, headers, data=None, proxies=None,
                merge_cf=False, cf_msg=None):
    """续期流程通用一步：fallback 请求 → 按字节定编码 → 状态/CF 检查。

    成功返回 response；失败打日志并返回 None（调用方直接 return False）。
    请求异常（直连也失败）直接抛出，由 submit_renewal 的 except 统一处理（与原行为一致）。
    label: 日志中的步骤名，如 "延长页"。
    merge_cf: True 时把"状态异常"与"CF 拦截"合并为一条日志（确认页风格）。
    cf_msg: CF 拦截时的自定义日志；不传则用默认格式。
    """
    if method == "GET":
        r = _request_proxy_fallback(session, "GET", url, headers=headers, timeout=20, proxies=proxies)
    else:
        r = _request_proxy_fallback(session, "POST", url, headers=headers, data=data, timeout=20, proxies=proxies)
    _fix_response_encoding(r)
    if merge_cf:
        if not r.ok or _resp_blocked_by_cf(r.text):
            log(f"❌ [续期] {label}异常 HTTP {r.status_code}")
            return None
    else:
        if not r.ok:
            log(f"❌ [续期] {label} HTTP {r.status_code}")
            return None
        if _resp_blocked_by_cf(r.text):
            log(cf_msg or f"❌ [续期] {label}被 Cloudflare 拦截（cookie 未通过校验）")
            return None
    return r


def submit_renewal(page, account_name):
    """混合模式：浏览器已过 Cloudflare，取 cookie 后用 requests 走表单续期"""
    log("🔄 [续期] 从浏览器提取 cookie...")
    try:
        browser_cookies = page.cookies()
        cookie_dict = {ck["name"]: ck["value"] for ck in browser_cookies}
        log(f"🔄 [续期] 拿到 {len(cookie_dict)} 个 cookie")
    except Exception as e:
        log(f"❌ [续期] 取 cookie 失败: {e}")
        return False

    # 关键：UA 与浏览器一致，减少 CF 对"网页过盾但 API 请求 UA 不同"的怀疑
    real_ua = get_browser_ua(page) or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    # curl_cffi + impersonate=chrome：模拟 Chrome 真实 TLS 指纹，续期 HTTP 层不再用
    # requests（其 TLS 指纹与浏览器差异明显，更容易被 Cloudflare 二次拦截）
    session = curl_requests.Session(impersonate="chrome")
    session.headers.update({
        "User-Agent": real_ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    })
    # 浏览器 cookie 以 Cookie header 直接携带（curl_cffi 的 cookie API 与 requests 有差异，
    # 手动 header 最可控；单一站点场景完全够用）
    cookie_header = "; ".join(
        f"{ck['name']}={ck['value']}" for ck in browser_cookies if ck.get("name")
    )
    if cookie_header:
        session.headers.update({"Cookie": cookie_header})

    proxy = get_proxy()
    proxies = {"http": proxy, "https": proxy} if proxy else {}

    try:
        log("🔄 [续期] GET 延长页面...")
        r = _renew_step(session, "GET", EXTEND_URL, "延长页",
                        headers={"referer": INFO_URL}, proxies=proxies)
        if r is None:
            return False
        eligibility = can_renew(r.text)
        if eligibility is False:
            log("⌛️ 当前仍未进入可续期窗口")
            return None
        if eligibility is None:
            _dump_extend_debug(r.text)
            log("❌ [续期] 延长页结构异常或状态无法判断，停止提交以避免误操作")
            return False
        log("🔄 [续期] 可续期，GET 续期输入页...")

        r2 = _renew_step(session, "GET", RENEW_URL, "续期输入页",
                         headers={"referer": EXTEND_URL}, proxies=proxies)
        if r2 is None:
            return False
        form_conf = extract_form_data(r2.text)
        log(f"🔄 [续期] 表单字段: {list(form_conf.keys())}")

        if "login_token" not in form_conf:
            lt = re.search(r'name=["\']login_token["\']\s+value=["\']([^"\']+)["\']', r2.text)
            if lt:
                form_conf["login_token"] = lt.group(1)
        has_submit = form_conf.pop("__has_submit__", False)
        if "period" not in form_conf:
            log("❌ [续期] 输入页缺少 period 字段，停止提交")
            return False
        if not has_submit:
            # 按钮可能无 name 或 name 不是 action_ 前缀，不再硬失败；隐藏字段完整即可尝试提交
            # 注意：仅按钮缺失会继续直接提交；period/login_token 缺失仍会停止（防会话失效误续期）
            log("⚠️ [续期] 输入页未检测到提交按钮字段，继续直接提交（period/login_token 仍会校验）")
        if not form_conf.get("login_token"):
            log("❌ [续期] 输入页缺少 login_token，可能会话失效，停止提交")
            return False

        log("🔄 [续期] POST 确认页...")
        time.sleep(1)
        r3 = _renew_step(session, "POST", CONF_URL, "确认页",
                         headers={"content-type": "application/x-www-form-urlencoded", "origin": BASE_URL, "referer": RENEW_URL},
                         data=form_conf, proxies=proxies, merge_cf=True)
        if r3 is None:
            return False
        # 注意：确认页正常会回显 login_token 隐藏域，不能把它当作会话失效标志；
        # 会话失效要看明确的登录提示文案（ログインしてください / ログイン画面）。
        if any(marker in r3.text for marker in ("ログインしてください", "ログイン画面")) and "延長" not in r3.text:
            log("❌ [续期] 确认页疑似会话失效，停止执行")
            return False

        form_do = extract_form_data(r3.text)
        if not form_do.get("login_token"):
            form_do["login_token"] = form_conf.get("login_token", "")
        if not form_do.get("period"):
            form_do["period"] = form_conf.get("period", "")
        has_do_submit = form_do.pop("__has_submit__", False)
        if not has_do_submit:
            # 与输入页同理：按钮缺失仅警告并继续；必要字段缺失仍停止
            log("⚠️ [续期] 确认页未检测到执行按钮字段，继续直接提交（period/login_token 仍会校验）")
        if not form_do.get("login_token") or not form_do.get("period"):
            log("❌ [续期] 确认页缺少必要字段，停止提交")
            return False

        log("🔄 [续期] POST 执行续期...")
        time.sleep(1)
        r4 = _renew_step(session, "POST", DO_URL, "执行请求",
                         headers={"content-type": "application/x-www-form-urlencoded", "origin": BASE_URL, "referer": CONF_URL},
                         data=form_do, proxies=proxies,
                         cf_msg="❌ [续期] 执行请求被 Cloudflare 拦截")
        if r4 is None:
            return False
        if any(marker in r4.text for marker in ("ログインしてください", "ログイン画面")):
            log("❌ [续期] 执行结果疑似会话失效")
            return False
        log("🔄 [续期] 请求已发送；最终结果仍以重新读取到的期限为准")
        return True

    except Exception as e:
        log(f"❌ [续期] 请求异常: {e}")
        return False
    finally:
        try:
            session.close()
        except Exception:
            pass

def update_cf_cron(remaining_hours, remaining_minutes):
    cf_account_id = os.environ.get("CF_ACCOUNT_ID", "")
    cf_script_name = os.environ.get("CF_SCRIPT_NAME", "")
    cf_api_token = os.environ.get("CF_API_TOKEN", "")

    if not all([cf_account_id, cf_script_name, cf_api_token]):
        log("⚠️ 未配置完整 Cloudflare 变量，跳过 Cron 更新")
        return False, "⚠️ 未配置 CF 环境变量", "未知", "未知"

    if remaining_hours < 0:
        cron_str = "0 */2 * * *"
        cst_next = "兜底每2小时"
    else:
        total = remaining_hours * 60 + remaining_minutes
        wait_minutes = max(10, total - 235)
        now = datetime.datetime.now(datetime.timezone.utc)
        next_run = now + datetime.timedelta(minutes=wait_minutes)
        cron_str = f"{next_run.minute} {next_run.hour} {next_run.day} {next_run.month} *"
        cst_next = next_run.astimezone(
            datetime.timezone(datetime.timedelta(hours=8))
        ).strftime("%Y-%m-%d %H:%M:%S")

    url = f"https://api.cloudflare.com/client/v4/accounts/{cf_account_id}/workers/scripts/{cf_script_name}/schedules"
    try:
        resp = _request_retry(None, "PUT", url,
            json=[{"cron": cron_str}],
            headers={
                "Authorization": f"Bearer {cf_api_token}",
                "Content-Type": "application/json",
            },
            timeout=15,
        )
        if resp.ok:
            log("✅ Cloudflare Worker Cron 更新成功")
            return True, "✅ 更新成功", cron_str, cst_next
        log(f"❌ Cloudflare Cron 更新失败: HTTP {resp.status_code}")
        return False, f"❌ 更新失败 HTTP {resp.status_code}", cron_str, cst_next
    except Exception as e:
        return False, f"❌ CF API 异常: {e}", cron_str, cst_next

_IP_INFO_CACHE = None  # 模块级缓存：一次运行只查一次出口 IP（notify 阶段 N 个账号复用）

def check_ip_info():
    global _IP_INFO_CACHE
    if _IP_INFO_CACHE is not None:
        return _IP_INFO_CACHE
    try:
        proxy = get_proxy()
        proxies = {"http": proxy, "https": proxy} if proxy else {}
        r = _request_proxy_fallback(None, "GET", IP_CHECK_URL, proxies=proxies, timeout=20)
        d = r.json()
        _IP_INFO_CACHE = (d.get("ip", "未知"), d.get("country", "未知"))
    except Exception:
        _IP_INFO_CACHE = ("未知", "未知")
    return _IP_INFO_CACHE

def notify_tg(name, result, raw_dl, cst_dl, remaining, cf_info, elapsed="未知"):
    if not TG_BOT:
        return
    parts = TG_BOT.split(",", 1)
    if len(parts) != 2:
        return
    chat_id, token = parts[0].strip(), parts[1].strip()

    proxy_ip, proxy_country = check_ip_info()
    msg = (
        "🎮 XServer Game 续期通知\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🖥 服务器名称: {name}\n"
        f"📅 到期时间: {raw_dl}\n"
        f"⏱️ CST: {cst_dl}\n"
        f"⏳ 剩余: {remaining}\n"
        f"📊 结果: {result}\n"
        f"🌐 IP: {proxy_ip} ({proxy_country})\n"
        f"☁️ CF Cron: {cf_info.get('status', '未知')} {cf_info.get('cron', '未知')}\n"
        f"⏰ 下次执行时间：{cf_info.get('cst', '未知')}\n"
        f"🕐 执行时间: {now_str()}\n"
        f"⏱ 总用时: {elapsed}\n"
        f"🚀 脚本版本: {SCRIPT_VERSION}\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    try:
        r = _request_retry(None, "POST",
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": msg},
            timeout=15,
        )
        if r.ok:
            log("📨 TG 推送成功")
        else:
            log(f"⚠️ TG 推送失败 HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        log(f"⚠️ TG 推送失败: {e}")

def run_account(page, account):
    global _HTTP_INIT, _HTTP_COOKIES, _HTTP_UA
    _HTTP_INIT = False  # 每个账号独立 cookie/UA，避免账号间交叉
    _HTTP_COOKIES = {}
    _HTTP_UA = ""
    divider(f"🖥️ 处理 {account['name']} 服务器")

    if not browser_login(page, account):
        NEXT_RUN_MINUTES.append(-1)  # 登录失败多半是瞬时问题，2 小时兜底重试，不按其他账号剩余时间排期
        return False, "❌ 登录失败", "未知", "未知", "0小时0分"

    if not open_game(page, account["name"]):
        NEXT_RUN_MINUTES.append(-1)
        return False, "❌ 游戏面板打开失败", "未知", "未知", "0小时0分"

    info = read_info(page)
    if not info:
        NEXT_RUN_MINUTES.append(-1)
        return False, "❌ 无法读取服务器信息", "未知", "未知", "0小时0分"

    h_before, m_before, dl_before, expired = info
    if not expired and (h_before < 0 or m_before < 0):
        log("❌ 服务器期限页面解析失败，禁止继续续期，避免把异常页面误判为到期")
        NEXT_RUN_MINUTES.append(-1)
        return False, "❌ 期限信息解析失败", dl_before, "未知", "未知"

    cst_before = get_exact_cst_time(h_before, m_before)
    remaining_before = f"{h_before} 小时 {m_before} 分"

    if expired:
        log(f"⚠️ 已过期: {dl_before}")
    else:
        log(f"📅 当前利用期限: {dl_before}")
        log(f"⏳ 剩余: {remaining_before}")
        if h_before >= RENEW_THRESHOLD_HOURS:
            NEXT_RUN_MINUTES.append(h_before * 60 + m_before)
            return True, "⌛️ 期限未至（无需续期）", dl_before, cst_before, remaining_before

    log(f"🔄 进入续期流程（剩余 {h_before}h{m_before}m < 阈值 {RENEW_THRESHOLD_HOURS}h）")
    renewed = submit_renewal(page, account["name"])
    log(f"🔄 续期函数返回: {renewed}")
    if renewed is None:
        NEXT_RUN_MINUTES.append(max(0, h_before * 60 + m_before))
        return True, "⌛️ 期限未至（暂不可续期）", dl_before, cst_before, remaining_before
    if not renewed:
        NEXT_RUN_MINUTES.append(-1)
        return False, "❌ 续期页面操作失败", dl_before, cst_before, remaining_before

    time.sleep(1.5)
    after = read_info(page)
    if not after:
        NEXT_RUN_MINUTES.append(-1)
        return False, "❌ 续期后无法读取状态", dl_before, cst_before, remaining_before

    h_after, m_after, dl_after, expired_after = after
    cst_after = get_exact_cst_time(h_after, m_after)
    remaining_after = f"{h_after} 小时 {m_after} 分"

    success = (expired and not expired_after) or (dl_after != dl_before) or (h_after > h_before)

    if not success:
        # 抖动兜底：提交成功但期限未变化，可能是服务器抖动没落上。
        # 浏览器会话还热，再跑一次 submit_renewal，重读后重新判定。
        # 若重试返回 None（暂不可续期），大概率第一次已落上，重读一次判定
        # （防"已续上但显示滞后"误判）。判定以重读结果为准。
        log(f"⚠️ {account['name']} 续期后期限未变化，重试一次...")
        submit_renewal(page, account["name"])
        time.sleep(1.5)
        after_retry = read_info(page)
        if after_retry:
            h_after, m_after, dl_after, expired_after = after_retry
            cst_after = get_exact_cst_time(h_after, m_after)
            remaining_after = f"{h_after} 小时 {m_after} 分"
            success = (expired and not expired_after) or (dl_after != dl_before) or (h_after > h_before)

    if success:
        NEXT_RUN_MINUTES.append(h_after * 60 + m_after)
        log(f"📅 续期后利用期限: {dl_after}")
        log(f"⏳ 续期后剩余: {remaining_after}")
        return True, "✅ 续期成功！", dl_after, cst_after, remaining_after

    NEXT_RUN_MINUTES.append(-1)
    log(f"📅 续期后利用期限: {dl_after or dl_before}")
    log(f"⏳ 续期后剩余: {remaining_after}")
    return False, "❌ 续期后期限未变化（已重试）", dl_after or dl_before, cst_after, remaining_after

SCRIPT_VERSION = "20261224g"  # 2026-12-24: jumpvps back to normal load (eager form not ready); skip 5s submit look-up when already on panel


def main():
    t0 = time.time()
    print("##############################", flush=True)
    print("   XServer 游戏服务器自动续期", flush=True)
    print(f"   脚本版本: {SCRIPT_VERSION}", flush=True)
    print("##############################", flush=True)
    failed = 0
    results = []

    # 每个账号使用独立、临时的 Chrome profile，避免多个账号共用 Cookie/登录态。
    import tempfile
    with tempfile.TemporaryDirectory(prefix="xserver-renew-") as temp_root:
        global _PROXY_DEAD
        for index, account in enumerate(ACCOUNTS):
            page = None
            profile = Path(temp_root) / f"account-{index + 1}"
            use_proxy_first = bool(get_proxy()) and not _PROXY_DEAD
            try:
                len_before = len(NEXT_RUN_MINUTES)
                page = ChromiumPage(build_options(profile=str(profile), use_proxy=use_proxy_first))
                result = run_account(page, account)
                # 浏览器层代理失效回退：仅当"失败 + 配置了代理 + 确认代理已死"才无代理重开一次；
                # 代理探测正常（非代理问题，如密码错/页面改版）不重试，避免盲重试烧时间。
                if not result[0] and get_proxy():
                    if _PROXY_DEAD:
                        should_retry_direct = True
                    else:
                        alive = _proxy_alive()
                        if not alive:
                            _PROXY_DEAD = True
                            should_retry_direct = True
                        else:
                            should_retry_direct = False
                            log(f"ℹ️ {account['name']} 失败但代理探测正常（非代理问题），不重试")
                    if should_retry_direct:
                        log(f"🔄 {account['name']} 失败且代理已确认不可用，无代理直连重开一次...")
                        try:
                            page.quit()
                        except Exception:
                            pass
                        # 直连重试用独立 profile，避免复用失败轮残留的半截 cookie/渲染状态
                        direct_profile = Path(temp_root) / f"account-{index + 1}-direct"
                        page = ChromiumPage(build_options(profile=str(direct_profile), use_proxy=False))
                        result = run_account(page, account)
                        if result[0]:
                            # 重试成功后清除第一轮失败 append 的 -1，避免污染下次 cron 调度
                            if len(NEXT_RUN_MINUTES) > len_before and NEXT_RUN_MINUTES[len_before] == -1:
                                del NEXT_RUN_MINUTES[len_before]
            except Exception as e:
                log(f"❌ {account['name']} 致命异常: {e}")
                result = (False, f"❌ 致命异常: {e}", "未知", "未知", "0小时0分")
                NEXT_RUN_MINUTES.append(-1)
            finally:
                if page is not None:
                    try:
                        page.quit()
                    except Exception:
                        pass

            results.append((account, result))
            if not result[0]:
                failed += 1

    if not NEXT_RUN_MINUTES or -1 in NEXT_RUN_MINUTES:
        cf = update_cf_cron(-1, -1)
    else:
        minutes = min(NEXT_RUN_MINUTES)
        cf = update_cf_cron(minutes // 60, minutes % 60)

    cf_info = {"status": cf[1], "cron": cf[2], "cst": cf[3]}
    elapsed = _fmt_elapsed(time.time() - t0)
    for account, result in results:
        notify_tg(account["name"], result[1], result[2], result[3], result[4], cf_info, elapsed)

    log(f"⏱ 总用时: {elapsed}")
    sys.exit(1 if failed else 0)

if __name__ == "__main__":
    main()
