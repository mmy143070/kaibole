# 开播了 Kaibole


官网：https://kblzdjd.cn （开播了 Kaibole，多平台主播开播提醒）
多平台主播开播邮件提醒（免部署网页版）。用户粘贴 B站 / 斗鱼 / 虎牙 / Twitch 的直播间链接，主播开播时发邮件提醒。免费版监控 3 个主播（带广告位占位），
付费版规划中。

本期 MVP 打通链路：注册 → 登录 → 添加主播 → （模拟）开播 → 邮件。
真实的开播状态轮询还没接，接口已留好（见下文「下一步」）。

## 启动

零外部依赖，只要 Python 3.12+：

```bash
cd live-alert
python3 app.py            # 默认 http://127.0.0.1:8765
PORT=8080 python3 app.py  # 换端口
```

首次启动自动建 SQLite 数据库 `live_alert.db`。

## 邮件配置

不配任何东西也能跑：邮件会写到 `outbox/*.eml`（开发模式），API 响应带 `dev_mode: true`，
控制台里点「模拟开播（测试）」或「发送测试邮件」即可验证链路。

真发邮件时配齐这 5 个环境变量（走 SMTP，465 用 SSL、其他端口用 STARTTLS）：

```bash
SMTP_HOST=smtp.example.com \
SMTP_PORT=465 \
SMTP_USER=你的发信账号 \
SMTP_PASS=你的发信密码或授权码 \
SMTP_FROM=开播了 <noreply@你的域名> \
python3 app.py
```

正式上线建议换专业发信服务（Resend / 阿里云邮件推送 / 腾讯云 SES），
并给发信域名配 SPF/DKIM/DMARC，否则容易进垃圾箱。换服务只改 `mailer.py`。

## 目录结构

```
live-alert/
├── app.py               # 后端：HTTP 服务 + JSON API + SQLite + 会话
├── mailer.py            # 邮件模块：SMTP 真发 / outbox 开发模式
├── monitor.py           # 监控轮询占位（下一步接开源框架的位置）
├── static/index.html    # 前端单文件：落地页 + 控制台（无框架无 CDN）
├── DESIGN.md            # 设计计划（frontend-design skill 流程产物）
├── test_chain.sh        # 链路验收脚本（curl）
├── tools/screenshot.mjs # 截图工具（无头 Chromium + CDP）
├── screenshots/         # 首页/控制台/手机版截图
├── outbox/              # 开发模式邮件落盘处（运行时生成）
└── live_alert.db        # SQLite 数据库（运行时生成）
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/register` | `{email, password}` 注册并登录 |
| POST | `/api/login` | `{email, password}` 登录 |
| POST | `/api/logout` | 退出 |
| GET | `/api/me` | 当前用户（未登录 401） |
| GET | `/api/streamers` | 我的监控列表 + 免费版限额 |
| POST | `/api/streamers` | `{room_url, display_name?, platform?}` 添加主播，平台按域名自动识别，认不出时传 platform 手动指定 |
| PATCH | `/api/streamers/{id}` | `{notify_enabled}` 开关邮件提醒 |
| DELETE | `/api/streamers/{id}` | 删除 |
| POST | `/api/streamers/{id}/simulate-live` | 模拟开播（测试用），触发提醒邮件 |
| POST | `/api/test-email` | 给当前用户发测试邮件 |

统一 JSON，错误带中文 `message`。密码 pbkdf2_hmac 加盐存储，会话 token 走
HttpOnly + SameSite=Lax cookie，7 天过期。免费版每用户最多 3 个主播
（`users.plan` 字段默认 `free`，付费版改这里）。

## 验证

```bash
python3 app.py &        # 先启动
bash test_chain.sh      # 注册→登录→添加→模拟开播→查 outbox→限额→删除→登出 401
node tools/screenshot.mjs   # 重新截图（需要无头 Chromium，路径见脚本内 CHROME）
```

## 下一步：接真实监控

轮询逻辑写进 `monitor.py`（文件头有详细说明）：

1. 从 `streamers` 表读所有被订阅主播，按 `(platform, room_id)` 去重合并后轮询公开状态接口
   （可参考开源项目 aio-dynamic-push 的各平台查询实现，代码自己写）。
2. 更新 `status` / `last_checked_at`；状态 offline → live 时对每个订阅者调用
   `app.notify_live(conn, user, streamer)`，它会检查通知开关并发邮件。
3. 注意平台反爬：1–2 分钟间隔 + 随机抖动 + 正常 UA，失败退避，必要时多 IP 轮换。

其他待办：付费版支付、广告联盟代码替换广告位占位、一键退订链接、找回密码、
HTTPS（部署时前面套 Caddy/Nginx 反代即可）。

## 腾讯云 SES 发信（已适配）

个人账号新开通 SES 不支持 SMTP，走 API 模板发送。环境变量：

```
MAIL_PROVIDER=tencent
TENCENT_SECRET_ID=...
TENCENT_SECRET_KEY=...
TENCENT_SES_REGION=ap-guangzhou
SES_FROM=noreply@你的域名
SES_TEMPLATE_CODE=验证码模板ID    # 变量 {{code}} {{what}}
SES_TEMPLATE_LIVE=开播提醒模板ID  # 变量 {{name}} {{platform}} {{url}}
SES_TEMPLATE_TEST=测试邮件模板ID  # 无变量
```

模板需在腾讯云 SES 控制台创建并审核通过（约一个工作日）。
