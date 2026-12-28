"""邮件发送模块。

两种模式：
- 配置了 SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS/SMTP_FROM 时，用 smtplib 真发。
- 没配置时（开发模式），把邮件写到 outbox/*.eml，链路照样可验证，
  返回值里 dev_mode=True，上层 API 会把这个信息透传给前端。

以后换专业发信服务（Resend / 阿里云邮件推送等）只改这个文件。
"""
import hashlib
import hmac
import json
import os
import smtplib
import urllib.request
from datetime import datetime, timezone
import ssl
import time
import uuid
from email.message import EmailMessage
from email.utils import formatdate

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTBOX_DIR = os.path.join(BASE_DIR, "outbox")


def _smtp_config():
    cfg = {k: os.environ.get(k, "").strip()
           for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "SMTP_FROM")}
    if all(cfg.values()):
        return cfg
    return None


# ---------------------------------------------------------------- 腾讯云 SES API
# 个人账号新开通 SES 不支持 SMTP，只能走 API；且默认只能模板发送。
# 配置（环境变量）：
#   MAIL_PROVIDER=tencent
#   TENCENT_SECRET_ID / TENCENT_SECRET_KEY   腾讯云 API 密钥
#   TENCENT_SES_REGION=ap-guangzhou          发信地域（广州/香港）
#   SES_FROM=noreply@你的域名                 已验证的发信地址
#   SES_TEMPLATE_CODE / SES_TEMPLATE_LIVE / SES_TEMPLATE_TEST  审核通过的模板 ID
# 模板变量：验证码 {{code}} {{what}}；开播 {{name}} {{platform}} {{url}}；测试无变量
def _load_mail_env():
    """每次发信前读取 mail.env（一次性配置页写入），改完不用重启服务。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mail.env")
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ[k.strip()] = v.strip()
    except OSError:
        pass


def _tencent_config():
    _load_mail_env()
    if os.environ.get("MAIL_PROVIDER", "").strip().lower() != "tencent":
        return None
    cfg = {
        "secret_id": os.environ.get("TENCENT_SECRET_ID", "").strip(),
        "secret_key": os.environ.get("TENCENT_SECRET_KEY", "").strip(),
        "region": os.environ.get("TENCENT_SES_REGION", "ap-guangzhou").strip(),
        "from": os.environ.get("SES_FROM", "").strip(),
    }
    return cfg if all(cfg.values()) else None


def _tc3_sign(secret_key, date, timestamp, service, canonical_request):
    def _hmac(key, msg):
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()
    k_date = _hmac(("TC3" + secret_key).encode(), date)
    k_service = _hmac(k_date, service)
    k_signing = _hmac(k_service, "tc3_request")
    string_to_sign = "\n".join([
        "TC3-HMAC-SHA256", timestamp, f"{date}/{service}/tc3_request",
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    return hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()


def send_via_tencent(to_addr, subject, template_id, template_data, trigger=1):
    """腾讯云 SES SendEmail（模板发送）。trigger=1 触发类即时投递（验证码/开播）。"""
    cfg = _tencent_config()
    host = "ses.tencentcloudapi.com"
    payload = json.dumps({
        "FromEmailAddress": cfg["from"],
        "Destination": [to_addr],
        "Subject": subject,
        "Template": {"TemplateID": int(template_id),
                     "TemplateData": json.dumps(template_data, ensure_ascii=False)},
        "TriggerType": trigger,
    }, ensure_ascii=False)
    now = datetime.now(timezone.utc)
    timestamp = str(int(now.timestamp()))
    date = now.strftime("%Y-%m-%d")
    canonical_request = "\n".join([
        "POST", "/", "",
        f"content-type:application/json\nhost:{host}\n",
        "content-type;host",
        hashlib.sha256(payload.encode()).hexdigest(),
    ])
    signature = _tc3_sign(cfg["secret_key"], date, timestamp, "ses", canonical_request)
    authorization = (
        f"TC3-HMAC-SHA256 Credential={cfg['secret_id']}/{date}/ses/tc3_request, "
        f"SignedHeaders=content-type;host, Signature={signature}")
    req = urllib.request.Request(
        f"https://{host}", data=payload.encode(), method="POST",
        headers={
            "Content-Type": "application/json",
            "Host": host,
            "Authorization": authorization,
            "X-TC-Action": "SendEmail",
            "X-TC-Version": "2020-10-02",
            "X-TC-Timestamp": timestamp,
            "X-TC-Region": cfg["region"],
        })
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    error = (data.get("Response") or {}).get("Error")
    if error:
        raise RuntimeError(f"腾讯云 SES {error.get('Code')}: {error.get('Message')}")
    return {"dev_mode": False, "detail": "邮件已发送（腾讯云 SES）"}


def send_email(to_addr, subject, body_text, template_env=None, template_data=None):
    """发一封纯文本邮件。返回 dict: {dev_mode, detail}。失败抛异常由上层处理。
    MAIL_PROVIDER=tencent 时走腾讯云 SES 模板发送（template_env 为模板 ID 的环境变量名）。"""
    if _tencent_config():
        template_id = os.environ.get(template_env or "", "").strip()
        if not template_id:
            raise RuntimeError(f"腾讯云 SES 模板未配置：请设置环境变量 {template_env}")
        return send_via_tencent(to_addr, subject, template_id, template_data or {})
    cfg = _smtp_config()
    msg = EmailMessage()
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body_text)

    if cfg is None:
        # 开发模式：落盘到 outbox/
        os.makedirs(OUTBOX_DIR, exist_ok=True)
        msg["From"] = "dev@livebell.local"
        fname = f"{int(time.time())}-{uuid.uuid4().hex[:8]}.eml"
        path = os.path.join(OUTBOX_DIR, fname)
        with open(path, "wb") as f:
            f.write(msg.as_bytes())
        return {"dev_mode": True, "detail": f"未配置 SMTP，邮件已写入 outbox/{fname}"}

    msg["From"] = cfg["SMTP_FROM"]
    port = int(cfg["SMTP_PORT"])
    if port == 465:
        with smtplib.SMTP_SSL(cfg["SMTP_HOST"], port,
                              context=ssl.create_default_context(), timeout=20) as s:
            s.login(cfg["SMTP_USER"], cfg["SMTP_PASS"])
            s.send_message(msg)
    else:
        with smtplib.SMTP(cfg["SMTP_HOST"], port, timeout=20) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(cfg["SMTP_USER"], cfg["SMTP_PASS"])
            s.send_message(msg)
    return {"dev_mode": False, "detail": "邮件已发送"}


PLATFORM_NAMES = {
    "bilibili": "哔哩哔哩",
    "douyu": "斗鱼",
    "huya": "虎牙",
    "twitch": "Twitch",
}


def send_live_alert(to_addr, streamer):
    """开播提醒邮件。streamer 是 dict，含 display_name/platform/room_url。"""
    url = streamer.get("room_url") or ""
    if streamer.get("platform") in ("twitch",):
        # 境外平台邮件只显示链接，不显示主播名/标题
        name = url
        title = ""
    else:
        name = streamer.get("display_name") or "你关注的主播"
        title = (streamer.get("last_title") or streamer.get("title") or "").strip()
    platform = PLATFORM_NAMES.get(streamer.get("platform"), streamer.get("platform") or "")
    subject = f"🔴 {name} 开播了"
    body = (
        f"{name} 刚刚在{platform}开播了。\n\n"
        + (f"直播标题：{title}\n" if title else "")
        + f"直播间：{url}\n\n"
        "——\n"
        "这封邮件来自开播了 Kaibole，你订阅了这位主播的开播提醒。\n"
        "不想再收到？登录开播了，在「我的监控」里关掉通知或删除这位主播即可。\n"
        "（退订链接占位：正式版会在这里放一键退订）\n"
    )
    return send_email(to_addr, subject, body, "SES_TEMPLATE_LIVE",
                      {"name": name, "platform": platform, "url": url, "title": title or f"{name}的直播间",
                       "room_id": streamer.get("room_id") or ""})


def send_test_email(to_addr):
    subject = "开播了测试邮件：能收到就说明链路通了"
    body = (
        "你好，这是开播了 Kaibole 的测试邮件。\n\n"
        "能收到这封，说明你的邮箱可以正常接收开播提醒。\n"
        "之后你监控的主播一开播，我们就会用这个邮箱通知你。\n\n"
        "——\n"
        "不想再收到？登录开播了，在「我的监控」里关掉通知即可。\n"
    )
    return send_email(to_addr, subject, body, "SES_TEMPLATE_TEST", {})


def send_code_email(to_addr, code, purpose):
    """发送 6 位验证码。purpose: register=注册 / notify=接收邮箱。"""
    what = {"register": "注册开播了账号", "password": "修改开播了账号密码"}.get(purpose, "把开播了的提醒邮件发到这个邮箱")
    subject = f"开播了验证码：{code}"
    body = (
        f"你好，你正在{what}。\n\n"
        f"验证码：{code}\n"
        "10 分钟内有效，请勿告诉任何人。\n\n"
        "如果不是你本人操作，忽略这封邮件即可，不会产生任何影响。\n"
        "—— 开播了 Kaibole\n"
    )
    return send_email(to_addr, subject, body, "SES_TEMPLATE_CODE",
                      {"code": code, "what": what})
