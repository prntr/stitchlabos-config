"""Embroidery macro behaviour in a virtual Klipper printer.

Run through sim/run.sh, which starts a private simulator and sets
STITCHLAB_SIM_URL. The tests use Moonraker's JSON-RPC API as Mainsail does,
and record the toolhead's moves through sim/trapq_probe.py where the order or
direction of motion matters.

What the simulator cannot show: its endstops read "triggered" at once, so
homing never moves an axis, and the real gpio25 behaviour (does it fire at
needle up, once per turn?) stays a hardware check. Its Moonraker records no
job history, so a job's end is checked on print_stats.state, which
Moonraker's history maps one to one ("complete" -> "completed").
"""

import itertools
import json
import os
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import pytest

URL = os.environ.get("STITCHLAB_SIM_URL")
NAME = os.environ.get("STITCHLAB_SIM_NAME", "stitchlab-macro-sim")
DATA = os.environ.get("STITCHLAB_SIM_DATA")
PROBE = "/home/printer/printer_data/sim/trapq_probe.py"
KLIPPER_PYTHON = "/home/printer/python-env/bin/python"

pytestmark = pytest.mark.skipif(not URL, reason="needs the simulator: run sim/run.sh")

PERIOD = 5.0
TOL = 1e-3
NEEDLE_COMMANDS = ["NEEDLE_TOGGLE", "STITCH", "LOCK_STITCH COUNT=2",
                   "NEEDLE_ADJUST AMOUNT=0.5", "ZERO_NEEDLE_POSITION"]


class KlipperError(Exception):
    pass


class SimulatorShutdown(Exception):
    """The simulated MCU shut down ("Timer too close").

    A simulator fault, not a macro result: simulavr's speed varies with the
    host's load and Klipper's clock prediction can lag it. run.sh reruns a
    test that ends with this, after the `alive` fixture restarted the MCU.
    """


_ids = itertools.count(1)


