#!/usr/bin/env python3
"""开播了 Kaibole — 多平台主播开播邮件提醒（MVP）。

零外部依赖：Python 3.12 标准库 http.server + sqlite3。
启动：python3 app.py   （默认端口 8765，可用环境变量 PORT 改）

链路：注册 → 登录 → 添加主播 → （模拟）开播 → 邮件通知。
真实监控轮询以后接开源框架，接口见 monitor.py。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import mailer
import push
import lookup as room_lookup
import search as streamer_search

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "live_alert.db")
STATIC_INDEX = os.path.join(BASE_DIR, "static", "index.html")
PORT = int(os.environ.get("PORT", "8765"))
SESSION_TTL = 7 * 24 * 3600          # 会话 7 天
FREE_LIMIT = 3                       # 免费版每用户最多监控 3 个主播
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# 公网部署基础限流：同 IP 对敏感接口每小时次数上限（内存计数，重启清零）
RATE_LIMITS = {"/api/register": 10, "/api/login": 30,
               "/api/test-email": 10, "/api/search": 120,
               "/api/send-code": 20, "/api/push-bind": 10,
               "/api/push-test": 10, "/api/streamers": 60}
_rate_hits = {}


def rate_limited(ip, path):
    limit = RATE_LIMITS.get(path)
    if path.endswith("/simulate-live"):
        limit = 30
    if limit is None:
        return False
    now = time.time()
    key = (ip, path if not path.endswith("/simulate-live") else "simulate-live")
    hits = [t for t in _rate_hits.get(key, []) if now - t < 3600]
    if len(hits) >= limit:
        _rate_hits[key] = hits
        return True
    hits.append(now)
    _rate_hits[key] = hits
    if len(_rate_hits) > 10000:  # 防内存无限增长
        for k in [k for k, v in _rate_hits.items() if not v or now - v[-1] >= 3600]:
            del _rate_hits[k]
    return False

# 图形验证码：内存存储，一次性，5 分钟过期。发验证码/登录失败多次时要求。
_captchas = {}
_login_fails = {}  # email -> [timestamps]
_code_reqs = {}  # (ip,email) -> [timestamps]，前 3 次免图形验证码


def make_captcha():
    import random
    import secrets as _secrets
    chars = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    code = "".join(random.choice(chars) for _ in range(4))
    cid = _secrets.token_urlsafe(12)
    now = time.time()
    for k in [k for k, v in _captchas.items() if now - v[1] > 300]:
        del _captchas[k]
    _captchas[cid] = (code, now)
    texts = "".join(
        f'<text x="{18 + i * 28}" y="{32 + random.randint(-4, 4)}" '
        f'font-size="26" font-family="monospace" font-weight="bold" '
        f'fill="#14213D" transform="rotate({random.randint(-18, 18)} {18 + i * 28} 28)">{c}</text>'
        for i, c in enumerate(code))
    lines = "".join(
        f'<line x1="{random.randint(0, 130)}" y1="{random.randint(0, 44)}" '
        f'x2="{random.randint(0, 130)}" y2="{random.randint(0, 44)}" '
        f'stroke="#9FB2CF" stroke-width="1"/>' for _ in range(4))
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="130" height="44">'
           f'<rect width="130" height="44" fill="#EEF2F7"/>{lines}{texts}</svg>')
    return cid, svg


def check_captcha(cid, answer):
    if not isinstance(cid, str) or not isinstance(answer, str):
        return False
    item = _captchas.pop(cid, None)
    if not item or time.time() - item[1] > 300:
        return False
    return answer.strip().upper() == item[0]


# 链接域名 → 平台。前端有同一份映射做即时识别，后端再校验一遍。
PLATFORM_HOSTS = [
    ("live.bilibili.com", "bilibili"),
    ("bilibili.com", "bilibili"),
    ("douyu.com", "douyu"),
    ("huya.com", "huya"),
    ("twitch.tv", "twitch"),
]
PLATFORMS = {p for _, p in PLATFORM_HOSTS}
# 境外平台不展示主播名/头像/标题，只保留用户自己填的链接
FOREIGN_PLATFORMS = {"twitch"}


def detect_platform(url):
    host = (urlparse(url).hostname or "").lower()
    for suffix, platform in PLATFORM_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return platform
    return None


# 按房间号添加时拼直播间链接（{id} 为房间号/主播 ID）
ROOM_URL_TEMPLATES = {
    "bilibili": "https://live.bilibili.com/{id}",
    "douyu": "https://www.douyu.com/{id}",
    "huya": "https://www.huya.com/{id}",
    "twitch": "https://www.twitch.tv/{id}",
}
ROOM_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def extract_room_id(url):
    """从链接里提取房间标识。YouTube 是 /@handle/live 形式，取 handle。"""
    path = urlparse(url).path.strip("/")
    parts = path.split("/") if path else []
    if parts and parts[0].startswith("@"):
        return parts[0].lstrip("@")
    return parts[-1] if parts else ""


# ---------------------------------------------------------------- 数据库
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'free',
            notify_email TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS streamers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            platform TEXT NOT NULL,
            room_url TEXT NOT NULL,
            room_id TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'offline',
            notify_enabled INTEGER NOT NULL DEFAULT 1,
            last_checked_at INTEGER,
            created_at INTEGER NOT NULL
        );
        """)
        # 老库迁移：接收邮箱（NULL = 还没选过，首次登录弹窗询问）
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
        scols = [r[1] for r in conn.execute("PRAGMA table_info(streamers)")]
        if "last_title" not in scols:
            conn.execute("ALTER TABLE streamers ADD COLUMN last_title TEXT NOT NULL DEFAULT ''")
        if "notify_email" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN notify_email TEXT")
        if "serverchan_key" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN serverchan_key TEXT")
        if "bark_key" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN bark_key TEXT")
        if "webhook_url" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN webhook_url TEXT")
        for col in ("email_enabled", "serverchan_enabled", "bark_enabled", "webhook_enabled"):
            if col not in cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} INTEGER NOT NULL DEFAULT 1")
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS mail_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            user_id INTEGER,
            email TEXT NOT NULL DEFAULT '',
            sent_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS email_codes (
            email TEXT NOT NULL,
            purpose TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (email, purpose)
        )""")


# ---------------------------------------------------------------- 密码/会话
def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        _, iters, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, AttributeError):
        return False


def create_session(conn, user_id):
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
                 (token, user_id, int(time.time()) + SESSION_TTL))
    return token


def user_from_token(conn, token):
    if not token:
        return None
    row = conn.execute(
        """SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token = ? AND s.expires_at > ?""",
        (token, int(time.time()))).fetchone()
    return row


# ---------------------------------------------------------------- 邮箱验证码
CODE_TTL = 600          # 10 分钟
CODE_COOLDOWN = 60      # 同一邮箱同一用途 60 秒内只能发一次
CODE_MAX_ATTEMPTS = 5


def _code_hash(email, purpose, code):
    return hashlib.sha256(f"{email}:{purpose}:{code}".encode()).hexdigest()


def issue_code(conn, email, purpose):
    """生成并保存验证码。冷却中返回 None，否则返回 6 位验证码。"""
    now = int(time.time())
    row = conn.execute(
        "SELECT created_at FROM email_codes WHERE email = ? AND purpose = ?",
        (email, purpose)).fetchone()
    if row and now - row["created_at"] < CODE_COOLDOWN:
        return None
    code = f"{secrets.randbelow(1_000_000):06d}"
    conn.execute(
        "INSERT OR REPLACE INTO email_codes "
        "(email, purpose, code_hash, expires_at, attempts, created_at) "
        "VALUES (?, ?, ?, ?, 0, ?)",
        (email, purpose, _code_hash(email, purpose, code), now + CODE_TTL, now))
    conn.commit()
    return code


def verify_code(conn, email, purpose, code):
    """校验并消费验证码。返回 True/False。"""
    code = (code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return False
    row = conn.execute(
        "SELECT * FROM email_codes WHERE email = ? AND purpose = ?",
        (email, purpose)).fetchone()
    if not row or int(time.time()) > row["expires_at"]:
        return False
    if row["attempts"] >= CODE_MAX_ATTEMPTS:
        return False
    if not secrets.compare_digest(row["code_hash"], _code_hash(email, purpose, code)):
        conn.execute(
            "UPDATE email_codes SET attempts = attempts + 1 "
            "WHERE email = ? AND purpose = ?", (email, purpose))
        conn.commit()
        return False
    # 不删行：保留 created_at 让 60 秒重发冷却继续生效
    conn.execute("UPDATE email_codes SET expires_at = 0 "
                 "WHERE email = ? AND purpose = ?", (email, purpose))
    conn.commit()
    return True


def notify_email_of(user):
    """提醒邮件实际发到的邮箱：用户选过就用选的，没选过用注册邮箱。"""
    try:
        return user["notify_email"] or user["email"]
    except (KeyError, IndexError):
        return user["email"]


def _user_get(user, field):
    try:
        return user[field]
    except (KeyError, IndexError, TypeError):
        return None


def me_json(user):
    return {
        "email": user["email"],
        "plan": user["plan"],
        "notify_email": notify_email_of(user),
        "need_notify_setup": not user["notify_email"],
        "serverchan_bound": bool(_user_get(user, "serverchan_key")),
        "bark_bound": bool(_user_get(user, "bark_key")),
        "email_enabled": _user_get(user, "email_enabled") != 0,
        "serverchan_enabled": _user_get(user, "serverchan_enabled") != 0,
        "bark_enabled": _user_get(user, "bark_enabled") != 0,
        "webhook_bound": bool(_user_get(user, "webhook_url")),
        "webhook_enabled": _user_get(user, "webhook_enabled") != 0,
        "is_admin": _user_get(user, "email") == "admin@example.com",
    }



# ---------------------------------------------------------------- 发信防滥用
# 每封邮件都花钱（腾讯云 SES 按量），所有用户触发的发信都过配额：
#   test     测试邮件：每账号 10 分钟 1 封、每天 3 封
#   simulate 模拟开播：每账号 10 分钟 1 封、每天 5 封
#   code     验证码：每邮箱每天 10 封（另有 60 秒冷却 + IP 限频）
#   全局：test+simulate+code 每天合计 300 封封顶，给真实开播提醒留额度
#         （腾讯云当前单日上限 500）
MAIL_QUOTA = {
    "test": {"cooldown": 600, "per_user_day": 3},
    "simulate": {"cooldown": 600, "per_user_day": 5},
    "code": {"cooldown": 0, "per_email_day": 10},
}
GLOBAL_NON_ALERT_DAY = 300


def _day_start():
    lt = time.localtime()
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))


def mail_quota_error(conn, kind, user_id=None, email=""):
    """超限返回提示语，没超限返回 None。只查不记，发送成功后调 record_mail。"""
    now = int(time.time())
    day = _day_start()
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM mail_log WHERE kind != 'live' AND sent_at >= ?",
        (day,)).fetchone()["n"]
    if total >= GLOBAL_NON_ALERT_DAY:
        return "今天的测试/验证码邮件额度用完了，明天再试（开播提醒不受影响）"
    rule = MAIL_QUOTA[kind]
    if rule.get("cooldown") and user_id:
        last = conn.execute(
            "SELECT MAX(sent_at) AS t FROM mail_log WHERE kind = ? AND user_id = ?",
            (kind, user_id)).fetchone()["t"]
        if last and now - last < rule["cooldown"]:
            wait = (rule["cooldown"] - (now - last) + 59) // 60
            return f"刚发过，{wait} 分钟后再试"
    if rule.get("per_user_day") and user_id:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM mail_log WHERE kind = ? AND user_id = ? AND sent_at >= ?",
            (kind, user_id, day)).fetchone()["n"]
        if n >= rule["per_user_day"]:
            return f"今天已经发了 {n} 封，明天再试"
    if rule.get("per_email_day") and email:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM mail_log WHERE kind = ? AND email = ? AND sent_at >= ?",
            (kind, email, day)).fetchone()["n"]
        if n >= rule["per_email_day"]:
            return "这个邮箱今天收到的验证码太多了，明天再试"
    return None


def record_mail(conn, kind, user_id=None, email=""):
    conn.execute("INSERT INTO mail_log (kind, user_id, email, sent_at) VALUES (?, ?, ?, ?)",
                 (kind, user_id, email, int(time.time())))
    conn.commit()

# ---------------------------------------------------------------- 通知入口
def notify_live(conn, user, streamer_row):
    """开播通知统一入口。模拟开播和以后的真实监控轮询都调这里。

    返回 mailer 的结果 dict；用户关了通知时返回 {'skipped': True}。
    """
    if not streamer_row["notify_enabled"]:
        return {"skipped": True, "detail": "该主播的通知开关已关闭，未发送提醒"}
    sent_channels = []
    if _user_get(user, "email_enabled") == 0:
        result = {"skipped": True, "detail": "邮件渠道已关闭"}
    else:
        result = mailer.send_live_alert(notify_email_of(user), dict(streamer_row))
        if not result.get("skipped"):
            sent_channels.append("邮件")
    # 推送渠道（用户自备额度）：失败不影响邮件，记日志即可
    platform = streamer_row["platform"]
    pname = mailer.PLATFORM_NAMES.get(platform, platform)
    if platform in FOREIGN_PLATFORMS:
        title = "您关注的直播间开播了"
        body = f"{streamer_row['room_url']} 正在直播"
    else:
        title = f"{streamer_row['display_name']} 开播了"
        body = f"{pname} · {streamer_row['last_title'] or '直播进行中'}\n{streamer_row['room_url']}"
    skey = _user_get(user, "serverchan_key")
    if skey and _user_get(user, "serverchan_enabled") != 0:
        try:
            push.send_serverchan(skey, title, body)
            sent_channels.append("Server酱")
        except Exception as e:
            print(f"[push] Server酱失败 user {user['id']}: {e}")
    bkey = _user_get(user, "bark_key")
    if bkey and _user_get(user, "bark_enabled") != 0:
        try:
            push.send_bark(bkey, title, body, streamer_row["room_url"])
            sent_channels.append("Bark")
        except Exception as e:
            print(f"[push] Bark失败 user {user['id']}: {e}")
    wurl = _user_get(user, "webhook_url")
    if wurl and _user_get(user, "webhook_enabled") != 0:
        try:
            push.send_webhook(wurl, {
                "event": "live", "title": title, "body": body,
                "platform": platform, "room_url": streamer_row["room_url"],
                "streamer": "" if platform in FOREIGN_PLATFORMS else streamer_row["display_name"],
                "live_title": "" if platform in FOREIGN_PLATFORMS else (streamer_row["last_title"] or ""),
            })
            sent_channels.append("Webhook")
        except Exception as e:
            print(f"[push] Webhook失败 user {user['id']}: {e}")
    result = dict(result)
    result["sent_channels"] = sent_channels
    if sent_channels:
        result.pop("skipped", None)
    return result


HERO_STREAMERS = [
    ("飞天狙想要努力变胖", "bilibili", "23197314"),
    ("玩机器丶Machine", "douyu", "6979222"),
    ("xQc", "twitch", "xqc"),
    ("炫神_", "bilibili", "14709735"),
]
_hero_cache = {"at": 0, "data": None}
import threading as _threading
_hero_lock = _threading.Lock()


def hero_status():
    import time as _time
    now = _time.time()
    if _hero_cache["data"] and now - _hero_cache["at"] < 60:
        return _hero_cache["data"]
    if not _hero_lock.acquire(blocking=False):
        return _hero_cache["data"] or []
    try:
        return _hero_status_locked(now)
    finally:
        _hero_lock.release()


def _hero_status_locked(now):
    from concurrent.futures import ThreadPoolExecutor
    def one(item):
        name, platform, room_id = item
        info = room_lookup.lookup_room(platform, room_id)
        return {"name": name, "platform": platform,
                "is_live": bool(info and info.get("is_live")),
                "title": (info or {}).get("title") or ""}
    with ThreadPoolExecutor(max_workers=4) as ex:
        out = list(ex.map(one, HERO_STREAMERS))
    _hero_cache.update(at=now, data=out)
    return out


def streamer_json(row):
    return {
        "id": row["id"],
        "platform": row["platform"],
        "platform_name": mailer.PLATFORM_NAMES.get(row["platform"], row["platform"]),
        "room_url": row["room_url"],
        "room_id": row["room_id"],
        "display_name": row["room_url"] if row["platform"] in FOREIGN_PLATFORMS else row["display_name"],
        "last_title": "" if row["platform"] in FOREIGN_PLATFORMS else (row["last_title"] if "last_title" in row.keys() else ""),
        "status": row["status"],
        "notify_enabled": bool(row["notify_enabled"]),
        "last_checked_at": row["last_checked_at"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "Kaibole/0.1"

    def log_message(self, fmt, *args):  # 安静一点，只打一行
        print(f"[{self.command}] {self.path} -> {args[1] if len(args) > 1 else ''}")

    # ---- 基础工具
    def send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def client_ip(self):
        # 应用只监听本机、前面是 Caddy，X-Forwarded-For 可信
        xff = self.headers.get("X-Forwarded-For") or ""
        # Caddy 把真实 IP 追加在最后，取最后一个防伪造 XFF 绕限流
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        return parts[-1] if parts else self.client_address[0]

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length == 0:
            return {}
        if length > 65536:  # 请求体上限 64KB，防大包打爆内存
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def session_cookie(self, token):
        c = cookies.SimpleCookie()
        c["session"] = token
        c["session"]["path"] = "/"
        c["session"]["httponly"] = True
        c["session"]["samesite"] = "Lax"
        if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
            c["session"]["secure"] = True
        c["session"]["max-age"] = str(SESSION_TTL)
        return c.output(header="").strip()

    def session_token(self):
        raw = self.headers.get("Cookie") or ""
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw)
        except cookies.CookieError:
            return None
        morsel = jar.get("session")
        return morsel.value if morsel else None

    def current_user(self, conn):
        return user_from_token(conn, self.session_token())

    def require_user(self, conn):
        user = self.current_user(conn)
        if user is None:
            self.send_json(401, {"message": "尚未登录或登录已过期，请重新登录"})
        return user

    # ---- 路由

    # ------------------------------------------------ 一次性发信配置页
    def handle_setup(self, token, data=None):
        """仅当服务器上存在 setup-token.txt 且 token 匹配时可用；保存后自毁。"""
        base = os.path.dirname(os.path.abspath(__file__))
        token_path = os.path.join(base, "setup-token.txt")
        try:
            expected = open(token_path).read().strip()
        except OSError:
            return self.send_json(404, {"message": "找不到这个页面"})
        if not expected or token != expected:
            return self.send_json(404, {"message": "找不到这个页面"})
        if data is None:
            html = """<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>开播了 · Twitch 配置</title>
