# Windows：双通道调度

建议**两个都配**，互相补位：

| 通道 | 覆盖场景 | 触发时机 |
|---|---|---|
| 启动文件夹 | 开机 / 注销后重新登录 | 登录后延迟 45 秒 |
| 任务计划程序 | 电脑长期不关机、连续跨天 | 每天固定时间 + 错过补跑 |

两条通道共用同一份 `tokens.json` 和同一把 `.refresh.lock`，同时触发也不会并发轮换凭据。

---

## 一、启动文件夹（登录触发）

### 1. 部署文件

假设主脚本在 `C:\Tools\wb-daily-checkin`：

1. 把整个项目放在该目录
2. 打开启动文件夹：`Win + R` → 输入 `shell:startup` → 回车
3. 把 `startup_checkin.pyw` 复制进去，改名为 `WorkBuddyCheckin.pyw`
4. 在**用户配置目录**新建 `home.txt`，内容写主脚本所在目录（一行路径，不要放进启动文件夹）：

```powershell
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\wb-daily-checkin" | Out-Null
Set-Content "$env:LOCALAPPDATA\wb-daily-checkin\home.txt" 'C:\Tools\wb-daily-checkin' -Encoding UTF8
```

> 为什么需要 `home.txt`：启动器用 `Path(__file__).parent` 找脚本，复制到启动文件夹后这个路径就变成了启动文件夹本身。这个配置让它可以回指项目目录。
>
> **为什么不能放在启动文件夹**：Windows 会打开「启动」文件夹里的所有文件，`.txt` 会被记事本弹出来。所以数据文件一律放 `%LOCALAPPDATA%\wb-daily-checkin\`，启动文件夹只留 `.pyw`。

### 2. 验证

在启动文件夹里打开终端，手动跑一次（参数 `0` = 不延迟）：

```powershell
python "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\WorkBuddyCheckin.pyw" 0
```

然后看日志：

```powershell
Get-Content "C:\Tools\wb-daily-checkin\logs\launcher.log" -Tail 2
```

应该看到：

```
[2026-01-01 09:00:00] 启动器被触发，等待 0s 后执行签到
[2026-01-01 09:00:00] 已拉起签到进程 pid=12345
```

### 3. 注意

- `.pyw` 后缀是「无控制台窗口」，不会闪黑框
- 如果 `.pyw` 没有文件关联，改用快捷方式：目标填 `pythonw.exe`，参数填 `"C:\Tools\wb-daily-checkin\startup_checkin.pyw"`，起始位置填项目目录
- 被杀毒软件拦截时，把这个目录和 `pythonw.exe` 加入白名单

---

## 二、任务计划程序（每日定时）

以下命令在**普通权限**的 PowerShell 里执行即可，不需要管理员。

```powershell
$exe    = 'C:\Python313\pythonw.exe'                          # 改成你的 pythonw.exe
$script = 'C:\Tools\wb-daily-checkin\wb_daily_checkin.py'
$wd     = 'C:\Tools\wb-daily-checkin'

$act = New-ScheduledTaskAction -Execute $exe `
       -Argument ('"' + $script + '" --retry 2 --retry-delay 600') `
       -WorkingDirectory $wd

$trg = New-ScheduledTaskTrigger -Daily -At '00:05'

$set = New-ScheduledTaskSettingsSet `
       -StartWhenAvailable `
       -MultipleInstances IgnoreNew `
       -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
       -AllowStartIfOnBatteries `
       -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName 'WorkBuddyCheckinDaily' `
    -Action $act -Trigger $trg -Settings $set `
    -Description 'WorkBuddy 每日签到（凭据自持版）' -Force
```

### 参数说明

| 选项 | 为什么这么设 |
|---|---|
| `pythonw.exe` | 无窗口，不会弹黑框打断你 |
| `--retry 2 --retry-delay 600` | 瞬时失败最多再等 10 分钟重试 2 次 |
| `StartWhenAvailable` | **关键**：到点时机器在休眠/关机，唤醒后补跑 |
| `MultipleInstances IgnoreNew` | 防止上一轮还没跑完又启动一个 |
| `AllowStartIfOnBatteries` | 笔记本用电池时也执行 |
| `00:05` | 跨天第一分钟就签，两次重试用完也才 00:25，当天余量充足 |

### 验证

```powershell
Start-ScheduledTask -TaskName 'WorkBuddyCheckinDaily'
Start-Sleep 12
Get-ScheduledTaskInfo -TaskName 'WorkBuddyCheckinDaily' | Select-Object LastRunTime, LastTaskResult, NextRunTime
```

`LastTaskResult` 为 `0` 表示成功。再去看 `logs\daily-checkin.log` 尾部确认业务结果。

### 查错

```powershell
# 任务状态
Get-ScheduledTask -TaskName 'WorkBuddyCheckinDaily' | Select-Object State

# 是否被禁用
(Get-ScheduledTask -TaskName 'WorkBuddyCheckinDaily').Settings.Enabled
```

---

## 三、卸载

```powershell
# 移除启动项
Remove-Item "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\WorkBuddyCheckin.pyw"
Remove-Item "$env:LOCALAPPDATA\wb-daily-checkin\home.txt"

# 移除计划任务
Unregister-ScheduledTask -TaskName 'WorkBuddyCheckinDaily' -Confirm:$false

# 删除凭据（等于退出登录）
Remove-Item "C:\Tools\wb-daily-checkin\tokens.json"
```
