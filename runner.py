# -*- coding: utf-8 -*-
"""多站点保活执行器（v1.2，由 app.py 拉起）

输出约定：
    SITE|<id>|<名称>             开始某个站点
    MTEAM_CAPTCHA|<截图路径>     检测到验证码，等待 Web 端提交答案
    MTEAM_CAPTCHA_DONE           验证码已提交
    RESULT=<代码>|<说明>         当前站点结果
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

try:
    from playwright.sync_api import TimeoutError as PWTimeout
    from playwright.sync_api import sync_playwright
except ImportError as e:
    print("RESULT=FAIL_CONFIG|Playwright 导入失败: %s" % e, flush=True)
    sys.exit(2)

APP_ROOT = Path(os.environ.get("APP_ROOT") or Path(__file__).resolve().parent)
CFG_PATH = APP_ROOT / "config" / "config.json"
JOBS_DIR = APP_ROOT / "logs" / "jobs"
CAPTCHA_DIR = APP_ROOT / "logs" / "captcha"

USERNAME_SELS = ["#username", "#user", "input[name='username']", "input[id='username']",
                 "input[autocomplete='username']", "input[type='text']"]
PASSWORD_SELS = ["#password", "input[name='password']", "input[type='password']"]
SUBMIT_SELS = ["button[type=submit]", "input[type=submit]", "form button", "button"]
CAPTCHA_SELS = ["input[placeholder*='驗證']", "input[placeholder*='验证']",
                "input[name*='captcha']", "input[id*='captcha']",
                "input[placeholder*='Code']", "input[placeholder*='code']",
                "iframe[src*='turnstile']", "iframe[src*='recaptcha']"]
CAPTCHA_WORDS = ["驗證碼", "验证码", "人機驗證", "人机验证", "captcha"]


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print("[%s] %s" % (now(), msg), flush=True)


def load_cfg():
    if not CFG_PATH.exists():
        raise SystemExit("RESULT=FAIL_CONFIG|缺少 config/config.json")
    return json.loads(CFG_PATH.read_text(encoding="utf-8"))


def path_of(rel):
    p = Path(rel or "")
    return p if p.is_absolute() else APP_ROOT / p


def merge_site(cfg: dict, site: dict) -> dict:
    """把全局配置和单站点配置合并成执行器使用的结构。"""
    out = copy.deepcopy(cfg)
    net = copy.deepcopy(cfg.get("network") or {})
    if site.get("proxy") is not None:
        net["proxy"] = site.get("proxy")
    br = copy.deepcopy(cfg.get("browser") or {})
    br["profile_dir"] = site.get("profile_dir") or ("config/profiles/" + str(site.get("id")))
    out.update({
        "site": {"base_url": str(site.get("base_url") or "").rstrip("/"),
                 "login_path": site.get("login_path") or "/login"},
        "account": {"username": site.get("username") or "", "password": site.get("password") or ""},
        "network": net, "browser": br,
        "selectors": site.get("selectors") or {},
        "captcha_words": site.get("captcha_words") or CAPTCHA_WORDS,
        "login_url_keywords": site.get("login_url_keywords") or ["login"],
        "body_min": int(site.get("body_min") or 20),
    })
    return out


def sels(cfg, key, defaults):
    custom = (cfg.get("selectors") or {}).get(key)
    return ([custom] if custom else []) + defaults


def build_context(pw, cfg, proxy):
    br = cfg["browser"]
    profile = path_of(br.get("profile_dir"))
    profile.mkdir(parents=True, exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled", "--disable-infobars",
            "--no-first-run", "--no-default-browser-check", "--disable-dev-shm-usage",
            "--no-sandbox", "--lang=%s" % br.get("locale", "zh-CN"),
            "--window-size=%dx%d" % (br["viewport"]["width"], br["viewport"]["height"])]
    kwargs = dict(
        user_data_dir=str(profile), headless=bool(br.get("headless", True)),
        args=args, ignore_default_args=["--enable-automation"],
        locale=br.get("locale", "zh-CN"), timezone_id=br.get("timezone", "Asia/Shanghai"),
        viewport=br["viewport"] if br.get("headless", True) else None,
        user_agent=br.get("user_agent"), bypass_csp=True, accept_downloads=False)
    if proxy:
        kwargs["proxy"] = {"server": proxy}
    ctx = pw.chromium.launch_persistent_context(**kwargs)
    ctx.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN','zh','en']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
        window.chrome = window.chrome || {runtime: {}};
    """)
    log("浏览器已启动 profile=%s 代理=%s" % (profile, proxy or "直连"))
    return ctx


def first_page(ctx):
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.set_default_timeout(30000)
    return page


def base_url(cfg):
    return cfg["site"]["base_url"] + "/"