def rpc(method, timeout=300, **params):
    """Call Moonraker's JSON-RPC API, the one Mainsail uses (here over HTTP).

    The REST routes cannot carry Klipper's macro errors: those end in a
    newline, which this Moonraker puts into the HTTP status line.
    """
    body = {"jsonrpc": "2.0", "method": method, "params": params, "id": next(_ids)}
    req = urllib.request.Request(URL + "/server/jsonrpc", data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        reply = json.load(resp)
    if "error" in reply:
        message = reply["error"].get("message", str(reply["error"]))
        if "shutdown" in message.lower():
            raise SimulatorShutdown(message)
        raise KlipperError(message)
    return reply["result"]


def check_alive():
    """Raise SimulatorShutdown unless klippy is ready."""
    info = rpc("printer.info", timeout=10)
    if info["state"] != "ready":
        raise SimulatorShutdown(info.get("state_message", info["state"]))


def recover():
    """Restart the simulated MCU and klippy; FIRMWARE_RESTART cannot reset simulavr."""
    subprocess.run(["docker", "exec", NAME, "supervisorctl", "-c",
                    "/etc/supervisor/supervisord.conf", "restart", "simulavr", "klipper"],
                   check=True, capture_output=True, timeout=120)
    time.sleep(2)
    wait_ready()


def gcode(script):
    return rpc("printer.gcode.script", script=script)


def refused(script):
    """Run a script that Klipper must refuse; return the error message."""
    with pytest.raises(KlipperError) as info:
        gcode(script)
    return str(info.value)


def query(*objects):
    return rpc("printer.objects.query",
               objects={name: None for name in objects})["status"]


@dataclass
class Position:
    physical: list
    logical: list
    homed: str


def position():
    st = query("toolhead", "gcode_move")
    return Position(st["toolhead"]["position"][:3],
                    st["gcode_move"]["gcode_position"][:3],
                    st["toolhead"]["homed_axes"])


def job_state():
    return query("print_stats")["print_stats"]["state"]


def wait_state(states, timeout=240):
    end = time.time() + timeout
    state = None
    while time.time() < end:
        state = job_state()
        if state == "error":
            check_alive()  # a job error from an MCU shutdown is the simulator's
        if state in states:
            return state
        time.sleep(0.3)
    raise AssertionError(f"job state stayed {state!r}, expected one of {states}")


def wait_ready(timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if rpc("printer.info", timeout=5)["state"] == "ready":
                return
        except (OSError, KlipperError):
            pass
        time.sleep(1)
    raise AssertionError("Klipper did not become ready")


def restart():
    """Restart klippy (re-reads printer.cfg) and wait until it is ready."""
    try:
        gcode("RESTART")
    except KlipperError:
        pass  # the request may end with the disconnect
    time.sleep(2)
    wait_ready()


_marks = itertools.count()


def mark():
    """Put a marker into the console; console_since(marker) returns what follows."""
    text = f"test-mark-{next(_marks)}-{time.time():.3f}"
    gcode(f'RESPOND MSG="{text}"')
    return text


def console_since(marker):
    store = rpc("server.gcode_store", count=1000)["gcode_store"]
    messages = [entry["message"] for entry in store]
    start = max(i for i, message in enumerate(messages) if marker in message)
    return messages[start + 1:]


def start_job(filename):
    rpc("printer.print.start", filename=filename)


@dataclass
class Move:
    """One toolhead move: back-to-back trapq segments in the same direction."""
    time: float
    end_time: float
    start: list
    direction: list
    distance: float

    def delta(self, axis):
        return self.distance * self.direction[axis]

    @property
    def moves_z(self):
        return abs(self.direction[2]) > 1e-9

    @property
    def moves_xy(self):
        return abs(self.direction[0]) > 1e-9 or abs(self.direction[1]) > 1e-9


def merge_segments(segments):
    """Join Klipper's accel/cruise/decel trapq segments into moves."""
    moves = []
    for time_, duration, start_v, accel, start, direction in sorted(segments):
        if duration <= 0:
            continue  # position marker, not a move
        distance = start_v * duration + 0.5 * accel * duration ** 2
        last = moves[-1] if moves else None
        if last and abs(time_ - last.end_time) < 1e-6 and all(
                abs(a - b) < 1e-9 for a, b in zip(direction, last.direction)):
            last.end_time = time_ + duration
            last.distance += distance
        else:
            moves.append(Move(time_, time_ + duration, list(start), list(direction), distance))
    return [m for m in moves if m.distance > 1e-6]


def record(script, job=False):
    """Run a script through the probe in the container; return (error, moves)."""
    cmd = ["docker", "exec", NAME, KLIPPER_PYTHON, PROBE, script]
    if job:
        cmd.append("--job")
    out = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=900)
    result = json.loads(out.stdout.strip().splitlines()[-1])
    if result["error"] and "shutdown" in result["error"].lower():
        raise SimulatorShutdown(result["error"])
    check_alive()
    return result["error"], merge_segments(result["moves"])


def needle_offset(z):
    """Distance of physical Z from the nearest needle-up position."""
    rem = z % PERIOD
    return min(rem, PERIOD - rem)


@pytest.fixture(scope="session", autouse=True)
def simulator():
    wait_ready()


@pytest.fixture(autouse=True)
def alive():
    """Each test starts with a running MCU; restart it after a simulator shutdown."""
    try:
        check_alive()
    except (SimulatorShutdown, KlipperError, OSError):
        recover()


@pytest.fixture
def idle():
    """Idle machine, all axes homed, no job left over."""
    state = job_state()
    if state in ("printing", "paused"):
        rpc("printer.print.cancel")
        wait_state(["cancelled", "standby", "complete", "error"])
    gcode("G28")


def test_macros_load_and_m30_rename_works():
    commands = rpc("printer.gcode.help")
    assert "M30.1" in commands, "virtual_sdcard's M30 was renamed"
    assert commands["M30"].startswith("End of job")
    for name in ["M0", "M00", "M600", "M2", "COLOR_CHANGE", "SDCARD_PRINT_FILE_BASE"]:
        assert name in commands
    assert commands["PAUSE"].startswith("Stitch-safe")
    assert commands["RESUME"].startswith("Stitch-safe")
    store = rpc("server.gcode_store", count=1000)["gcode_store"]
    assert not any("not stitch-safe" in e["message"] for e in store)


def test_needle_commands_refused_before_homing_without_a_state_report():
    gcode("M84")
    marker = mark()
    for command in NEEDLE_COMMANDS:
        message = refused(command)
        assert "not homed" in message, (command, message)
    console = console_since(marker)
    assert not any("Needle UP" in line or "Needle DOWN" in line for line in console)
    assert "z" not in position().homed


def test_job_start_refused_before_homing():
    gcode("M84")
    with pytest.raises(KlipperError) as info:
        start_job("inkstitch_style.gcode")
    assert "not homed" in str(info.value)
    assert job_state() != "printing"


def test_g28_x_from_unhomed_homes_z_first():
    gcode("M84")
    error, moves = record("G28 X")
    assert error is None
    assert position().homed == "xz"
    z_idx = [i for i, m in enumerate(moves) if m.moves_z]
    xy_idx = [i for i, m in enumerate(moves) if m.moves_xy]
    assert z_idx and xy_idx, moves
    assert max(z_idx) < min(xy_idx), "Z (needle) must be homed before X moves"
    assert all(moves[i].direction[1] == 0 for i in xy_idx), "Y was not requested"


def test_g28_x_with_needle_down_turns_forward_before_x(idle):
    gcode("NEEDLE_TOGGLE")
    before = position()
    assert abs(before.physical[2] - 2.5) < TOL
    error, moves = record("G28 X")
    assert error is None
    z_moves = [m for m in moves if m.moves_z]
    xy_moves = [m for m in moves if m.moves_xy]
    assert len(z_moves) == 1 and z_moves[0].delta(2) == pytest.approx(2.5, abs=TOL)
    assert z_moves[0].time < min(m.time for m in xy_moves)
    after = position()
    assert after.physical[2] == pytest.approx(5.0, abs=TOL)
    assert after.logical[2] == pytest.approx(before.logical[2], abs=TOL)
    assert after.homed == "xyz"


def test_g28_all_with_needle_down_turns_forward_then_homes_z_then_xy(idle):
    gcode("NEEDLE_TOGGLE")
    error, moves = record("G28")
    assert error is None
    z_moves = [m for m in moves if m.moves_z]
    xy_moves = [m for m in moves if m.moves_xy]
    assert z_moves[0].delta(2) == pytest.approx(2.5, abs=TOL), "needle up first, forward"
    assert z_moves[-1].direction[2] < 0, "then Z homing towards the endstop"
    assert max(m.time for m in z_moves) < min(m.time for m in xy_moves)
    assert needle_offset(position().physical[2]) < TOL


def test_needle_toggle_reads_physical_z_and_keeps_logical_z(idle):
    start = position()
    marker = mark()
    physical = []
    for _ in range(4):
        gcode("NEEDLE_TOGGLE")
        now = position()
        physical.append(round(now.physical[2], 3))
        assert now.logical[2] == pytest.approx(start.logical[2], abs=TOL)
    assert physical == [2.5, 5.0, 7.5, 10.0]
    reports = [line for line in console_since(marker) if "Needle " in line and "moving to" in line]
    assert [r.split()[2] for r in reports] == ["UP", "DOWN", "UP", "DOWN"]

    gcode("NEEDLE_ADJUST AMOUNT=1.2")
    marker = mark()
    gcode("EMBROIDERY_STATUS")
    assert any("Needle State: BETWEEN" in line for line in console_since(marker))
    gcode("NEEDLE_TOGGLE")
    assert position().physical[2] == pytest.approx(15.0, abs=TOL), "BETWEEN goes forward to UP"
    marker = mark()
    gcode("EMBROIDERY_STATUS")
    assert any("Needle State: UP" in line for line in console_since(marker))

    # Same windows as the Mainsail panel: UP is strictly less than 0.5 mm off.
    gcode("NEEDLE_ADJUST AMOUNT=0.5")
    marker = mark()
    gcode("EMBROIDERY_STATUS")
    assert any("Needle State: BETWEEN" in line for line in console_since(marker))


def test_job_ending_in_m30_completes(idle):
    marker = mark()
    start_job("inkstitch_style.gcode")
    assert wait_state(["complete", "cancelled", "error"]) == "complete"
    console = console_since(marker)
    assert not any("SD write not supported" in line for line in console)
    assert any("End of job" in line for line in console)
    pos = position()
    assert pos.logical[2] == pytest.approx(60.0, abs=TOL)
    assert needle_offset(pos.physical[2]) < TOL


def test_next_job_starts_at_logical_zero_without_turning_back(idle):
    start_job("inkstitch_style.gcode")
    assert wait_state(["complete", "cancelled", "error"]) == "complete"
    before = position()
    assert before.logical[2] > 0, "previous job left the logical Z high"
    error, moves = record("SDCARD_PRINT_FILE FILENAME=inkstitch_style.gcode", job=True)
    assert error is None
    assert job_state() == "complete"
    backward = [m for m in moves if m.moves_z and m.direction[2] < 0]
    assert not backward, "a job start must never turn the handwheel back"
    after = position()
    assert after.logical[2] == pytest.approx(60.0, abs=TOL)
    assert after.physical[2] == pytest.approx(before.physical[2] + 60.0, abs=TOL)


@pytest.mark.parametrize("filename", ["turtlestitch_style.gcode", "m2_end.gcode"])
def test_other_job_ends_complete(idle, filename):
    start_job(filename)
    assert wait_state(["complete", "cancelled", "error"]) == "complete"


def test_guards_while_printing_and_paused_and_stitch_safe_resume(idle):
    start_job("long_job.gcode")
    wait_state(["printing"])
    time.sleep(2)
    for command in NEEDLE_COMMANDS + ["EMBROIDERY_HOME", "G28", "G28 X",
                                      "SDCARD_PRINT_FILE FILENAME=m2_end.gcode"]:
        message = refused(command)
        assert "a job is printing" in message, (command, message)
    assert job_state() == "printing"

    rpc("printer.print.pause")
    assert wait_state(["paused"]) == "paused"
    paused = position()
    saved = query("gcode_macro _EMBROIDERY_VARS")["gcode_macro _EMBROIDERY_VARS"]
    assert saved["pause_saved"] is True
    assert [saved["pause_x"], saved["pause_y"], saved["pause_z"]] == \
        pytest.approx(paused.logical, abs=TOL), "no Z lift, no XY park"
    assert needle_offset(paused.physical[2]) < TOL, "needle up at the pause"
    assert 30 <= paused.physical[0] <= 34.1 and 40 <= paused.physical[1] <= 59.3, \
        "still over the design, not parked"

    for command in ["ZERO_NEEDLE_POSITION", "NEEDLE_ADJUST AMOUNT=0.5", "EMBROIDERY_HOME",
                    "G28", "G28 X",
                    "SDCARD_PRINT_FILE FILENAME=m2_end.gcode"]:
        message = refused(command)
        assert "paused" in message, (command, message)

    # Rethreading: needle down, one turn, the hoop pushed aside, Z jogged both
    # ways (plain G1, which no macro can refuse).
    gcode("NEEDLE_TOGGLE")
    gcode("STITCH")
    gcode("G91\nG1 X5 F6000\nG1 Z1.3\nG1 Z-0.4\nG90")
    moved = position()
    assert moved.physical[2] == pytest.approx(paused.physical[2] + 8.4, abs=TOL)
    assert moved.logical[2] == pytest.approx(paused.logical[2] + 0.9, abs=TOL), "jog shifted it"

    error, moves = record("RESUME", job=True)
    assert error is None
    assert job_state() == "complete"
    assert not [m for m in moves if m.moves_z and m.direction[2] < 0], "never turn back"
    first_z = next(m for m in moves if m.moves_z)
    first_xy = next(m for m in moves if m.moves_xy)
    assert first_z.delta(2) == pytest.approx(1.6, abs=TOL), "needle up first, forward"
    assert first_z.time < first_xy.time
    assert first_xy.delta(0) == pytest.approx(-5.0, abs=TOL), "back to the pause XY"
    assert first_xy.start[2] == pytest.approx(paused.physical[2] + 10.0, abs=TOL)
    end = position()
    assert end.logical[2] == pytest.approx(750.0, abs=TOL), "stitch count unchanged"
    assert end.physical[2] - end.logical[2] == pytest.approx(
        paused.physical[2] - paused.logical[2] + 10.0, abs=TOL)


def test_colour_changes_pause_in_place(idle):
    marker = mark()
    start_job("colour_change.gcode")
    # M00, M0, M600, COLOR_CHANGE, each after three stitches
    expected = [(15.0, 31.6), (30.0, 34.0), (45.0, 31.6), (60.0, 34.0)]
    for logical_z, x in expected:
        pos = wait_paused_at(logical_z)
        assert pos.logical[0] == pytest.approx(x, abs=TOL), "no XY park"
        assert needle_offset(pos.physical[2]) < TOL
        rpc("printer.print.resume")
    assert wait_state(["complete", "cancelled", "error"]) == "complete"
    changes = [line for line in console_since(marker) if "Colour change" in line]
    assert len(changes) == 4


def wait_paused_at(logical_z, timeout=240):
    end = time.time() + timeout
    while time.time() < end:
        state = job_state()
        if state == "error":
            check_alive()
        assert state in ("printing", "paused"), state
        pos = position()
        if state == "paused" and abs(pos.logical[2] - logical_z) < TOL:
            return pos
        time.sleep(0.3)
    raise AssertionError(f"no pause at logical Z {logical_z}")


def test_resume_refused_after_motors_off(idle):
    start_job("long_job.gcode")
    wait_state(["printing"])
    time.sleep(1)
    rpc("printer.print.pause")
    wait_state(["paused"])
    gcode("M84")
    message = refused("RESUME")
    assert "not homed" in message
    assert job_state() == "paused"
    rpc("printer.print.cancel")
    assert wait_state(["cancelled", "standby"]) in ("cancelled", "standby")


def test_wrong_include_order_is_reported_at_startup():
    config = Path(DATA) / "config" / "printer.cfg"
    original = config.read_text()
    swapped = original.replace(
        "[include mainsail.cfg]\n[include embroidery_macros.cfg]",
        "[include embroidery_macros.cfg]\n[include mainsail.cfg]")
    assert swapped != original
    try:
        config.write_text(swapped)
        marker = mark()
        restart()
        time.sleep(2)
        assert any("not stitch-safe" in line for line in console_since(marker))
    finally:
        config.write_text(original)
        restart()
    commands = rpc("printer.gcode.help")
    assert commands["PAUSE"].startswith("Stitch-safe")
