# -*- coding: utf-8 -*-
"""多站点保活控制台 · Docker 版（v1.2）

Web 界面：管理任意多个站点、多时间点定时、立即执行、日志、验证码输入。
仅依赖 Python 标准库；执行逻辑交给 runner.py。
"""
from __future__ import annotations

import base64
import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

APP_ROOT = Path(os.environ.get("APP_ROOT") or Path(__file__).resolve().parent)
CONFIG_DIR = APP_ROOT / "config"
LOG_DIR = APP_ROOT / "logs"
JOBS_DIR = LOG_DIR / "jobs"
CAPTCHA_DIR = LOG_DIR / "captcha"
CONFIG_FILE = CONFIG_DIR / "config.json"
SCHEDULES_FILE = CONFIG_DIR / "schedules.json"
STATE_FILE = CONFIG_DIR / "schedule_state.json"
EXAMPLE_CONFIG = Path(__file__).resolve().parent / "config.example.json"
EXAMPLE_SCHEDULES = Path(__file__).resolve().parent / "schedules.example.json"
LOG_FILE = LOG_DIR / "mteam.log"
WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"
RUNNER = Path(__file__).resolve().parent / "runner.py"
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


# ---------------------------------------------------------------- 基础工具
def ensure_dirs():
    for d in (CONFIG_DIR, LOG_DIR, JOBS_DIR, CAPTCHA_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return copy.deepcopy(default)


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def migrate_legacy(cfg: dict) -> dict:
    """旧版单站点配置自动升级为 sites 数组。"""
    if cfg.get("sites"):
        return cfg
    site = cfg.get("site") or {}
    acc = cfg.get("account") or {}
    net = cfg.get("network") or {}
    br = cfg.get("browser") or {}
    cfg["sites"] = [{
        "id": "mteam", "name": "M-Team", "enabled": True,
        "base_url": site.get("base_url") or "https://kp.m-team.cc",
        "login_path": site.get("login_path") or "/login",
        "username": acc.get("username") or "", "password": acc.get("password") or "",
        "proxy": net.get("proxy"), "profile_dir": br.get("profile_dir") or "config/mteam_profile",
        "selectors": {"username": "#username", "password": "#password", "submit": "", "captcha": ""},
        "captcha_words": ["驗證碼", "验证码", "captcha"],
        "login_url_keywords": ["login"], "body_min": 20,
    }]
    return cfg


def init_files():
    ensure_dirs()
    if not CONFIG_FILE.exists():
        save_json(CONFIG_FILE, load_json(EXAMPLE_CONFIG, {}))
    else:
        cfg = load_json(CONFIG_FILE, {})
        migrated = migrate_legacy(cfg)
        if "sites" not in cfg:
            save_json(CONFIG_FILE, migrated)
    if not SCHEDULES_FILE.exists():
        save_json(SCHEDULES_FILE, load_json(EXAMPLE_SCHEDULES, {}))
    if not STATE_FILE.exists():
        save_json(STATE_FILE, {})


def masked_config() -> dict:
    cfg = copy.deepcopy(load_json(CONFIG_FILE, {}))
    if (cfg.get("account") or {}).get("password"):
        cfg["account"]["password"] = "******"
    for s in cfg.get("sites") or []:
        if s.get("password"):
            s["password"] = "******"
    return cfg


def local_now():
    tz_name = (load_json(SCHEDULES_FILE, {}).get("timezone") or "Asia/Shanghai")
    try:
        if ZoneInfo:
            return datetime.now(ZoneInfo(tz_name))
    except Exception:
        pass
    return datetime.now()


def now_str():
    return local_now().strftime("%Y-%m-%d %H:%M:%S")


def append_log(text):
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(text.rstrip("\n") + "\n")
    except Exception:
        pass


def tail_log(n=200):
    try:
        return "\n".join(LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except Exception:
        return ""


# ---------------------------------------------------------------- 任务管理
RUN_LOCK = threading.Lock()
RUN = {
    "id": 0, "mode": "", "lines": [], "done": True, "exit": None,
    "proc": None, "captcha": "", "result": "", "started": "",
    "site": "", "results": {},
}


def start_run(mode="keepalive", site_id=None):
    with RUN_LOCK:
        if not RUN["done"]:
            return None, "已有任务在执行，请等待结束"
        RUN["id"] += 1
        run_id = RUN["id"]
        RUN.update({"lines": [], "done": False, "exit": None, "proc": None,
                    "captcha": "", "result": "", "mode": mode, "started": now_str(),
                    "site": site_id or "", "results": {}})

    cmd = [sys.executable, "-u", str(RUNNER), "--job", str(run_id), "--mode", mode]
    if site_id:
        cmd += ["--site", str(site_id)]
    env = dict(os.environ)
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "APP_ROOT": str(APP_ROOT)})

    def work():
        current = ""
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(APP_ROOT), env=env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", bufsize=1)
            with RUN_LOCK:
                RUN["proc"] = proc
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                stamp = "[%s] " % now_str()
                with RUN_LOCK:
                    RUN["lines"].append(stamp + line)
                    if line.startswith("SITE|"):
                        parts = line.split("|", 2)
                        current = parts[1] if len(parts) > 1 else ""
                    elif line.startswith("MTEAM_CAPTCHA|"):
                        RUN["captcha"] = line.split("|", 1)[1]
                    elif line.startswith("MTEAM_CAPTCHA_DONE"):
                        RUN["captcha"] = ""
                    elif line.startswith("RESULT="):
                        RUN["result"] = line
                        if current:
                            RUN["results"][current] = line
                append_log(stamp + line)
            proc.wait(timeout=1800)
            code = proc.returncode
        except Exception as e:
            with RUN_LOCK:
                RUN["lines"].append("[%s] 执行异常: %r" % (now_str(), e))
            code = -1
        finally:
            try:
                (JOBS_DIR / ("%d.answer" % run_id)).unlink(missing_ok=True)
            except Exception:
                pass
        with RUN_LOCK:
            RUN["done"] = True
            RUN["exit"] = code
            RUN["captcha"] = ""

    threading.Thread(target=work, daemon=True).start()
    return run_id, None


