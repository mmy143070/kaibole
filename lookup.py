"""按房间号查询主播信息（添加前确认用）。

只查公开的房间/主播基本信息：名字、头像、标题、是否在播。
支持 B站 / 虎牙 / 斗鱼；其他平台返回 None，前端走通用确认卡。
单次查询、失败返回 None，不重试、不绕过平台限制。
"""
import json
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _get_json(url, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def lookup_bilibili(room_id):
    info = _get_json(
        f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}")
    if info.get("code") != 0:
        return None
    d = info["data"]
    name, avatar = "", ""
    try:
        anchor = _get_json(
            "https://api.live.bilibili.com/live_user/v1/UserInfo/"
            f"get_anchor_in_room?roomid={room_id}")
        a = anchor["data"]["info"]
        name, avatar = a.get("uname", ""), a.get("face", "")
    except Exception:
        pass
    return {
        "display_name": name or f"哔哩哔哩主播 {room_id}",
        "avatar": avatar,
        "title": d.get("title", ""),
        "category": d.get("parent_area_name", ""),
        "followers": d.get("attention"),
        "is_live": d.get("live_status") == 1,
        "room_id": str(d.get("room_id") or room_id),
    }


def lookup_douyu(room_id):
    # betard 接口带 videoLoop 字段：1=轮播录播，不算真开播
    # （open.douyucdn 的 room_status 对轮播也返回 1，分不出来）
    try:
        data = _get_json(f"https://www.douyu.com/betard/{room_id}")
        d = data.get("room") or {}
        if d.get("room_id"):
            return {
                "display_name": d.get("owner_name") or f"斗鱼主播 {room_id}",
                "avatar": d.get("owner_avatar", ""),
                "title": d.get("room_name", ""),
                "category": d.get("cate_name", ""),
                "followers": None,
                "is_live": d.get("show_status") == 1 and d.get("videoLoop") != 1,
                "room_id": str(d["room_id"]),
            }
    except Exception:
        pass
    # betard 失败时用旧接口兜底，但旧接口分不清轮播：
    # 它说未开播可信；它说在播无法区分真播/轮播，返回 None 保持原状态
    try:
        data = _get_json(f"https://open.douyucdn.cn/api/RoomApi/room/{room_id}")
        if data.get("error") == 0:
            d = data["data"]
            if str(d.get("room_status")) != "1":
                return {
                    "display_name": d.get("owner_name") or f"斗鱼主播 {room_id}",
                    "avatar": d.get("avatar", ""),
                    "title": d.get("room_name", ""),
                    "category": d.get("cate_name", ""),
                    "followers": None,
                    "is_live": False,
                    "room_id": str(d.get("room_id") or room_id),
                }
    except Exception:
        pass
    return None


def lookup_huya(room_id):
    data = _get_json(
        f"https://mp.huya.com/cache.php?m=Live&do=profileRoom&roomid={room_id}")
    if data.get("status") != 200:
        return None
    d = data["data"]
    profile = d.get("profileInfo") or {}
    live = d.get("liveData") or {}
    if not profile.get("nick"):
        return None
    return {
        "display_name": profile["nick"],
        "avatar": profile.get("avatar180", ""),
        "title": live.get("roomName", ""),
        "category": live.get("gameFullName") or live.get("gameHostName", ""),
        "followers": None,
        # 虎牙 liveStatus/realLiveStatus 是 "ON"/"OFF"；轮播时 realLiveStatus=OFF
        "is_live": str(d.get("realLiveStatus") or d.get("liveStatus")).upper() == "ON",
        "room_id": str(profile.get("profileRoom") or room_id),
    }



LOOKUPERS = {
    "bilibili": lookup_bilibili,
    "douyu": lookup_douyu,
    "huya": lookup_huya,
}


def lookup_room(platform, room_id):
    """返回主播信息 dict；查不到/不支持/失败返回 None。"""
    fn = LOOKUPERS.get(platform)
    if not fn:
        return None
    try:
        return fn(room_id)
    except Exception:
        return None


def lookup_youtube(handle):
    """抓频道 /live 页解析 isLive（公开页面，无需 API key）。"""
    import re
    handle = handle.lstrip("@")
    req = urllib.request.Request(
        f"https://www.youtube.com/@{handle}/live",
        headers={"User-Agent": UA, "Accept-Language": "en-US"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        html = resp.read().decode("utf-8", "ignore")
    is_live = '"isLive":true' in html
    title = ""
    m = re.search(r'"playerOverlayVideoDetailsRenderer":\{"title":\{"simpleText":"([^"]*)"', html)
    if m:
        title = m.group(1)
    return {
        "display_name": handle,
        "avatar": "",
        "title": title,
        "category": "",
        "followers": None,
        "is_live": is_live,
        "room_id": handle,
    }


LOOKUPERS["youtube"] = lookup_youtube


# ---- Twitch 官方 Helix API（凭证存服务器 twitch.env，配置页写入） ----
import os
import time as _time
import urllib.parse

_twitch_token = {"value": None, "expires": 0}


def _twitch_creds():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "twitch.env")
    creds = {}
    try:
        for line in open(path):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                creds[k] = v
    except OSError:
        pass
    return creds.get("TWITCH_CLIENT_ID"), creds.get("TWITCH_CLIENT_SECRET")


def _twitch_access_token(cid, secret):
    if _twitch_token["value"] and _time.time() < _twitch_token["expires"] - 60:
        return _twitch_token["value"]
    body = urllib.parse.urlencode({
        "client_id": cid, "client_secret": secret,
        "grant_type": "client_credentials"}).encode()
    req = urllib.request.Request("https://id.twitch.tv/oauth2/token", data=body)
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())
    _twitch_token["value"] = data["access_token"]
    _twitch_token["expires"] = _time.time() + int(data.get("expires_in", 3600))
    return _twitch_token["value"]


def lookup_twitch(login):
    cid, secret = _twitch_creds()
    if not cid or not secret:
        return None
    token = _twitch_access_token(cid, secret)
    headers = {"Client-Id": cid, "Authorization": f"Bearer {token}"}
    login = login.lower().lstrip("@")
    req = urllib.request.Request(
        f"https://api.twitch.tv/helix/streams?user_login={urllib.parse.quote(login)}",
        headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        streams = json.loads(resp.read().decode()).get("data") or []
    if streams:
        s = streams[0]
        # type: live=真直播，rerun/vodcast=录播重播，不算开播
        return {
            "display_name": s.get("user_name") or login,
            "avatar": "",
            "title": s.get("title", ""),
            "category": s.get("game_name", ""),
            "followers": None,
            "is_live": s.get("type") == "live",
            "room_id": login,
        }
    req = urllib.request.Request(
        f"https://api.twitch.tv/helix/users?login={urllib.parse.quote(login)}",
        headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        users = json.loads(resp.read().decode()).get("data") or []
    if not users:
        return None
    return {
        "display_name": users[0].get("display_name") or login,
        "avatar": users[0].get("profile_image_url", ""),
        "title": "", "category": "", "followers": None,
        "is_live": False, "room_id": login,
    }


LOOKUPERS["twitch"] = lookup_twitch