def login_url(cfg):
    return base_url(cfg).rstrip("/") + (cfg["site"]["login_path"] or "/login")


def goto(page, cfg, url, tag):
    log("[%s] 打开 %s" % (tag, url))
    page.goto(url, wait_until="domcontentloaded", timeout=cfg["network"]["nav_timeout_ms"])
    page.wait_for_timeout(2500)


def visible(page, selector):
    try:
        loc = page.locator(selector)
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:
        return False


def on_login_page(page, cfg):
    url = (page.url or "").lower()
    if any(k.lower() in url for k in cfg["login_url_keywords"]):
        return True
    u = sels(cfg, "username", USERNAME_SELS)
    p = sels(cfg, "password", PASSWORD_SELS)
    return any(visible(page, s) for s in u) and any(visible(page, s) for s in p)


def page_is_dead(page):
    try:
        return page.evaluate("document.body ? document.body.innerText.trim().length : 0") < 10
    except Exception:
        return True


def verify_logged_in(page, cfg):
    try:
        goto(page, cfg, base_url(cfg), "verify")
        if on_login_page(page, cfg):
            return False
        body = page.evaluate("document.body ? document.body.innerText : ''") or ""
        return len(body.strip()) > int(cfg["body_min"])
    except Exception as e:
        log("验证登录态出错: %s" % e)
        return False


def detect_captcha(page, cfg):
    for sel in sels(cfg, "captcha", CAPTCHA_SELS):
        if visible(page, sel):
            return sel
    try:
        body = page.evaluate("document.body ? document.body.innerText : ''") or ""
        for w in cfg["captcha_words"]:
            if w.lower() in body.lower():
                return "文案:%s" % w
    except Exception:
        pass
    return ""


def modal_text(page):
    out = []
    for sel in [".ant-message", ".ant-notification", ".ant-form-item-explain",
                ".ant-alert", "[role=alert]", ".error", ".alert"]:
        try:
            for i in range(min(page.locator(sel).count(), 3)):
                t = (page.locator(sel).nth(i).inner_text() or "").strip()
                if t:
                    out.append(t[:200])
        except Exception:
            continue
    return " | ".join(dict.fromkeys(out))


def wait_answer(job_id, max_wait):
    f = JOBS_DIR / ("%s.answer" % job_id)
    log("⚠ 检测到验证码，请在网页控制台输入，最长等待 %d 秒" % max_wait)
    start = time.time()
    while time.time() - start < max_wait:
        if f.exists():
            try:
                text = f.read_text(encoding="utf-8").strip()
            except Exception:
                text = ""
            try:
                f.unlink()
            except Exception:
                pass
            if text:
                print("MTEAM_CAPTCHA_DONE", flush=True)
                return text
        time.sleep(1)
    return ""


def submit_captcha(page, cfg, answer):
    for sel in sels(cfg, "captcha", CAPTCHA_SELS)[:6]:
        try:
            box = page.locator(sel).first
            if box.count() > 0 and box.is_visible():
                box.fill(""); box.type(answer, delay=80); box.press("Enter")
                return True
        except Exception:
            continue
    try:
        boxes = page.locator("input[type=text]")
        for i in range(min(boxes.count(), 6)):
            b = boxes.nth(i)
            if b.is_visible():
                b.fill(""); b.type(answer, delay=80); b.press("Enter")
                return True
    except Exception:
        pass
    return False


def find_box(page, cfg, key, defaults):
    for sel in sels(cfg, key, defaults):
        try:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


