# -*- coding: utf-8 -*-
"""滑块验证码：抓图 + 结构 dump（--solve 才开始尝试拖动）

跨平台：Windows 优先用内置 chrome，Linux/macOS 用系统 chromium/chrome，
driver 缺失时交给 Selenium Manager 自动匹配。容器/无显示器环境加 HEADLESS=1。
"""
from __future__ import annotations

import base64
import os
import platform
import shutil
import sys
import tempfile
import time

ROOT = os.environ.get("SUPERSTAR_HOME") or os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

from api.base import Chaoxing, Account, SessionManager  # noqa: E402
from api.logger import configure_console_logger  # noqa: E402
from selenium import webdriver  # noqa: E402
from selenium.webdriver.chrome.service import Service  # noqa: E402

CHROME_DIR = os.environ.get("CHROME_DIR") or r"D:\Desktop\chaoxingStduy-Helper\chromedriver"
OUT = os.path.join(ROOT, "_probe", "captcha")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")

DUMP_JS = """
var root = document.querySelector('.captcha');
if (!root) return null;
var out = [];
(function walk(e, d) {
  var r = e.getBoundingClientRect();
  out.push({d: d, tag: e.tagName, id: e.id || '', cls: String(e.className || '').slice(0, 40),
            w: Math.round(r.width), h: Math.round(r.height),
            x: Math.round(r.left), y: Math.round(r.top),
            src: (e.src || '').slice(0, 80),
            bg: (getComputedStyle(e).backgroundImage || '').slice(0, 60)});
  for (var i = 0; i < e.children.length; i++) walk(e.children[i], d + 1);
})(root, 0);
return out;
"""


def headless() -> bool:
    return str(os.environ.get("HEADLESS", "")).lower() in ("1", "true", "yes", "on")


def pick_browser() -> tuple[str | None, str | None]:
    """返回 (chrome 可执行文件, chromedriver)；None 表示交给 Selenium 自己找"""
    env_bin = os.environ.get("CHROME_BIN")
    env_drv = os.environ.get("CHROMEDRIVER")
    if env_bin:
        return env_bin, (env_drv if env_drv and os.path.isfile(env_drv) else None)
    # 1) 项目自带（Windows 打包版）
    if os.name == "nt":
        b = os.path.join(CHROME_DIR, "chrome.exe")
        d = os.path.join(CHROME_DIR, "chromedriver.exe")
        if os.path.isfile(b):
            return b, (d if os.path.isfile(d) else None)
        for p in (r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"):
            if os.path.isfile(p):
                return p, (d if os.path.isfile(d) else None)
        return None, None
    # 2) Linux / macOS：系统浏览器
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
                 "chrome", "microsoft-edge"):
        p = shutil.which(name)
        if p:
            return p, (env_drv if env_drv and os.path.isfile(env_drv) else None)
    for p in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              "/Applications/Chromium.app/Contents/MacOS/Chromium"):
        if os.path.isfile(p):
            return p, None
    return None, None


def make_driver():
    opts = webdriver.ChromeOptions()
    binary, driver = pick_browser()
    if binary:
        opts.binary_location = binary
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("--lang=zh-CN")
    opts.add_argument(f"--user-agent={UA}")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--disable-infobars")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    if os.name != "nt" or headless():
        # 容器/CI 里必须的几项
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--disable-software-rasterizer")
        opts.add_argument(f"--user-data-dir={tempfile.mkdtemp(prefix='cxprof_')}")
    if headless():
        opts.add_argument("--headless=new")
    elif os.name != "nt" and not os.environ.get("DISPLAY") \
            and platform.system() == "Linux":
        print("[提示] 没有 DISPLAY，建议用 xvfb-run -a 启动；或设 HEADLESS=1 走无头模式")
    print(f"[浏览器] {binary or 'Selenium 自动选择'}  headless={headless()}  os={platform.system()}")
    dr = webdriver.Chrome(service=Service(driver) if driver else Service(), options=opts)
    # 反自动化指纹
    dr.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
        "source": """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN','zh','en']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
        window.chrome = window.chrome || {runtime: {}};
        const q = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function (p) {
            if (p === 37445) return 'Intel Inc.';
            if (p === 37446) return 'Intel Iris OpenGL Engine';
            return q.apply(this, arguments);
        };
        """})
    return dr


