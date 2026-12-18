#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
验证码监控台 · 独立后端
=================================

只做一件事：把手机 / 转发脚本推上来的短信存进本地 SQLite，并给页面提供读接口。
单文件、纯标准库，不需要脚手架，不需要第三方包。

    python3 server.py            # 默认监听 127.0.0.1:8000
    python3 server.py --port 9000

首次启动会自动生成 config.json（含随机管理令牌与登录密码），并打印到终端。
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "monitor.db")
CONSOLE_PATH = os.path.join(BASE_DIR, "console.html")

SESSION_COOKIE = "sms_sess"
RELAY_MAX_ITEMS = 50          # 一次推送最多处理 50 条，防止被灌
FETCH_WAIT_MAX = 20           # 取结果最多等 20 秒
KEEP_ALIVE = 90               # 多久没有推送就算通道离线（秒）

DEFAULT_CONFIG = {
    "admin_token": "",        # 留空 = 首次启动自动生成
    "login_user": "admin",
    "login_pass": "",         # 留空 = 首次启动自动生成并打印
    "pc_token": "",           # 预留：电脑端远控密钥（本仓库未实现远控）
    "host": "127.0.0.1",
    "port": 8000,
    "session_ttl": 12 * 3600,
    "relay_token": "",        # 留空 = 只有管理令牌 / 登录会话能推送
}

_LOCK = threading.Lock()
_SESS = {}                    # 会话令牌 -> 过期时间戳
_JOBS = {}                    # 抓取任务 -> {"since": id, "at": ts}
_LASTPUSH = {}                # 通道 -> 最后一次推送时间
_CFG = {}


# ---------------------------------------------------------------- 基础工具

def log(msg):
    print("[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = db()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS sms(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device TEXT NOT NULL,
            address TEXT,
            body TEXT NOT NULL,
            sms_ts INTEGER NOT NULL,
            code TEXT,
            fingerprint TEXT NOT NULL UNIQUE,
            received_at INTEGER NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sms_time ON sms(sms_ts DESC)")
        conn.commit()
    finally:
        conn.close()


def load_config():
    global _CFG
    if not os.path.exists(CONFIG_PATH):
        c = dict(DEFAULT_CONFIG)
        c["admin_token"] = "adm_" + secrets.token_urlsafe(24)
        c["login_pass"] = secrets.token_urlsafe(10)
        c["pc_token"] = "pc_" + secrets.token_urlsafe(24)
        c["relay_token"] = secrets.token_urlsafe(24)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=2)
        log("已生成 config.json —— 登录用户名 %s，密码 %s"
            % (c["login_user"], c["login_pass"]))
        log("管理令牌 admin_token = %s" % c["admin_token"])
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg or {})
    _CFG = merged
    return merged


def now():
    return int(time.time())


def sha(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:20]


CODE_RE = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")


def pick_code(body):
    """从短信正文里挑一个最像验证码的数字串：优先「验证码」后面那串。"""
    if not body:
        return ""
    m = re.search(r"验证码[^\d]{0,12}(\d{4,8})", body)
    if m:
        return m.group(1)
    m = CODE_RE.search(body)
    return m.group(1) if m else ""


def parse_ts(v):
    """把时间统一成秒级时间戳：接受数字、毫秒数字、ISO 与常见中文格式。"""
    if v in (None, ""):
        return now()
    if isinstance(v, (int, float)):
        n = int(v)
        return n // 1000 if n > 10 ** 12 else n
    s = str(v).strip()
    if s.isdigit():
        n = int(s)
        return n // 1000 if n > 10 ** 12 else n
    s = s.replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return int(time.mktime(time.strptime(s[:19], fmt)))
        except Exception:
            pass
    return now()


