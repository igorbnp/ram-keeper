#!/usr/bin/env bash
# A successful systemctl try-restart is a no-op when a unit is inactive.
# The installer must start BOTH ram-keeper.service and ram-keeper-notify.service
# on a fresh installation, render PYTHON_OVERRIDE into the notify unit, and
# support read-only `./install.sh --check`.
set -uo pipefail

PLUGIN="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/home"
export HOME="$TMP/home"
export RAM_KEEPER_CONFIG="$TMP/config.fixture.json"
export SYSTEMCTL_LOG="$TMP/systemctl.log"
export HELPER_CALLS="$TMP/helper-calls.log"
export SYSTEMCTL_ACTIVE="$TMP/ram-keeper-active"
export NOTIFY_ACTIVE="$TMP/ram-keeper-notify-active"
export PATH="$TMP/bin:$PATH"

cat >"$TMP/bin/systemctl" <<'MOCK'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$SYSTEMCTL_LOG"
case "$*" in
  "--user is-active --quiet ram-keeper.service") [[ -e "$SYSTEMCTL_ACTIVE" ]] ;;
  "--user is-enabled ram-keeper.service") [[ -e "$HOME/.config/systemd/user/ram-keeper.service" ]] ;;
  "--user try-restart ram-keeper.service") exit 0 ;;
  "--user restart ram-keeper.service"|"--user start ram-keeper.service") [[ "${FAIL_DAEMON_START:-0}" == "1" ]] || touch "$SYSTEMCTL_ACTIVE" ;;
  "--user try-restart ram-keeper-notify.service") exit 0 ;;
  "--user restart ram-keeper-notify.service"|"--user start ram-keeper-notify.service") touch "$NOTIFY_ACTIVE" ;;
  "--user is-active --quiet ram-keeper-notify.service") [[ -e "$NOTIFY_ACTIVE" ]] ;;
  "--user show ram-keeper.service -p ExecMainStartTimestamp --value") echo "now" ;;
  "--user show ram-keeper.service -p NRestarts --value") echo "0" ;;
  "--user show ram-keeper.service -p ExecStart --value") echo "/usr/bin/python3 helper/ram_keeper.py --daemon" ;;
  "is-active --quiet systemd-oomd") exit 0 ;;
  *) exit 0 ;;
esac
MOCK

cat >"$TMP/bin/journalctl" <<'MOCK'
#!/usr/bin/env bash
exit 0
MOCK

cat >"$TMP/bin/systemd-tmpfiles" <<'MOCK'
#!/usr/bin/env bash
exit 0
MOCK
# Simulate cgroup-v2 precondition on CI containers; no systemd unit or real
# reclaim is started. Stub the helper only for resource reads/doctor.
cat >"$TMP/bin/stat" <<'MOCK'
#!/usr/bin/env bash
if [[ "$*" == "-fc %T $RAM_KEEPER_CGROUP_ROOT" ]]; then
  echo cgroup2fs
else
  exec /usr/bin/stat "$@"
fi
MOCK
cat >"$TMP/bin/python-fixture" <<'MOCK'
#!/usr/bin/env bash
case "${2:-}" in
  --once)
    printf '%s\n' "$2" >>"$HELPER_CALLS"
    if [[ "${OBSERVE_FIXTURE:-0}" == 1 ]]; then
      printf '%s\n' '{"free_percent":40,"mem_total":8192,"state":"ok","memory_reading_valid":true,"observe_only":true,"decision":{"mode":"observe","planned_bytes":0},"relief":{"acted":false,"freed":0}}'
      exit 0
    fi
    case "${FAIL_HELPER_SNAPSHOT:-}" in
      exit) exit 1 ;;
      invalid) echo 'not json' ;;
      unmeasured) echo '{"free_percent":0,"state":"unknown","memory_reading_valid":false}' ;;
      *) printf '%s\n' '{"free_percent":40,"mem_total":8192,"state":"ok","memory_reading_valid":true}' ;;
    esac ;;

  --doctor) printf '%s\n' "$2" >>"$HELPER_CALLS"; echo 'fixture doctor'; exit 0 ;;
  --observe-only|--relieve|--sweep-cache|--resume|--pause|--daemon|--plan) printf '%s\n' "$2" >>"$HELPER_CALLS"; exit 99 ;;
  *) exec /usr/bin/python3 "$@" ;;
esac
MOCK
export RAM_KEEPER_PYTHON="$TMP/bin/python-fixture"
export RAM_KEEPER_CGROUP_ROOT="$TMP/cgroup"
mkdir -p "$RAM_KEEPER_CGROUP_ROOT"
cat >"$TMP/bin/sleep" <<'MOCK'
#!/usr/bin/env bash
exit 0
MOCK
chmod +x "$TMP/bin/systemctl" "$TMP/bin/journalctl" "$TMP/bin/systemd-tmpfiles" "$TMP/bin/stat" "$TMP/bin/python-fixture" "$TMP/bin/sleep"