def inject_cookies(dr, jar):
    dr.get("https://mooc1.chaoxing.com/")
    ok = 0
    for c in jar:
        try:
            dr.add_cookie({"name": c.name, "value": c.value,
                           "domain": c.domain or ".chaoxing.com", "path": c.path or "/"})
            ok += 1
        except Exception:
            pass
    return ok


def wait_captcha(dr, timeout=20.0):
    """等滑块验证码出现（真实容器是 #eject / .cx_comImageValidate）"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        for sel in ("#eject .cx_comImageValidate", ".cx_comImageValidate", "#eject"):
            for e in dr.find_elements("css selector", sel):
                try:
                    s = e.size
                    if s["width"] > 200 and s["height"] > 200 and e.is_displayed():
                        return e
                except Exception:
                    pass
        time.sleep(0.4)
    return None


CANVAS_JS = """
var c = document.querySelector('#cx_obstacle_canvas');
if (!c) return null;
var ctx = c.getContext('2d', {willReadFrequently: true});
var d = ctx.getImageData(0, 0, c.width, c.height).data;
var minx = 1e9, maxx = -1, miny = 1e9, maxy = -1, n = 0;
for (var y = 0; y < c.height; y++) {
  for (var x = 0; x < c.width; x++) {
    var i = (y * c.width + x) * 4;
    if (d[i + 3] > 10) { n++; if (x < minx) minx = x; if (x > maxx) maxx = x;
                          if (y < miny) miny = y; if (y > maxy) maxy = y; }
  }
}
return {minx: minx, maxx: maxx, miny: miny, maxy: maxy, n: n, w: c.width, h: c.height};
"""

URLS_JS = """
function bgurl(el){ if(!el) return ''; var bg=getComputedStyle(el).backgroundImage||'';
  var m=bg.match(/url\\("?([^")]+)"?\\)/); return m? m[1] : ''; }
var box = document.querySelector('#cx_imgBg');
var cands = ['#cx_imgBtn img', '#cx_imgDrag', '.cx_imgBtn img'];
var psrc = '';
for (var i = 0; i < cands.length; i++) {
  var el = document.querySelector(cands[i]);
  if (el) { if (el.src) { psrc = el.src; break; } if (bgurl(el)) { psrc = bgurl(el); break; } }
}
return {big: bgurl(box), small: psrc,
        bgw: box ? box.getBoundingClientRect().width : 0,
        bgh: box ? box.getBoundingClientRect().height : 0};
