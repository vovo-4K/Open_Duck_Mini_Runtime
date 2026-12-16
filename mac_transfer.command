#!/bin/bash
#
# Push runtime code to a duck: walk + head-puppet + Web UI + every runtime
# module, plus the ops kits (captive-portal, Xbox auto-reconnect). Each file's MD5
# is read on the duck first; a file that already matches is left alone. A missing
# or different file is copied, then its MD5 is checked again (one retry) so a
# transfer cut short by the duck's Wi-Fi is not kept. Existing files are backed up
# once on the duck as <file>.orig before being overwritten (re-running keeps that
# first backup); brand-new files are just created (revert = delete). List + revert
# hint are built from FILES.
#
# This is also the SECOND-DUCK deploy: it copies all code identically; the per-robot
# CALIBRATION + system setup that it can't ship is printed as an ordered checklist at
# the end (motor offsets, IMU trim, walk tuning, captive portal, reboot).
#
# NOTE: it ASKS for the duck's SSH login on launch (Enter = the default bdxv2@bdxv2.local,
# or type your own user@host), so it works on any duck without editing this file.
# This deliberately does NOT touch ~/duck_config.json (per-robot: offsets, IMU trim,
# feature flags) — use scripts/apply_stability_defaults.py to seed the walk tuning.
#
# On Ubuntu, run ./mac_transfer.command or source it from Bash.
# On Windows, use windows_transfer.ps1 instead (same deploy, PowerShell).

# When sourced, keep strict mode, traps and exit inside a separate Bash process.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  /bin/bash "${BASH_SOURCE[0]}" "$@"
  return $?
fi

set -euo pipefail

# Pause on both success and failure without blocking unattended runs.
HASH_LIST=""
cleanup() {
  local status=$?
  if [ -n "${HASH_LIST}" ]; then rm -f "${HASH_LIST}" || true; fi
  if [[ -t 0 ]]; then
    echo
    read -r -p "Press Enter to finish. " || true
  fi
  return "$status"
}
trap cleanup EXIT

# Resolve Ubuntu shortcuts to the script in the checkout, even from another cwd.
SCRIPT_PATH="${BASH_SOURCE[0]}"
if command -v realpath >/dev/null 2>&1; then
  SCRIPT_PATH="$(realpath "${SCRIPT_PATH}")"
fi
LOCAL_ROOT="$(CDPATH= cd -- "$(dirname "${SCRIPT_PATH}")" && pwd -P)"

# Default duck login. You can override it interactively below, so this script works
# on any duck / any SSH login without editing the file.
REMOTE_USER="bdxv2"
REMOTE_HOST="bdxv2.local"

# Ask which duck to deploy to (Enter = the default). Custom input is "user@host".
# On a non-interactive run (no terminal) the default is used automatically.
DEFAULT_LOGIN="${REMOTE_USER}@${REMOTE_HOST}"
echo "Deploy target SSH login."
echo "  • Press Return to use the default:  ${DEFAULT_LOGIN}"
echo "  • Or type your duck's login as user@host (e.g. pi@duck2.local)"
ANSWER=""
read -r -p "Login [${DEFAULT_LOGIN}]: " ANSWER || ANSWER=""
if [ -n "${ANSWER}" ]; then
  if [[ "${ANSWER}" == *"@"* ]]; then
    REMOTE_USER="${ANSWER%@*}"
    REMOTE_HOST="${ANSWER#*@}"
  else
    # only a hostname given -> keep the default user
    REMOTE_HOST="${ANSWER}"
  fi
fi
REMOTE_ROOT="/home/${REMOTE_USER}/Open_Duck_Mini_Runtime"
echo "→ deploying to ${REMOTE_USER}@${REMOTE_HOST}  (${REMOTE_ROOT})"
echo

# Checksum of a local file (macOS has md5, Linux has md5sum).
local_md5() {
  if command -v md5 >/dev/null 2>&1; then md5 -q "$1"; else md5sum "$1" | cut -d' ' -f1; fi
}

# Reuse ONE ssh connection for every step -> a single password prompt.
CTRL="/tmp/transfer-${REMOTE_USER}-${REMOTE_HOST}.sock"
SSH_OPTS=(-o "ControlMaster=auto" -o "ControlPath=${CTRL}" -o "ControlPersist=120" -o "ConnectTimeout=10")
ssh_cmd() { ssh "${SSH_OPTS[@]}" "${REMOTE_USER}@${REMOTE_HOST}" "$@"; }

