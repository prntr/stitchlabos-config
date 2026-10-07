# StitchLabOS Config

Runtime configuration files for [StitchLabOS](https://github.com/prntr/StitchlabOS) — a Raspberry Pi OS image that turns a Klipper-based machine into a computerized embroidery system.

This repo is deployed to `~/stitchlabos-config` on the Pi and updated OTA via Moonraker's update manager.

## Contents

```
moonraker/components/
  wifi_manager.py        Moonraker component — WiFi API endpoints via NetworkManager
  stitchlab_intake.py    Moonraker component — G-code intake, wraps the image's stitchlab_intake core

printer_data/config/
  embroidery_macros.cfg  Klipper macros: needle commands, needle-first homing, job start/end, stitch-safe PAUSE/RESUME

printer_data/scripts/
  wifi_status.sh         JSON output: current connection, signal, AP mode
  wifi_scan.sh           JSON output: visible networks with signal strength
  wifi_profiles.sh       JSON output: saved WiFi/AP profiles
```

### WiFi Manager

`wifi_manager.py` is a custom Moonraker component that exposes REST/WebSocket endpoints for WiFi management. It calls the shell scripts via Moonraker's `shell_command` facility, which in turn wrap `nmcli`. The Mainsail UI (StitchLab fork) uses these endpoints to provide a WiFi settings panel.

### Embroidery Macros

`embroidery_macros.cfg` provides Klipper G-code macros for needle control. The Z axis drives the needle via a handwheel — 1 full rotation (5mm) = 1 complete stitch cycle. Z homes on its endstop to Z 0 = needle up; the needle state is read from the physical Z (`printer.toolhead.position.z`): UP less than 0.5 mm from a multiple of 5, DOWN within 0.5 mm of 2.5 past it, else BETWEEN, and unknown before Z is homed. The Mainsail panel uses the same windows.

Key macros:
- `NEEDLE_TOGGLE` — move needle between UP and DOWN, forward only (also while a job is paused, for rethreading)
- `STITCH` — one full rotation without changing the logical Z position (also while paused)
- `LOCK_STITCH` — multiple rotations in place (default 3) to secure thread (also while paused)
- `NEEDLE_ADJUST` — fine-tune by `AMOUNT` mm, keeps the logical Z
- `ZERO_NEEDLE_POSITION` — needle up, then logical Z 0
- `EMBROIDERY_HOME` — `G28`, then move to the hoop centre
- `EMBROIDERY_STATUS` — print needle state, physical and logical Z, homed axes

Safety rules (StitchLabOS beta6):
- `[homing_override]`: every `G28` brings the needle up first (Z endstop, or forward to the next up position when Z is homed), then homes the requested X/Y.
- While a job prints, the needle macros, `G28` and `EMBROIDERY_HOME` are refused. While it is paused, only `NEEDLE_TOGGLE`, `STITCH` and `LOCK_STITCH` run.
- Job start (`SDCARD_PRINT_FILE`, which Mainsail uses): needs X, Y, Z homed; needle up, `G90`, logical Z 0, and a defined feed rate (`_EMBROIDERY_VARS` `job_feedrate`, default `max_z_velocity` × 60).
- `M30` and `M2` end a job cleanly (needle up, `M400`); `M0`, `M00`, `M600` and `COLOR_CHANGE` pause in place for a colour change.
- `PAUSE` and `RESUME` replace mainsail.cfg's: no Z lift, no XY park; `RESUME` turns the needle forward to up, goes back to the pause XY, restores the pause's logical Z, and never turns the handwheel backward.

`printer.cfg` must include `mainsail.cfg` **before** `embroidery_macros.cfg`; the macros report a wrong order on the console at startup.

### Tests

- `make test` (`tests/`): unit tests for the Moonraker components, no Moonraker needed. The meta repo's `make test-wifi` runs the same.
- `make test-sim` (`sim/run.sh`): the embroidery macros in a private virtual Klipper printer (Docker image `mainsail-crew/virtual-klipper-printer`, about 10 minutes). It starts its own container on port 7135 with `sim/printer.cfg`, the upstream `mainsail.cfg` (`sim/fixtures/`, mainsail-config `ff3869a`) and this repo's macros, drives it through Moonraker's JSON-RPC API, records toolhead moves where order and direction matter (`sim/trapq_probe.py`), and removes the container. Its endstops trigger at once, so the real Z endstop stays a hardware check. simulavr can shut down with "Timer too close" when the host is busy; that test is rerun (at most twice) after the MCU restarts, and pytest reports the reruns. Pass pytest arguments through, e.g. `sim/run.sh -k pause`.

## Deployment

On a StitchLabOS image, files are symlinked to their expected locations:

```
~/stitchlabos-config/moonraker/components/wifi_manager.py
  -> ~/moonraker/moonraker/components/wifi_manager.py

~/stitchlabos-config/printer_data/config/embroidery_macros.cfg
  -> ~/printer_data/config/embroidery_macros.cfg

~/stitchlabos-config/printer_data/scripts/wifi_*.sh
  -> ~/printer_data/scripts/wifi_*.sh
```

The symlink into `~/moonraker/` is excluded from Moonraker's git tracking via `.git/info/exclude`.

## OTA Updates

Moonraker is configured to pull updates from this repo:

```ini
[update_manager stitchlabos]
type: git_repo
path: ~/stitchlabos-config
origin: https://github.com/prntr/stitchlabos-config.git
primary_branch: main
managed_services: moonraker
```

Updates appear in the Mainsail update panel. After update, Moonraker restarts to pick up any changes to the components. Klipper does not restart: changed macros take effect after `RESTART` (or add `klipper` to `managed_services`).

## License

GPLv3 — see individual file headers.