<body style="font-family:system-ui;max-width:480px;margin:40px auto;padding:0 16px">
<h2>Twitch API 配置</h2>
<p>填完点保存，密钥只存在服务器上，页面随即失效。</p>
<form id=f>
<label>Client ID<br><input name=TWITCH_CLIENT_ID required style="width:100%"></label><br><br>
<label>Client Secret<br><input name=TWITCH_CLIENT_SECRET required type=password style="width:100%"></label><br><br>
<button style="padding:10px 28px">保存</button>
</form><p id=m></p>
<script>
f.onsubmit=async e=>{e.preventDefault();
 const body=Object.fromEntries(new FormData(f));
 const r=await fetch(location.pathname,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
 const d=await r.json(); m.textContent=d.message; if(r.ok) f.remove();};
</script></body>"""
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        keys = ["TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET"]
        vals = {k: str(data.get(k) or "").strip() for k in keys}
        if not all(vals.values()) or any("\n" in v or "\r" in v for v in vals.values()):
            return self.send_json(400, {"message": "有字段没填或格式不对"})
        env_path = os.path.join(base, "twitch.env")
        with open(env_path, "w") as fh:
            fh.write("\n".join(f"{k}={vals[k]}" for k in keys) + "\n")
        os.chmod(env_path, 0o600)
        os.remove(token_path)
        return self.send_json(200, {"message": "保存成功，配置页已失效。回聊天告诉 Muse 一声即可。"})

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.serve_index()
        if path == "/robots.txt":
            body = b"User-agent: *\nAllow: /\nSitemap: https://example.com/sitemap.xml\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/sitemap.xml":
            body = (b'<?xml version="1.0" encoding="UTF-8"?>'
                    b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    b'<url><loc>https://example.com/</loc></url></urlset>')
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/setup/"):
            return self.handle_setup(path[len("/setup/"):])
        if path == "/api/captcha":
            cid, svg = make_captcha()
            return self.send_json(200, {"id": cid, "svg": svg})
        if path == "/api/hero-status":
            return self.send_json(200, {"streamers": hero_status()})
        if path == "/api/admin-stats":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                if user["email"] != "admin@example.com":
                    return self.send_json(403, {"message": "无权限"})
                now = int(time.time())
                day = now - now % 86400
                def one(sql, *args):
                    return conn.execute(sql, args).fetchone()[0]
                stats = {
                    "users_total": one("SELECT COUNT(*) FROM users"),
                    "users_today": one("SELECT COUNT(*) FROM users WHERE created_at >= ?", day),
                    "users_7d": one("SELECT COUNT(*) FROM users WHERE created_at >= ?", now - 7*86400),
                    "streamers_total": one("SELECT COUNT(*) FROM streamers"),
                    "rooms_unique": one("SELECT COUNT(*) FROM (SELECT DISTINCT platform, room_id FROM streamers)"),
                    "mail_today": one("SELECT COUNT(*) FROM mail_log WHERE sent_at >= ?", day),
                    "mail_7d": one("SELECT COUNT(*) FROM mail_log WHERE sent_at >= ?", now - 7*86400),
                    "mail_total": one("SELECT COUNT(*) FROM mail_log"),
                    "mail_live_today": one("SELECT COUNT(*) FROM mail_log WHERE kind='live' AND sent_at >= ?", day),
                    "push_bound": one("SELECT COUNT(*) FROM users WHERE serverchan_key IS NOT NULL OR bark_key IS NOT NULL OR webhook_url IS NOT NULL"),
                }
                stats["ses_daily_cap"] = 500
                stats["ses_today_remain"] = max(0, 500 - stats["mail_today"])
                stats["ses_free_total"] = 1000
                stats["ses_free_remain_est"] = max(0, 1000 - stats["mail_total"])
                stats["mail_daily_avg_7d"] = round(stats["mail_7d"] / 7, 1)
                stats["users_daily_avg_7d"] = round(stats["users_7d"] / 7, 1)
            return self.send_json(200, stats)
        if path == "/api/me":
            with db() as conn:
                user = self.require_user(conn)
                if user:
                    self.send_json(200, me_json(user))
            return
        if path == "/api/search":
            if rate_limited(self.client_ip(), "/api/search"):
                return self.send_json(429, {"message": "搜索过于频繁，请稍后再试"})
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
            qs = parse_qs(urlparse(self.path).query)
            keyword = (qs.get("q") or [""])[0].strip()
            platform = (qs.get("platform") or ["all"])[0].strip().lower()
            if len(keyword) < 1 or len(keyword) > 40:
                return self.send_json(400, {"message": "请输入主播名称（1-40 个字符）"})
            if platform != "all" and platform not in streamer_search.SEARCHERS:
                return self.send_json(400, {"message": "该平台暂不支持按名称搜索，请选择全部平台或使用房间号添加"})
            results, failed = streamer_search.search_streamers(
                keyword, None if platform == "all" else [platform])
            return self.send_json(200, {"results": results, "failed_platforms": failed})
        if path == "/api/lookup":
            if rate_limited(self.client_ip(), "/api/search"):
                return self.send_json(429, {"message": "查询过于频繁，请稍后再试"})
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
            qs = parse_qs(urlparse(self.path).query)
            platform = (qs.get("platform") or [""])[0].strip().lower()
            room_id = (qs.get("room_id") or [""])[0].strip().lstrip("@")
            if platform not in PLATFORMS or not ROOM_ID_RE.match(room_id):
                return self.send_json(400, {"message": "请选择平台并输入房间号"})
            if platform not in room_lookup.LOOKUPERS:
                return self.send_json(200, {"found": False, "unsupported": True,
                                            "platform": platform, "room_id": room_id})
            info = room_lookup.lookup_room(platform, room_id)
            if not info:
                return self.send_json(200, {"found": False, "unsupported": False,
                                            "platform": platform, "room_id": room_id})
            if platform in FOREIGN_PLATFORMS:
                info["display_name"] = ROOM_URL_TEMPLATES[platform].format(id=info["room_id"])
                info["avatar"] = ""
                info["title"] = ""
                info["category"] = ""
                info["followers"] = None
            info.update({
                "found": True, "platform": platform,
                "room_url": ROOM_URL_TEMPLATES[platform].format(id=info["room_id"]),
            })
            return self.send_json(200, info)
        if path == "/api/streamers":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                rows = conn.execute(
                    "SELECT * FROM streamers WHERE user_id = ? ORDER BY created_at, id",
                    (user["id"],)).fetchall()
                self.send_json(200, {
                    "streamers": [streamer_json(r) for r in rows],
                    "limit": FREE_LIMIT if user["plan"] == "free" else None,
                    "plan": user["plan"],
                })
            return
        self.send_json(404, {"message": "找不到这个页面"})

    def do_POST(self):
        path = urlparse(self.path).path
        if rate_limited(self.client_ip(), path):
            return self.send_json(429, {"message": "操作过于频繁，请稍后再试"})
        data = self.read_json()
        if data is None:
            return self.send_json(400, {"message": "请求格式不对，请刷新页面重试"})
        if path.startswith("/setup/"):
            return self.handle_setup(path[len("/setup/"):], data)

        if path == "/api/send-code":
            return self.handle_send_code(data)
        if path == "/api/register":
            return self.handle_register(data)
        if path == "/api/login":
            return self.handle_login(data)
        if path == "/api/change-password":
            return self.handle_change_password(data)
        if path == "/api/logout":
            with db() as conn:
                raw = self.headers.get("Cookie") or ""
                jar = cookies.SimpleCookie()
                try:
                    jar.load(raw)
                    if jar.get("session"):
                        conn.execute("DELETE FROM sessions WHERE token = ?",
                                     (jar["session"].value,))
                except cookies.CookieError:
                    pass
            c = cookies.SimpleCookie()
            c["session"] = ""
            c["session"]["path"] = "/"
            c["session"]["max-age"] = "0"
            return self.send_json(200, {"message": "已退出登录"},
                                  {"Set-Cookie": c.output(header="").strip()})
        if path == "/api/notify-email":
            email = (data.get("email") if isinstance(data.get("email"), str) else "").strip().lower()
            if not EMAIL_RE.match(email):
                return self.send_json(400, {"message": "邮箱格式不正确，请检查 @ 与域名"})
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                # 换成新邮箱要验证码证明是本人的；用注册邮箱不用（注册时已验证）
                if email != user["email"] and not verify_code(
                        conn, email, "notify", data.get("code")):
                    return self.send_json(400, {"message": "验证码不正确或已过期，请重新获取"})
                conn.execute("UPDATE users SET notify_email = ? WHERE id = ?",
                             (email, user["id"]))
                conn.commit()
                user = conn.execute("SELECT * FROM users WHERE id = ?",
                                    (user["id"],)).fetchone()
            body = me_json(user)
            body["message"] = f"提醒邮件会发到 {email}"
            return self.send_json(200, body)
        if path == "/api/streamers":
            return self.handle_add_streamer(data)
        if path == "/api/notify-all":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                enabled = 1 if data.get("enabled") else 0
                conn.execute("UPDATE streamers SET notify_enabled = ? WHERE user_id = ?",
                             (enabled, user["id"]))
                conn.commit()
                return self.send_json(200, {"message": "已打开全部开播提醒" if enabled
                                            else "已关闭全部开播提醒，不会再收到提醒邮件"})
        if path == "/api/push-bind":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                channel = str(data.get("channel") or "")
                value = str(data.get("value") or "").strip()
                if channel == "serverchan":
                    if value and not push.SERVERCHAN_KEY_RE.match(value):
                        return self.send_json(400, {"message": "SendKey 格式不对，请在 Server酱后台完整复制（Turbo 以 SCT 开头，Max 以 scx- 开头）"})
                    if value:
                        try:
                            push.send_serverchan(value, "开播了 Kaibole 绑定成功",
                                                 "收到这条说明 Server酱绑定成功，主播开播时会这样提醒您。")
                        except Exception as e:
                            return self.send_json(400, {"message": f"SendKey 验证失败，未绑定：{e}"})
                    conn.execute("UPDATE users SET serverchan_key = ? WHERE id = ?",
                                 (value or None, user["id"]))
                elif channel == "webhook":
                    url = push.validate_webhook_url(value) if value else None
                    if value and not url:
                        return self.send_json(400, {"message": "Webhook 地址不对，只支持公网 http/https 地址"})
                    if url:
                        try:
                            push.send_webhook(url, {"event": "bind",
                                "title": "开播了 Kaibole 绑定成功",
                                "body": "收到这条说明 Webhook 绑定成功，主播开播时会这样提醒您。"})
                        except Exception as e:
                            return self.send_json(400, {"message": f"Webhook 验证失败，未绑定：{e}"})
                    conn.execute("UPDATE users SET webhook_url = ? WHERE id = ?",
                                 (url, user["id"]))
                elif channel == "bark":
                    key = push.parse_bark_key(value) if value else None
                    if value and not key:
                        return self.send_json(400, {"message": "Bark 地址不对，请粘贴 App 里 https://api.day.app/ 开头的推送地址或 key"})
                    if key:
                        try:
                            push.send_bark(key, "开播了 Kaibole 绑定成功",
                                           "收到这条说明 Bark 绑定成功，主播开播时会这样提醒您。")
                        except Exception as e:
                            return self.send_json(400, {"message": f"Bark 验证失败，未绑定：{e}"})
                    conn.execute("UPDATE users SET bark_key = ? WHERE id = ?",
                                 (key, user["id"]))
                else:
                    return self.send_json(400, {"message": "未知推送渠道"})
                conn.commit()
                user = conn.execute("SELECT * FROM users WHERE id = ?",
                                    (user["id"],)).fetchone()
            body = me_json(user)
            body["message"] = "已绑定并发送验证推送，开播时会同步提醒" if value else "已解绑"
            return self.send_json(200, body)
        if path == "/api/channel-toggle":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                channel = str(data.get("channel") or "")
                col = {"email": "email_enabled", "serverchan": "serverchan_enabled",
                       "bark": "bark_enabled", "webhook": "webhook_enabled"}.get(channel)
                if not col:
                    return self.send_json(400, {"message": "未知推送渠道"})
                enabled = 1 if data.get("enabled") else 0
                conn.execute(f"UPDATE users SET {col} = ? WHERE id = ?",
                             (enabled, user["id"]))
                conn.commit()
                user = conn.execute("SELECT * FROM users WHERE id = ?",
                                    (user["id"],)).fetchone()
            body = me_json(user)
            names = {"email": "邮件", "serverchan": "Server酱", "bark": "Bark", "webhook": "Webhook"}
            body["message"] = f"{names[channel]}提醒已{'打开' if enabled else '关闭'}"
            return self.send_json(200, body)
        if path == "/api/push-test":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                channel = str(data.get("channel") or "")
                err = mail_quota_error(conn, "test", user["id"], notify_email_of(user))
                if err:
                    return self.send_json(429, {"message": err})
                try:
                    if channel == "serverchan" and _user_get(user, "serverchan_key"):
                        push.send_serverchan(user["serverchan_key"], "开播了 Kaibole 测试推送",
                                             "收到这条说明 Server酱绑定成功，主播开播时会这样提醒您。")
                    elif channel == "webhook" and _user_get(user, "webhook_url"):
                        push.send_webhook(user["webhook_url"], {
                            "event": "test", "title": "开播了 Kaibole 测试推送",
                            "body": "收到这条说明 Webhook 绑定成功，主播开播时会这样提醒您。"})
                    elif channel == "bark" and _user_get(user, "bark_key"):
                        push.send_bark(user["bark_key"], "开播了 Kaibole 测试推送",
                                       "收到这条说明 Bark 绑定成功，主播开播时会这样提醒您。")
                    else:
                        return self.send_json(400, {"message": "请先绑定该渠道再测试"})
                except Exception as e:
                    return self.send_json(502, {"message": f"推送没发出去：{e}"})
                record_mail(conn, "test", user["id"], notify_email_of(user))
                msgs = {"serverchan": "测试推送已发送，请查看微信",
                        "bark": "测试推送已发送，请查看手机",
                        "webhook": "测试 Webhook 已发送，请查看您的接收端"}
                return self.send_json(200, {"message": msgs.get(channel, "测试推送已发送")})
        if path == "/api/test-email":
            with db() as conn:
                user = self.require_user(conn)
                if not user:
                    return
                err = mail_quota_error(conn, "test", user["id"], notify_email_of(user))
                if err:
                    return self.send_json(429, {"message": err})
                try:
                    result = mailer.send_test_email(notify_email_of(user))
                    record_mail(conn, "test", user["id"], notify_email_of(user))
                except Exception as e:  # SMTP 故障等
                    return self.send_json(502, {"message": f"邮件没发出去：{e}"})
                return self.send_json(200, {"message": "测试邮件已发送，请查收邮箱（未收到请检查垃圾邮件箱）",
                                            **result})
        m = re.fullmatch(r"/api/streamers/(\d+)/simulate-live", path)
        if m:
            return self.handle_simulate_live(int(m.group(1)))
        self.send_json(404, {"message": "找不到这个页面"})

    def do_PATCH(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/streamers/(\d+)", path)
        if not m:
            return self.send_json(404, {"message": "找不到这个页面"})
        data = self.read_json()
        if data is None or "notify_enabled" not in data:
            return self.send_json(400, {"message": "缺少 notify_enabled 字段"})
        with db() as conn:
            user = self.require_user(conn)
            if not user:
                return
            cur = conn.execute(
                "UPDATE streamers SET notify_enabled = ? WHERE id = ? AND user_id = ?",
                (1 if data["notify_enabled"] else 0, int(m.group(1)), user["id"]))
            if cur.rowcount == 0:
                return self.send_json(404, {"message": "该主播不在您的监控列表中"})
            row = conn.execute("SELECT * FROM streamers WHERE id = ?",
                               (int(m.group(1)),)).fetchone()
            self.send_json(200, {"streamer": streamer_json(row)})

    def do_DELETE(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/streamers/(\d+)", path)
        if not m:
            return self.send_json(404, {"message": "找不到这个页面"})
        with db() as conn:
            user = self.require_user(conn)
            if not user:
                return
            cur = conn.execute("DELETE FROM streamers WHERE id = ? AND user_id = ?",
                               (int(m.group(1)), user["id"]))
            if cur.rowcount == 0:
                return self.send_json(404, {"message": "该主播不在您的监控列表中"})
            self.send_json(200, {"message": "已删除，将不再监控该主播"})

    # ---- 具体处理
    def serve_index(self):
        try:
            with open(STATIC_INDEX, "rb") as f:
                body = f.read()
        except FileNotFoundError:
            return self.send_json(500, {"message": "前端文件缺失"})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_send_code(self, data):
        email = (data.get("email") if isinstance(data.get("email"), str) else "").strip().lower()
        purpose = (data.get("purpose") if isinstance(data.get("purpose"), str) else "").strip()
        if purpose not in ("register", "notify", "password"):
            return self.send_json(400, {"message": "请求不对，请刷新页面重试"})
        if not EMAIL_RE.match(email):
            return self.send_json(400, {"message": "邮箱格式不正确，请检查 @ 与域名"})
        now = time.time()
        key = self.client_ip()
        reqs = [t for t in _code_reqs.get(key, []) if now - t < 3600]
        if len(reqs) >= 3 and not check_captcha(data.get("captcha_id"), data.get("captcha")):
            return self.send_json(400, {"message": "操作频繁，请输入图形验证码",
                                        "need_captcha": True})
        reqs.append(now)
        _code_reqs[key] = reqs
        with db() as conn:
            if purpose == "notify":
                user = self.require_user(conn)
                if not user:
                    return
                if email == user["email"]:
                    return self.send_json(400, {"message": "该邮箱为您的注册邮箱，无需验证码，请直接选择「使用注册邮箱」"})
            if purpose == "password":
                # 修改/重置密码：验证码只发给已注册邮箱。
                # 未注册也返回同样的成功提示，避免被用来枚举注册邮箱；
                # 这里直接不发码，前端提示一致。
                exists = conn.execute(
                    "SELECT id FROM users WHERE email = ?", (email,)).fetchone()
                if not exists:
                    return self.send_json(200, {
                        "message": f"如果 {email} 注册过，验证码已发送，10 分钟内有效",
                        "dev_mode": False})
            if purpose == "register":
                exists = conn.execute(
                    "SELECT id FROM users WHERE email = ?", (email,)).fetchone()
                if exists:
                    return self.send_json(409, {"message": "该邮箱已注册，请直接登录"})
            err = mail_quota_error(conn, "code", None, email)
            if err:
                return self.send_json(429, {"message": err})
            code = issue_code(conn, email, purpose)
        if code is None:
            return self.send_json(429, {"message": "验证码已发送，请 60 秒后重试"})
        try:
            result = mailer.send_code_email(email, code, purpose)
            with db() as conn:
                record_mail(conn, "code", None, email)
        except Exception as e:
            return self.send_json(502, {"message": f"验证码邮件没发出去：{e}"})
        body = {"message": f"验证码已发到 {email}，10 分钟内有效",
                "dev_mode": result["dev_mode"]}
        if result["dev_mode"]:
            # 未配置 SMTP 的开发模式：把验证码透传前端方便测试。
            # 配好 SMTP 后 dev_mode=False，这里不会泄露验证码。
            body["dev_code"] = code
        return self.send_json(200, body)


    def handle_change_password(self, data):
        """邮箱验证码修改/重置密码。登录状态改自己账号；未登录凭邮箱+验证码重置。"""
        code = (data.get("code") if isinstance(data.get("code"), str) else "").strip()
        new_password = data.get("new_password") or ""
        if len(new_password) < 8:
            return self.send_json(400, {"message": "新密码至少 8 位，请设置更长的密码"})
        with db() as conn:
            user = self.current_user(conn)
            if user:
                email = user["email"]
            else:
                email = (data.get("email") if isinstance(data.get("email"), str) else "").strip().lower()
                user = conn.execute("SELECT * FROM users WHERE email = ?",
                                    (email,)).fetchone()
                if not user:
                    return self.send_json(400, {"message": "验证码不正确或已过期，请重新获取"})
            if not verify_code(conn, email, "password", code):
                return self.send_json(400, {"message": "验证码不正确或已过期，请重新获取"})
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                         (hash_password(new_password), user["id"]))
            # 其他设备全部下线，只保留当前会话（未登录重置则全部下线）
            token = self.session_token()
            if token:
                conn.execute("DELETE FROM sessions WHERE user_id = ? AND token != ?",
                             (user["id"], token))
            else:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
            conn.commit()
        return self.send_json(200, {"message": "密码已修改，其他设备已下线"})

    def handle_register(self, data):
        email = (data.get("email") if isinstance(data.get("email"), str) else "").strip().lower()
        password = data.get("password") or ""
        if not EMAIL_RE.match(email):
            return self.send_json(400, {"message": "邮箱格式不正确，请检查 @ 与域名"})
        if len(password) < 8:
            return self.send_json(400, {"message": "密码至少 8 位，请设置更长的密码"})
        with db() as conn:
            exists = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if exists:
                return self.send_json(409, {"message": "该邮箱已注册，请直接登录"})
            if not verify_code(conn, email, "register", data.get("code")):
                return self.send_json(400, {"message": "验证码不正确或已过期，请重新获取"})
            cur = conn.execute(
                "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                (email, hash_password(password), int(time.time())))
            token = create_session(conn, cur.lastrowid)
            conn.commit()
        self.send_json(201, {"email": email, "plan": "free",
                             "notify_email": email, "need_notify_setup": True,
                             "message": "注册成功，已自动登录"},
                       {"Set-Cookie": self.session_cookie(token)})

    def handle_login(self, data):
        email = (data.get("email") if isinstance(data.get("email"), str) else "").strip().lower()
        password = data.get("password") or ""
        now = time.time()
        fails = [t for t in _login_fails.get(email, []) if now - t < 900]
        _login_fails[email] = fails
        if len(fails) >= 10:
            return self.send_json(429, {"message": "登录失败次数过多，请 15 分钟后再试"})
        if len(fails) >= 3 and not check_captcha(data.get("captcha_id"), data.get("captcha")):
            return self.send_json(400, {"message": "请输入图形验证码",
                                        "need_captcha": True})
        with db() as conn:
            user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            # 不泄露账号是否存在：两种情况同一句提示
            if user is None or not verify_password(password, user["password_hash"]):
                fails.append(now)
                _login_fails[email] = fails
                return self.send_json(401, {"message": "邮箱或密码不正确，请检查后重试",
                                            "need_captcha": len(fails) >= 3})
            _login_fails.pop(email, None)
            token = create_session(conn, user["id"])
            conn.commit()
        body = me_json(user)
        body["message"] = "登录成功"
        self.send_json(200, body, {"Set-Cookie": self.session_cookie(token)})

    def handle_add_streamer(self, data):
        raw = (data.get("room_url") if isinstance(data.get("room_url"), str) else "").strip()
        display_name = (data.get("display_name") if isinstance(data.get("display_name"), str) else "").strip()[:60]
        last_title = (data.get("title") if isinstance(data.get("title"), str) else "").strip()[:120]
        chosen = (data.get("platform") if isinstance(data.get("platform"), str) else "").strip().lower()
        with db() as conn:
            user = self.require_user(conn)
            if not user:
                return
            if raw.startswith(("http://", "https://")):
                # 粘贴链接：以链接识别的平台为准，忽略平台选择；
                # 链接认不出时才用所选平台兜底
                url = raw
                platform = detect_platform(url)
                if platform not in PLATFORMS:
                    return self.send_json(400, {"message": "该链接不属于支持的直播平台，请检查后重试，或改用房间号添加",
                                                "need_platform": True})
            else:
                # 按房间号：必须选平台，用房间号拼直播间链接
                room_id = raw.lstrip("@")
                if not room_id or not ROOM_ID_RE.match(room_id):
                    return self.send_json(400, {"message": "请输入直播间链接，或输入房间号并选择平台"})
                if chosen not in PLATFORMS:
                    return self.send_json(400, {"message": "使用房间号添加前，请先选择平台",
                                                "need_platform": True})
                platform = chosen
                url = ROOM_URL_TEMPLATES[platform].format(id=room_id)
            count = conn.execute("SELECT COUNT(*) AS n FROM streamers WHERE user_id = ?",
                                 (user["id"],)).fetchone()["n"]
            if user["plan"] == "free" and count >= FREE_LIMIT:
                return self.send_json(403, {
                    "message": f"免费版最多监控 {FREE_LIMIT} 位主播，名额已满。删除一位主播后可继续添加，或等待付费版上线"})
            dup = conn.execute(
                "SELECT id FROM streamers WHERE user_id = ? AND room_url = ?",
                (user["id"], url)).fetchone()
            if dup:
                return self.send_json(409, {"message": "该主播已在您的监控列表中"})
            # 校验房间号格式，短链/乱填的链接直接拒绝
            room_id = extract_room_id(url)
            if platform in ("bilibili", "douyu") and not room_id.isdigit():
                return self.send_json(400, {"message": "没有从链接里识别出房间号，请粘贴直播间链接，或改用房间号添加"})
            if not ROOM_ID_RE.match(room_id or ""):
                return self.send_json(400, {"message": "没有从链接里识别出房间号，请粘贴直播间链接，或改用房间号添加"})
            # 统一成标准直播间链接（去掉分享参数）
            url = ROOM_URL_TEMPLATES[platform].format(id=room_id)
            dup = conn.execute(
                "SELECT id FROM streamers WHERE user_id = ? AND platform = ? AND room_id = ?",
                (user["id"], platform, room_id)).fetchone()
            if dup:
                return self.send_json(409, {"message": "该主播已在您的监控列表中"})
            if not display_name:
                display_name = f"{mailer.PLATFORM_NAMES.get(platform, platform)}主播 {room_id}".strip()
            # 添加时先查一次当前状态作为基线：正在直播也只记状态、不发邮件，
            # 之后只有「未开播 -> 开播」的那一下才提醒。
            # 支持监控的平台查不到房间直接拒绝，避免乱填链接占名额。
            init_status = "offline"
            if platform in MONITOR_PLATFORMS:
                info = room_lookup.lookup_room(platform, room_id)
                if not info or "is_live" not in info:
                    return self.send_json(400, {"message": "没有查到这个直播间，请确认链接或房间号是否正确"})
                init_status = "live" if info.get("is_live") else "offline"
                if info.get("title") and platform not in FOREIGN_PLATFORMS:
                    last_title = info["title"][:120]
                if info.get("display_name") and platform not in FOREIGN_PLATFORMS:
                    display_name = info["display_name"][:60]
            print(f"[add] {platform}/{room_id} 基线状态={init_status}")
            cur = conn.execute(
                """INSERT INTO streamers
                   (user_id, platform, room_url, room_id, display_name, last_title,
                    status, last_checked_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (user["id"], platform, url, room_id, display_name,
                 last_title, init_status, int(time.time()), int(time.time())))
            conn.commit()
            row = conn.execute("SELECT * FROM streamers WHERE id = ?",
                               (cur.lastrowid,)).fetchone()
            self.send_json(201, {"streamer": streamer_json(row),
                                 "message": f"开始监控「{url if platform in FOREIGN_PLATFORMS else display_name}」，开播就发邮件到 {notify_email_of(user)}"})

    def handle_simulate_live(self, streamer_id):
        with db() as conn:
            user = self.require_user(conn)
            if not user:
                return
            row = conn.execute("SELECT * FROM streamers WHERE id = ? AND user_id = ?",
                               (streamer_id, user["id"])).fetchone()
            if row is None:
                return self.send_json(404, {"message": "该主播不在您的监控列表中"})
            title = row["last_title"] if "last_title" in row.keys() else ""
            try:
                info = room_lookup.lookup_room(row["platform"], row["room_id"])
                if info.get("title"):
                    title = info["title"][:120]
            except Exception:
                pass
            conn.execute(
                "UPDATE streamers SET status = 'live', last_checked_at = ?, last_title = ? WHERE id = ?",
                (int(time.time()), title, streamer_id))
            conn.commit()
            row = conn.execute("SELECT * FROM streamers WHERE id = ?",
                               (streamer_id,)).fetchone()
            err = None
            if _user_get(user, "email_enabled") != 0:
                err = mail_quota_error(conn, "simulate", user["id"], notify_email_of(user))
            if err:
                return self.send_json(429, {"message": err})
            try:
                result = notify_live(conn, user, row)
                if "邮件" in result.get("sent_channels", []):
                    record_mail(conn, "simulate", user["id"], notify_email_of(user))
            except Exception as e:
                return self.send_json(502, {"message": f"邮件没发出去：{e}"})
            channels = result.get("sent_channels", [])
            if not channels:
                return self.send_json(200, {"message": "没有启用的通知渠道，未发送提醒", **result})
            self.send_json(200, {
                "message": f"已模拟「{row['display_name']}」开播，已通过{'、'.join(channels)}发送提醒",
                **result})



# ---------------------------------------------------------------- 真实监控
MONITOR_INTERVAL = int(os.environ.get("MONITOR_INTERVAL", "60"))
MONITOR_PLATFORMS = ("bilibili", "huya", "douyu", "twitch")  # 有合规公开状态接口的平台
# 各平台轮询间隔（秒）：默认 60 秒，个别平台可单独放慢
PLATFORM_INTERVALS = {}


def monitor_once():
    """轮询一轮：同房间去重只查一次；offline→live 发邮件，live→offline 重置。"""
    with db() as conn:
        rows = conn.execute(
            "SELECT s.*, u.email AS user_email, u.notify_email AS user_notify_email, "
            "u.plan AS user_plan, u.serverchan_key AS user_serverchan_key, "
            "u.bark_key AS user_bark_key, u.email_enabled AS user_email_enabled, "
            "u.serverchan_enabled AS user_serverchan_enabled, "
            "u.bark_enabled AS user_bark_enabled, u.webhook_url AS user_webhook_url, "
            "u.webhook_enabled AS user_webhook_enabled FROM streamers s JOIN users u ON u.id = s.user_id "
            "WHERE s.platform IN (%s)" % ",".join("?" * len(MONITOR_PLATFORMS)),
            MONITOR_PLATFORMS).fetchall()
    rooms = {}
    for r in rows:
        rooms.setdefault((r["platform"], r["room_id"]), []).append(r)
    now_ts = int(time.time())
    for (platform, room_id), subs in rooms.items():
        interval = PLATFORM_INTERVALS.get(platform, MONITOR_INTERVAL)
        last = max((r["last_checked_at"] or 0) for r in subs)
        if now_ts - last < interval - 5:
            continue  # 还没到该平台的轮询间隔
        try:
            info = room_lookup.lookup_room(platform, room_id)
        except Exception:
            info = None
        if not info:
            continue  # 查不到就保持原状态，下轮再试，不误报
        is_live = bool(info.get("is_live"))
        title = (info.get("title") or "")[:120]
        now = int(time.time())
        with db() as conn:
            for r in subs:
                # 以数据库当前状态为准，避免添加/删除与本轮轮询竞态误报
                cur = conn.execute("SELECT status FROM streamers WHERE id = ?",
                                   (r["id"],)).fetchone()
                if cur is None:
                    continue
                was_live = cur["status"] == "live"
                conn.execute(
                    "UPDATE streamers SET status = ?, last_checked_at = ?, "
                    "last_title = CASE WHEN ? != '' THEN ? ELSE last_title END WHERE id = ?",
                    ("live" if is_live else "offline", now, title, title, r["id"]))
                if is_live and not was_live:
                    fresh = conn.execute("SELECT * FROM streamers WHERE id = ?",
                                         (r["id"],)).fetchone()
                    user = {"id": r["user_id"], "email": r["user_email"],
                            "notify_email": r["user_notify_email"], "plan": r["user_plan"],
                            "serverchan_key": r["user_serverchan_key"],
                            "bark_key": r["user_bark_key"],
                            "email_enabled": r["user_email_enabled"],
                            "serverchan_enabled": r["user_serverchan_enabled"],
                            "bark_enabled": r["user_bark_enabled"],
                            "webhook_url": r["user_webhook_url"],
                            "webhook_enabled": r["user_webhook_enabled"]}
                    try:
                        result = notify_live(conn, user, fresh)
                        if not result.get("skipped"):
                            record_mail(conn, "live", r["user_id"], notify_email_of(user))
                        print(f"[monitor] {platform}/{room_id} 开播，已通知 user {r['user_id']}")
                    except Exception as e:
                        conn.execute("UPDATE streamers SET status = 'offline' WHERE id = ?",
                                     (r["id"],))
                        print(f"[monitor] 开播邮件失败 user {r['user_id']}: {e}，下一轮重试")
            conn.commit()
        time.sleep(0.3)  # 对平台接口温柔一点


def monitor_loop():
    while True:
        try:
            monitor_once()
        except Exception as e:
            print(f"[monitor] 本轮出错：{e}")
        time.sleep(MONITOR_INTERVAL)

def main():
    init_db()
    if os.environ.get("MONITOR", "1") != "0":
        threading.Thread(target=monitor_loop, daemon=True).start()
        print(f"真实监控已启动：每 {MONITOR_INTERVAL} 秒轮询 {'/'.join(MONITOR_PLATFORMS)}")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"开播了 Kaibole 已启动：http://127.0.0.1:{PORT}")
    if mailer._smtp_config() is None:
        print("未配置 SMTP 环境变量，邮件将写入 outbox/（开发模式）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
