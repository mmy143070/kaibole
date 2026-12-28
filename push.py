"""Server酱 / Bark 推送渠道。

用户自备 SendKey / Bark key，推送走用户自己的免费额度，本站零成本。
只发开播提醒文本（主播名/平台/标题/链接），境外平台只发链接，
与邮件的展示规则一致（调用方负责传已处理好的 title/body/url）。
"""
import json
import re
import urllib.parse
import urllib.request

UA = "Kaibole/1.0"
SERVERCHAN_KEY_RE = re.compile(
    r"^(SCT[A-Za-z0-9]{10,64}|scx-[1-9][0-9]{0,19}-[A-Za-z0-9_-]{6,128}|sctp[0-9]+t[A-Za-z0-9_-]{6,128})$")
BARK_KEY_RE = re.compile(r"^[A-Za-z0-9]{16,64}$")


def parse_bark_key(value):
    """接受 Bark key 本身，或 https://api.day.app/{key}/... 形式的地址。"""
    value = (value or "").strip()
    if BARK_KEY_RE.match(value):
        return value
    try:
        u = urllib.parse.urlparse(value)
    except Exception:
        return None
    if u.scheme != "https" or u.hostname != "api.day.app":
        return None
    parts = [p for p in u.path.split("/") if p]
    if parts and BARK_KEY_RE.match(parts[0]):
        return parts[0]
    return None


def send_serverchan(sendkey, title, body):
    # 按 Key 前缀路由：Turbo(SCT)/Max(scx-uid-)/SC3(sctp<uid>t)
    m = re.match(r"^scx-([1-9][0-9]{0,19})-", sendkey)
    m3 = re.match(r"^sctp([0-9]+)t", sendkey)
    if m:
        url = f"https://{m.group(1)}.max.ft07.com/{sendkey}.send"
    elif m3:
        url = f"https://{m3.group(1)}.push.ft07.com/send/{sendkey}.send"
    else:
        url = f"https://sctapi.ftqq.com/{sendkey}.send"
    data = urllib.parse.urlencode({"title": title[:100], "desp": body}).encode()
    req = urllib.request.Request(
        url,
        data=data, headers={"User-Agent": UA})
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None  # 防重定向到内网地址绕 SSRF 校验
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=8) as resp:
        result = json.loads(resp.read().decode("utf-8", "ignore"))
    if result.get("code") != 0:
        raise RuntimeError(result.get("message") or "Server酱推送失败")
    return {"ok": True}


def send_bark(key, title, body, url=""):
    payload = {"title": title[:100], "body": body, "group": "开播了"}
    if url:
        payload["url"] = url
    req = urllib.request.Request(
        f"https://api.day.app/{key}",
        data=json.dumps(payload).encode(),
        headers={"User-Agent": UA, "Content-Type": "application/json"})
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None  # 防重定向到内网地址绕 SSRF 校验
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=8) as resp:
        result = json.loads(resp.read().decode("utf-8", "ignore"))
    if result.get("code") != 200:
        raise RuntimeError(result.get("message") or "Bark 推送失败")
    return {"ok": True}


def validate_webhook_url(value):
    """只允许公网 http/https 地址，防 SSRF 打内网。"""
    import ipaddress
    import socket
    value = (value or "").strip()
    try:
        u = urllib.parse.urlparse(value)
    except Exception:
        return None
    if u.scheme not in ("https", "http") or not u.hostname:
        return None
    host = u.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        return None
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return None
    return value


def send_webhook(url, payload):
    """校验后把连接钉在已校验的公网 IP 上，防 DNS rebinding 与重定向 SSRF。"""
    import http.client
    import ipaddress
    import socket
    import ssl
    u = urllib.parse.urlparse(url)
    host = u.hostname
    port = u.port or (443 if u.scheme == "https" else 80)
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    ip = None
    for info in infos:
        cand = ipaddress.ip_address(info[4][0])
        if cand.is_private or cand.is_loopback or cand.is_link_local \
                or cand.is_reserved or cand.is_multicast:
            raise RuntimeError("Webhook 地址解析到内网，已拒绝")
        ip = info[4][0]
        break
    if not ip:
        raise RuntimeError("Webhook 地址无法解析")
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = {"Host": host, "User-Agent": UA,
               "Content-Type": "application/json",
               "Content-Length": str(len(body))}
    if u.scheme == "https":
        ctx = ssl.create_default_context()
        raw = socket.create_connection((ip, port), timeout=8)
        sock = ctx.wrap_socket(raw, server_hostname=host)
        conn = http.client.HTTPSConnection(host, port, timeout=8)
        conn.sock = sock
    else:
        conn = http.client.HTTPConnection(ip, port, timeout=8)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(1024)
        if resp.status >= 400:
            raise RuntimeError(f"Webhook 返回 {resp.status}")
    finally:
        conn.close()
    return {"ok": True}
