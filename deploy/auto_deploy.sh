#!/bin/bash
# Pull new commits of the checked-out branch, test them, and restart the MCP server —
# so a change pushed to GitHub reaches the VM without anyone logging in.
#
# Installed as /usr/local/sbin/garmin-auto-deploy by deploy/install_auto_deploy.sh and
# run by garmin-auto-deploy.timer every 5 minutes as root (it has to restart a system
# service). Every git / pip / pytest step runs as the repo owner, never as root.
#
# Safety rails:
#   * only fast-forwards; a rewritten branch or local edits stop it (state not_fast_forward / dirty)
#   * the new commit's test suite must pass in a throw-away worktree before anything changes
#   * after the restart /healthz must answer, otherwise the previous commit is restored
#   * a running Garmin write job is never cut off: the deploy waits for the next round
# Outcome of every round: <repo>/.deploy_status.json (read by the garmin_deploy_status tool).
set -uo pipefail

REPO=${GARMIN_REPO:-/home/opc/garmin-givemydata}
OWNER=${GARMIN_OWNER:-opc}
SERVICE=garmin-mcp-http.service
HEALTH=${GARMIN_HEALTH_URL:-http://127.0.0.1:8765/healthz}
RESTART=${GARMIN_RESTART_CMD:-systemctl restart $SERVICE}
STATUS=$REPO/.deploy_status.json
TESTLOG=$REPO/.deploy_last_test.log
PY=$REPO/venv/bin/python

exec 9>"${GARMIN_LOCK:-/run/garmin-auto-deploy.lock}"
flock -n 9 || exit 0

as_owner() { runuser -u "$OWNER" -- env HOME="/home/$OWNER" "$@"; }
git_() { as_owner git -C "$REPO" "$@"; }

status() {  # status <state> <message> [old] [new]
  as_owner python3 - "$STATUS" "$1" "$2" "${3:-}" "${4:-}" <<'PY'
import json, sys, datetime, os
path, state, msg, old, new = sys.argv[1:6]
now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
try:
    prev = json.load(open(path))
except Exception:
    prev = {}
out = dict(prev)
out.update(state=state, message=msg, checked_at=now)
if state != "up_to_date":
    out["changed_at"] = now
if old:
    out["previous_commit"] = old[:12]
if new:
    out["target_commit"] = new[:12]
if state == "deployed":
    out["deployed_commit"] = new[:12]
    out["deployed_at"] = now
tmp = path + ".tmp"
json.dump(out, open(tmp, "w"), ensure_ascii=False, indent=1)
os.replace(tmp, path)
PY
  logger -t garmin-auto-deploy "$1: $2"
}

upstream=$(git_ rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null) \
  || { status no_upstream "the checked-out branch has no upstream"; exit 1; }
remote=${upstream%%/*}

if ! git_ fetch -q "$remote" 2>/dev/null; then
  status fetch_failed "git fetch $remote failed (network or GitHub)"; exit 1
fi
old=$(git_ rev-parse HEAD)
new=$(git_ rev-parse "$upstream")
if [ "$old" = "$new" ]; then
  status up_to_date "nothing new on $upstream" "" ""; exit 0
fi
# a commit that already failed is not retried every 5 minutes; a new push is needed
failed=$(python3 -c "import json,sys
try: d=json.load(open('$STATUS'))
except Exception: sys.exit()
if d.get('state') in ('tests_failed','rolled_back','pip_failed','down'): print(d.get('target_commit',''))" 2>/dev/null)
if [ -n "$failed" ] && [ "$failed" = "${new:0:12}" ]; then
  exit 1  # status already says why; nothing to add
fi
if ! git_ diff --quiet || ! git_ diff --cached --quiet; then
  status dirty "tracked files were edited on the VM; not touching them" "$old" "$new"; exit 1
fi
if ! git_ merge-base --is-ancestor "$old" "$new"; then
  status not_fast_forward "$upstream is not a fast-forward of the running commit" "$old" "$new"; exit 1
fi
busy=$REPO/.garmin_write_running
if [ -e "$busy" ] && [ -n "$(find "$busy" -mmin -15 2>/dev/null)" ]; then
  status waiting "a Garmin write is running; retrying next round" "$old" "$new"; exit 0
fi

# dependencies first, so the tests run against what the new code needs
if ! git_ diff --quiet "$old" "$new" -- requirements.txt pyproject.toml; then
  tmpreq=$(as_owner mktemp)
  git_ show "$new:requirements.txt" > "$tmpreq"
  if ! as_owner "$PY" -m pip install -q -r "$tmpreq" > "$TESTLOG" 2>&1; then
    rm -f "$tmpreq"; status pip_failed "pip install for $new failed" "$old" "$new"; exit 1
  fi
  rm -f "$tmpreq"
fi

wt=$(as_owner mktemp -d /tmp/garmin-deploy.XXXXXX)
cleanup() { git_ worktree remove --force "$wt" >/dev/null 2>&1; rm -rf "$wt"; git_ worktree prune >/dev/null 2>&1; }
git_ worktree add -q --detach "$wt" "$new" || { status worktree_failed "git worktree add failed" "$old" "$new"; cleanup; exit 1; }
if ! as_owner bash -c "cd '$wt' && timeout 900 '$PY' -m pytest -q -p no:cacheprovider tests" > "$TESTLOG" 2>&1; then
  status tests_failed "tests failed on ${new:0:12}; still running ${old:0:12}" "$old" "$new"; cleanup; exit 1
fi
cleanup

git_ merge -q --ff-only "$new" || { status merge_failed "fast-forward merge failed" "$old" "$new"; exit 1; }
$RESTART 9>&-  # the service must not inherit the lock
healthy_on() {  # healthy_on <commit>: /healthz answers from exactly that commit
  [ "$(curl -fsS -m 3 "$HEALTH" 2>/dev/null)" = "ok ${1:0:12}" ]
}
for _ in $(seq 1 20); do
  sleep 2
  if healthy_on "$new"; then
    status deployed "running ${new:0:12}" "$old" "$new"; exit 0
  fi
done

# the new version did not come up: put the old one back
git_ reset -q --hard "$old"
$RESTART 9>&-  # the service must not inherit the lock
back=0
for _ in $(seq 1 15); do sleep 2; if healthy_on "$old"; then back=1; break; fi; done
if [ "$back" -eq 1 ]; then
  status rolled_back "${new:0:12} did not start; back on ${old:0:12}" "$old" "$new"
else
  status down "${new:0:12} did not start and the rollback to ${old:0:12} did not answer either" "$old" "$new"
fi
journalctl -u "$SERVICE" -n 40 --no-pager > "$TESTLOG" 2>&1 || true
chown "$OWNER": "$TESTLOG"
exit 1
