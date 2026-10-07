"""Tests for the Moonraker stitchlab_intake component wrapper.

No Moonraker and no image: the component is loaded against stand-ins for
Moonraker's modules and for the image's stitchlab_intake core, once as the
beta5 core (Adapter without query_klippy_settings) and once as the newer one.
"""

import asyncio
import dataclasses
import importlib.util
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parent.parent
COMPONENT = ROOT / "moonraker/components/stitchlab_intake.py"


def core_module(with_settings):
    """A stand-in for the image's stitchlab_intake.component."""
    fields = [
        ("run_cli", Callable),
        ("query_klippy_macros", Callable),
        ("is_printing", Callable),
        ("emit_event", Callable),
    ]
    if with_settings:
        fields.append(("query_klippy_settings", Callable | None,
                       dataclasses.field(default=None)))
    module = types.ModuleType("stitchlab_intake.component")
    module.Adapter = dataclasses.make_dataclass("Adapter", fields)
    module.CliResult = dataclasses.make_dataclass(
        "CliResult", [("returncode", int), ("stdout", str), ("stderr", str)])
    module.IntakeConfig = lambda **kw: types.SimpleNamespace(**kw)

    class IntakeCore:
        def __init__(self, cfg, adapter):
            self.cfg = cfg
            self.adapter = adapter

    module.IntakeCore = IntakeCore
    return module


def load_component(with_settings):
    common = types.ModuleType("moonraker.common")
    common.RequestType = types.SimpleNamespace(GET="GET", POST="POST")
    package = types.ModuleType("stitchlab_intake")
    stubs = {
        "moonraker": types.ModuleType("moonraker"),
        "moonraker.components": types.ModuleType("moonraker.components"),
        "moonraker.common": common,
        "stitchlab_intake": package,
        "stitchlab_intake.component": core_module(with_settings),
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(
            "moonraker.components.stitchlab_intake", COMPONENT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
    return module


class FakeKlippyApis:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.queries = []

    async def query_objects(self, objects):
        self.queries.append(objects)
        if self.error:
            raise self.error
        return self.result


class FakeServer:
    def __init__(self, kapi, connected=True):
        self.kapi = kapi
        self.connected = connected

    def register_endpoint(self, *args: Any) -> None:
        pass

    def register_notification(self, *args: Any) -> None:
        pass

    def register_event_handler(self, *args: Any) -> None:
        pass

    def is_klippy_connected(self):
        return self.connected

    def lookup_component(self, name):
        assert name == "klippy_apis"
        return self.kapi


class FakeConfig:
    def __init__(self, server):
        self.server = server

    def get_server(self):
        return self.server

    def get(self, key, default=None):
        return default

    def getfloat(self, key, default=None):
        return default

    def getint(self, key, default=None):
        return default


def make(with_settings, kapi=None, connected=True):
    module = load_component(with_settings)
    server = FakeServer(kapi or FakeKlippyApis(), connected)
    return module.load_component(FakeConfig(server))


def test_loads_on_a_beta5_core_without_the_settings_callback():
    component = make(with_settings=False)
    assert not hasattr(component.core.adapter, "query_klippy_settings")


def test_newer_core_gets_klippers_loaded_settings():
    settings = {"stepper_x": {"position_max": 90.0}, "stepper_y": {"position_max": 120.0}}
    kapi = FakeKlippyApis(result={"configfile": {"settings": settings}})
    component = make(with_settings=True, kapi=kapi)
    query = component.core.adapter.query_klippy_settings
    assert asyncio.run(query()) == settings
    assert kapi.queries == [{"configfile": ["settings"]}]


@pytest.mark.parametrize("kapi, connected", [
    (FakeKlippyApis(result={"configfile": {}}), True),
    (FakeKlippyApis(error=RuntimeError("klippy busy")), True),
    (FakeKlippyApis(result={"configfile": {"settings": {}}}), False),
])
def test_settings_are_none_when_klippy_cannot_answer(kapi, connected):
    component = make(with_settings=True, kapi=kapi, connected=connected)
    assert asyncio.run(component.core.adapter.query_klippy_settings()) is None
