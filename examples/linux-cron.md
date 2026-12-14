# Linux：cron 或 systemd timer

Linux 下最省事的是 cron；如果机器经常休眠、希望「错过补跑」，用 systemd timer 更合适。

路径按你的实际目录替换，下文假设项目在 `/opt/workbuddy-daily-checkin`。

---

## 一、cron（简单）

```bash
crontab -e
```

加入一行（每天 00:05）：

```cron
5 0 * * * cd /opt/workbuddy-daily-checkin && /usr/bin/python3 wb_daily_checkin.py --retry 2 --retry-delay 600 >> logs/cron.log 2>&1
```

### 注意

- **cron 的 PATH 很短**，脚本里调外部命令（如 `icacls` 之类）可能找不到。本项目不依赖外部命令，正常没影响。
- 如果用了 pyenv / conda 的 Python，`crontab` 里要写**绝对路径**，例如 `/home/you/.pyenv/shims/python3`。
- `cd` 到项目目录是关键：`tokens.json`、`logs/` 都相对于脚本目录。
- 想看 cron 有没有真的执行，检查系统日志：

```bash
grep CRON /var/log/syslog | tail -5
```

---

## 二、systemd timer（推荐，支持错过补跑）

### 1. 服务单元

`~/.config/systemd/user/workbuddy-checkin.service`

```ini
[Unit]
Description=WorkBuddy daily check-in
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/Tools/workbuddy-daily-checkin
ExecStart=/usr/bin/python3 %h/Tools/workbuddy-daily-checkin/wb_daily_checkin.py --retry 2 --retry-delay 600
# 退出码 2 是凭据问题，重试无意义，视为失败以便观察
SuccessExitStatus=0
TimeoutStartSec=40min
```

### 2. 定时器单元

`~/.config/systemd/user/workbuddy-checkin.timer`

```ini
[Unit]
Description=Run WorkBuddy check-in daily at 00:05

[Timer]
OnCalendar=*-*-* 00:05:00
# 关键：错过（休眠/关机）后尽快补跑
Persistent=true
# 加一点随机延迟，避免整点集中请求
RandomizedDelaySec=120
Unit=workbuddy-checkin.service

[Install]
WantedBy=timers.target
```

### 3. 启用

```bash
systemctl --user daemon-reload
systemctl --user enable --now workbuddy-checkin.timer

# 立即测试一次
systemctl --user start workbuddy-checkin.service

# 看状态
systemctl --user list-timers workbuddy-checkin.timer
journalctl --user -u workbuddy-checkin.service -n 20 --no-pager
```

### 为什么要 `--user`

签到只需要用户级凭据，不需要 root；用 `--user` 更安全，`tokens.json` 也自然落在用户目录下。

如果希望「不登录也运行」，需要开 linger：

```bash
sudo loginctl enable-linger "$USER"
```

---

## 三、权限

凭据文件由脚本自己收敛到 `600`。确认一下：

```bash
ls -l /opt/workbuddy-daily-checkin/tokens.json
# 期望：-rw------- 1 you you ... tokens.json
```

若不是，手动修：

```bash
chmod 600 tokens.json
```
