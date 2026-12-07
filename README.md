# tgnotifier

One-file Telegram watcher for your GitHub PRs. It polls (read-only, via
the GitHub CLI) open PRs in your owned public repositories plus PRs you
authored elsewhere, and sends a Telegram message only when a PR actually
changes — new PR, failing CI, review requesting changes, merge conflict,
or a PR that disappeared — and stays silent otherwise.

No third-party dependencies. Python 3.11+ and `gh` (logged in) is enough.

## Setup (about 5 minutes)

1. Open Telegram and talk to [@BotFather](https://t.me/BotFather):
   `/newbot`, pick a name, copy the token it gives you.
2. Send your new bot any message (e.g. `hi`).
3. Set the token as an environment variable — never put it in a
   committed file:

   ```sh
   # Windows PowerShell
   $env:TELEGRAM_BOT_TOKEN = "your-token"

   # macOS/Linux
   export TELEGRAM_BOT_TOKEN="your-token"
   ```

4. Find your chat id:

   ```sh
   python tgnotifier.py --get-chat-id
   ```

5. Run it:

   ```sh
   python tgnotifier.py --chat-id <your-chat-id>
   ```

From now on, run the same command in the background (or on a schedule).

## Use it

```sh
python tgnotifier.py --chat-id 12345             # watch forever (300s poll)
python tgnotifier.py --chat-id 12345 --once      # one sweep, then exit
python tgnotifier.py --chat-id 12345 --digest    # one morning-digest message, then exit
python tgnotifier.py --chat-id 12345 --interval 600
```

The digest groups PRs into needs-attention, mergeable, and stale
(no activity for `--stale-days`, default 7). It sends even when
everything is quiet, so it works as a daily 8am briefing from cron.

Telegram commands (only your chat id is obeyed):

- `/status` — watching count, active alarms, last sweep + mute state
- `/prs` — list tracked PRs
- `/digest` — send the morning digest now
- `/ack me/repo#12` — acknowledge that PR's alarm (stops repeats until it changes)
- `/snooze 1d me/repo#12` — snooze one PR (`30m`/`2h`/`1d`)
- `/mute 2` — silence all alerts for 2 hours (`/mute` alone = 1 hour; also accepts `30m`, `2h`, `1d`)
- `/unmute` — resume alerts
- `/help`, `/ping`, `/whoami` — help, liveness, this chat's id

Alerts are formatted messages with inline buttons (**Open PR**, **Ack**,
**Snooze 1d**, **Mute repo**) — tap instead of typing. When a PR's status
changes, its existing alert message is edited in place.

Alerts are tiered: **critical** (failing CI, conflicts, changes
requested — repeats hourly until acked or changed), **warning**
(stale PRs — repeats daily), **info** (new/mergeable/closed). A PR
quiet for 30 days escalates to critical.

State lives in `.tgnotifier-state.json` next to where you run it.
Delete it to start fresh. It never contains your token.

## Configuration file

Optional `tgnotifier.toml` in the working directory (or `--config <path>`):

```toml
quiet_hours = "22:00-08:00"   # warnings/info deferred to digest; critical still sends
stale_days = 7
repos = ["me/repo"]           # optional allowlist; omit to watch everything

[[watch]]
repo = "me/important"
stale_days = 3
chat_id = "12345"             # route this repo's alerts to another chat
```

CLI `--stale-days` overrides the config value when set. Invalid config
exits with a clear error instead of a traceback.

The same file can watch more than PRs:

```toml
[[uptime]]
name = "site"
url = "https://example.com"
expected = 200            # alerts on transitions; TLS expiry warns at 14d, critical at 3d

[[logwatch]]
name = "app"
path = "/var/log/app.log"
keyword = "ERROR"
ignore_case = false
threshold = 1             # new matching lines needed to alert
```

Log watch offsets persist in the state file (first sight baselines at
end-of-file, so old lines never alert). Watchers respect global mute
and quiet hours, with critical bypassing quiet hours.

## What counts as a change

The script stores a small fingerprint per PR (status, review decision,
merge state, check counts) and alerts when it differs from the last
poll. Failing checks are named in the alert. Read-only: it never
comments, approves, merges, or pushes.

## Run it on a schedule

- **Windows:** Task Scheduler → `pythonw tgnotifier.py --chat-id ... --once`
  every few minutes, or just leave the long-running command in a terminal.
- **macOS/Linux:** `cron` with `--once`, or a `systemd` user service
  running the long-running command.

## Development

```sh
python -m pytest -q
```

Tests are offline: Telegram and `gh` are mocked, no token needed.

## License

MIT. See `LICENSE`.
