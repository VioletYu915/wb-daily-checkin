# 接口细节与实现说明

> 本文记录本项目使用的接口形状与判定规则。**这些都不是公开文档**，来自实测，官方随时可能改动。
> 如果哪天工具失效，第一件事是回来核对这里。

---

## 一、凭据模型

### 为什么不用客户端本地的 token

客户端 5.6.2+ 起把登录态里的敏感字段做了字段级加密：

```json
{
  "account": { "nickname": { "$wbEncrypted": 1, "envelope": "eyJzdWl0ZSI6..." } },
  "auth":    { "accessToken": { "$wbEncrypted": 1, "envelope": "..." } }
}
```

- 算法：AES-256-GCM（`scheme = sym-v1`），nonce 12 字节、authTag 16 字节
- keyId：`sha256(key).hex()[:16]`
- 密钥：由系统凭据机制托管，**只驻留客户端进程内存，不落盘**
- 加密策略：客户端内是编译期固定值，没有配置项 / 环境变量可关

所以「本地读文件 + 解密」这条路成本极高且脆弱。本项目直接绕开。

### 改用插件登录接口

走客户端「插件」身份用的登录接口，服务端会**直接下发明文** `accessToken` 与 `refreshToken`。拿到之后：

```
tokens.json = { accessToken, refreshToken, atExp, rtExp, lastRefresh, phone(打码) }
```

后续所有请求都用自己这份凭据，不再碰客户端文件。

---

## 二、登录

### 1. 发送验证码

```
POST https://www.workbuddy.cn/v2/plugin/login/send-sms
Content-Type: application/json

{"phone": "138xxxxxxxx"}
```

### 2. 验证码换凭据

```
POST https://www.workbuddy.cn/v2/plugin/login/token
Content-Type: application/json

{"login_method": "phone", "phone": "138xxxxxxxx", "sms_code": "123456"}
```

成功判定：`code` 为 `0` 或 `200`，且响应里能取到 `accessToken` / `refreshToken`。

### 这里最容易踩的坑

字段名不是想当然的。实测三个容易错的点：

| 猜测 | 实际 |
|---|---|
| 验证码字段 `code` / `verifyCode` / `smsCode` | **`sms_code`** |
| 没有登录方式字段 | 需要 **`login_method: "phone"`** |
| 域名用 `copilot.tencent.com` | 用 **`www.workbuddy.cn`** |

字段缺失或写错时的报错长这样：

```
HTTP 400 code=10001 msg='unsupported login_method: '
```

注意 `msg` 冒号后面是空的 —— 它不会告诉你少了哪个字段。

因为字段名无文档，`wb_login.py` 里保留了一份候选清单，会逐个试并把每一行的实际响应打印出来，方便官方改字段后快速定位：

```python
LOGIN_BODY_VARIANTS = [
    {"login_method": "phone", "phone": None, "sms_code": None},   # 实测可用
    {"loginMethod": "phone", "phone": None, "sms_code": None},
    {"login_method": "phone", "phone": None, "code": None},
    {"login_method": "sms", "phone": None, "sms_code": None},
    {"phone": None, "code": None},
]
```

验证码有效期 **300 秒**。

### 发送验证码被限流

短时间内重复请求发码会返回：

```
HTTP 429  code=12155  msg='12155:验证码请求频繁，请稍后再试'
```

这是**限流**，不是字段名错误——此时字段是对的。`wb_login.py` 遇到 429 / 12155 会**立即停止**，不再尝试其它字段名或换域名，
提示等几分钟后再运行。只有服务端明确返回 `phone is required` 时，脚本才会去试下一个字段名候选。

---

## 三、续期

```
POST https://copilot.tencent.com/v2/plugin/auth/token/refresh
Content-Type: application/json
X-Refresh-Token: <refreshToken>
X-Auth-Refresh-Source: plugin
X-Domain: www.workbuddy.cn
X-Request-ID: <随机，可用 md5(time)>
Authorization: Bearer <accessToken>        # 可选
X-User-Id: <JWT 的 sub>                    # 可选，与上面配套

{}
```

成功判定：`code == 0` 且 `data.accessToken` 非空。

响应里会**同时给出新的 `refreshToken`**，必须写回本地 —— 这一步是轮换，不写回就等于丢了一把钥匙。

### 触发时机

```python
need = (not at) or (at_exp - now < 7天) or (now - last_refresh > 10天)
```

阈值取 `7 天 / 10 天` 的原因：RT 有效期约 30 天，10 天刷一次有 3 次缓冲机会，任何一次失败都还有时间补救。

### 并发保护

续期会轮换 RT，两个进程同时刷新可能让其中一个的 RT 立刻失效。因此刷新前取文件锁：

