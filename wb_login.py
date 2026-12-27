"""WorkBuddy 短信登录工具（方案 v2 · 凭据自持）

走官方插件登录接口，由服务端直接下发明文 accessToken / refreshToken，
不读、不解密桌面端认证文件，因此不受客户端 at-rest 加密影响。

用法（三步走，也可一次交互跑完）：
  python wb_login.py                          # 交互式：输手机号 → 收码 → 输码
  python wb_login.py --phone 138xxxxxxxx --send-only
                                              # 只发验证码，状态存 login_pending.json
  python wb_login.py --code 123456            # 用上一步的手机号提交验证码
  python wb_login.py --phone ... --code ... --verify
                                              # 直接两步合一，并顺带验证刷新接口

产物：tokens.json（AT + RT + 到期时间），供 wb_daily_checkin.py 使用。
      login_pending.json 为临时状态，成功后自动删除。

注意：tokens.json 里的 refreshToken 等同于账号密码，不要外传、不要进 git。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

BASE_DIR = Path(__file__).resolve().parent
TOKENS_FILE = Path(os.getenv("WORKBUDDY_TOKENS_FILE", BASE_DIR / "tokens.json"))
PENDING_FILE = BASE_DIR / "login_pending.json"

UA = "WorkBuddy/5.9.3 WorkBuddy/5.9.3 CLI/2.165.0"
DOMAIN = "www.workbuddy.cn"
TIMEOUT = 20

# 登录接口域名：参考项目实测 www.workbuddy.cn 可用，放在最前
BASE_CANDIDATES = ["https://www.workbuddy.cn", "https://copilot.tencent.com"]
SEND_PATH = "/v2/plugin/login/send-sms"
TOKEN_PATH = "/v2/plugin/login/token"

# 手机号字段候选：实测 phone 可用，放最前
PHONE_FIELDS = ["phone", "phoneNumber", "mobile"]

# 提交验证码的请求体候选：实测第一条为官方插件接口的真实形状
LOGIN_BODY_VARIANTS = [
    {"login_method": "phone", "phone": None, "sms_code": None},
    {"loginMethod": "phone", "phone": None, "sms_code": None},
    {"login_method": "phone", "phone": None, "code": None},
    {"login_method": "sms", "phone": None, "sms_code": None},
    {"phone": None, "code": None},
]


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def mask_phone(p: str) -> str:
    return p[:3] + "****" + p[-4:] if len(p) >= 8 else p


def base_headers() -> dict:
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://www.workbuddy.cn",
        "Referer": "https://www.workbuddy.cn/",
        "User-Agent": UA,
        "X-Domain": DOMAIN,
        "X-Request-ID": str(uuid.uuid4()),
        "X-Auth-Refresh-Source": "plugin",
    }


def post_json(url: str, body: dict) -> tuple[int, dict | str]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(url, data=data, headers=base_headers(), method="POST")
    try:
        with urlrequest.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, _try_json(raw)
    except urlerror.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, _try_json(raw)
    except urlerror.URLError as e:
        return 0, f"网络异常: {e.reason}"


def _try_json(raw: str):
    try:
        return json.loads(raw)
    except Exception:
        return raw[:300]


def brief(resp) -> str:
    if isinstance(resp, dict):
        code = resp.get("code")
        msg = str(resp.get("msg") or resp.get("message") or "")[:80]
        data = resp.get("data")
        keys = list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__
        return f"code={code} msg={msg!r} data_keys={keys}"
    return str(resp)[:120]


# ---------------- 凭据解析与校验 ----------------

def _b64url(seg: str) -> dict:
    seg += "=" * (-len(seg) % 4)
    return json.loads(base64.urlsafe_b64decode(seg))


def jwt_claims(tok: str) -> dict | None:
    try:
        parts = tok.split(".")
        if len(parts) != 3:
            return None
        return _b64url(parts[1])
    except Exception:
        return None


def find_token(obj, *names) -> str | None:
    """在响应里递归找 token 字段，兼容 accessToken / access_token 等写法。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in names and isinstance(v, str) and len(v) > 20:
                return v
        for v in obj.values():
            got = find_token(v, *names)
            if got:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = find_token(v, *names)
            if got:
                return got
    return None