"$PLUGIN/install.sh" >"$TMP/install.log" 2>&1 || {
  cat "$TMP/install.log"
  echo "FAIL: installer exited nonzero"
  exit 1
}

if [[ ! -e "$SYSTEMCTL_ACTIVE" ]]; then
  echo "FAIL: installer left ram-keeper.service inactive"
  cat "$TMP/install.log"
  exit 1
fi
if [[ ! -e "$NOTIFY_ACTIVE" ]]; then
  echo "FAIL: installer left ram-keeper-notify.service inactive (D-16 try-restart bug)"
  cat "$TMP/install.log"
  exit 1
fi
if ! grep -q '^Environment=RAM_KEEPER_PYTHON=' "$HOME/.config/systemd/user/ram-keeper-notify.service"; then
  echo "FAIL: rendered notify unit is missing Environment=RAM_KEEPER_PYTHON="
  exit 1
fi
if [[ ! -f "$HOME/.config/user-tmpfiles.d/ram-keeper.conf" ]]; then
  echo "FAIL: user-tmpfiles.d/ram-keeper.conf was not created"
  exit 1
fi
echo "PASS: inactive RAM Keeper and notifier services were started"
# Updating an observation installation must not modify the saved mode or make
# an active-protection claim. Only the read-only snapshot is needed.
printf '%s\n' '{"observe_only":true}' >"$RAM_KEEPER_CONFIG"
cp "$RAM_KEEPER_CONFIG" "$TMP/observation-config.before"
if ! OBSERVE_FIXTURE=1 "$PLUGIN/install.sh" >"$TMP/observation-install.log" 2>&1; then
  cat "$TMP/observation-install.log"
  echo "FAIL: observation installer could not complete read-only health proof"
  exit 1
fi
if ! cmp -s "$TMP/observation-config.before" "$RAM_KEEPER_CONFIG" \
   || grep -qvE '^(--once|--doctor)$' "$HELPER_CALLS" \
   || grep -qiE 'protection (is running|unaffected|enabled)|automatic reclamation enabled' "$TMP/observation-install.log"; then
  echo "FAIL: installation changed observation mode or claimed active protection"
  exit 1
fi
echo "PASS: observation installation preserves config and invokes only read-only helper checks"

rm -f "$SYSTEMCTL_ACTIVE"
if FAIL_DAEMON_START=1 "$PLUGIN/install.sh" >"$TMP/failure.log" 2>&1; then
  cat "$TMP/failure.log"
  echo "FAIL: installer reported success after daemon remained inactive"
  exit 1
fi
if grep -q 'done. The bar widget' "$TMP/failure.log"; then
  echo "FAIL: installer claimed done despite inactive daemon"
  exit 1
fi
touch "$SYSTEMCTL_ACTIVE"
echo "PASS: installer exits nonzero rather than announcing success for an inactive daemon"
snapshot_failures=0
for mode in exit invalid unmeasured; do
  if FAIL_HELPER_SNAPSHOT="$mode" "$PLUGIN/install.sh" >"$TMP/snapshot-$mode.log" 2>&1; then
    cat "$TMP/snapshot-$mode.log"
    echo "FAIL: installer announces success for unreadable/unmeasured snapshot ($mode)"
    snapshot_failures=$((snapshot_failures + 1))
    continue
  fi
  if grep -q 'done. The bar widget' "$TMP/snapshot-$mode.log"; then
    echo "FAIL: false done message for snapshot mode $mode"
    exit 1
  fi
  echo "PASS: invalid snapshot ($mode) cannot complete install"
done



(( snapshot_failures == 0 )) || exit 1

# Verify `--check` honours RAM_KEEPER_STATE_DIR and Hermes profile skills.
mkdir -p "$TMP/custom-state/flags" "$TMP/hermes/profiles/dev/skills/ram-memory-diagnosis"
touch "$TMP/hermes/profiles/dev/skills/ram-memory-diagnosis/SKILL.md"
RAM_KEEPER_STATE_DIR="$TMP/custom-state" HERMES_HOME="$TMP/hermes" \
  "$PLUGIN/install.sh" --check >"$TMP/check.log" 2>&1 || true
if ! grep -q 'ram-keeper.service is running' "$TMP/check.log"; then
  cat "$TMP/check.log"
  echo "FAIL: install.sh --check did not report running service"
  exit 1
fi
if ! grep -q "state directory writable: $TMP/custom-state/flags" "$TMP/check.log"; then
  cat "$TMP/check.log"
  echo "FAIL: install.sh --check ignored RAM_KEEPER_STATE_DIR"
  exit 1
fi
if ! grep -q "Hermes diagnosis skill present" "$TMP/check.log"; then
  cat "$TMP/check.log"
  echo "FAIL: install.sh --check missed Hermes profile skill"
  exit 1
fi
echo "PASS: install.sh --check verified service state, RAM_KEEPER_STATE_DIR and Hermes skill"
exit 0
