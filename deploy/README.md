# Oracle Cloud VM deployment

Everything here lived only on one VM until 2026-09-05. It is the layer that makes
`garmin-givemydata` reachable as a claude.ai connector at
`https://aroncsikos.duckdns.org/mcp` — without it the FitBodAI dashboard's live half
and its sync watchdog both stop working, and rebuilding it means re-running two
root-cause investigations (see the FitBodAI repo's `docs/architecture-overview.md`,
sections 7b and 7c).

Host: Oracle Cloud Ampere A1 (ARM64), Oracle Linux 9, user `opc`,
repo at `/home/opc/garmin-givemydata`, virtualenv at `venv/`.

## What goes where

| File here | Destination on the VM |
|---|---|
| `../run_mcp_http.py` | `/home/opc/garmin-givemydata/run_mcp_http.py` (repo root) |
| `systemd/garmin-sync.service` | `/etc/systemd/system/` |
| `systemd/garmin-sync.service.d/override.conf` | `/etc/systemd/system/garmin-sync.service.d/` |
| `systemd/garmin-sync.timer` | `/etc/systemd/system/` |
| `systemd/garmin-mcp-http.service` | `/etc/systemd/system/` |
| `selinux/garmin_mcp_http.te` | built and loaded, see below |
| `caddy/Caddyfile` | `/etc/caddy/Caddyfile` |

## The two pieces that are not obvious

**`override.conf` is not optional.** The sync launches a snap-packaged Chromium, and
`snap-confine` requires a real user runtime directory. Without
`XDG_RUNTIME_DIR=/run/user/1000` the chromedriver dies instantly on every run, while
working fine from an interactive shell — which is exactly how it went unnoticed for
half a day. It also needs `sudo loginctl enable-linger opc` so `/run/user/1000` exists
without a login session; that is host state, not a file, so it cannot live in this repo:

```bash
sudo loginctl enable-linger opc
```

**The SELinux module is what lets systemd start the server at all.** `init_t` has to be
allowed to read a symlink under `user_home_t`. Build and load it:

```bash
cd deploy/selinux
checkmodule -M -m -o garmin_mcp_http.mod garmin_mcp_http.te
semodule_package -o garmin_mcp_http.pp -m garmin_mcp_http.mod
sudo semodule -i garmin_mcp_http.pp
```

The compiled `.pp` is deliberately not committed — it is generated from the `.te`
above, and a binary in git ages worse than the two commands that produce it.

## Bringing a fresh VM up

```bash
sudo cp deploy/systemd/garmin-sync.service deploy/systemd/garmin-sync.timer \
        deploy/systemd/garmin-mcp-http.service /etc/systemd/system/
sudo mkdir -p /etc/systemd/system/garmin-sync.service.d
sudo cp deploy/systemd/garmin-sync.service.d/override.conf /etc/systemd/system/garmin-sync.service.d/
sudo loginctl enable-linger opc
sudo systemctl daemon-reload
sudo systemctl enable --now garmin-sync.timer garmin-mcp-http.service
```

Check it: `systemctl status garmin-mcp-http.service` and
`journalctl -u garmin-sync.service -n 50 --no-pager`.

## The whole chain, end to end

```
claude.ai connector
      │  https://aroncsikos.duckdns.org/mcp
      ▼
DuckDNS  ──►  the VM's public IP (static, an Oracle reserved address —
      │        there is no updater scheduled, and none is needed)
      ▼
Caddy (:443)  ── TLS, ACME HTTP-01 ──►  reverse_proxy 127.0.0.1:8765
      ▼
run_mcp_http.py  ──►  garmin_mcp.server  ──►  garmin.db (SQLite, mode=ro for queries)
```

The Caddyfile is three lines and holds no secret: certificates come from the default
HTTP-01 challenge, so no DNS API token is involved. Ports **80 and 443 must be open**
— 80 for the ACME challenge, not only 443 — in both the OS firewall and the Oracle
Cloud security list. That is host and cloud-console state, not a file, so it cannot
live here.

## Not captured, and why

The DuckDNS hostname registration is a one-off in Áron's own DuckDNS account, and the
Garmin credentials live in a gitignored `.env` on the VM. Neither is here and neither
will be — see the FitBodAI repo's `docs/integration-credentials.md` for the rule.

## Morning training brief

