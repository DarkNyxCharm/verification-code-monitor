# 验证码监控台 / Verification Code Monitor

一个自用的**手机短信验证码监控台**：手机（或任何转发脚本）把收到的短信推上来，网页端实时显示最新验证码、按条数滚动列表、一键复制，多设备共用一条时间线。

- 单文件后端，**只用 Python 标准库**，没有 Flask、没有 Node、没有数据库服务
- 前端是单个 HTML（液态玻璃界面，深浅自动适配），本身就是全部 UI
- 数据只落在本地一个 SQLite 文件里，不上传任何第三方

> 本仓库只包含「监控台」这一块：网页端 + 独立后端。手机端抓取 App、Termux 通知转发、电脑远控不在其中，但推送接口是通用的，任何能发 HTTP 的脚本都能接。

## 目录

```
verification-code-monitor/
├── server.py            # 后端：HTTP 服务 + SQLite + 鉴权（唯一需要运行的文件）
├── console.html         # 前端：监控台页面（后端直接原样返回）
├── config.example.json  # 配置样例，复制成 config.json 后修改
├── README.md
├── LICENSE
└── data/                # 首次运行自动创建，存 monitor.db
```

## 快速开始

```bash
git clone <本仓库地址>
cd verification-code-monitor
python3 server.py
```

首次启动会自动生成 `config.json`，并在终端打印登录用户名与密码：

```
[2026-01-01 12:00:00] 已生成 config.json —— 登录用户名 admin，密码 xxxxxxxxxx
[2026-01-01 12:00:00] 验证码监控台已启动: http://127.0.0.1:8000/console.html
```

打开 <http://127.0.0.1:8000/console.html>，用上面的账号密码登录即可。

改端口：

```bash
python3 server.py --port 9000
# 或直接改 config.json 里的 host / port
```

## 短信怎么进来

任何能发 HTTP 的脚本都可以往 `/api/sms/push` 推短信，用 `relay_token` 鉴权：

```bash
curl -X POST http://127.0.0.1:8000/api/sms/push \
  -H "Content-Type: application/json" \
  -d '{
    "token": "你的 relay_token",
    "device": "android",
    "messages": [
      {"address": "106903", "body": "【某服务】验证码 482913，5 分钟内有效", "date": 1766000000}
    ]
  }'
```

字段说明：

| 字段 | 说明 |
| --- | --- |
| `token` | `relay_token`（或管理令牌 / 登录会话） |
| `device` | 通道名，含 `termux` 视为 Termux 通道，其余都算 APK 通道 |
| `messages` | 单条对象或数组；也接受 `sms` 作为同义键 |
| `messages[].address` | 号码或发送方名称，也可用 `number` / `from` / `sender` |
| `messages[].body` | 短信正文，也可用 `text` / `content` / `message` |
| `messages[].date` | 时间戳（秒或毫秒）、`YYYY-MM-DD HH:MM:SS`，也可用 `ts` / `received` / `time` |

同一条短信重复推送不会重复入库（按设备 + 号码 + 正文 + 时间做指纹去重）。验证码自动从正文里提取，优先取「验证码」后面的那串数字。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/console.html` | 监控台页面 |
| GET | `/health` | 健康检查，返回条数与最大 id |
| POST | `/api/login` | `{username, password}` → 下发 HttpOnly 会话 Cookie |
| GET | `/api/session` | 读 Cookie，返回当前会话与 `pc_token` |
| GET | `/api/sms/head` | 只回水位 `{cnt, max_id}`，页面靠它决定要不要拉全量 |
| GET | `/api/sms/list?limit=30` | 最近若干条短信 |
| POST | `/api/sms/fetch` | 新建一次抓取任务，返回 `job` |
| GET | `/api/sms/fetch/result?job=&wait=8` | 取该任务结果（最多等 20 秒） |
| GET | `/api/phone/status` | 各推送通道是否在线（90 秒内有推送算在线） |
| GET | `/api/pc/status` | 本仓库未实现，固定返回「未启用」 |
| POST | `/api/pc/act` | 同上 |
| POST | `/api/sms/push` | 推送短信（见上） |

鉴权一律走 `?token=`、`X` 无关的 Cookie 会话，或 `admin_token` / `relay_token` 直传；未授权的读接口返回 `403 {"ok":false,"msg":"forbidden"}`，页面会自动弹出登录框。

## 部署到公网

默认只监听 `127.0.0.1`。要外网访问，请放在反向代理后面（Caddy / Nginx），并且：

- **务必走 HTTPS**，否则 Cookie 与登录密码会明文过网
- 不要把 8000 端口直接暴露到公网
- `config.json` 里有令牌与密码，不要提交进仓库（`.gitignore` 已排除）

Caddy 最小配置：

```
example.com {
    reverse_proxy 127.0.0.1:8000
}
```

## 已知范围

- 不含手机端 App 抓取、不含 Termux 通知转发脚本：这两者的作用是「把短信 POST 到 `/api/sms/push`」，你可以自己写十行脚本代替
- 不含电脑远控（截屏 / 关机 / 键鼠）：控制台对应区域会显示「未启用」
- 单用户：只校验一组账号密码，面向个人自建

## 安全提示

这是**个人自用工具**，拿到登录凭据的人能看到你所有短信。请不要在多人共用的机器上裸跑，也不要把它当作面向公众的服务。

## 许可证

[MIT](LICENSE)