- Windows：`msvcrt.locking(..., LK_NBLCK, 1)`
- POSIX：`fcntl.flock(..., LOCK_EX | LOCK_NB)`

拿不到锁就等（默认 30 秒超时），拿到后**重新读一次** `tokens.json`，避免重复刷新。

---

## 四、签到

### 查询状态

```
POST https://copilot.tencent.com/v2/billing/meter/checkin-activity-status
Authorization: Bearer <accessToken>
X-User-Id: <JWT 的 sub>
X-Domain: www.workbuddy.cn
X-Product: workbuddy
```

响应（已裁剪）：

```json
{
  "code": 0,
  "msg": "OK",
  "data": {
    "active": true,
    "today_checked_in": false,
    "streak_days": 18,
    "daily_credit": 100,
    "total_credits": 1800,
    "theme_name": "Buddy加油站",
    "start_time": "2026-09-30 00:00:00",
    "end_time": "2026-12-31 23:59:59",
    "checkin_dates": ["2026-07-01", "2026-06-30"]
  }
}
```

用到的字段：

| 字段 | 用途 |
|---|---|
| `active` | 活动是否开启，`false` 时领取必失败 |
| `today_checked_in` | 今天是否已签，用于跳过与**成功后回读确认** |
| `streak_days` | 连续天数（仅展示） |
| `daily_credit` | 每日积分数 |
| `total_credits` | 累计积分 |

### 领取积分

```
POST https://copilot.tencent.com/v2/billing/meter/daily-checkin
（请求头同上）
```

### 成功判定：不看 HTTP 200

这是本项目刻意和「随手写的脚本」区分开的地方：

```python
result = call_api(at, CLAIM_PATH)          # 拿到响应
check  = call_api(at, STATUS_PATH)         # 再查一次
success = check["data"]["today_checked_in"] # 以回读为准
```

理由：领取接口可能返回 200 但实际没发积分（例如当天额度已满、活动尾期）。只有服务端状态真的变成「今日已签」，才算成功。

同时会识别「已领过」的语义，避免把幂等返回误判为失败：

```python
already = data.get("already_claimed") is True or any(
    k in msg for k in ("已领取", "已领过", "已签到", "already")
)
```

### 错误码分层

| 状态 / code | 含义 | 处理 |
|---|---|---|
| HTTP 401 / 403，或 `code ∈ {401, 40100}` | 凭据失效 | 强制续期一次后重试；仍失败则退出码 2，提示重新登录 |
| HTTP 404 | 域名或路径不对 | 换下一个候选域名 |
| HTTP 500 且 `code = 10001` | 瞬时可重试 | 退出码 3，交给外层按 10 分钟间隔重试 |
| `code = 41000` | 活动未开启 | 视为不可重试 |
| `code = 40901` | 任务暂不可领 | 视为不可重试 |
| `code ∈ {0, 200}` | 成功 | 进入回读确认 |

> **顺序很重要**：网关返回的 401 可能是 HTML（`<title>401 Authorization Required</title>`）而不是 JSON。
> 必须先按 **HTTP 状态码** 判为 `auth`，再去判断响应体是不是 JSON —— 否则 401 会被误当成普通失败，
> 既不触发续期，也不返回「需要重新登录」的退出码 2。

域名候选（按顺序尝试，404 才换）：

```python
BASE_CANDIDATES = ["https://copilot.tencent.com", "https://www.workbuddy.cn"]
```

---

## 五、凭据体检

登录拿到 token 后，先做本地校验再决定是否认账，避免把「粘错了、被截断了」当成网络问题反复重试：

| 检查 | 判据 |
|---|---|
| AT 是三段式 JWT | `len(token.split(".")) == 3` |
| RT 是三段式 JWT | 同上 |
| RT 的 `typ` | 应为 `Offline`；若是 `Bearer` 说明 AT/RT 抄反了 |
| RT 的 `iss` | 应包含 `/auth/realms/copilot` |

不通过就不保存，并打印具体是哪一条不满足。

---

## 六、User-Agent

```
WorkBuddy/5.9.3 WorkBuddy/5.9.3 CLI/2.165.0
```

这不是伪装成客户端做隐蔽操作，而是插件接口本身期望的调用方标识。如果官方调整版本号校验，这一行需要更新。

---

## 七、不做什么

明确排除，避免混淆风险边界：

- 不刷成长任务、不做「每日任务」「互动玩法」等批量动作
- 不伪造设备指纹、不模拟小程序埋点
- 不读取、不替换客户端的认证文件
- 不常驻、不装系统服务、不上报任何数据

只做一件事：领取每日积分。
