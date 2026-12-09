#!/usr/bin/env bash
# Daily homelab healthcheck for the offsite-snapshot-check cron job.
# Always exits 0 — the agent judges the content and stays silent when green.
cd ~/Projects/homelab-setup && git pull -q 2>/dev/null
bash scripts/healthcheck.sh 2>&1 | sed 's/\x1b\[[0-9;]*m//g'
exit 0