def do_login(page, cfg, job_id):
    acc = cfg["account"]
    delay = int(cfg["browser"].get("typing_delay_ms", 90))
    user_box = find_box(page, cfg, "username", USERNAME_SELS)
    pwd_box = find_box(page, cfg, "password", PASSWORD_SELS)
    if not user_box or not pwd_box:
        return "FAIL_CONFIG", "未找到用户名/密码输入框，请在站点设置里填写正确的 CSS 选择器"
    user_box.click(); user_box.fill(""); user_box.type(acc["username"], delay=delay)
    pwd_box.click(); pwd_box.fill(""); pwd_box.type(acc["password"], delay=delay)
    log("已填写账号，提交登录表单")

    submitted = False
    custom = (cfg.get("selectors") or {}).get("submit")
    candidates = [page.locator(custom)] if custom else []
    candidates += [page.get_by_role("button", name=re) for re in
                   ("登 錄", "登錄", "登录", "Log in", "Sign in", "Login")]
    candidates += [page.locator(s) for s in SUBMIT_SELS]
    for locator in candidates:
        try:
            if locator.count() > 0 and locator.first.is_visible():
                locator.first.click(timeout=6000)
                submitted = True
                break
        except Exception:
            continue
    if not submitted:
        pwd_box.press("Enter")
    page.wait_for_timeout(4000)

    sel = detect_captcha(page, cfg)
    if sel:
        CAPTCHA_DIR.mkdir(parents=True, exist_ok=True)
        shot = CAPTCHA_DIR / ("%s.png" % job_id)
        try:
            page.screenshot(path=str(shot), full_page=True)
            print("MTEAM_CAPTCHA|%s" % shot, flush=True)
        except Exception as e:
            log("验证码截图失败: %s" % e)
        answer = wait_answer(job_id, int(cfg["captcha"].get("max_wait_sec", 600)))
        if not answer:
            return "FAIL_CAPTCHA", "等待验证码输入超时"
        if not submit_captcha(page, cfg, answer):
            return "FAIL_CAPTCHA", "未找到验证码输入框，无法提交答案"
        page.wait_for_timeout(5000)

    msg = modal_text(page)
    if msg:
        log("页面提示: %s" % msg)
    if verify_logged_in(page, cfg):
        return "OK_LOGIN", "登录成功"
    if msg:
        for kw in ("密碼", "密码", "password", "帳號或密碼", "账号或密码", "incorrect"):
            if kw.lower() in msg.lower():
                return "FAIL_PASSWORD", msg
        return "FAIL_UNKNOWN", msg
    return "FAIL_UNKNOWN", "提交后仍未登录，未取到明确提示"


def run_one_site(pw, cfg, mode, job_id):
    net = cfg["network"]
    proxy = net.get("proxy") or None
    attempts = ([proxy, None] if proxy and net.get("proxy_first", True)
                else ([None, proxy] if proxy else [None]))
    last_err = ""
    for idx, px in enumerate(attempts, 1):
        tag = "尝试%d/%d" % (idx, len(attempts))
        ctx = None
        try:
            ctx = build_context(pw, cfg, px)
            page = first_page(ctx)
            goto(page, cfg, base_url(cfg), tag)
            if page_is_dead(page):
                last_err = "页面空白（可能被拦截）"
                log(last_err)
                raise RuntimeError("dead")
            if not on_login_page(page, cfg) and verify_logged_in(page, cfg):
                if mode == "force":
                    log("已有登录态，强制登录模式继续走登录流程")
                    goto(page, cfg, login_url(cfg), tag)
                else:
                    log("登录态有效，无需重新登录")
                    return "OK_ALREADY", "登录态有效"
            elif mode == "check":
                return "FAIL_NOT_LOGGED_IN", "当前无有效登录态（仅检查模式）"
            if on_login_page(page, cfg):
                return do_login(page, cfg, job_id)
            if mode == "check":
                return "FAIL_NOT_LOGGED_IN", "当前无有效登录态"
            goto(page, cfg, login_url(cfg), tag)
            return do_login(page, cfg, job_id)
        except RuntimeError:
            continue
        except PWTimeout as e:
            last_err = "超时: %s" % str(e).splitlines()[0][:160]
            log(last_err)
            continue
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e).splitlines()[0][:160])
            log("异常 %s" % last_err)
            log(traceback.format_exc(limit=3))
            continue
        finally:
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
    if "空白" in last_err:
        return "FAIL_BLOCKED", last_err
    return "FAIL_NETWORK", last_err or "所有出口均失败"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", default="0")
    ap.add_argument("--mode", default="keepalive", choices=["keepalive", "force", "check"])
    ap.add_argument("--site", default="", help="只跑指定站点 id；留空跑所有启用站点")
    args = ap.parse_args()

    cfg = load_cfg()
    sites = cfg.get("sites") or []
    if args.site:
        sites = [s for s in sites if str(s.get("id")) == args.site]
        if not sites:
            print("RESULT=FAIL_CONFIG|未找到站点 %s" % args.site, flush=True)
            return 1
    else:
        sites = [s for s in sites if s.get("enabled", True)]
    if not sites:
        print("RESULT=FAIL_CONFIG|没有启用的站点", flush=True)
        return 1

    all_ok = True
    with sync_playwright() as pw:
        for site in sites:
            sid = str(site.get("id") or "")
            print("SITE|%s|%s" % (sid, site.get("name") or sid), flush=True)
            log("开始处理站点 %s (%s)" % (site.get("name") or sid, site.get("base_url")))
            if not site.get("username") or not site.get("password"):
                code, detail = "FAIL_CONFIG", "该站点未填写账号或密码"
            else:
                try:
                    code, detail = run_one_site(pw, merge_site(cfg, site), args.mode, args.job)
                except Exception as e:
                    code, detail = "FAIL_UNKNOWN", "%s: %s" % (type(e).__name__, e)
                    log(traceback.format_exc(limit=4))
            all_ok = all_ok and code.startswith("OK")
            print("RESULT=%s|%s" % (code, detail), flush=True)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
