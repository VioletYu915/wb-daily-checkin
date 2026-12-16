r"""登录补签启动器（.pyw = Windows 下无控制台窗口）

用法：放到 Windows「启动」文件夹（shell:startup），每次登录后延迟若干秒静默跑一次签到，然后退出。
不常驻、不留后台进程。

路径解析顺序（因此放在启动文件夹里也能跑）：
  1. 环境变量 WORKBUDDY_HOME
  2. 同目录存在 wb_daily_checkin.py → 用同目录
  3. 用户配置目录里的 home.txt：
     Windows  %LOCALAPPDATA%\wb-daily-checkin\home.txt
     其他     $XDG_CONFIG_HOME/wb-daily-checkin/home.txt（默认 ~/.config/...）
     内容写主脚本所在目录（一行）
  4. 以上都不满足则写日志说明路径缺失

⚠ 不要把 home.txt / 任何 .txt 放进「启动」文件夹 —— 系统会在开机时把它当文档打开。
   配置必须放在 3. 说的用户配置目录里。

解释器默认用当前解释器（Windows 下自动优先 pythonw.exe，避免黑框），
也可用环境变量 WORKBUDDY_PYTHON 指定。

调试：python startup_checkin.pyw 0    # 0 = 不延迟，立即执行
卸载：删除「启动」文件夹里的副本（或快捷方式）即可。
"""

import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def config_home_file() -> Path:
    """配置文件路径（不在启动文件夹里，避免开机被当文档打开）。"""
    base = os.getenv("LOCALAPPDATA") or os.getenv("XDG_CONFIG_HOME")
    if not base:
        base = str(Path.home() / ".config")
    return Path(base) / "wb-daily-checkin" / "home.txt"


def resolve_base() -> Path:
    env = os.getenv("WORKBUDDY_HOME")
    if env and (Path(env) / "wb_daily_checkin.py").exists():
        return Path(env)
    if (HERE / "wb_daily_checkin.py").exists():
        return HERE
    home_file = config_home_file()
    if home_file.exists():
        try:
            cand = Path(home_file.read_text(encoding="utf-8-sig").strip())
            if (cand / "wb_daily_checkin.py").exists():
                return cand
        except Exception:
            pass
    return HERE


BASE = resolve_base()
SCRIPT = BASE / "wb_daily_checkin.py"
LOG = BASE / "logs" / "launcher.log"

# Windows 下用 CREATE_NO_WINDOW 彻底避免控制台闪现；其他平台为 0
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def note(msg):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def find_interpreter():
    """优先无窗口解释器（Windows 的 pythonw.exe），其次当前解释器。"""
    env = os.getenv("WORKBUDDY_PYTHON")
    if env and Path(env).exists():
        return env
    exe = Path(sys.executable)
    if os.name == "nt":
        pyw = exe.with_name("pythonw.exe")
        if pyw.exists():
            return str(pyw)
    return str(exe)


def main():
    delay = 45
    if len(sys.argv) > 1:
        try:
            delay = int(sys.argv[1])
        except ValueError:
            pass

    note("启动器被触发，等待 %ds 后执行签到" % delay)
    if delay > 0:
        time.sleep(delay)

    python = find_interpreter()
    if not Path(python).exists() or not SCRIPT.exists():
        note("路径缺失: python=%s(%s) script=%s(%s)"
             % (python, Path(python).exists(), SCRIPT, SCRIPT.exists()))
        return

    try:
        proc = subprocess_popen(python)
        note("已拉起签到进程 pid=%d" % proc.pid)
    except Exception as e:
        note("拉起失败: %r" % (e,))


def subprocess_popen(python):
    import subprocess

    kwargs = dict(cwd=str(BASE), close_fds=True)
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.Popen(
        [python, str(SCRIPT), "--retry", "2", "--retry-delay", "600"], **kwargs
    )


if __name__ == "__main__":
    main()
