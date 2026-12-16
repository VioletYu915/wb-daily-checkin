# WorkBuddy 每日签到（凭据自持版）

一个零依赖的 Python 小工具，帮你自动领取 WorkBuddy（CodeBuddy 桌面端）「Buddy 加油站」的每日积分。

**核心思路：不读客户端本地文件、不逆向它的加密，而是用官方插件登录接口自己拿一份凭据，自己续期。**
这样客户端怎么升级、怎么改加密，都和本项目无关。

> ⚠️ 本项目走的是**未公开接口**，随时可能因官方调整而失效。定位是「教学 / 自用」，不承诺长期可用。
> 使用前请先读 [SECURITY.md](SECURITY.md) 与下方「已知边界与风险」。

---

## 它解决什么问题

早期最简单的做法是「读桌面端存在本地的 token，替它发签到请求」。这条路在 **WorkBuddy 5.6.2+ 已经走不通**：

| 变化 | 后果 |
|---|---|
| 本地登录态里的 `accessToken` / `refreshToken` 变成 `{"$wbEncrypted":1,"envelope":"..."}` 信封 | 读到的是密文，直接当 Bearer token 发出去会被网关 401 |
| 加密用 AES-256-GCM，密钥由系统凭据机制托管、**不落盘** | 想本地解密无密钥可用 |
| 加密策略在客户端里是编译期固定值 | 没有配置项或环境变量能关掉 |

本项目的做法是换一条路：

```
短信登录一次 → 服务端下发明文 AT/RT → 存到本地 tokens.json
              → 之后每 10 天内自动续期并轮换 RT
              → 每次运行查状态、领取积分、回读确认
```

凭据从此由自己持有，不再依赖任何客户端文件。

---

## 特性

| 特性 | 说明 |
|---|---|
| 零第三方依赖 | 只用 Python 标准库（`urllib` / `json` / `hashlib`），不需要 `pip install` |
| 不常驻 | 跑完即退出，不留后台进程、不装服务 |
| 跨平台 | Windows / macOS / Linux 均可，文件锁自动选 `msvcrt` 或 `fcntl` |
| 凭据自动续期 | AT 剩余 <7 天，或距上次刷新 >10 天时自动刷新，RT 随之轮换 |
| 并发安全 | 刷新前取文件锁，多实例同时运行时不会撞车导致 RT 被吊销 |
| 幂等 | 已签到会返回「已签到」并正常退出，重复运行安全 |
| 成功后回读 | 领取后重新查询服务端状态确认，不以 HTTP 200 判定成功 |
| 日志脱敏 | 只打印 token 指纹（SHA-256 前 8 位）与到期时间，绝不打印本体 |

---

## 快速开始

### 1. 环境要求

- Python **3.10+**（代码用了 `X | None` 语法）
- 能访问 `www.workbuddy.cn` / `copilot.tencent.com`
- 一个能收短信的手机号（对应你的 WorkBuddy 账号）

### 2. 拿到代码

```bash
git clone https://github.com/VioletYu915/wb-daily-checkin.git
cd wb-daily-checkin
```

### 3. 登录一次

```bash
python wb_login.py
```

按提示输入手机号 → 收到验证码 → 输入验证码。成功后会生成 `tokens.json`，并打印 AT/RT 到期时间与 RT 指纹。

> 验证码 5 分钟内有效，收到后尽快输入。
> 手机号、验证码请用英文输入法输入，全角数字会导致失败。

也可以拆成两步（适合脚本化）：

```bash
python wb_login.py --phone 138xxxxxxxx --send-only   # 只发码，状态存入 login_pending.json
python wb_login.py --code 123456                     # 用上一步的手机号提交验证码
```

### 4. 先验证，再领取

```bash
python wb_daily_checkin.py --dry-run     # 只查状态，不领取
python wb_daily_checkin.py               # 正式签到
```

`--dry-run` 能打印出「活动状态 / 今日是否已签 / 连续天数 / 累计积分」，说明整条链路已经通了。

### 5. 配置定时（二选一或都配）

| 平台 | 方案 | 说明 |
|---|---|---|
| Windows | 启动文件夹 | 每次登录跑一次，覆盖「开机 / 注销重登」 |
| Windows | 任务计划程序 | 每天固定时间跑一次，覆盖「长期不关机」 |
| macOS | launchd | 见 [examples/macos-launchd.plist](examples/macos-launchd.plist) |
| Linux | cron / systemd timer | 见 [examples/linux-cron.md](examples/linux-cron.md) |

Windows 两种都配是最省心的组合：启动项管登录，计划任务管跨天。

---

## 目录结构

| 文件 | 作用 |
|---|---|
| `wb_login.py` | 短信登录工具，产出 `tokens.json` |
| `wb_daily_checkin.py` | 主脚本：续期 + 查状态 + 领取 + 回读确认 |
| `startup_checkin.pyw` | Windows 登录启动器（`.pyw` = 无控制台窗口） |
| `examples/` | 三平台调度配置样例 |
| `docs/` | 接口细节与踩坑记录 |

运行时生成（已在 `.gitignore` 中排除）：