# "local path (relative to repo)  |  remote directory (relative to REMOTE_ROOT)"
FILES=(
  # --- scripts (entrypoints) ---
  "scripts/head_puppet.py|scripts"
  "scripts/mode_announce.py|scripts"
  "scripts/v2_rl_walk_mujoco.py|scripts"
  "scripts/probe_battery.py|scripts"
  "scripts/find_soft_offsets.py|scripts"
  "scripts/calibrate_imu.py|scripts"
  "scripts/imu_health_check.py|scripts"
  "scripts/apply_stability_defaults.py|scripts"
  "scripts/gamepad_probe.py|scripts"
  "scripts/first_time_setup.py|scripts"
  "scripts/analyze_falls.py|scripts"
  "scripts/voltage_sag_test.py|scripts"
  # Replace older copies that still import removed servo helpers from duck_config.
  "scripts/configure_all_motors.py|scripts"
  "scripts/configure_motor.py|scripts"
  "scripts/check_voltage.py|scripts"
  "scripts/record_data.py|scripts"
  "scripts/new_record_data.py|scripts"
  # pip install -e . reads these; without them the duck keeps the old dependency list
  "setup.cfg|."
  "pyproject.toml|."
  # --- runtime library (mini_bdx_runtime package) ---
  "mini_bdx_runtime/mini_bdx_runtime/xbox_controller.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/buttons.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/face_tracker.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/scanner_sound.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/control_bus.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/web_control.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/telemetry.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/battery.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/fall_detector.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/walk_record.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/duck_config.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/rustypot_position_hwi.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/raw_imu.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/imu_device.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/imu_trim.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/stability_governor.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/walk_defaults.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/offset_tuner.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/antennas.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/antenna_anim.py|mini_bdx_runtime/mini_bdx_runtime"
  # --- stability suite: policy slots, soft landing, get-up, black box ---
  "mini_bdx_runtime/mini_bdx_runtime/policy_slots.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/fall_reflex.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/getup.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/flight_recorder.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/command_shaper.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/loop_health.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/imu_sanity.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/rest_pose.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/head_life.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/duck_voice.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/sounds.py|mini_bdx_runtime/mini_bdx_runtime"
  "mini_bdx_runtime/mini_bdx_runtime/gamepad_pairing.py|mini_bdx_runtime/mini_bdx_runtime"
  # --- selectable policies (ONNX + description; see policies/README.md) ---
  "policies/README.md|policies"
  "policies/LICENSE-dk5426.txt|policies"
  "policies/dk5426-walk.json|policies"
  "policies/dk5426_walker_258M.onnx|policies"
  "policies/dk5426-getup-real2.json|policies"
  "policies/dk5426_getup_real2_80M.onnx|policies"
  "policies/dk5426-getup-real.json|policies"
  "policies/dk5426_getup_real_41M.onnx|policies"
  # --- Web UI page (served by web_control.py) ---
  "mini_bdx_runtime/mini_bdx_runtime/webui/index.html|mini_bdx_runtime/mini_bdx_runtime/webui"
  "mini_bdx_runtime/mini_bdx_runtime/webui/offsets.html|mini_bdx_runtime/mini_bdx_runtime/webui"
  "mini_bdx_runtime/mini_bdx_runtime/webui/mock_server.py|mini_bdx_runtime/mini_bdx_runtime/webui"
  "mini_bdx_runtime/mini_bdx_runtime/webui/preview.html|mini_bdx_runtime/mini_bdx_runtime/webui"
  # --- scanner sounds ---
  "mini_bdx_runtime/assets/scanner/lamp.wav|mini_bdx_runtime/assets/scanner"
  "mini_bdx_runtime/assets/scanner/lamp2.wav|mini_bdx_runtime/assets/scanner"
  "mini_bdx_runtime/assets/scanner/lamp3.wav|mini_bdx_runtime/assets/scanner"
  # --- spoken announcements for the operator (recording started / stopped) ---
  "mini_bdx_runtime/assets/announce/takerecording_started.wav|mini_bdx_runtime/assets/announce"
  "mini_bdx_runtime/assets/announce/takerecording_stopped.wav|mini_bdx_runtime/assets/announce"
  # --- mode announcements (played right after the foot press) ---
  "mini_bdx_runtime/assets/modes/walk_mode.wav|mini_bdx_runtime/assets/modes"
  "mini_bdx_runtime/assets/modes/headpuppet_mode.wav|mini_bdx_runtime/assets/modes"
  # --- Xbox Bluetooth auto-reconnect kit (run on the Pi; see ops/bluetooth/README.md) ---
  "ops/bluetooth/README.md|ops/bluetooth"
  "ops/bluetooth/setup-bluetooth-reconnect.sh|ops/bluetooth"
  "ops/bluetooth/duck-pad-reconnect.sh|ops/bluetooth"
  "ops/bluetooth/duck-pad-reconnect.service|ops/bluetooth"
  "ops/bluetooth/install-xpadneo.md|ops/bluetooth"
  # --- Captive portal (phone joins the duck Wi-Fi -> control UI; run setup on the Pi) ---
  "ops/captive-portal/README.md|ops/captive-portal"
  "ops/captive-portal/setup-captive-portal.sh|ops/captive-portal"
  "ops/captive-portal/duck-captive.nft|ops/captive-portal"
  "ops/captive-portal/90-duck-captive|ops/captive-portal"
  "ops/captive-portal/dnsmasq-captive.conf|ops/captive-portal"
  # --- Antenna jitter fix (pigpio hardware PWM; run setup on the Pi) ---
  "ops/pigpio/README.md|ops/pigpio"
  "ops/pigpio/setup-pigpio.sh|ops/pigpio"
  "ops/pigpio/pigpiod-override.conf|ops/pigpio"
)
# --- the voice library: every take in assets/voice plus voice.json, the list the
#     runtime reads (made by tools/render_voice_library.py) ---
for f in "${LOCAL_ROOT}"/mini_bdx_runtime/assets/voice/*; do
  [ -f "$f" ] && FILES+=("mini_bdx_runtime/assets/voice/$(basename "$f")|mini_bdx_runtime/assets/voice")
done

echo "================================================="
echo " Overnight dev suite  ->  ${REMOTE_USER}@${REMOTE_HOST}"
echo " (head-puppet + walk + web UI + new modules)"
echo "================================================="
echo

# 1) make sure every local file is present before we touch the robot
for entry in "${FILES[@]}"; do
  rel="${entry%%|*}"
  if [ ! -f "${LOCAL_ROOT}/${rel}" ]; then
    echo "ERROR: local file missing: ${LOCAL_ROOT}/${rel}"
    exit 1
  fi
done

# 2) open + verify the connection (this is where you type the password, once)
echo "Connecting to ${REMOTE_HOST} ..."
if HN="$(ssh_cmd hostname 2>/dev/null)"; then
  echo "  connected to: ${HN}"
else
  echo "ERROR: cannot SSH to ${REMOTE_USER}@${REMOTE_HOST}"
  echo "       (is the duck on and reachable? try: ping ${REMOTE_HOST})"
  exit 1
fi
echo

# 3) hash first, copy only a miss, then hash the copy again.
#    One SSH lists every remote MD5 (or MISSING). Unchanged files are not touched.
#    The duck's Wi-Fi drops now and then, so each copy is hashed again and retried
#    once before the script stops.
echo "Hashing local files ..."
REL_PATHS=()
REMOTE_PATHS=()
REVERT_PATHS=()
LOCAL_MD5S=()
for entry in "${FILES[@]}"; do
  rel="${entry%%|*}"
  remdir="${entry##*|}"
  base="$(basename "${rel}")"
  REL_PATHS+=("${rel}")
  REMOTE_PATHS+=("${REMOTE_ROOT}/${remdir}/${base}")
  REVERT_PATHS+=("${remdir}/${base}")
  LOCAL_MD5S+=("$(local_md5 "${LOCAL_ROOT}/${rel}")")
done

echo "Checking hashes on the duck ..."
HASH_LIST="$(mktemp "${TMPDIR:-/tmp}/duckhash.XXXXXX")"
if ! printf '%s\n' "${REMOTE_PATHS[@]}" | ssh_cmd 'while IFS= read -r p; do
  [ -z "$p" ] && continue
  if [ -f "$p" ]; then md5sum "$p"; else printf "MISSING %s\n" "$p"; fi
done' > "${HASH_LIST}"; then
  echo "ERROR: could not read hashes on the duck."
  echo "       The link may have dropped. Move closer to the duck and run this again."
  exit 1
fi

remote_n="$(grep -c -v '^$' "${HASH_LIST}" || true)"
if [ "${remote_n}" -ne "${#REMOTE_PATHS[@]}" ]; then
  echo "ERROR: expected ${#REMOTE_PATHS[@]} hash lines from the duck, got ${remote_n}."
  echo "       The link may have dropped. Move closer to the duck and run this again."
  exit 1
fi

SEND_INDEX=()
KIND=()
SAME_COUNT=0
idx=0
while IFS= read -r line || [ -n "${line}" ]; do
  [ -z "${line}" ] && continue
  want="${LOCAL_MD5S[$idx]}"
  if [ "${line#MISSING }" != "${line}" ]; then
    SEND_INDEX+=("${idx}")
    KIND[$idx]="new"
  else
    got="${line%% *}"
    if [ "${got}" = "${want}" ]; then
      SAME_COUNT=$((SAME_COUNT + 1))
    else
      SEND_INDEX+=("${idx}")
      KIND[$idx]="mod"
    fi
  fi
  idx=$((idx + 1))
done < "${HASH_LIST}"

NEW_FILES=()
MODIFIED_FILES=()
send_n="${#SEND_INDEX[@]}"
echo "  ${SAME_COUNT} already match, ${send_n} to copy."
echo

if [ "${send_n}" -gt 0 ]; then
  # Back up (once) or create the directory before any byte is overwritten.
  if ! {
    for idx in "${SEND_INDEX[@]}"; do
      printf '%s\n' "${REMOTE_PATHS[$idx]}"
    done
  } | ssh_cmd 'while IFS= read -r p; do
    [ -z "$p" ] && continue
    if [ -f "$p" ]; then
      if [ ! -f "$p.orig" ]; then cp "$p" "$p.orig"; fi
    else
      mkdir -p "$(dirname "$p")"
    fi
  done'; then
    echo "ERROR: could not prepare the files on the duck. Move closer and run this again."
    exit 1
  fi

  for idx in "${SEND_INDEX[@]}"; do
    rel="${REL_PATHS[$idx]}"
    remote="${REMOTE_PATHS[$idx]}"
    base="$(basename "${rel}")"
    want="${LOCAL_MD5S[$idx]}"
    echo "• ${base}"
    echo "    -> ${remote}"
    if [ "${KIND[$idx]}" = "new" ]; then
      echo "    new file on the duck (no backup; revert = delete)"
    else
      echo "    backed up robot original -> ${base}.orig (or kept existing)"
    fi

    ok=0
    for attempt in 1 2; do
      scp -q "${SSH_OPTS[@]}" "${LOCAL_ROOT}/${rel}" "${REMOTE_USER}@${REMOTE_HOST}:${remote}" || true
      got="$(ssh_cmd "md5sum '${remote}' 2>/dev/null | cut -d' ' -f1" || true)"
      if [ "${got}" = "${want}" ]; then ok=1; break; fi
      echo "    checksum differs after copy (attempt ${attempt}); copying again ..."
    done
    if [ "${ok}" -ne 1 ]; then
      echo "ERROR: ${base} did not arrive intact on the duck (checksum mismatch)."
      echo "       Nothing after it was copied. Move closer to the duck and run this again."
      exit 1
    fi
    if [ "${KIND[$idx]}" = "new" ]; then
      NEW_FILES+=("${REVERT_PATHS[$idx]}")
    else
      MODIFIED_FILES+=("${REVERT_PATHS[$idx]}")
    fi
    echo "    transferred, checksum matches ✓"
    echo
  done
fi

# 3b) every Python file must at least parse on the duck (never start a broken walk).
#     One SSH for the whole list: a round trip per file is most of the deploy time.
echo "Checking that the Python files parse on the duck ..."
if ! {
  for i in "${!REL_PATHS[@]}"; do
    case "${REL_PATHS[$i]}" in
      *.py) printf '%s\n' "${REMOTE_PATHS[$i]}" ;;
    esac
  done
} | ssh_cmd 'bad=0
while IFS= read -r p; do
  [ -z "$p" ] && continue
  if ! python3 -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$p"; then
    echo "  ✗ does not parse: $p"
    bad=1
  fi
done
exit "$bad"'; then
  echo "ERROR: at least one file is broken on the duck. Do NOT start the walk; run this again."
  exit 1
fi
echo "  all Python files parse ✓"
# Flush to the SD card: a duck switched off right after a deploy must not lose files.
if [ "${send_n}" -gt 0 ]; then
  ssh_cmd "sync" || true
fi
echo

# 4) close the shared connection
ssh "${SSH_OPTS[@]}" -O exit "${REMOTE_USER}@${REMOTE_HOST}" 2>/dev/null || true

echo "================================================="
echo " Done. ${#MODIFIED_FILES[@]} updated, ${#NEW_FILES[@]} new, ${SAME_COUNT} unchanged."
echo
cat <<'EOF'
 New / second-duck bring-up — per-robot (the code above is now identical to the ref;
 each robot still needs its OWN calibration, which is NOT auto-shipped).

 >>> EASIEST: one guided command does everything below, every step skippable:
       cd ~/Open_Duck_Mini_Runtime && python scripts/first_time_setup.py

 Or do it by hand, in THIS order:

   1. First time only: install the package in the venv:
        cd ~/Open_Duck_Mini_Runtime && pip install -e .
        (Pi 5 also: pip uninstall -y RPi.GPIO && pip install lgpio)
   2. Motors (skip if IDs already set): python scripts/configure_all_motors.py
        (a brand-new servo first: python scripts/configure_motor.py --id <n>)
   3. Zero offsets:  python scripts/find_soft_offsets.py    (writes joints_offsets)
                     Fine-tune later from your phone: http://<duck>:8080/offsets
   4. IMU:           python scripts/calibrate_imu.py
                     python scripts/imu_health_check.py      (writes imu_trim; set
                     "imu_upside_down": true if the BNO055 is mounted inverted)
   5. Walk tuning (known-good starting points -- RE-TUNE per robot):
                     python scripts/apply_stability_defaults.py
   6. Features: edit ~/duck_config.json "expression_features"
                (camera/speaker/antennas/projector). Web UI on by default
                ("web_ui": false to disable, "web_port": 8080). Battery under
                "battery". Face tracking + live camera view need cv2 in the venv.
                Tune walk / camera / antennas live from the phone (TUNE button).
   7. Antenna jitter fix (pigpio hardware PWM; I2S-safe -t 0):
                     sudo bash ops/pigpio/setup-pigpio.sh
   8. Phone captive portal (join Wi-Fi -> control UI, stays connected):
                     sudo bash ops/captive-portal/setup-captive-portal.sh
                     sudo reboot         # activates the DNS half
   9. Xbox auto-reconnect (optional):
                     bash ops/bluetooth/setup-bluetooth-reconnect.sh
  10. Stability suite (new): pick the walk policy, soft landing and get-up from the
                phone (TUNE -> Policy / Safety / Health). Everything starts in its
                safe setting; follow docs/STABILITY_SUITE.md for the first test.
                Supply check under load: python scripts/turn_on.py
                                         python scripts/voltage_sag_test.py

 NOTE: for a DIFFERENT hostname/user, edit REMOTE_* at the top. If the second duck
 is an identical clone (user bdxv2, host bdxv2.local), just connect your Mac to
 ITS Wi-Fi and re-run this script -- it targets whichever duck you're joined to.
EOF
echo
echo " To REVERT on the duck:"
if [ "${#MODIFIED_FILES[@]}" -gt 0 ]; then
  echo "   restore overwritten files from their .orig backups:"
  for f in "${MODIFIED_FILES[@]}"; do
    echo "     mv '${REMOTE_ROOT}/${f}.orig' '${REMOTE_ROOT}/${f}'"
  done
fi
if [ "${#NEW_FILES[@]}" -gt 0 ]; then
  echo "   delete the new files:"
  for f in "${NEW_FILES[@]}"; do
    echo "     rm -f '${REMOTE_ROOT}/${f}'"
  done
fi
echo "================================================="
