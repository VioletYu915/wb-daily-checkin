"""WorkBuddy 每日签到 · v2（短信登录版 · 凭据自持）

与 v1 的根本区别：
  v1 读客户端认证文件里的明文 token —— 5.6.2 起客户端把该字段加密，此路已死。
  v2 用 wb_login.py 换取明文 AT/RT 存在本地 tokens.json，自己续期，与客户端完全解耦。

用法:
  python wb_daily_checkin.py             # 执行签到（先自动续期）
  python wb_daily_checkin.py status      # 查看凭据与最近一次签到
  python wb_daily_checkin.py --dry-run   # 只查状态，不领取
  python wb_daily_checkin.py --force     # 即使已签也尝试领取
  python wb_daily_checkin.py --retry 2 --retry-delay 600

设计约束：
  - 零第三方依赖（只用标准库）
  - 不常驻、不留后台进程，跑完即退出
  - 日志里绝不打印 token 本体，只打印指纹与到期时间
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

try:
    import msvcrt  # Windows 文件锁
except ImportError:  # pragma: no cover
    msvcrt = None

try:
    import fcntl  # Linux / macOS 文件锁
except ImportError:  # pragma: no cover
    fcntl = None

SCRIPT_DIR = Path(__file__).resolve().parent
TOKENS_FILE = Path(os.getenv("WORKBUDDY_TOKENS_FILE", SCRIPT_DIR / "tokens.json"))
STATUS_FILE = SCRIPT_DIR / "last_checkin.json"
LOCK_FILE = SCRIPT_DIR / ".refresh.lock"
LOG_DIR = SCRIPT_DIR / "logs"
LOG_FILE = LOG_DIR / "daily-checkin.log"

TIMEOUT = 20
UA = "WorkBuddy/5.9.3 WorkBuddy/5.9.3 CLI/2.165.0"
X_DOMAIN = "www.workbuddy.cn"

REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"

# 业务接口：优先 v1 已验证过的链路，失败再试参考项目用的 web 域名
BASE_CANDIDATES = ["https://copilot.tencent.com", "https://www.workbuddy.cn"]
STATUS_PATH = "/v2/billing/meter/checkin-activity-status"
CLAIM_PATH = "/v2/billing/meter/daily-checkin"

# 续期触发条件（参考项目口径）
AT_REFRESH_BEFORE_SEC = 7 * 86400     # AT 剩余不足 7 天
REFRESH_MAX_AGE_SEC = 10 * 86400      # 距上次刷新超过 10 天
TRANSIENT_RETRY_DELAY = 600           # 瞬时错误默认等 10 分钟


# ---------------- 基础设施 ----------------

def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def fmt_ts(ts: int) -> str:
    if not ts:
        return "未知"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def jwt_claims(tok: str) -> dict:
    try:
        parts = tok.split(".")
        if len(parts) != 3:
            return {}
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))
    except Exception:
        return {}


def token_fp(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()[:8] if tok else "-"


# ---------------- 凭据 ----------------

def load_tokens() -> dict | None:
    if not TOKENS_FILE.exists():
        return None
    try:
        return json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"读取 tokens.json 失败: {e}")
        return None


def save_tokens(rec: dict) -> None:
    tmp = TOKENS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, TOKENS_FILE)


class FileLock:
    """跨进程互斥，防止多实例同时轮换 RT 导致 refresh token revoked。"""

    def __init__(self, path: Path, timeout: float = 30.0):
        self.path = path
        self.timeout = timeout
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+")
        deadline = time.time() + self.timeout
        while True:
            try:
                if msvcrt:
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                elif fcntl:
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    self.fh.close()
                    raise TimeoutError("等待刷新锁超时")
                time.sleep(0.5)

    def __exit__(self, *exc):
        try:
            if msvcrt:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            self.fh.close()


def _post(url: str, headers: dict, body: dict | None = None) -> tuple[int, dict | str]:
    data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(url, data=data, headers=headers, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw[:300]
    except urlerror.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw[:300]
    except urlerror.URLError as e:
        return 0, f"网络异常: {e.reason}"


def refresh_tokens(rec: dict) -> dict | None:
    """用 RT 换新 AT。成功返回新的 tokens 记录，失败返回 None。"""
    with FileLock(LOCK_FILE):
        fresh = load_tokens() or rec  # 拿锁后重读，避免别处刚刷新过
        rt = fresh.get("refreshToken", "")
        if not rt:
            log("tokens.json 里没有 refreshToken")
            return None
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "Origin": "https://www.workbuddy.cn",
            "Referer": "https://www.workbuddy.cn/",
            "User-Agent": UA,
            "X-Domain": X_DOMAIN,
            "X-Refresh-Token": rt,
            "X-Auth-Refresh-Source": "plugin",
            "X-Request-ID": hashlib.md5(f"{time.time()}".encode()).hexdigest(),
        }
        at = fresh.get("accessToken", "")
        if at:
            headers["Authorization"] = "Bearer " + at
            sub = jwt_claims(at).get("sub")
            if sub:
                headers["X-User-Id"] = str(sub)

        status, payload = _post(REFRESH_URL, headers)
        if not isinstance(payload, dict):
            log(f"续期失败: HTTP {status} {str(payload)[:120]}")
            return None
        if str(payload.get("code")) != "0":
            log(f"续期失败: code={payload.get('code')} msg={str(payload.get('msg'))[:120]}")
            return None
        data = payload.get("data") or {}
        new_at = data.get("accessToken")
        if not new_at:
            log("续期响应里没有 accessToken")
            return None
        new_rt = data.get("refreshToken") or rt
        out = dict(fresh)
        out.update({
            "accessToken": new_at,
            "refreshToken": new_rt,
            "atExp": int(jwt_claims(new_at).get("exp") or 0),
            "rtExp": int(jwt_claims(new_rt).get("exp") or 0),
            "lastRefresh": int(time.time()),
            "refreshedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        save_tokens(out)
        log(f"续期成功 | AT 到期 {fmt_ts(out['atExp'])} | RT 指纹 {token_fp(new_rt)}")
        return out


def ensure_access_token(rec: dict) -> dict | None:
    at = rec.get("accessToken", "")
    now = int(time.time())
    exp = int(jwt_claims(at).get("exp") or rec.get("atExp") or 0)
    last = int(rec.get("lastRefresh") or 0)
    need = (not at) or (exp and exp - now < AT_REFRESH_BEFORE_SEC) or (now - last > REFRESH_MAX_AGE_SEC)
    if not need:
        return rec
    log("触发续期条件，开始刷新 token")
    return refresh_tokens(rec)


# ---------------- 业务请求 ----------------

def api_headers(at: str) -> dict:
    sub = jwt_claims(at).get("sub")
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Authorization": "Bearer " + at,
        "X-User-Id": str(sub) if sub else "",
        "X-Domain": X_DOMAIN,
        "X-Product": "workbuddy",
        "User-Agent": UA,
        "Origin": "https://www.workbuddy.cn",
        "Referer": "https://www.workbuddy.cn/profile/growth-center",
    }


class ApiError(Exception):
    def __init__(self, status: int, payload, kind: str = "unknown"):
        self.status = status
        self.payload = payload
        self.kind = kind  # auth / transient / unknown
        if isinstance(payload, dict):
            desc = payload.get("msg")
        else:
            head = str(payload).strip().splitlines()
            desc = head[0][:80] if head else ""
        super().__init__(f"HTTP {status} {desc}")


def call_api(at: str, path: str) -> dict:
    last_err: ApiError | None = None
    for base in BASE_CANDIDATES:
        status, payload = _post(base + path, api_headers(at))
        # 网关的 401/403 可能是 HTML 而非 JSON，鉴权判定必须放在 payload 类型判断之前
        if status in (401, 403):
            raise ApiError(status, payload, "auth")
        if not isinstance(payload, dict):
            last_err = ApiError(status, payload, "unknown")
            continue
        code = payload.get("code")
        msg = str(payload.get("msg") or "")
        if str(code) in ("401", "40100"):
            raise ApiError(status, payload, "auth")
        if status == 404:
            last_err = ApiError(status, payload, "unknown")
            continue  # 换下一个域名再试
        if status >= 500 or str(code) == "41000" or "稍后" in msg or "重试" in msg:
            raise ApiError(status, payload, "transient")
        if str(code) in ("0", "200"):
            return payload
        raise ApiError(status, payload, "unknown")
    if last_err:
        raise last_err
    raise ApiError(0, "所有域名都不可用", "unknown")


# ---------------- 主流程 ----------------

def write_status(record: dict) -> None:
    try:
        STATUS_FILE.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"写状态文件失败: {e}")


def print_status() -> int:
    rec = load_tokens()
    print("=" * 52)
    if not rec:
        print("  凭据: 尚未登录（缺少 tokens.json）")
        print("  下一步: python wb_login.py")
    else:
        now = int(time.time())
        at_left = max(0, int(rec.get("atExp") or 0) - now) // 86400
        rt_left = max(0, int(rec.get("rtExp") or 0) - now) // 86400
        print(f"  手机号    : {rec.get('phone', '未知')}")
        print(f"  AT 到期   : {fmt_ts(int(rec.get('atExp') or 0))}（剩 {at_left} 天）")
        print(f"  RT 到期   : {fmt_ts(int(rec.get('rtExp') or 0))}（剩 {rt_left} 天）")
        print(f"  上次刷新  : {fmt_ts(int(rec.get('lastRefresh') or 0))}")
    if STATUS_FILE.exists():
        try:
            last = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            icon = "OK" if last.get("success") else "FAIL"
            print("-" * 52)
            print(f"  最近一次  : {last.get('date', '未知')}  [{icon}]")
            print(f"  结果      : {last.get('message', '')}")
            if last.get("points") is not None:
                print(f"  获得积分  : {last['points']}")
            if last.get("streak") is not None:
                print(f"  连续签到  : {last['streak']} 天")
        except Exception:
            pass
    print("=" * 52)
    return 0


def run(args) -> int:
    record = {
        "date": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "success": False, "message": "", "points": None, "streak": None,
    }

    rec = load_tokens()
    if not rec:
        record["message"] = "缺少 tokens.json，请先执行 python wb_login.py 登录"
        log(record["message"])
        write_status(record)
        return 2

    try:
        rec = ensure_access_token(rec)
    except Exception as e:
        log(f"续期异常: {e!r}")
        rec = None
    if not rec:
        record["message"] = "token 续期失败，可能需要重新登录（python wb_login.py）"
        log(record["message"])
        write_status(record)
        return 2

    at = rec["accessToken"]
    log(f"账号 {rec.get('phone', '?')} | AT 到期 {fmt_ts(int(rec.get('atExp') or 0))} | 指纹 {token_fp(at)}")

    try:
        payload = call_api(at, STATUS_PATH)
    except ApiError as e:
        if e.kind == "auth":
            log("状态查询鉴权失败，强制刷新一次后重试")
            rec = refresh_tokens(rec)
            if not rec:
                record["message"] = "鉴权失败且刷新未成功，需要重新登录"
                log(record["message"])
                write_status(record)
                return 2
            at = rec["accessToken"]
            try:
                payload = call_api(at, STATUS_PATH)
            except ApiError as e2:
                record["message"] = f"刷新后仍失败: {e2}"
                log(record["message"])
                write_status(record)
                return 1
        else:
            record["message"] = f"查询状态失败: {e}"
            log(record["message"])
            write_status(record)
            return 3 if e.kind == "transient" else 1

    data = payload.get("data") or {}
    log(f"活动状态: active={data.get('active')}, 今日已签={data.get('today_checked_in')}, "
        f"连续 {data.get('streak_days', 0)} 天, 每日 {data.get('daily_credit', 0)} 积分, "
        f"累计 {data.get('total_credits', 0)}")

    if data.get("today_checked_in") and not args.force:
        record.update(success=True, points=0, streak=data.get("streak_days", 0),
                      message=f"今天已签到（连续 {data.get('streak_days', 0)} 天），无需重复领取")
        log("今天已经签到过了，跳过")
        write_status(record)
        return 0

    if args.dry_run:
        record.update(success=True, points=0, streak=data.get("streak_days", 0),
                      message="dry-run: 仅查询，未领取")
        log("dry-run: 仅查询，未领取")
        write_status(record)
        return 0

    try:
        result = call_api(at, CLAIM_PATH)
    except ApiError as e:
        if e.kind == "transient":
            record["message"] = f"签到瞬时失败，稍后重试: {e}"
            log(record["message"])
            write_status(record)
            return 3
        if e.kind == "auth":
            record["message"] = "签到鉴权失败，凭据已失效，需要重新登录（python wb_login.py）"
            log(record["message"])
            write_status(record)
            return 2
        record["message"] = f"签到失败: {e}"
        log(record["message"])
        write_status(record)
        return 1

    cdata = result.get("data") or {}
    msg = str(result.get("msg") or "")
    already = bool(cdata.get("already_claimed")) or any(
        k in msg for k in ("已领取", "已领过", "已签到", "already"))
    credit = cdata.get("credit") or cdata.get("daily_credit") or data.get("daily_credit", 0)

    # 回读确认：不以 HTTP 200 判定成功
    confirmed = False
    streak = data.get("streak_days", 0)
    try:
        check = call_api(at, STATUS_PATH).get("data") or {}
        confirmed = bool(check.get("today_checked_in"))
        streak = check.get("streak_days", streak)
    except Exception:
        pass

    if confirmed:
        record.update(success=True, points=credit, streak=streak,
                      message=f"签到成功，获得 {credit} 积分，连续 {streak} 天")
    elif already:
        record.update(success=True, points=0, streak=streak,
                      message=f"服务端提示已领取（{msg[:40]}），回读未确认")
    else:
        record.update(success=False, streak=streak,
                      message=f"领取返回成功但回读未确认（msg={msg[:40]}），下一轮再查")
        log(record["message"])
        write_status(record)
        return 3

    log(record["message"])
    write_status(record)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="WorkBuddy 每日签到 v2（短信登录版）")
    ap.add_argument("command", nargs="?", default="run", choices=["run", "status"])
    ap.add_argument("--dry-run", action="store_true", help="只查询状态，不领取")
    ap.add_argument("--force", action="store_true", help="即使已签到也尝试领取")
    ap.add_argument("--retry", type=int, default=0, help="失败后额外重试次数")
    ap.add_argument("--retry-delay", type=int, default=TRANSIENT_RETRY_DELAY,
                    help="重试间隔秒数（默认 600）")
    args = ap.parse_args()

    if args.command == "status":
        return print_status()

    attempts = max(1, args.retry + 1)
    rc = 1
    for i in range(attempts):
        rc = run(args)
        if rc == 0:
            return 0
        if rc == 2:  # 凭据问题，重试无意义
            return 2
        if i < attempts - 1:
            delay = args.retry_delay if rc == 3 else min(args.retry_delay, 180)
            log(f"本次失败（rc={rc}），{delay} 秒后重试（第 {i + 2}/{attempts} 次）")
            time.sleep(delay)
    return rc


if __name__ == "__main__":
    sys.exit(main())
