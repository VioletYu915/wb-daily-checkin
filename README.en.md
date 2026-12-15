# WorkBuddy Daily Check-in

> 中文说明见 [README.md](README.md)。

A zero-dependency Python tool that claims the daily credits from WorkBuddy's "Buddy 加油站" check-in activity
on your behalf.

**Design choice: don't read the desktop client's local credential file, and don't try to break its encryption.
Log in once through the plugin auth endpoint, hold your own token pair, and renew it yourself.**
This keeps the tool independent of client versions and changes to its at-rest encryption.

> ⚠️ Built on **undocumented endpoints**. They can change without notice, and this tool may break permanently.
> Intended for learning and personal use only. Read [SECURITY.md](SECURITY.md) before running.

---

## Why the obvious approach fails

The naive method — read the `accessToken` cached by the desktop client and replay the check-in request — stopped
working in **WorkBuddy 5.6.2+**:

| Change | Consequence |
|---|---|
| Credential fields became `{"$wbEncrypted":1,"envelope":"..."}` | You read ciphertext; using it as a Bearer token returns 401 |
| AES-256-GCM, key managed by the OS and **never written to disk** | No local key available for decryption |
| Encryption policy is a compile-time constant | No config flag or env var disables it |

So this project takes a different route:

```
One SMS login  →  server returns plaintext AT/RT  →  stored in tokens.json
               →  auto-renewed (and RT rotated) every ≤10 days
               →  each run: query status → claim → read back to confirm
```

---

## Features

- **No third-party packages** — standard library only (`urllib`, `json`, `hashlib`)
- **No daemon** — runs and exits; no background process, no system service
- **Cross-platform** — Windows / macOS / Linux; file locking picks `msvcrt` or `fcntl` automatically
- **Self-renewing credentials** — refreshes when AT has <7 days left or last refresh was >10 days ago
- **Concurrency-safe** — takes a file lock before rotating, so parallel runs can't revoke your RT
- **Idempotent** — an already-claimed day exits cleanly with code 0
- **Truth from the server** — after claiming, it re-queries state; HTTP 200 alone is not treated as success
- **Redacted logs** — only token fingerprints (first 8 hex of SHA-256) and expiry times, never the token itself

---

## Quick start

Requires **Python 3.10+**.

```bash
git clone https://github.com/VioletYu915/wb-daily-checkin.git
cd wb-daily-checkin

python wb_login.py                    # interactive: phone → SMS code
python wb_daily_checkin.py --dry-run  # query only, no claim
python wb_daily_checkin.py            # claim today's credits
```

Then schedule it:

| Platform | Mechanism | Guide |
|---|---|---|
| Windows | Startup folder (on logon) | [examples/windows-startup.md](examples/windows-startup.md) |
| Windows | Task Scheduler (daily, catch-up) | [examples/windows-startup.md](examples/windows-startup.md) |
| macOS | launchd | [examples/macos-launchd.plist](examples/macos-launchd.plist) |
| Linux | cron / systemd timer | [examples/linux-cron.md](examples/linux-cron.md) |

---

## Exit codes

| Code | Meaning | What a scheduler should do |
|---|---|---|
| `0` | Success, or already claimed today | Nothing |
| `1` | Generic failure | Retry rarely helps |
| `2` | Credential problem (missing `tokens.json`, revoked RT) | **Do not retry** — log in again |
| `3` | Transient failure (network / 5xx / server says "retry later") | **Retry** after ~10 minutes |

```bash
python wb_daily_checkin.py --retry 2 --retry-delay 600
```

Only code `3` consumes the retry budget; code `2` aborts immediately to avoid pointless requests.

---

## Files

| File | Purpose |
|---|---|
| `wb_login.py` | SMS login; produces `tokens.json` |
| `wb_daily_checkin.py` | Renew → query → claim → confirm |
| `startup_checkin.pyw` | Windows logon launcher (`.pyw` = no console window) |
| `docs/design.md` | Endpoint shapes, status codes, decision rules |
| `docs/pitfalls.md` | Real problems hit during development |
| `examples/` | Scheduler configs for three platforms |

Generated at runtime and **git-ignored**: `tokens.json`, `login_pending.json`, `last_checkin.json`,
`logs/`, `.refresh.lock`.

---

## Known limits

1. **Undocumented endpoints.** Login, refresh, and check-in are all unofficial. Expect breakage.
2. **`tokens.json` is equivalent to your password.** Never commit it, never share it, never sync it to a cloud drive.
3. **Renewal requires the script to run.** RT lives ~30 days and is rotated on each refresh. As long as the script runs at
   least once every 10 days, credentials stay alive indefinitely. 30 days of silence means logging in again.
4. **Enterprise tenants may not work.** Some return `400 / code=10001` by policy.
5. **Check-in only.** No growth tasks, no device-fingerprint spoofing, no mini-program event simulation, no replacing the
   client's auth files.
6. **Use at your own risk.** Automated calls may be flagged. Keep the call volume to one check-in per day.

---

## License

[MIT](LICENSE). For personal learning and use.