"""

FETCH_JS = """
var url = arguments[0], done = arguments[arguments.length - 1];
fetch(url).then(function (r) { return r.arrayBuffer(); }).then(function (b) {
  var arr = new Uint8Array(b), s = '';
  for (var i = 0; i < arr.length; i++) s += String.fromCharCode(arr[i]);
  done(btoa(s));
}).catch(function (e) { done('ERR:' + e); });
"""


def _fetch_png(dr, url: str):
    """在浏览器里 fetch 图片 -> PIL.Image；失败（如 CORS）则退回 requests 直连"""
    import base64
    from io import BytesIO

    from PIL import Image

    if not url:
        return None
    b64 = dr.execute_async_script(FETCH_JS, url)
    if b64 and not str(b64).startswith("ERR"):
        head = str(b64)[:8]
        if not (head.startswith("PCFET0NU") or head.startswith("PGh0bWw")):   # 不是 HTML
            try:
                return Image.open(BytesIO(base64.b64decode(b64))).convert("RGB")
            except Exception:
                pass
    # 兜底：requests 直连（不受浏览器 CORS 限制）
    try:
        import requests

        jar = {}
        try:
            jar = {c.get("name"): c.get("value") for c in dr.get_cookies()}
        except Exception:
            pass
        r = requests.get(url, cookies=jar, timeout=20,
                         headers={"Referer": dr.current_url or "https://mooc1.chaoxing.com/",
                                  "User-Agent": UA})
        if r.ok and r.content[:2] == b"\xff\xd8" or r.content[:4] == b"\x89PNG":
            print("[取图] 浏览器 fetch 失败，已用 requests 兜底成功")
            return Image.open(BytesIO(r.content)).convert("RGB")
    except Exception as e:
        print("[取图] requests 兜底也失败:", type(e).__name__)
    return None


def gap_distance(big_img, small_img) -> tuple[int, float, dict]:
    """返回 (需要拖动的像素, 匹配得分, 诊断信息)。
       模板取 small 里拼图块的内容区，在大图上按同一 y 滑动做归一化互相关。"""
    import numpy as np

    S = np.asarray(small_img).astype(np.float32)
    B = np.asarray(big_img).astype(np.float32)
    dbg = {"small": small_img.size, "big": big_img.size}
    m = S.mean(2) > 60                        # 拼图块内容（跳过暗底和微弱光晕）
    if m.sum() < 150:
        m = S.mean(2) > 25
    if m.sum() < 150:
        return 0, 0.0, {**dbg, "err": "small 里找不到拼图块"}
    ys, xs = np.where(m)
    y0, y1 = int(ys.min()), int(ys.max())
    ty0, ty1 = y0 + 2, y1 - 2
    colcnt = m[ty0:ty1 + 1].sum(0)
    cols = np.where(colcnt > max(2, colcnt.max() * 0.3))[0]
    if cols.size < 8:
        return 0, 0.0, {**dbg, "err": "拼图块太窄"}
    px0, px1 = int(cols.min()) + 2, int(cols.max()) - 2
    if px1 - px0 < 12:
        px0, px1 = int(cols.min()), int(cols.max())
    T = S[ty0:ty1 + 1, px0:px1 + 1].mean(2)
    th, tw = T.shape
    if tw >= B.shape[1] - 5:
        return 0, 0.0, {**dbg, "err": f"模板过宽 {tw}"}
    Ta = T - T.mean()
    Td = float(np.sqrt((Ta * Ta).sum())) or 1e-6
    best_s, best_dx = -2.0, 0
    for dx in range(0, B.shape[1] - tw):
        Q = B[ty0:ty1 + 1, dx:dx + tw].mean(2)
        Qa = Q - Q.mean()
        den = float(np.sqrt((Qa * Qa).sum())) * Td
        s = float((Ta * Qa).sum() / (den or 1e-6))
        if s > best_s:
            best_s, best_dx = s, dx
    dbg.update({"piece_box": (px0, ty0, px1, ty1), "notch_x": best_dx, "score": round(best_s, 3)})
    return best_dx - px0, best_s, dbg




def notch_box(dr):
    """缺口（canvas 上不透明像素的外接框）"""
    try:
        return dr.execute_script(CANVAS_JS)
    except Exception:
        return None


def drag_slider(dr, distance: float) -> None:
    """按住滑块、带缓动和小抖动拖到 distance 处再松开"""
    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By

    handle = dr.find_element(By.CSS_SELECTOR, ".cx_rightBtn")
    ac = ActionChains(dr)
    ac.move_to_element(handle).click_and_hold().perform()
    time.sleep(0.12)
    moved = 0.0
    steps = 26
    for i in range(1, steps + 1):
        # 缓入缓出
        p = i / steps
        target = distance * (0.35 * p + 0.65 * (p ** 0.55))
        step = round(target - moved, 2)
        if step <= 0:
            continue
        y = -1 if i % 5 == 0 else (1 if i % 7 == 0 else 0)
        ActionChains(dr).move_by_offset(step, y).perform()
        moved += step
        time.sleep(0.012 + 0.02 * (i / steps))
    time.sleep(0.25)
    ActionChains(dr).move_by_offset(max(0.0, round(distance - moved, 2)), 0).perform()
    time.sleep(0.18)
    ActionChains(dr).release().perform()


def captcha_visible(dr) -> bool:
    for e in dr.find_elements("css selector", ".cx_comImageValidate"):
        try:
            if e.is_displayed() and e.size["height"] > 100:
                return True
        except Exception:
            pass
    return False


PIECE_LEFT_JS = """
var el = document.querySelector('#cx_imgBtn') || document.querySelector('.cx_imgBtn');
if (!el) return {found: false};
var st = getComputedStyle(el);
return {found: true, left: parseFloat(st.left) || 0, transform: st.transform,
        styleLeft: el.style.left, cls: String(el.className)};