def save_sms(device, address, body, ts, fingerprint=""):
    body = (body or "").strip()
    if not body:
        return False
    fp = fingerprint or sha("|".join([device or "", address or "", body, str(ts)]))
    conn = db()
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO sms(device,address,body,sms_ts,code,fingerprint,received_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (device or "android", address or "", body, int(ts), pick_code(body), fp, now()))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_sms(limit=30):
    conn = db()
    try:
        rows = conn.execute(
            "SELECT id,device,address,body,sms_ts,code FROM sms ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 200)),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def head_sms():
    conn = db()
    try:
        cnt, mx = conn.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM sms").fetchone()
        return int(cnt or 0), int(mx or 0)
    finally:
        conn.close()


def channel_of(device):
    d = (device or "").lower()
    return "termux" if "termux" in d else "apk"


def channel_online():
    out = {}
    for key in ("apk", "termux"):
        t = _LASTPUSH.get(key, 0)
        out[key] = t and (now() - t) < KEEP_ALIVE
    return out


def channel_payload():
    on = channel_online()
    items = []
    for key, name in (("apk", "APK"), ("termux", "Termux")):
        t = _LASTPUSH.get(key, 0)
        ago = -1 if not t else int(now() - t)
        items.append({"key": key, "name": name,
                      "online": bool(on.get(key)) and ago >= 0, "ago": ago})
    return items


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "VerificationCodeMonitor/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---- 输出 ----
    def send_bytes(self, code, body, ctype="text/html; charset=utf-8", headers=None, head_only=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def send_json(self, obj, code=200, headers=None):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8", headers)

    def body_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0:
            return {}
        try:
            raw = self.rfile.read(min(n, 4 * 1024 * 1024))
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {}

    # ---- 鉴权 ----
    def qs(self):
        return parse_qs(urlparse(self.path).query)

    def cookie_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == SESSION_COOKIE:
                return v.strip()
        return ""

    def session_ok(self, tok):
        if not tok:
            return False
        with _LOCK:
            exp = _SESS.get(tok)
            if not exp:
                return False
            if exp < now():
                _SESS.pop(tok, None)
                return False
            return True

    def new_session(self):
        tok = secrets.token_urlsafe(24)
        with _LOCK:
            # 顺手清掉过期会话，数量很小，直接全扫
            for k, exp in list(_SESS.items()):
                if exp < now():
                    _SESS.pop(k, None)
            _SESS[tok] = now() + int(_CFG.get("session_ttl") or 12 * 3600)
        return tok

    def auth(self, extra=""):
        """管理令牌、登录会话、或额外令牌（用于推送）三者任一即可。"""
        tok = (self.qs().get("token") or [""])[0] or self.cookie_token()
        admin = str(_CFG.get("admin_token") or "")
        if tok and admin and hmac.compare_digest(tok, admin):
            return True
        if extra and tok and hmac.compare_digest(tok, str(extra)):
            return True
        return self.session_ok(tok)

    def deny(self):
        self.send_json({"ok": False, "msg": "forbidden"}, 403)

    # ---- 路由 ----
    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            qs = self.qs()

            if path in ("/console.html", "/SmsConsole.html"):
                return self.serve_console()

            if path == "/":
                return self.send_bytes(302, b"", "text/plain; charset=utf-8",
                                       {"Location": "/console.html"})

            if path == "/health":
                cnt, mx = head_sms()
                return self.send_json({"ok": True, "time": now(), "count": cnt, "max_id": mx})

            if path == "/bg":
                return self.serve_bg()

            if path == "/api/login" and method == "POST":
                return self.api_login()

            if path == "/api/session":
                tok = self.cookie_token()
                if self.session_ok(tok):
                    return self.send_json({"ok": True, "token": tok,
                                           "pc_token": _CFG.get("pc_token") or ""})
                return self.send_json({"ok": False, "msg": "pin required"}, 403)

            if path == "/api/sms/head":
                if not self.auth():
                    return self.deny()
                cnt, mx = head_sms()
                return self.send_json({"ok": True, "cnt": cnt, "max_id": mx})

            if path == "/api/sms/list":
                if not self.auth():
                    return self.deny()
                try:
                    limit = int((qs.get("limit") or ["30"])[0])
                except Exception:
                    limit = 30
                return self.send_json({"ok": True, "items": list_sms(limit)})

            if path == "/api/phone/status":
                if not self.auth():
                    return self.deny()
                return self.send_json({"ok": True, "channels": channel_payload()})

            if path == "/api/pc/status":
                if not self.auth():
                    return self.deny()
                return self.send_json({"ok": False,
                                       "msg": "远控功能未包含在本仓库中"})

            if path == "/api/sms/fetch/result":
                if not self.auth():
                    return self.deny()
                return self.api_fetch_result(qs)

            if path == "/api/sms/fetch" and method == "POST":
                if not self.auth():
                    return self.deny()
                return self.api_fetch_start()

            if path == "/api/pc/act" and method == "POST":
                if not self.auth():
                    return self.deny()
                return self.send_json({"ok": False, "msg": "远控功能未包含在本仓库中"})

            if path in ("/api/sms/push", "/api/sms_push", "/push_sms") and method == "POST":
                return self.api_push()

            return self.send_json({"ok": False, "msg": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            import traceback
            log("处理请求出错: " + traceback.format_exc())
            try:
                self.send_json({"ok": False, "msg": "server error"}, 500)
            except Exception:
                pass

    # ---- 具体接口 ----
    def serve_console(self):
        if not os.path.isfile(CONSOLE_PATH):
            return self.send_bytes(500, b"console.html missing", "text/plain; charset=utf-8")
        with open(CONSOLE_PATH, "rb") as f:
            raw = f.read()
        return self.send_bytes(200, raw, "text/html; charset=utf-8",
                               {"Cache-Control": "no-store, must-revalidate"})

    def serve_bg(self):
        """一张极简渐变壁纸：页面在没有随机图接口时会退回这里，不至于 404 刷屏。"""
        svg = ("<svg xmlns='http://www.w3.org/2000/svg' width='1600' height='1000'>"
               "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
               "<stop offset='0' stop-color='#dfe9f7'/><stop offset='0.5' stop-color='#eef2f9'/>"
               "<stop offset='1' stop-color='#e6eef6'/></linearGradient></defs>"
               "<rect width='100%' height='100%' fill='url(#g)'/></svg>")
        return self.send_bytes(200, svg.encode("utf-8"), "image/svg+xml",
                               {"Cache-Control": "public, max-age=3600"})

    def api_login(self):
        body = self.body_json()
        user = str(body.get("username") or "").strip()
        pwd = str(body.get("password") or "")
        ok_user = hmac.compare_digest(user, str(_CFG.get("login_user") or ""))
        ok_pass = hmac.compare_digest(pwd, str(_CFG.get("login_pass") or ""))
        if not (ok_user and ok_pass):
            log("登录失败 user=%s ip=%s" % (user or "-", self.client_address[0]))
            return self.send_json({"ok": False, "msg": "账号或密码不正确"}, 401)
        tok = self.new_session()
        log("登录成功 ip=%s" % self.client_address[0])
        return self.send_json(
            {"ok": True, "message": "登录成功", "token": tok,
             "pc_token": _CFG.get("pc_token") or ""},
            headers={"Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Lax"
                                   % (SESSION_COOKIE, tok)})

    def api_push(self):
        body = self.body_json()
        tok = str(body.get("token") or "")
        extra = _CFG.get("relay_token") or ""
        if not self.auth(extra) and not (tok and extra and hmac.compare_digest(tok, str(extra))):
            return self.send_json({"ok": False, "msg": "forbidden"}, 403)
        items = body.get("messages") or body.get("sms") or []
        if isinstance(items, dict):
            items = [items]
        elif isinstance(items, str):
            try:
                parsed = json.loads(items)
                items = parsed if isinstance(parsed, list) else [parsed]
            except Exception:
                items = [ln for ln in items.splitlines() if ln.strip()]
        device = str(body.get("device") or "android")
        with _LOCK:
            _LASTPUSH[channel_of(device)] = now()
        added = skipped = 0
        for m in items[:RELAY_MAX_ITEMS]:
            if isinstance(m, str):
                try:
                    m = json.loads(m)
                except Exception:
                    if save_sms(device, "", m, now()):
                        added += 1
                    continue
            if not isinstance(m, dict):
                skipped += 1
                continue
            addr = str(m.get("address") or m.get("number") or m.get("from")
                       or m.get("sender") or "").strip()
            text = str(m.get("body") or m.get("text") or m.get("content")
                       or m.get("message") or "")
            ts = parse_ts(m.get("date") or m.get("ts") or m.get("received") or m.get("time"))
            if save_sms(device, addr, text, ts):
                added += 1
            else:
                skipped += 1
        log("推送 device=%s 收到=%d 新增=%d 跳过=%d"
            % (device, len(items), added, skipped))
        return self.send_json({"ok": True, "added": added, "skipped": skipped})

    def api_fetch_start(self):
        cnt, mx = head_sms()
        job = secrets.token_hex(6)
        with _LOCK:
            _JOBS[job] = {"since": mx, "at": now()}
            for k, v in list(_JOBS.items()):
                if now() - v["at"] > 600:
                    _JOBS.pop(k, None)
        return self.send_json({"ok": True, "job": job, "since": mx})

    def api_fetch_result(self, qs):
        job = (qs.get("job") or [""])[0]
        try:
            wait = int((qs.get("wait") or ["8"])[0])
        except Exception:
            wait = 8
        wait = max(0, min(wait, FETCH_WAIT_MAX))
        with _LOCK:
            info = _JOBS.get(job)
        if not info:
            return self.send_json({"ok": False, "msg": "任务不存在或已过期"}, 404)
        deadline = time.time() + wait
        since = info["since"]
        while True:
            conn = db()
            try:
                rows = conn.execute(
                    "SELECT device, COUNT(*) AS n FROM sms WHERE id > ? GROUP BY device",
                    (since,)).fetchall()
            finally:
                conn.close()
            if rows or time.time() >= deadline:
                break
            time.sleep(0.3)
        counts = {"apk": 0, "termux": 0}
        for r in rows:
            counts[channel_of(r["device"])] += int(r["n"] or 0)
        on = channel_online()
        self.send_json({
            "ok": True,
            "total": counts["apk"] + counts["termux"],
            "channels": [{"key": "apk", "count": counts["apk"]},
                         {"key": "termux", "count": counts["termux"]}],
            "apk_online": bool(on.get("apk")),
            "termux_online": bool(on.get("termux")),
        })


def main():
    args = sys.argv[1:]
    load_config()
    host = str(_CFG.get("host") or "127.0.0.1")
    port = int(_CFG.get("port") or 8000)
    # 命令行优先于 config.json，方便临时换个端口跑一份测试实例
    if "--host" in args:
        host = args[args.index("--host") + 1]
    if "--port" in args:
        port = int(args[args.index("--port") + 1])
    init_db()
    srv = ThreadingHTTPServer((host, port), Handler)
    log("验证码监控台已启动: http://%s:%d/console.html" % (host, port))
    log("数据文件: %s" % DB_PATH)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("收到中断，退出")


if __name__ == "__main__":
    main()