# ---------------------------------------------------------------- 调度器
def next_run_text(sch, state):
    now = local_now()
    best = None
    for s in sch.get("schedules", []):
        if not s.get("enabled", True):
            continue
        if s.get("type") == "interval":
            try:
                minutes = max(1, int(s.get("minutes", 180)))
            except Exception:
                continue
            key = "interval:%s" % s.get("id")
            last = state.get(key)
            if last:
                try:
                    dt = datetime.fromisoformat(last)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=now.tzinfo)
                    nxt = dt + timedelta(minutes=minutes)
                    while nxt <= now:
                        nxt += timedelta(minutes=minutes)
                except Exception:
                    nxt = now
            else:
                nxt = now
        else:
            m = TIME_RE.match(str(s.get("time") or ""))
            if not m:
                continue
            nxt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
        if best is None or nxt < best:
            best = nxt
    return best.strftime("%Y-%m-%d %H:%M") if best else "未设置"


def scheduler_loop():
    while True:
        try:
            cfg = load_json(CONFIG_FILE, {})
            ready = [s for s in cfg.get("sites") or []
                     if s.get("enabled", True) and s.get("username") and s.get("password")]
            sch = load_json(SCHEDULES_FILE, {})
            state = load_json(STATE_FILE, {})
            now = local_now()
            due = None
            for s in sch.get("schedules", []):
                if not s.get("enabled", True):
                    continue
                sid = str(s.get("id") or "")
                if s.get("type") == "interval":
                    try:
                        minutes = max(1, int(s.get("minutes", 180)))
                    except Exception:
                        continue
                    key = "interval:%s" % sid
                    last = state.get(key)
                    if last and (now - datetime.fromisoformat(last).replace(tzinfo=now.tzinfo)).total_seconds() < minutes * 60:
                        continue
                    due = key
                    break
                m = TIME_RE.match(str(s.get("time") or ""))
                if not m:
                    continue
                sched_dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
                key = "daily:%s:%s" % (sid, now.strftime("%Y-%m-%d"))
                if now >= sched_dt and state.get(key) != "done":
                    # 首启动/长时间停机后，不补跑超过 15 分钟的过期任务
                    if (now - sched_dt).total_seconds() > 900:
                        state[key] = "done"
                        save_json(STATE_FILE, state)
                        continue
                    due = key
                    break
            if due and ready:
                with RUN_LOCK:
                    busy = not RUN["done"]
                if not busy:
                    state[due] = "done"
                    save_json(STATE_FILE, state)
                    append_log("[%s] [调度] 触发定时任务 %s" % (now_str(), due))
                    start_run("keepalive")
        except Exception as e:
            append_log("[%s] [调度] 异常: %r" % (now_str(), e))
        time.sleep(20)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "SiteKeepalive/1.2"

    def log_message(self, fmt, *args):
        pass

    def _authorized(self):
        user, pwd = os.environ.get("WEB_USER"), os.environ.get("WEB_PASS")
        if not user:
            return True
        hdr = self.headers.get("Authorization") or ""
        if not hdr.startswith("Basic "):
            return False
        try:
            u, p = base64.b64decode(hdr[6:]).decode("utf-8").split(":", 1)
            return u == user and p == (pwd or "")
        except Exception:
            return False

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _guard(self):
        if self._authorized():
            return True
        self._send(401, "Unauthorized", "text/plain; charset=utf-8",
                   {"WWW-Authenticate": 'Basic realm="Site Keepalive"'})
        return False

    def do_GET(self):
        if not self._guard():
            return
        u = urllib.parse.urlparse(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)

        if path in ("/", "/index.html"):
            try:
                self._send(200, WEB_INDEX.read_text(encoding="utf-8"), "text/html; charset=utf-8")
            except Exception as e:
                self._send(500, "页面读取失败: %r" % (e,), "text/plain; charset=utf-8")
            return

        if path == "/api/state":
            sch = load_json(SCHEDULES_FILE, {})
            state = load_json(STATE_FILE, {})
            with RUN_LOCK:
                info = {"running": not RUN["done"], "run_id": RUN["id"],
                        "mode": RUN["mode"], "captcha": RUN["captcha"],
                        "result": RUN["result"], "started": RUN["started"],
                        "site": RUN["site"], "results": dict(RUN["results"])}
            cfg = masked_config()
            profiles = list(CONFIG_DIR.glob("profiles/*")) + list(CONFIG_DIR.glob("mteam_profile"))
            self._json({
                "ok": True, "config": cfg, "sites": cfg.get("sites") or [],
                "schedules": sch.get("schedules", []),
                "timezone": sch.get("timezone") or "Asia/Shanghai",
                "server_time": now_str(), "next_run": next_run_text(sch, state),
                "job": info, "profile_count": len([p for p in profiles if p.is_dir()]),
                "version": "1.2.0",
            })
            return

        if path == "/api/job":
            run_id = int((qs.get("run") or ["0"])[0] or 0)
            pos = int((qs.get("pos") or ["0"])[0] or 0)
            with RUN_LOCK:
                if run_id != RUN["id"]:
                    self._json({"ok": False, "error": "任务编号已过期"})
                    return
                lines = RUN["lines"][pos:]
                self._json({"ok": True, "lines": lines, "pos": pos + len(lines),
                            "done": RUN["done"], "exit": RUN["exit"],
                            "captcha": RUN["captcha"], "result": RUN["result"],
                            "results": dict(RUN["results"])})
            return

        if path == "/api/logs":
            n = int((qs.get("lines") or ["200"])[0] or 200)
            self._json({"ok": True, "text": tail_log(n)})
            return

        if path == "/captcha.png":
            p = CAPTCHA_DIR / ("%s.png" % ((qs.get("run") or ["0"])[0] or "0"))
            if not p.exists():
                self._send(404, "暂无验证码截图", "text/plain; charset=utf-8")
                return
            self._send(200, p.read_bytes(), "image/png")
            return

        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if not self._guard():
            return
        path = urllib.parse.urlparse(self.path).path
        body = self._body()

        if path == "/api/config":
            cfg = load_json(CONFIG_FILE, {})
            net = cfg.setdefault("network", {})
            if "proxy" in body:
                net["proxy"] = str(body["proxy"]).strip() or None
            if "nav_timeout_ms" in body:
                net["nav_timeout_ms"] = int(body["nav_timeout_ms"])
            if "page_ready_timeout_ms" in body:
                net["page_ready_timeout_ms"] = int(body["page_ready_timeout_ms"])
            br = cfg.setdefault("browser", {})
            if "headless" in body:
                br["headless"] = bool(body["headless"])
            if "typing_delay_ms" in body:
                br["typing_delay_ms"] = int(body["typing_delay_ms"])
            cap = cfg.setdefault("captcha", {})
            if "max_wait_sec" in body:
                cap["max_wait_sec"] = int(body["max_wait_sec"])
            save_json(CONFIG_FILE, cfg)
            self._json({"ok": True, "message": "全局设置已保存"})
            return

        if path == "/api/sites":
            items = body.get("sites")
            if not isinstance(items, list):
                self._json({"ok": False, "error": "格式错误"})
                return
            old = {s.get("id"): s for s in (load_json(CONFIG_FILE, {}).get("sites") or [])}
            clean, seen = [], set()
            for raw in items:
                sid = str(raw.get("id") or "").strip() or ("site-%d" % int(time.time() * 1000))
                if sid in seen:
                    continue
                seen.add(sid)
                base = str(raw.get("base_url") or "").strip().rstrip("/")
                if not re.match(r"^https?://[^/]+", base):
                    self._json({"ok": False, "error": "站点 %s 地址需以 http:// 或 https:// 开头" % sid})
                    return
                pwd = str(raw.get("password") or "")
                if pwd == "******" or not pwd:
                    pwd = str((old.get(sid) or {}).get("password") or "")
                sels = raw.get("selectors") or {}
                item = {
                    "id": sid, "name": str(raw.get("name") or sid).strip(),
                    "enabled": bool(raw.get("enabled", True)),
                    "base_url": base,
                    "login_path": str(raw.get("login_path") or "/login"),
                    "username": str(raw.get("username") or "").strip(),
                    "password": pwd,
                    "proxy": str(raw.get("proxy") or "").strip() or None,
                    "profile_dir": str(raw.get("profile_dir") or ("config/profiles/" + sid)),
                    "selectors": {
                        "username": str(sels.get("username") or ""),
                        "password": str(sels.get("password") or ""),
                        "submit": str(sels.get("submit") or ""),
                        "captcha": str(sels.get("captcha") or ""),
                    },
                    "captcha_words": raw.get("captcha_words") or ["验证码", "captcha"],
                    "login_url_keywords": raw.get("login_url_keywords") or ["login"],
                    "body_min": int(raw.get("body_min") or 20),
                }
                clean.append(item)
            cfg = load_json(CONFIG_FILE, {})
            cfg["sites"] = clean
            save_json(CONFIG_FILE, cfg)
            self._json({"ok": True, "message": "已保存 %d 个站点" % len(clean)})
            return

        if path == "/api/schedules":
            items = body.get("schedules")
            if not isinstance(items, list):
                self._json({"ok": False, "error": "格式错误"})
                return
            clean = []
            for s in items:
                sid = str(s.get("id") or "")
                typ = "interval" if s.get("type") == "interval" else "daily"
                item = {"id": sid, "type": typ, "enabled": bool(s.get("enabled", True))}
                if typ == "interval":
                    item["minutes"] = max(1, int(s.get("minutes") or 180))
                else:
                    t = str(s.get("time") or "")
                    if not TIME_RE.match(t):
                        self._json({"ok": False, "error": "时间格式应为 HH:MM，例如 09:00"})
                        return
                    item["time"] = t
                clean.append(item)
            sch = load_json(SCHEDULES_FILE, {})
            sch["schedules"] = clean
            if body.get("timezone"):
                sch["timezone"] = str(body["timezone"])
            save_json(SCHEDULES_FILE, sch)
            self._json({"ok": True, "message": "定时计划已保存"})
            return

        if path == "/api/run":
            mode = str(body.get("mode") or "keepalive")
            if mode not in ("keepalive", "force", "check"):
                mode = "keepalive"
            run_id, err = start_run(mode, str(body.get("site") or "") or None)
            if err:
                self._json({"ok": False, "error": err})
            else:
                self._json({"ok": True, "run": run_id})
            return

        if path == "/api/captcha":
            run_id = str(body.get("run") or RUN["id"])
            answer = str(body.get("answer") or "").strip()
            if not answer:
                self._json({"ok": False, "error": "验证码不能为空"})
                return
            (JOBS_DIR / ("%s.answer" % run_id)).write_text(answer, encoding="utf-8")
            self._json({"ok": True, "message": "已提交，等待任务继续"})
            return

        self._json({"ok": False, "error": "not found"}, 404)


def main():
    init_files()
    port = int(os.environ.get("PORT") or 8765)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    append_log("[%s] 控制台启动，端口 %d" % (now_str(), port))
    print("多站点保活控制台已启动: http://0.0.0.0:%d/" % port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