def credential_check(at: str, rt: str) -> list[str]:
    """本地凭据体检，不联网。返回问题列表，空表示没问题。"""
    issues = []
    at_c, rt_c = jwt_claims(at), jwt_claims(rt)
    if not at_c:
        issues.append("AT 不是三段式 JWT（可能被截断或带引号）")
    if not rt_c:
        issues.append("RT 不是三段式 JWT（可能被截断或带引号）")
    if rt_c:
        typ = str(rt_c.get("typ", ""))
        if typ and typ.lower() != "offline":
            issues.append(f"RT 的 typ={typ}，应为 Offline（AT/RT 可能写反）")
        iss = str(rt_c.get("iss", ""))
        if iss and "/auth/realms/copilot" not in iss:
            issues.append(f"RT 签发域是 {iss}，不是国内 WorkBuddy 签发域")
    return issues


def save_tokens(at: str, rt: str, phone: str, source: str) -> dict:
    at_c = jwt_claims(at) or {}
    rt_c = jwt_claims(rt) or {}
    now = int(time.time())
    rec = {
        "version": 2,
        "phone": mask_phone(phone),
        "accessToken": at,
        "refreshToken": rt,
        "atExp": int(at_c.get("exp") or 0),
        "rtExp": int(rt_c.get("exp") or 0),
        "lastRefresh": now,
        "savedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
    }
    tmp = TOKENS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, TOKENS_FILE)
    _harden_permissions(TOKENS_FILE)
    return rec


def _harden_permissions(path: Path) -> None:
    """Windows 下尽量把文件权限收到只有当前用户；失败不影响主流程。"""
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return
    user = os.environ.get("USERNAME", "")
    if not user:
        return
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r"],
                       capture_output=True, timeout=15, check=False)
        subprocess.run(["icacls", str(path), "/grant:r", f"{user}:F"],
                       capture_output=True, timeout=15, check=False)
    except Exception:
        pass


# ---------------- 两步登录 ----------------

def _is_rate_limited(status: int, resp) -> bool:
    """发送验证码被限流：HTTP 429 或业务码 12155 / 提示「频繁」「稍后」。"""
    if status == 429:
        return True
    if isinstance(resp, dict):
        if str(resp.get("code")) == "12155":
            return True
        msg = str(resp.get("msg") or "")
        if "频繁" in msg or "稍后" in msg:
            return True
    return False


def _phone_field_rejected(status: int, resp) -> bool:
    """服务端明确抱怨缺 phone 字段——说明字段名猜错了，可以换下一个候选。"""
    if not isinstance(resp, dict):
        return False
    msg = str(resp.get("msg") or "").lower()
    return "phone is required" in msg


