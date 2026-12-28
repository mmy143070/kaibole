#!/usr/bin/env python3
"""按主播名搜索候选（B站/虎牙/斗鱼公开搜索接口）。

合规边界（与产品红线一致）：
- 只查公开搜索接口，不登录、不破解签名、不绕风控；被限流就返回空并提示降级。
- 用户主动触发的即时查询；结果只在内存缓存 10 分钟，不建主播索引库、不落盘。
- 只取主播名/头像/平台/房间链接/是否直播等公开信息。

"""
import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIMEOUT = 6
CACHE_TTL = 600
_cache = {}
TAG_RE = re.compile(r"<[^>]+>")


_buvid3 = None


def _bilibili_cookie():
    """取匿名访客 buvid3（浏览器访问 B站时自动下发的同类标识，非登录态）。"""
    global _buvid3
    if _buvid3:
        return _buvid3
    try:
        data = _get_json("https://api.bilibili.com/x/frontend/finger/spi",
                         "https://www.bilibili.com/")
        _buvid3 = (data.get("data") or {}).get("b_3")
    except Exception:
        _buvid3 = None
    return _buvid3


def _get_json(url, referer, cookie=None):
    headers = {
        "User-Agent": UA, "Referer": referer,
        "Accept": "application/json, text/plain, */*",
    }
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _clean(text):
    return TAG_RE.sub("", str(text or "")).strip()


def search_bilibili(keyword):
    q = urllib.parse.quote(keyword)
    buvid = _bilibili_cookie()
    data = _get_json(
        "https://api.bilibili.com/x/web-interface/search/type"
        f"?search_type=live_user&keyword={q}&page=1",
        "https://search.bilibili.com/",
        cookie=f"buvid3={buvid}" if buvid else None)
    out = []
    for r in ((data.get("data") or {}).get("result") or [])[:8]:
        room_id = r.get("roomid") or r.get("id")
        if not room_id:
            continue
        face = r.get("uface") or ""
        if face.startswith("//"):
            face = "https:" + face
        out.append({
            "platform": "bilibili",
            "display_name": _clean(r.get("uname")),
            "room_id": str(room_id),
            "room_url": f"https://live.bilibili.com/{room_id}",
            "avatar": face,
            "followers": r.get("attentions"),
            "category": _clean(r.get("cate_name")),
            "is_live": bool(r.get("is_live") or r.get("live_status") == 1),
        })
    return out


def search_huya(keyword):
    q = urllib.parse.quote(keyword)
    data = _get_json(
        "https://search.cdn.huya.com/?m=Search&do=getSearchContent"
        f"&q={q}&uid=0&v=4&typ=-5&livestate=0&rows=8&start=0",
        "https://www.huya.com/")
    docs = (((data.get("response") or {}).get("1") or {}).get("docs") or [])
    out = []
    for r in docs[:8]:
        link = (r.get("game_liveLink") or "").replace("http://", "https://")
        if not link:
            continue
        out.append({
            "platform": "huya",
            "display_name": _clean(r.get("game_nick")),
            "room_id": str(r.get("room_id") or link.rstrip("/").rsplit("/", 1)[-1]),
            "room_url": link,
            "avatar": r.get("game_avatarUrl180") or r.get("game_avatarUrl52") or "",
            "followers": r.get("game_activityCount"),
            "category": _clean(r.get("game_name")),
            "is_live": bool(r.get("gameLiveOn")),
        })
    return out


def search_douyu(keyword):
    q = urllib.parse.quote(keyword)
    data = _get_json(
        "https://www.douyu.com/japi/search/api/searchShow"
        f"?kw={q}&isLive=0&page=1&pageSize=8"
        "&did=10000000000000000000000000001501",
        "https://www.douyu.com/search/")
    out = []
    for r in ((data.get("data") or {}).get("relateShow") or [])[:8]:
        rid = r.get("rid")
        if not rid:
            continue
        out.append({
            "platform": "douyu",
            "display_name": _clean(r.get("nickName")),
            "room_id": str(rid),
            "room_url": f"https://www.douyu.com/{rid}",
            "avatar": r.get("avatar") or "",
            "followers": None,
            "category": _clean(r.get("cateName")),
            "is_live": bool(r.get("isLive")),
        })
    return out


def search_twitch(keyword):
    # 官方 Helix search/channels，凭证与 lookup 共用 twitch.env
    import lookup as _lookup
    cid, secret = _lookup._twitch_creds()
    if not cid or not secret:
        return []
    token = _lookup._twitch_access_token(cid, secret)
    q = urllib.parse.quote(keyword)
    req = urllib.request.Request(
        f"https://api.twitch.tv/helix/search/channels?query={q}&first=8",
        headers={"Client-Id": cid, "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = json.loads(resp.read().decode())
    out = []
    for r in (data.get("data") or [])[:8]:
        login = r.get("broadcaster_login")
        if not login:
            continue
        out.append({
            "platform": "twitch",
            "display_name": r.get("display_name") or login,
            "room_id": login,
            "room_url": f"https://www.twitch.tv/{login}",
            "avatar": r.get("thumbnail_url") or "",
            "followers": None,
            "category": r.get("game_name") or "",
            "is_live": bool(r.get("is_live")),
        })
    return out


SEARCHERS = {
    "bilibili": search_bilibili,
    "huya": search_huya,
    "douyu": search_douyu,
    # Twitch 不开放名字搜索（境外内容展示风险），只支持房间号/链接添加
}


def search_streamers(keyword, platforms=None):
    """返回 (results, failed_platforms)。单平台失败不影响其他平台。
    platforms 为 None 表示全部支持搜索的平台。"""
    keyword = keyword.strip()
    wanted = [p for p in (platforms or SEARCHERS) if p in SEARCHERS]
    cache_key = (keyword, tuple(sorted(wanted)))
    now = time.time()
    cached = _cache.get(cache_key)
    if cached and now - cached[0] < CACHE_TTL:
        return cached[1], cached[2]
    results, failed = [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {pool.submit(SEARCHERS[name], keyword): name
                   for name in wanted}
        for fut, name in futures.items():
            try:
                results.extend(fut.result(timeout=TIMEOUT + 2))
            except Exception:
                failed.append(name)
    # 直播中的排前面，其次粉丝数
    results.sort(key=lambda r: (not r["is_live"], -(r["followers"] or 0)))
    if results:  # 全失败不缓存，避免把限流结果钉住 10 分钟
        _cache[cache_key] = (now, results, failed)
    return results, failed
