# Hermes routines

Agent-run routines for the homelab, executed by Hermes Agent's cron scheduler.

## homelab-daily-healthcheck

Daily (08:00 local) health check of the whole homelab; a Signal message is sent
**only when something is wrong** — green days are silent.

- **Collected by:** `scripts/offsite-healthcheck.sh` — pulls the private
  `homelab-setup` repo and runs its `scripts/healthcheck.sh` (ZFS pool,
  boot-disk backup, systemd units, Docker containers, app endpoints,
  off-site ZFS replica, k3s).
- **Judged by:** the agent — if every check is `ok` it replies `[SILENT]`
  (delivery suppressed); on any `FAIL` (or missing/truncated output) it sends
  a short plain-text alert: `Homelab PROBLEM: N checks failed` plus one line
  per failure with a quick confirmation detail.
- **Delivered to:** Signal (Note to Self), via a `signal-cli` daemon linked as
  a secondary device and the Hermes Signal platform.

### Recreating the job

```
cronjob action=create name=homelab-daily-healthcheck schedule="every day at 8am" \
  script=offsite-healthcheck.sh skills=[homelab-ops] deliver=signal
```

(prompt kept in the job itself; the script lives in `~/.hermes/scripts/`)

### Signal plumbing prerequisites

1. `signal-cli` (needs Java 25+ on recent releases) installed on the agent host.
2. Linked as a secondary device: `signal-cli link -n <name>`, scan QR from the phone.
3. Daemon running in HTTP mode — see `systemd/signal-cli-daemon.service`
   (replace `REPLACE_NUM` with the account in E.164; keep the real unit private).
4. Hermes `.env`: `SIGNAL_HTTP_URL`, `SIGNAL_ACCOUNT`, `SIGNAL_ALLOWED_USERS`,
   `SIGNAL_HOME_CHANNEL` (own number = Note to Self), then restart the gateway.

Nothing here contains credentials; the daemon's session data under
`~/.local/share/signal-cli/` is the account secret and never leaves the host.