def send_sms(phone: str) -> dict | None:
    log(f"开始发验证码到 {mask_phone(phone)}")
    for base in BASE_CANDIDATES:
        url = base + SEND_PATH
        switch_domain = False
        for field in PHONE_FIELDS:
            body = {field: phone}
            status, resp = post_json(url, body)
            log(f"  {url} body={list(body)} -> HTTP {status} {brief(resp)}")
            if isinstance(resp, dict) and str(resp.get("code")) in ("0", "200"):
                pending = {"base": base, "phone_field": field, "phone": phone,
                           "sentAt": int(time.time())}
                PENDING_FILE.write_text(json.dumps(pending, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
                return pending
            if _is_rate_limited(status, resp):
                log("!! 被限流（HTTP 429 / 12155）：等几分钟后再运行 wb_login.py，不要连着重试。")
                return None
            if _phone_field_rejected(status, resp):
                time.sleep(1.2)  # 字段名不对，换下一个候选
                continue
            if status in (0, 404):
                switch_domain = True  # 网络问题或路径不对，换下一个域名
                break
            log("!! 发送失败（非字段名问题），已停止尝试，按上面响应人工确认。")
            return None
        if not switch_domain:
            # 所有候选字段都被判「缺 phone」，换域名没有意义
            break
    log("!! 没有成功发出验证码。上面每行的 body/响应都已打印，可据此人工判断。")
    return None


def submit_code(code: str) -> bool:
    if not PENDING_FILE.exists():
        log("!! 找不到 login_pending.json，请先执行 --send-only 或交互模式")
        return False
    pending = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    base, phone = pending["base"], pending["phone"]
    url = base + TOKEN_PATH
    log(f"提交验证码到 {url}")
    for tpl in LOGIN_BODY_VARIANTS:
        body = {}
        for k, v in tpl.items():
            if v is None:
                body[k] = code if k in ("code", "sms_code") else phone
            else:
                body[k] = v
        status, resp = post_json(url, body)
        log(f"  body={list(body)} -> HTTP {status} {brief(resp)}")
        if isinstance(resp, dict) and str(resp.get("code")) in ("0", "200"):
            at = find_token(resp, "accessToken", "access_token", "token")
            rt = find_token(resp, "refreshToken", "refresh_token")
            if not at or not rt:
                log("!! 响应里没找到 AT/RT，完整响应结构已打印，可据此调整 find_token 的字段名")
                print(json.dumps(resp, ensure_ascii=False, indent=2)[:2000])
                return False
            issues = credential_check(at, rt)
            if issues:
                log("!! 凭据体检未通过：")
                for i in issues:
                    log("   - " + i)
                return False
            rec = save_tokens(at, rt, phone, "sms-login")
            PENDING_FILE.unlink(missing_ok=True)
            log("✅ 登录成功，凭据已保存")
            log(f"   手机号 {rec['phone']} | AT 到期 "
                f"{_fmt_ts(rec['atExp'])} | RT 到期 {_fmt_ts(rec['rtExp'])}")
            log(f"   RT 指纹 {hashlib.sha256(rt.encode()).hexdigest()[:8]}")
            return True
        time.sleep(1.2)
    return False


def _fmt_ts(ts: int) -> str:
    if not ts:
        return "未知"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def verify_refresh() -> bool:
    """调一次刷新接口，确认 RT 真的能用。"""
    if not TOKENS_FILE.exists():
        log("!! 没有 tokens.json")
        return False
    rec = json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
    url = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"
    headers = base_headers()
    headers["X-Refresh-Token"] = rec["refreshToken"]
    at = rec.get("accessToken", "")
    if at:
        headers["Authorization"] = "Bearer " + at
        sub = (jwt_claims(at) or {}).get("sub")
        if sub:
            headers["X-User-Id"] = str(sub)
    req = urlrequest.Request(url, data=b"{}", headers=headers, method="POST")
    try:
        with urlrequest.urlopen(req, timeout=TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        log(f"!! 刷新失败: {e!r}")
        return False
    data = payload.get("data") or {}
    if str(payload.get("code")) == "0" and data.get("accessToken"):
        new_at, new_rt = data["accessToken"], data.get("refreshToken") or rec["refreshToken"]
        save_tokens(new_at, new_rt, rec.get("phone", ""), "sms-login(verified)")
        log("✅ 刷新验证通过，AT 已更新，RT 轮换状态已保存")
        return True
    log(f"!! 刷新未成功: {brief(payload)}")
    return False


# ---------------- 入口 ----------------

def main() -> int:
    ap = argparse.ArgumentParser(description="WorkBuddy 短信登录（方案 v2）")
    ap.add_argument("--phone", help="手机号，省略则交互输入")
    ap.add_argument("--code", help="验证码，省略则交互输入")
    ap.add_argument("--send-only", action="store_true", help="只发验证码就退出")
    ap.add_argument("--verify", action="store_true", help="登录成功后顺带验证刷新接口")
    args = ap.parse_args()

    if args.code:
        ok = submit_code(args.code)
        if ok and args.verify:
            return 0 if verify_refresh() else 1
        return 0 if ok else 1

    phone = args.phone or input("手机号: ").strip()
    if not phone:
        print("手机号不能为空")
        return 1
    if not send_sms(phone):
        return 1
    if args.send_only:
        log("验证码已发出。收到后执行：python wb_login.py --code <验证码>")
        return 0

    code = input("验证码: ").strip()
    if not code:
        print("验证码不能为空")
        return 1
    ok = submit_code(code)
    if ok and args.verify:
        return 0 if verify_refresh() else 1
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