"""


def solve_slider(dr, max_try: int = 8) -> bool:
    """反复尝试直到验证码消失（说明过了）。返回是否通过"""
    tweaks = [0, -4, 4, -8, 8, -2, 2, -6]
    for k in range(1, max_try + 1):
        cap = wait_captcha(dr, 12)
        if not cap:
            return True                      # 没有验证码 = 已通过
        big = small = None
        info = {}
        for _w in range(8):                  # 图可能还没加载好
            info = dr.execute_script(URLS_JS)
            big_url = info.get("big") or ""
            small_url = info.get("small") or ""
            if big_url and ("/slide/big/" not in small_url or True):
                if not small_url or "/slide/big/" not in small_url:
                    small_url = big_url.replace("/slide/big/", "/slide/small/")
            big = _fetch_png(dr, big_url)
            small = _fetch_png(dr, small_url)
            if big is not None and small is not None:
                break
            time.sleep(0.4)
        if big is None or small is None:
            print(f"  [{k}] 图片没取到 big={'OK' if big else 'FAIL'} "
                  f"small={'OK' if small else 'FAIL'}")
            time.sleep(0.8)
            continue
        os.makedirs(OUT, exist_ok=True)
        big.save(os.path.join(OUT, f"try{k}_big.png"))
        small.save(os.path.join(OUT, f"try{k}_small.png"))
        dist, score, dbg = gap_distance(big, small)
        if score <= 0:
            print(f"  [{k}] 缺口定位失败 {dbg}")
            time.sleep(0.8)
            continue
        off = tweaks[min(k - 1, len(tweaks) - 1)]
        # 鼠标按在滑块按钮中心，按钮宽 40px => 拼图块实际位移比鼠标位移少 20px
        d = max(25, dist + off + 20)
        print(f"  [{k}] 得分 {score:.2f} 缺口x={dbg.get('notch_x')} 块x0={dbg.get('piece_box')} "
              f"=> 基准 {dist}px，本轮拖动 {d}px")
        before = dr.execute_script(PIECE_LEFT_JS)
        drag_slider(dr, d)
        time.sleep(0.5)
        after = dr.execute_script(PIECE_LEFT_JS)
        print(f"       拼图块: {before} -> {after}")
        dr.save_screenshot(os.path.join(OUT, f"drag{k}.png"))
        time.sleep(1.9)
        if not captcha_visible(dr):
            print(f"  [{k}] 验证码已消失，判定通过")
            return True
        print(f"  [{k}] 未通过，验证码已刷新")
        time.sleep(0.8)
    return False




def dump_captcha(dr, cap, tag="c1"):
    os.makedirs(OUT, exist_ok=True)
    info = dr.execute_script(DUMP_JS.replace(".captcha", "#eject .cx_comImageValidate"))
    print(f"\n=== 验证码结构（{len(info or [])} 个节点）===")
    for d in info or []:
        print("  " + "  " * d["d"] + f"{d['tag']:<6} id={d['id'][:14]:<15} cls={d['cls'][:30]:<32} "
              f"{d['w']}x{d['h']} @({d['x']},{d['y']}) src={d['src']} bg={d['bg']}")
    p = os.path.join(OUT, f"widget_{tag}.png")
    cap.screenshot(p)
    print("控件截图 ->", p, cap.size)
    print("缺口:", notch_box(dr))
    dr.save_screenshot(os.path.join(OUT, f"full_{tag}.png"))


def main():
    configure_console_logger("WARNING")
    solve = "--solve" in sys.argv
    cx = Chaoxing(account=Account(sys.argv[1], sys.argv[2]))
    assert cx.login().get("status")
    jar = list(SessionManager.get_session().cookies)
    dr = make_driver()
    print("cookie 注入:", inject_cookies(dr, jar))
    dr.get("https://mooc1.chaoxing.com/exam-ans/exam/test/examcode/examnotes?courseId=265939074"
           "&classId=151540613&examId=11243610&cpi=491127616")
    time.sleep(2.5)
    print("须知页:", dr.title)
    dr.execute_script("arguments[0].click();", dr.find_element("css selector", ".face_agreement"))
    time.sleep(0.6)
    dr.execute_script("arguments[0].click();", dr.find_element("id", "startBtn"))
    time.sleep(2.5)
    cf = dr.find_elements("css selector", "#confirmEnterWin .confirm")
    if cf and cf[0].is_displayed():
        dr.execute_script("arguments[0].click();", cf[0])
    cap = wait_captcha(dr)
    print("找到 .captcha:", bool(cap), "| URL:", dr.current_url[:110])
    if not cap:
        dr.save_screenshot(os.path.join(OUT, "no_captcha.png"))
        print("没等到验证码，截图已存 no_captcha.png；页面标题:", dr.title)
        dr.quit()
        return
    dump_captcha(dr, cap, "c1")
    if solve:
        ok = solve_slider(dr)
        print("\n滑块结果:", "通过" if ok else "失败")
        time.sleep(2)
        print("当前 URL:", dr.current_url[:160])
        dr.save_screenshot(os.path.join(OUT, "after_solve.png"))
    dr.quit()


if __name__ == "__main__":
    main()
