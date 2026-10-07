#!/usr/bin/env bash
# Test embroidery_macros.cfg in a private virtual Klipper printer (Docker).
#
# Starts its own container from mainsail-crew/virtual-klipper-printer (not the
# shared `make sim` one), with sim/printer.cfg, the upstream mainsail.cfg
# fixture and this repo's embroidery_macros.cfg, runs sim/test_macros_sim.py
# against its Moonraker API, and removes the container again.
#
# Needs: Docker running, uv. Usage: sim/run.sh [pytest args, e.g. -k pause]
# Environment: STITCHLAB_SIM_PORT (default 7135), STITCHLAB_SIM_NAME,
#   STITCHLAB_SIM_IMAGE, STITCHLAB_SIM_WORK (kept work dir, its printer_data/ is recreated),
#   STITCHLAB_SIM_KEEP=1 (leave the container running afterwards),
#   STITCHLAB_SIM_RATE (simulavr pacing, fraction of real time, default 0.1)
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(dirname "$here")"
name="${STITCHLAB_SIM_NAME:-stitchlab-macro-sim}"
port="${STITCHLAB_SIM_PORT:-7135}"
image="${STITCHLAB_SIM_IMAGE:-ghcr.io/mainsail-crew/virtual-klipper-printer:latest}"
# simulavr pacing as a fraction of real time, 0 = unpaced (see sim/supervisord.conf)
rate="${STITCHLAB_SIM_RATE:-0.1}"
avrsim_args=""
if [ "$rate" != "0" ]; then avrsim_args="-r $rate"; fi
if [ -n "${STITCHLAB_SIM_WORK:-}" ]; then
  work="$STITCHLAB_SIM_WORK"
  rm -rf "$work/printer_data"
  mkdir -p "$work"
else
  work="$(mktemp -d "${TMPDIR:-/tmp}/stitchlab-sim.XXXXXX")"
fi
data="$work/printer_data"

cleanup() {
  if [ -n "${STITCHLAB_SIM_KEEP:-}" ]; then
    echo "kept container $name (port $port) and $work" >&2
    return
  fi
  docker rm -f "$name" >/dev/null 2>&1 || true
  if [ -z "${STITCHLAB_SIM_WORK:-}" ]; then rm -rf "$work"; fi
}
trap cleanup EXIT

# config/addons: the image's start script links timelapse.cfg there
mkdir -p "$data/config/addons" "$data/gcodes" "$data/logs" "$data/database" "$data/sim"
cp "$here/printer.cfg" "$here/moonraker.conf" "$here/fixtures/mainsail.cfg" "$data/config/"
cp "$repo/printer_data/config/embroidery_macros.cfg" "$data/config/"
cp "$here"/jobs/*.gcode "$data/gcodes/"
cp "$here/trapq_probe.py" "$data/sim/"
sed "s/@AVRSIM_ARGS@/$avrsim_args/" "$here/supervisord.conf" > "$work/supervisord.conf"

docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" -p "127.0.0.1:$port:7125" \
  -v "$data:/home/printer/printer_data" \
  -v "$work/supervisord.conf:/etc/supervisor/supervisord.conf:ro" \
  --tmpfs /tmp --tmpfs /home/printer/printer_data/comms \
  "$image" >/dev/null

STITCHLAB_SIM_URL="http://127.0.0.1:$port" \
STITCHLAB_SIM_NAME="$name" \
STITCHLAB_SIM_DATA="$data" \
PYTHONDONTWRITEBYTECODE=1 \
  uv run --no-project --python 3.13 --with pytest --with pytest-rerunfailures \
  pytest -q -p no:cacheprovider --reruns 2 --only-rerun SimulatorShutdown "$here" "$@"
