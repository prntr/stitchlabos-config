"""Tests for the Moonraker wifi_manager component and its scripts.

No NetworkManager needed: the component runs against a simulated nmcli, and
the scripts against a fake nmcli on PATH.
"""

import asyncio
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPTS = ROOT / "printer_data/scripts"


def load_component():
    """Import wifi_manager.py without Moonraker, which it imports relatively."""
    common = types.ModuleType("moonraker.common")
    common.RequestType = types.SimpleNamespace(GET="GET", POST="POST")
    for name, module in {
        "moonraker": types.ModuleType("moonraker"),
        "moonraker.components": types.ModuleType("moonraker.components"),
        "moonraker.common": common,
    }.items():
        sys.modules.setdefault(name, module)
    spec = importlib.util.spec_from_file_location(
        "moonraker.components.wifi_manager", ROOT / "moonraker/components/wifi_manager.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wm = load_component()


# --- pure helpers -----------------------------------------------------------

def test_parse_connection_list():
    out = "a1:802-11-wireless\nb2:802-3-ethernet\n\n"
    assert wm.parse_connection_list(out) == [("a1", "802-11-wireless"), ("b2", "802-3-ethernet")]


@pytest.mark.parametrize("wanted,name,ssid,mode,expected", [
    ("My Net", "My_Net", "My Net", "infrastructure", True),   # add_network's sanitised name
    ("My_Net", "My_Net", "My Net", "infrastructure", True),   # the page connects by name
    ("StitchlabSRV", "StitchlabSRV", "StitchlabSRV", "", True),
    ("Stitchlab", "AccessPopup", "Stitchlab", "ap", False),   # never the access point
    ("Other", "My_Net", "My Net", "infrastructure", False),
])
def test_profile_matches(wanted, name, ssid, mode, expected):
    assert wm.profile_matches(wanted, name, ssid, mode) is expected


# --- component against a simulated NetworkManager ----------------------------

class ShellError(Exception):
    pass


def fake_uuid(n):
    return f"00000000-0000-4000-8000-{n:012d}"


AP_UUID = fake_uuid(0)
FIRST_UUID = fake_uuid(1)


def psk_valid(key_mgmt, psk):
    """NetworkManager's check on save: WPA-PSK needs 8-63 characters or 64
    hex digits, SAE any non-empty password."""
    if key_mgmt == "sae":
        return bool(psk)
    return 8 <= len(psk) <= 63 or (len(psk) == 64 and all(c in "0123456789abcdefABCDEF" for c in psk))


class FakeNetworkManager:
    """Answers the nmcli commands the component sends. Creating a profile
    yields to the event loop, like the real call, so an unserialised second
    request can look up profiles in between. `connection edit` reads its
    commands from stdin and echoes them, as nmcli does without a terminal."""

    error = ShellError

    def __init__(self):
        self.profiles = {
            AP_UUID: {"connection.id": "AccessPopup", "802-11-wireless.ssid": "Stitchlab",
                      "802-11-wireless.mode": "ap"},
        }
        self.commands = []   # argv of every command, after sudo -n
        self.raw = []        # every command line as the component built it
        self.stdin = []      # what each command got on stdin (None for nothing)
        self.fail = set()    # command prefixes (joined args) that should fail
        self.scan = ""       # `nmcli -t -f SSID,SECURITY device wifi list`

    def _create(self, name, ssid, extra=None):
        uuid = fake_uuid(len(self.profiles))
        self.profiles[uuid] = {"connection.id": name, "802-11-wireless.ssid": ssid,
                               "802-11-wireless.mode": "infrastructure", **(extra or {})}
        return uuid

    def _lookup(self, args):
        """Profile UUID for `uuid <u>`, `id <name>` or a bare name."""
        if args[0] == "uuid":
            return args[1] if args[1] in self.profiles or args[1] == FIRST_UUID else None
        name = args[1] if args[0] == "id" else args[0]
        return next((u for u, p in self.profiles.items() if p["connection.id"] == name), None)

    def _edit(self, uuid, script):
        out = ["", "===| nmcli interactive connection editor |===", ""]
        if uuid is None:
            raise ShellError("Error: unknown connection")
        profile = self.profiles.setdefault(uuid, {"connection.id": "StitchlabSRV",
                                                  "802-11-wireless.mode": "infrastructure"})
        pending = {}
        lines = iter(script.splitlines())
        for line in lines:
            out.append(f"nmcli> {line}")
            if line == "set wifi-sec.psk":
                value = next(lines)
                out.append(f"Enter 'psk' value: {value}")
                pending["802-11-wireless-security.psk"] = value
            elif line.startswith("set "):
                prop, _, value = line[4:].partition(" ")
                prop = prop.replace("wifi-sec.", "802-11-wireless-security.")
                pending[prop] = value.strip()
            elif line == "save persistent":
                merged = {**profile, **pending}
                key_mgmt = merged.get("802-11-wireless-security.key-mgmt", "wpa-psk")
                if not psk_valid(key_mgmt, merged.get("802-11-wireless-security.psk", "")):
                    out.append(f"Error: Failed to save '{profile['connection.id']}' ({uuid}) "
                               "connection: 802-11-wireless-security.psk: property is invalid")
                else:
                    profile.update(pending)
                    out.append(f"Connection '{profile['connection.id']}' ({uuid}) "
                               "successfully updated.")
            elif line in ("quit", "nmcli save-confirmation no"):
                pass
            else:
                out.append(f"Error: unknown command: '{line}'")
        return "\n".join(out)

    async def exec_cmd(self, cmd, timeout=None, log_complete=True, proc_input=None):
        self.raw.append(cmd)
        self.stdin.append(proc_input)
        args = shlex.split(cmd)
        if args[:2] == ["sudo", "-n"]:
            args = args[2:]
        self.commands.append(args)
        joined = " ".join(args)
        if any(joined.startswith(prefix) for prefix in self.fail):
            raise ShellError(f"failed: {joined}")
        if args[0] == "/usr/bin/systemctl":
            return ""
        if args[0].endswith("/wifi_profiles.sh"):
            return json.dumps({"profiles": [
                {"name": "StitchlabSRV", "uuid": FIRST_UUID, "type": "wifi", "ssid": "StitchlabSRV"},
            ]})
        if args == ["nmcli", "device", "disconnect", "wlan0"]:
            return ""
        if args == ["nmcli", "-t", "-f", "UUID,TYPE", "connection", "show"]:
            return "\n".join(f"{u}:802-11-wireless" for u in self.profiles) + "\n"
        if args == ["nmcli", "-t", "-f", "SSID,SECURITY", "device", "wifi", "list"]:
            return self.scan
        if args[:4] == ["nmcli", "-e", "no", "-g"] and args[5:8] == ["connection", "show", "uuid"]:
            return self.profiles[args[8]].get(args[4], "") + "\n"
        if args[:4] == ["nmcli", "device", "wifi", "connect"]:
            await asyncio.sleep(0.01)
            self._create(args[4], args[4])
            return "Device 'wlan0' successfully activated."
        if args[:4] == ["nmcli", "connection", "add", "type"]:
            await asyncio.sleep(0.01)
            name = args[args.index("con-name") + 1]
            extra = {}
            if "wifi-sec.key-mgmt" in args:
                extra["802-11-wireless-security.key-mgmt"] = args[args.index("wifi-sec.key-mgmt") + 1]
            if "connection.autoconnect" in args:
                extra["connection.autoconnect"] = args[args.index("connection.autoconnect") + 1]
            uuid = self._create(name, args[args.index("ssid") + 1], extra)
            return f"Connection '{name}' ({uuid}) successfully added."
        if args[:3] == ["nmcli", "connection", "edit"]:
            return self._edit(self._lookup(args[3:]), proc_input or "")
        if args[:3] == ["nmcli", "connection", "delete"]:
            uuid = self._lookup(args[3:])
            if uuid is None:
                raise ShellError(f"unknown connection {args[3:]}")
            self.profiles.pop(uuid, None)
            return ""
        if args[:3] == ["nmcli", "connection", "modify"]:
            bad = [a for a in args[4:] if a.startswith("wireless.")]
            if bad:
                # nmcli knows 802-11-wireless and its alias wifi, not wireless.
                raise ShellError(f"Error: invalid or not allowed setting 'wireless': {bad}")
        if args[:3] == ["nmcli", "connection", "modify"] or args[:3] == ["nmcli", "connection", "up"]:
            if self._lookup(args[3:]) is None:
                raise ShellError(f"unknown connection {args[3:]}")
            return ""
        raise ShellError(f"unexpected command: {args}")

    def wifi_clients(self):
        return [p for p in self.profiles.values() if p["802-11-wireless.mode"] != "ap"]


class FakeServer:
    error = RuntimeError

    def __init__(self, nm):
        self.nm = nm

    def load_component(self, config, name):
        return self.nm

    def register_endpoint(self, *args, **kwargs):
        pass


class FakeRequest:
    def __init__(self, **params):
        self.params = params

    def get_str(self, name, default=...):
        return self.params.get(name, default)

    def get_boolean(self, name, default=...):
        return self.params.get(name, default)

    def get_int(self, name, default=...):
        return self.params.get(name, default)


def manager():
    nm = FakeNetworkManager()
    server = FakeServer(nm)
    config = types.SimpleNamespace(get_server=lambda: server)
    return wm.WiFiManager(config), nm


def run(coro):
    return asyncio.run(coro)


def test_save_and_connect_at_once_make_one_profile():
    # The page sent server.wifi.add and server.wifi.connect together; each
    # created a profile and NetworkManager ended up with two of one name.
    async def both():
        mgr, nm = manager()
        params = {"ssid": "StitchlabSRV", "password": "secret"}
        await asyncio.gather(
            mgr._handle_add_network(FakeRequest(**params)),
            mgr._handle_connect(FakeRequest(**params)),
        )
        return nm

    nm = run(both())
    assert len(nm.wifi_clients()) == 1


def test_connect_uses_the_saved_profile_of_an_ssid_with_a_space():
    async def flow():
        mgr, nm = manager()
        await mgr._handle_add_network(FakeRequest(ssid="My Net", password="pw"))
        await mgr._handle_connect(FakeRequest(ssid="My Net", password="pw"))
        return nm

    nm = run(flow())
    assert [p["connection.id"] for p in nm.wifi_clients()] == ["My_Net"]
    assert nm.commands[-1] == ["nmcli", "connection", "up", "uuid", FIRST_UUID]


def test_connect_by_profile_name():
    async def flow():
        mgr, nm = manager()
        await mgr._handle_add_network(FakeRequest(ssid="My Net"))
        await mgr._handle_connect(FakeRequest(ssid="My_Net"))
        return nm

    nm = run(flow())
    assert len(nm.wifi_clients()) == 1
    assert nm.commands[-1][:3] == ["nmcli", "connection", "up"]


def test_add_again_updates_instead_of_adding():
    async def flow():
        mgr, nm = manager()
        await mgr._handle_add_network(FakeRequest(ssid="StitchlabSRV", password="old"))
        result = await mgr._handle_add_network(FakeRequest(ssid="StitchlabSRV", password="new"))
        return nm, result

    nm, result = run(flow())
    assert len(nm.wifi_clients()) == 1
    assert result["profile"] == "StitchlabSRV"


def test_new_network_with_password_gets_a_profile_then_connects():
    async def flow():
        mgr, nm = manager()
        await mgr._handle_connect(FakeRequest(ssid='Cafe "Eck"', password='p"w $x and more'))
        return nm

    nm = run(flow())
    [profile] = nm.wifi_clients()
    assert profile["connection.id"] == 'Cafe "Eck"'
    assert profile["802-11-wireless.ssid"] == 'Cafe "Eck"'
    assert profile["802-11-wireless-security.psk"] == 'p"w $x and more'
    assert profile["connection.autoconnect"] == "yes"
    assert nm.commands[-1] == ["nmcli", "connection", "up", "uuid", fake_uuid(1)]


def test_new_open_network_connects_directly():
    mgr, nm = manager()
    run(mgr._handle_connect(FakeRequest(ssid="Open Cafe")))
    assert nm.commands[-1] == ["nmcli", "device", "wifi", "connect", "Open Cafe"]


def test_connect_never_activates_the_access_point_profile():
    async def flow():
        mgr, nm = manager()
        await mgr._handle_connect(FakeRequest(ssid="Stitchlab"))
        return nm

    nm = run(flow())
    assert nm.commands[-1][:4] == ["nmcli", "device", "wifi", "connect"]


# --- the password never goes on a command line --------------------------------

PW = "  Kl1ngel draht\\$x 'q' \"dq\"  "   # blanks at both ends survive only on stdin


def assert_password_only_on_stdin(nm, password=PW):
    for raw, args in zip(nm.raw, nm.commands):
        assert password not in raw and password.strip() not in raw
        assert not any(password.strip() in arg for arg in args)
    assert any(password in (stdin or "") for stdin in nm.stdin)


def test_connect_new_network_keeps_the_password_off_argv():
    mgr, nm = manager()
    run(mgr._handle_connect(FakeRequest(ssid="Werkstatt", password=PW)))
    assert_password_only_on_stdin(nm)
    [profile] = nm.wifi_clients()
    assert profile["802-11-wireless-security.psk"] == PW


def test_connect_saved_network_keeps_the_password_off_argv():
    async def flow():
        mgr, nm = manager()
        await mgr._handle_add_network(FakeRequest(ssid="Werkstatt"))
        await mgr._handle_connect(FakeRequest(ssid="Werkstatt", password=PW))
        return nm

    nm = run(flow())
    assert_password_only_on_stdin(nm)
    assert nm.wifi_clients()[0]["802-11-wireless-security.psk"] == PW


@pytest.mark.parametrize("saved_before", [False, True])
def test_add_network_keeps_the_password_off_argv(saved_before):
    async def flow():
        mgr, nm = manager()
        if saved_before:
            await mgr._handle_add_network(FakeRequest(ssid="Werkstatt"))
        await mgr._handle_add_network(FakeRequest(
            ssid="Werkstatt", password=PW, autoconnect=False, priority=7))
        return nm

    nm = run(flow())
    assert_password_only_on_stdin(nm)
    [profile] = nm.wifi_clients()
    assert profile["802-11-wireless-security.psk"] == PW
    if not saved_before:
        # Autoconnect and priority are saved together with the password.
        assert profile["connection.autoconnect"] == "no"
        assert profile["connection.autoconnect-priority"] == "7"


def test_ap_configure_keeps_the_password_off_argv():
    mgr, nm = manager()
    result = run(mgr._handle_ap_configure(FakeRequest(password=PW)))
    assert result["changes"] == ["password=***"]
    assert_password_only_on_stdin(nm)
    assert nm.profiles[AP_UUID]["802-11-wireless-security.psk"] == PW
    assert nm.commands[-1] == ["nmcli", "connection", "edit", "id", "AccessPopup"]


def test_short_password_falls_back_to_sae():
    mgr, nm = manager()
    run(mgr._handle_connect(FakeRequest(ssid="Werkstatt", password="kurz")))
    [profile] = nm.wifi_clients()
    assert profile["802-11-wireless-security.key-mgmt"] == "sae"
    assert_password_only_on_stdin(nm, "kurz")


def test_wpa3_only_network_is_saved_with_sae():
    mgr, nm = manager()
    nm.scan = "Other:WPA2\nCafe\\:Eck:WPA3\n"
    run(mgr._handle_connect(FakeRequest(ssid="Cafe:Eck", password="longenough")))
    [profile] = nm.wifi_clients()
    assert profile["802-11-wireless-security.key-mgmt"] == "sae"


def test_failed_save_reports_no_password_and_leaves_no_profile():
    mgr, nm = manager()
    nm.fail.add("nmcli connection edit")
    with pytest.raises(RuntimeError) as err:
        run(mgr._handle_add_network(FakeRequest(ssid="Werkstatt", password=PW)))
    assert PW.strip() not in str(err.value)
    assert nm.wifi_clients() == []


def test_editor_error_is_redacted():
    mgr, nm = manager()
    # 64 characters that are not hex: invalid for wpa-psk; the profile is AP.
    bad = "x" * 64
    with pytest.raises(RuntimeError) as err:
        run(mgr._handle_ap_configure(FakeRequest(password=bad)))
    assert "property is invalid" in str(err.value)
    assert bad not in str(err.value)
    assert_password_only_on_stdin(nm, bad)


def test_failed_connect_removes_the_profile_it_created():
    mgr, nm = manager()
    nm.fail.add("nmcli connection up")
    with pytest.raises(RuntimeError):
        run(mgr._handle_connect(FakeRequest(ssid="Werkstatt", password=PW)))
    assert nm.wifi_clients() == []


@pytest.mark.parametrize("password", ["line\nbreak123", "nul\x00char123", "tab\there123"])
def test_password_with_control_characters_is_refused(password):
    mgr, nm = manager()
    for handler, params in [(mgr._handle_connect, {"ssid": "Werkstatt"}),
                            (mgr._handle_add_network, {"ssid": "Werkstatt"}),
                            (mgr._handle_ap_configure, {})]:
        with pytest.raises(RuntimeError, match="control characters"):
            run(handler(FakeRequest(password=password, **params)))
    assert nm.commands == []


def test_psk_editor_script_puts_the_password_on_its_own_line():
    script = wm.psk_editor_script(PW, [("wifi-sec.key-mgmt", "wpa-psk")])
    lines = script.split("\n")
    assert lines[lines.index("set wifi-sec.psk") + 1] == PW
    assert lines[-3:] == ["save persistent", "quit", ""]
    with pytest.raises(ValueError):
        wm.psk_editor_script("two\nlines", [])


@pytest.mark.parametrize("output,expected", [
    ("nmcli> save persistent\nConnection 'a' (u) successfully updated.\nnmcli> quit", None),
    ("nmcli> save persistent\nError: Failed to save 'a' (u) connection: x\nnmcli> quit",
     "Error: Failed to save 'a' (u) connection: x"),
    ("nmcli> quit", "nmcli did not confirm saving the connection"),
])
def test_editor_error(output, expected):
    assert wm.editor_error(output) == expected


@pytest.mark.parametrize("security,expected", [
    ("WPA3", ["sae", "wpa-psk"]),
    ("WPA2 WPA3", ["wpa-psk", "sae"]),
    ("WPA1 WPA2", ["wpa-psk", "sae"]),
    ("", ["wpa-psk", "sae"]),
])
def test_key_mgmt_order(security, expected):
    assert wm.key_mgmt_order(security) == expected


def test_security_of_unescapes_terse_output():
    out = "Net\\:1:WPA2\nback\\\\slash:WPA3\n:WPA2\n"
    assert wm.security_of(out, "Net:1") == "WPA2"
    assert wm.security_of(out, "back\\slash") == "WPA3"
    assert wm.security_of(out, "missing") == ""


# --- scripts against a fake nmcli -------------------------------------------

FAKE_NMCLI = r'''#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_NM_STATE"]))
args = sys.argv[1:]
if args == ["-t", "-f", "UUID,DEVICE", "connection", "show", "--active"]:
    for uuid, p in state["profiles"].items():
        if p.get("device"):
            print(f"{uuid}:{p['device']}")
elif args == ["-t", "-f", "AUTOCONNECT-PRIORITY,UUID,TYPE", "connection", "show"]:
    for uuid, p in state["profiles"].items():
        print(f"{p['priority']}:{uuid}:802-11-wireless")
elif args[:3] == ["-e", "no", "-g"] and args[4:6] == ["connection", "show"]:
    print(state["profiles"][args[7]].get(args[3], ""))
elif args[:3] == ["-f", "IN-USE,SIGNAL", "device"]:
    print("IN-USE  SIGNAL\n*       78")
elif args == ["radio", "wifi"]:
    print("enabled")
else:
    sys.exit(f"fake nmcli: unexpected {args}")
'''

STATE = {"profiles": {
    "u-ap": {"connection.id": "AccessPopup", "802-11-wireless.ssid": "Stitchlab",
             "802-11-wireless.mode": "ap", "connection.autoconnect": "no", "priority": 0},
    "u-1": {"connection.id": "StitchlabSRV", "802-11-wireless.ssid": "StitchlabSRV",
            "802-11-wireless.mode": "infrastructure", "connection.autoconnect": "yes",
            "priority": 5, "device": "wlan0", "IP4.ADDRESS": "10.1.2.3/24"},
    "u-2": {"connection.id": "StitchlabSRV", "802-11-wireless.ssid": "StitchlabSRV",
            "802-11-wireless.mode": "infrastructure", "connection.autoconnect": "yes",
            "priority": 0},
    "u-3": {"connection.id": 'Cafe "Eck"', "802-11-wireless.ssid": 'Cafe "Eck" 2\\G',
            "802-11-wireless.mode": "", "connection.autoconnect": "yes", "priority": 1},
}}


def run_script(name, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool, body in {"nmcli": FAKE_NMCLI,
                       "systemctl": "#!/bin/sh\necho active\n"}.items():
        (bin_dir / tool).write_text(body)
        (bin_dir / tool).chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps(STATE))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_NM_STATE": str(state)}
    out = subprocess.run(["bash", str(SCRIPTS / name)], capture_output=True, text=True,
                         env=env, check=True, timeout=20).stdout
    return json.loads(out)


def test_profiles_script_with_duplicate_names_and_quotes(tmp_path):
    profiles = run_script("wifi_profiles.sh", tmp_path)["profiles"]
    assert [p["priority"] for p in profiles] == [5, 1, 0, 0]
    by_uuid = {p["uuid"]: p for p in profiles}
    assert by_uuid["u-1"]["ssid"] == "StitchlabSRV"          # not "StitchlabSRV\nStitchlabSRV"
    assert by_uuid["u-3"]["ssid"] == 'Cafe "Eck" 2\\G'       # whole SSID, escaped
    assert by_uuid["u-3"]["type"] == "wifi"
    assert by_uuid["u-ap"]["type"] == "ap"
    assert by_uuid["u-1"]["autoconnect"] is True
    assert by_uuid["u-ap"]["autoconnect"] is False


def test_status_script_with_duplicate_names(tmp_path):
    status = run_script("wifi_status.sh", tmp_path)
    assert status["status"] == "connected"
    assert status["connection"]["ssid"] == "StitchlabSRV"
    assert status["connection"]["ip"] == "10.1.2.3"
    assert status["connection"]["signal"] == 78
    assert status["timer_active"] is True


# --- AP mode against AccessPopup's timer --------------------------------------

STOP = ["/usr/bin/systemctl", "stop", "AccessPopup.timer"]
START = ["/usr/bin/systemctl", "start", "AccessPopup.timer"]


def test_ap_enable_stops_the_timer_before_the_ap_comes_up():
    # The timer left the AP for a known network 11 s after AP mode was chosen.
    mgr, nm = manager()
    run(mgr._handle_ap_enable(FakeRequest()))
    assert nm.commands.index(STOP) < nm.commands.index(["nmcli", "connection", "up", "AccessPopup"])
    assert START not in nm.commands


def test_ap_enable_refuses_when_the_timer_cannot_be_stopped():
    mgr, nm = manager()
    nm.fail.add("/usr/bin/systemctl stop")
    with pytest.raises(RuntimeError, match="AccessPopup.timer"):
        run(mgr._handle_ap_enable(FakeRequest()))
    assert ["nmcli", "connection", "up", "AccessPopup"] not in nm.commands


def test_failed_ap_enable_restores_the_timer():
    mgr, nm = manager()
    nm.fail.add("nmcli connection up")
    with pytest.raises(RuntimeError):
        run(mgr._handle_ap_enable(FakeRequest()))
    assert nm.commands[-1] == START


def test_ap_disable_reconnects_by_uuid_and_restarts_the_timer():
    mgr, nm = manager()
    result = run(mgr._handle_ap_disable(FakeRequest()))
    assert result == {"status": "reconnected", "ssid": "StitchlabSRV"}
    assert ["nmcli", "connection", "up", "uuid", FIRST_UUID] in nm.commands
    assert nm.commands[-1] == START


def test_ap_disable_restarts_the_timer_even_without_a_network():
    mgr, nm = manager()
    nm.fail.add("nmcli connection up")
    result = run(mgr._handle_ap_disable(FakeRequest()))
    assert result == {"status": "ap_disabled"}
    assert nm.commands[-1] == START
