"""监控引擎占位模块（本期不实现真实抓取）。

下一步接开源框架时（例如 aio-dynamic-push 一类
多平台状态查询实现），轮询逻辑放这里：

1. 从 streamers 表读出所有被订阅的主播，按 (platform, room_id) 去重合并
   —— 同一主播被 1000 人订阅只查一次。
2. 每 1–2 分钟查一次公开状态接口，更新 status / last_checked_at。
3. 状态从 offline → live 时，对每个订阅者调用 app.notify_live(user, streamer)，
   它负责检查 notify_enabled 并发邮件（见 app.py）。
4. 注意平台反爬：请求加随机间隔、正常 UA、必要时多 IP 轮换；
   失败退避，不要把接口打挂。

本期验证链路用的是控制台里的「模拟开播」按钮，
它直接调用 app.notify_live，绕过轮询。
"""


def run_forever():  # pragma: no cover - 占位
    raise NotImplementedError("监控轮询尚未接入，见本文件顶部说明")