`garmin_mcp.brief` sends one email a morning, from this machine. The timer fires
every 15 minutes and the module decides whether to send: only between 05:00 and
11:00 local, only once a day (a `.brief-sent` marker beside the database), and
only once the night's sleep and readiness rows actually exist. That is what makes
it an "after waking" email rather than a clock-based one — `training_readiness`
holds the day's most recent snapshot, so an evening send would read a
post-session score and print it as a waking value.

```bash
sudo cp deploy/systemd/garmin-brief.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now garmin-brief.timer
```

Mail settings go in `.env`, which is git-ignored. **Set these by hand** — a Gmail
app password, not the account password:

```
BRIEF_TO=you@example.com
BRIEF_SMTP_USER=you@example.com
BRIEF_SMTP_PASSWORD=...
```

`BRIEF_SMTP_HOST` (default `smtp.gmail.com`) and `BRIEF_SMTP_PORT` (default 587,
STARTTLS) only need setting for a different provider.

Check it without sending anything:

```bash
./venv/bin/python -m garmin_mcp.brief --dry-run
```

`--force` ignores the time window and the once-a-day marker; `--date YYYY-MM-DD`
builds an older day. A run that finds no sleep or readiness logs that it is
waiting and exits 0 — the next quarter-hour tries again.

## Secret path and Garmin writes (2026-11-28)

The connector URL used to be `https://aroncsikos.duckdns.org/mcp` with no
authentication at all: anyone who found it could read the whole database.
`run_mcp_http.py` now serves on the path in `MCP_PATH` (from `.env`), and plain
`/mcp` answers 404 once a secret path is set.

The server can also **write to Garmin Connect** — create and schedule workouts,
remove them from the calendar, correct a strength activity's sets
(`garmin_workout_push`, `garmin_workout_schedule`, `garmin_workout_unschedule`,
`garmin_workout_delete`, `garmin_activity_sets`, `garmin_write_status`). That is
off unless `GARMIN_WRITE_ENABLED=1`, and the server refuses to start with writes
on while `MCP_PATH` is still guessable. Writes run in the background through the
same headless browser as the sync; a file lock in the browser profile
(`.garmin_profile.lock`) makes the sync timer, an MCP sync and a write job wait
for each other instead of colliding.

Turning it on, on the VM:

```bash
cd /home/opc/garmin-givemydata
git pull
SECRET="/mcp-$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"
printf '\nMCP_PATH=%s\nGARMIN_WRITE_ENABLED=1\n' "$SECRET" >> .env
sudo systemctl restart garmin-mcp-http.service
systemctl status garmin-mcp-http.service --no-pager | tail -5
echo "New connector URL: https://aroncsikos.duckdns.org$SECRET"
```

Then put the new URL into the claude.ai connector and the FitBodAI dashboard.
Treat it like a password: it is the only thing standing between the internet
and the Garmin account.

## Header key and auto-deploy (2026-11-28, later)

The secret path leaked (it ends up in screenshots and terminal pastes), so the
endpoint now takes a **header key**: `MCP_API_KEY` in `.env`, sent by the client as
`Authorization: Bearer <key>` (or `X-API-Key`) to plain `https://aroncsikos.duckdns.org/mcp`.
The claude.ai custom connector sets it under "Request headers". `MCP_PATH` still
works as a second way in for clients that cannot send headers (the FitBodAI
dashboard). Without the key `/mcp` answers 401, every other path 404, and
`GET /healthz` answers `ok <commit>`. Writes need at least one of the two keys.

**Auto-deploy.** `garmin-auto-deploy.timer` runs `/usr/local/sbin/garmin-auto-deploy`
(a copy of `deploy/auto_deploy.sh`) every 5 minutes. When the branch's upstream has
a new commit it: installs changed requirements, runs the whole test suite on the new
commit in a throw-away worktree, fast-forwards, restarts `garmin-mcp-http`, and waits
for `/healthz` to report the new commit — otherwise it resets to the previous commit
and restarts again. It never touches local edits, rewritten history, or a server in
the middle of a Garmin write, and a commit that failed is not retried until a newer
one is pushed. Every round writes `.deploy_status.json`; the `garmin_deploy_status`
MCP tool reports it (plus the failing test output). Changes to `auto_deploy.sh`
itself or the unit files need the installer again.

One-time setup on the VM (also generates the key and, with `--rotate`, a new secret path):

```bash
cd /home/opc/garmin-givemydata && git pull && sudo bash deploy/install_auto_deploy.sh --rotate
```

It prints the connector header and the dashboard URL once — copy them straight into
the connector / dashboard and `clear` the screen. Logs: `journalctl -t garmin-auto-deploy`.