| 文件 | 内容 |
|---|---|
| `tokens.json` | **凭据**：AT / RT / 到期时间 / 打码手机号 |
| `login_pending.json` | 登录中间态，成功后自动删除 |
| `last_checkin.json` | 最近一次签到结果 |
| `logs/daily-checkin.log` | 主脚本日志 |
| `logs/launcher.log` | 启动器触发记录 |
| `.refresh.lock` | 续期用的文件锁，0 字节，正常现象 |

---

## 工作原理

### 三层接口

| 用途 | 方法与地址 | 关键请求头 |
|---|---|---|
| 发送验证码 | `POST /v2/plugin/login/send-sms`（`www.workbuddy.cn`） | `User-Agent`、`X-Domain` |
| 验证码换凭据 | `POST /v2/plugin/login/token`（`www.workbuddy.cn`） | 同上 |
| 续期 | `POST /v2/plugin/auth/token/refresh`（`copilot.tencent.com`） | `X-Refresh-Token`、`X-Auth-Refresh-Source: plugin` |
| 查询签到状态 | `POST /v2/billing/meter/checkin-activity-status` | `Authorization`、`X-User-Id`、`X-Product: workbuddy` |
| 领取积分 | `POST /v2/billing/meter/daily-checkin` | 同上 |

请求体与响应字段的细节见 [docs/design.md](docs/design.md)。

### 一次运行做了什么

```
读取 tokens.json
   └─ 判断是否需要续期（AT 剩余 <7 天 / 距上次刷新 >10 天 / 无 AT）
         └─ 需要 → 取文件锁 → 调续期接口 → 原子写回 tokens.json → 释放锁
   └─ 查签到状态
         └─ 今日已签 → 打印并退出 0
         └─ 未签 → 调领取 → 再查一次状态确认 → 写 last_checkin.json
```

### 退出码

| 码 | 含义 | 调度器该怎么处理 |
|---|---|---|
| `0` | 成功，或今日已签 | 正常结束 |
| `1` | 一般失败 | 可重试，但通常重试无益 |
| `2` | 凭据问题（缺 `tokens.json` / RT 失效） | **不要重试**，需重新登录 |
| `3` | 瞬时失败（网络 / 5xx / 服务端提示稍后重试） | **应重试**，建议间隔 10 分钟 |

脚本自带 `--retry N --retry-delay S`，默认间隔 600 秒：

```bash
python wb_daily_checkin.py --retry 2 --retry-delay 600
```

仅当退出码为 `3` 时才会等满间隔重试；`2` 会立即放弃，避免白白撞风控。

### 查看状态

```bash
python wb_daily_checkin.py status
```

打印凭据到期时间、剩余天数、上次刷新时间，以及最近一次签到结果。

---

## 已知边界与风险

**1. 依赖未公开接口。** 登录、续期、签到都不是公开文档里的 API。官方调整字段、加设备校验、加风控，本项目就会失效，且无法保证修得好。请当成「随时可能坏的工具」使用。

**2. `tokens.json` 等同账号密码。** 里面的 `refreshToken` 能换取长期有效的访问权。不要提交到 git、不要放网盘、不要发给别人、不要截图。仓库已默认 `.gitignore` 它，但你自己别绕过。

**3. 续期有前提：脚本得跑。** RT 有效期约 30 天，每次续期会换新并顺延。只要脚本**每 10 天内至少运行一次**，凭据就能一直续下去；连续 30 天不运行则需要重新登录（要再收一次短信）。

**4. 企业账号可能不适用。** 部分企业租户调用签到接口会返回 `400 / code=10001`，属于服务端策略而非本工具问题。

**5. 只做签到。** 本项目**不包含**刷成长任务、伪造设备指纹、模拟小程序埋点、替换客户端认证文件等能力。那些行为的风险等级完全不同，也不在本项目范围内。

**6. 账号风险自担。** 自动化调用接口存在被判定异常的可能。建议只跑签到这一个动作，别高频调用。

---

## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `未找到 tokens.json` / 退出码 2 | 还没登录 | 先跑 `python wb_login.py` |
| `unsupported login_method` | 登录请求体字段不对 | 本项目已按实测填写；若官方改了，看 `wb_login.py` 里的 `LOGIN_BODY_VARIANTS` |
| 签到返回 401 | AT 失效且续期失败 | 跑一次 `wb_login.py` 重新登录 |
| 续期失败 `code=…` | RT 被吊销或已过期 | 重新登录；若反复出现，说明服务端收紧了策略 |
| `今天已经签到过了，跳过` | 今日已领 | 正常，退出码 0，不需要处理 |
| 启动器日志写「路径缺失」 | 启动文件夹里的副本找不到主脚本 | 在 `%LOCALAPPDATA%\wb-daily-checkin\home.txt` 写主脚本所在目录（**不要**放启动文件夹） |
| 日志里没有任何记录 | 调度没触发 | 检查启动项是否被任务管理器禁用、计划任务状态是否 Ready |

更多历史踩坑见 [docs/pitfalls.md](docs/pitfalls.md)。

---

## 实测状态

在一个 Windows 环境里连续运行验证过：定时任务每天准点触发、休眠错过时自动补跑、跨天不断签、自动续期并完成 RT 轮换。这些都属于「调度与续期链路可用」的证据，**不构成对接口长期稳定的任何承诺**。

---

## 许可证

[MIT](LICENSE)。仅供个人学习与自用。
