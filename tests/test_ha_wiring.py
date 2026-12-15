"""Production-path tests with a small Home Assistant stub.

Home Assistant is not installed in the unit-test environment. These tests
load the real integration modules against minimal HA-shaped fakes so config
flow, migration, coordinator, and sensor identity wiring are exercised.
They do not prove behaviour in a real Home Assistant installation.
"""

import asyncio
import dataclasses
import enum
import importlib.util
import json
import pathlib
import sys
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components" / "eyedro"
PACKAGE = "eyedro_under_test"


def _module(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class _AbortFlow(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _ConfigFlow:
    hass = None
    unique_id = None
    reconfigure_entry = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        for entry in self.hass.config_entries.entries:
            if entry.unique_id == self.unique_id:
                raise _AbortFlow("already_configured")

    def async_create_entry(self, *, title, data):
        return {"type": "create_entry", "title": title, "data": data}

    def async_abort(self, *, reason):
        return {"type": "abort", "reason": reason}

    def async_show_form(self, *, step_id, data_schema, errors):
        return {"type": "form", "step_id": step_id, "errors": errors}

    def _get_reconfigure_entry(self):
        return self.reconfigure_entry


class _OptionsFlow:
    config_entry = None

    def async_create_entry(self, *, data):
        return {"type": "create_entry", "data": data}

    def async_show_form(self, *, step_id, data_schema):
        return {"type": "form", "step_id": step_id}


class _UpdateFailed(Exception):
    pass


class _ConfigEntryError(Exception):
    pass


class _DataUpdateCoordinator:
    def __init__(self, hass, logger, *, name, update_interval):
        self.hass = hass
        self.name = name
        self.update_interval = update_interval
        self.data = None
        self.last_update_success = True

    def __class_getitem__(cls, item):
        return cls

    async def async_config_entry_first_refresh(self):
        self.data = await self._async_update_data()
        self.last_update_success = True

    def async_add_listener(self, listener):
        return lambda: None


class _CoordinatorEntity:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    def __class_getitem__(cls, item):
        return cls

    @property
    def available(self):
        return self.coordinator.last_update_success

    async def async_added_to_hass(self):
        return None


@dataclasses.dataclass(frozen=True, kw_only=True)
class _SensorEntityDescription:
    key: str
    name: str | None = None
    device_class: object | None = None
    state_class: object | None = None
    native_unit_of_measurement: object | None = None
    suggested_display_precision: int | None = None


class _RestoreSensor:
    async def async_added_to_hass(self):
        return None

    async def async_get_last_sensor_data(self):
        return None


def _install_stubs():
    vol = _module("voluptuous")
    vol.Schema = lambda schema: schema
    vol.Required = lambda key, default=None: ("required", key, default)
    vol.Optional = lambda key, default=None: ("optional", key, default)
    vol.All = lambda *args: args
    vol.Coerce = lambda value: value
    vol.Range = lambda **kwargs: kwargs

    _module("homeassistant")
    _module(
        "homeassistant.config_entries",
        ConfigEntry=object,
        ConfigFlow=_ConfigFlow,
        ConfigFlowResult=dict,
        OptionsFlow=_OptionsFlow,
    )
    _module(
        "homeassistant.const",
        CONF_HOST="host",
        CONF_NAME="name",
        CONF_PORT="port",
        PERCENTAGE="%",
        Platform=types.SimpleNamespace(SENSOR="sensor"),
        UnitOfElectricCurrent=types.SimpleNamespace(AMPERE="A"),
        UnitOfElectricPotential=types.SimpleNamespace(VOLT="V"),
        UnitOfEnergy=types.SimpleNamespace(KILO_WATT_HOUR="kWh"),
        UnitOfPower=types.SimpleNamespace(WATT="W"),
    )
    _module(
        "homeassistant.core",
        HomeAssistant=object,
        callback=lambda func: func,
    )
    _module("homeassistant.components")
    _module(
        "homeassistant.components.sensor",
        RestoreSensor=_RestoreSensor,
        SensorDeviceClass=types.SimpleNamespace(
            POWER="power",
            VOLTAGE="voltage",
            CURRENT="current",
            POWER_FACTOR="power_factor",
            ENERGY="energy",
            TIMESTAMP="timestamp",
        ),
        SensorEntity=object,
        SensorEntityDescription=_SensorEntityDescription,
        SensorStateClass=types.SimpleNamespace(
            MEASUREMENT="measurement",
            TOTAL="total",
            TOTAL_INCREASING="total_increasing",
        ),
    )
    _module(
        "homeassistant.exceptions",
        ConfigEntryError=_ConfigEntryError,
    )
    _module("homeassistant.helpers")
    _module(
        "homeassistant.helpers.aiohttp_client",
        async_get_clientsession=lambda hass: hass.session,
    )
    _module(
        "homeassistant.helpers.selector",
        NumberSelector=lambda config: config,
        NumberSelectorConfig=lambda **kwargs: kwargs,
        NumberSelectorMode=types.SimpleNamespace(BOX="box"),
    )
    _module(
        "homeassistant.helpers.update_coordinator",
        CoordinatorEntity=_CoordinatorEntity,
        DataUpdateCoordinator=_DataUpdateCoordinator,
        UpdateFailed=_UpdateFailed,
    )
    _module(
        "homeassistant.helpers.device_registry",
        DeviceInfo=lambda **kwargs: kwargs,
    )
    _module(
        "homeassistant.helpers.entity",
        EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"),
    )
    _module(
        "homeassistant.helpers.entity_platform",
        AddEntitiesCallback=object,
    )


def _load_package():
    _install_stubs()
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(COMPONENT)]
    sys.modules[PACKAGE] = package
    _module(
        f"{PACKAGE}.frontend",
        async_register_card=lambda hass: asyncio.sleep(0),
    )
    modules = {}
    for name in (
        "const",
        "api",
        "identity",
        "device_lock",
        "energy",
        "coordinator",
        "config_flow",
        "sensor",
    ):
        spec = importlib.util.spec_from_file_location(
            f"{PACKAGE}.{name}", COMPONENT / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{PACKAGE}.{name}"] = module
        spec.loader.exec_module(module)
        modules[name] = module
    spec = importlib.util.spec_from_file_location(
        "eyedro_integration_under_test", COMPONENT / "__init__.py"
    )
    integration = importlib.util.module_from_spec(spec)
    integration.__package__ = PACKAGE
    sys.modules["eyedro_integration_under_test"] = integration
    spec.loader.exec_module(integration)
    modules["integration"] = integration
    return modules


MODULES = _load_package()
api = MODULES["api"]
config_flow = MODULES["config_flow"]
coordinator_module = MODULES["coordinator"]
integration = MODULES["integration"]
sensor = MODULES["sensor"]


@dataclasses.dataclass
class FakeEntry:
    entry_id: str = "entry-1"
    title: str = "Grid"
    data: dict = dataclasses.field(default_factory=dict)
    options: dict = dataclasses.field(default_factory=dict)
    unique_id: str | None = None
    version: int = 1
    update_listeners: list = dataclasses.field(default_factory=list)

    def add_update_listener(self, listener):
        self.update_listeners.append(listener)
        return lambda: None

    def async_on_unload(self, callback):
        return callback


class FakeConfigEntries:
    def __init__(self, entries=None):
        self.entries = list(entries or [])
        self.updates = []
        self.reloads = []
        self.forwarded = []

    def async_entries(self, domain):
        return list(self.entries)

    def async_update_entry(self, entry, **kwargs):
        self.updates.append((entry.entry_id, kwargs))
        if "data" in kwargs:
            entry.data = kwargs["data"]
        if "version" in kwargs:
            entry.version = kwargs["version"]
        if "unique_id" in kwargs:
            entry.unique_id = kwargs["unique_id"]

    async def async_reload(self, entry_id):
        self.reloads.append(entry_id)
        return True

    async def async_forward_entry_setups(self, entry, platforms):
        self.forwarded.append((entry.entry_id, platforms))
        return True

    async def async_unload_platforms(self, entry, platforms):
        return True


class FakeContent:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    async def iter_chunked(self, size):
        yield self._body


class FakeResponse:
    def __init__(self, payload, delay=0):
        self.status = 200
        self.content = FakeContent(payload)
        self._delay = delay

    async def __aenter__(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, payload=None, delay=0):
        self.payload = payload or {"data": [[988, 11665, 11800, 1360]]}
        self.delay = delay
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return FakeResponse(self.payload, delay=self.delay)


class FakeHass:
    def __init__(self, entries=None, session=None):
        self.data = {}
        self.config_entries = FakeConfigEntries(entries)
        self.session = session or FakeSession()


def make_flow(hass, entry=None):
    flow = config_flow.EyedroConfigFlow()
    flow.hass = hass
    flow.reconfigure_entry = entry
    return flow


class TestHaWiring(unittest.TestCase):
    def test_migration_preserves_identity(self):
        entry = FakeEntry(
            data={"host": "EYEDRO.Local.", "port": 80, "name": "Grid"},
            unique_id="eyedro.local:80",
            version=1,
        )
        hass = FakeHass([entry])
        self.assertTrue(asyncio.run(integration.async_migrate_entry(hass, entry)))
        self.assertEqual(entry.version, 2)
        self.assertEqual(entry.data["device_id"], "eyedro.local:80")
        self.assertEqual(entry.data["host"], "eyedro.local")

    def test_setup_persists_learned_channel_count(self):
        entry = FakeEntry(
            data={
                "host": "192.0.2.10",
                "port": 80,
                "name": "Grid",
                "device_id": "stable-id",
            },
            unique_id="stable-id",
            version=2,
        )
        session = FakeSession(
            {
                "data": [
                    [988, 11665, 11800, 1360],
                    [989, 11665, 4854, 560],
                ]
            }
        )
        hass = FakeHass([entry], session)
        self.assertTrue(asyncio.run(integration.async_setup_entry(hass, entry)))
        self.assertEqual(entry.data["channel_count"], 2)
        self.assertEqual(len(session.urls), 1)
        self.assertEqual(len(entry.update_listeners), 1)

    def test_invalid_legacy_host_fails_setup_cleanly(self):
        entry = FakeEntry(
            data={
                "host": "http://192.0.2.10:80",
                "port": 80,
                "name": "Grid",
                "device_id": "stable-id",
            },
            unique_id="stable-id",
            version=2,
        )
        hass = FakeHass([entry])
        with self.assertRaises(_ConfigEntryError):
            asyncio.run(integration.async_setup_entry(hass, entry))
        self.assertEqual(hass.session.urls, [])

    def test_duplicate_same_host_other_port_does_not_poll(self):
        entry = FakeEntry(
            data={"host": "192.0.2.10", "port": 80, "device_id": "stable-id"},
            unique_id="stable-id",
            version=2,
        )
        hass = FakeHass([entry])
        result = asyncio.run(
            make_flow(hass).async_step_user(
                {"host": "192.0.2.10", "port": 8080, "name": "Again"}
            )
        )
        self.assertEqual(result, {"type": "abort", "reason": "already_configured"})
        self.assertEqual(hass.session.urls, [])

    def test_duplicate_hostname_ip_does_not_poll(self):
        entry = FakeEntry(
            data={"host": "eyedro.local", "port": 80, "device_id": "stable-id"},
            unique_id="stable-id",
            version=2,
        )
        hass = FakeHass([entry])
        original = config_flow.async_resolve_host

        async def fake_resolve(host):
            return {"192.0.2.10"}

        config_flow.async_resolve_host = fake_resolve
        try:
            result = asyncio.run(
                make_flow(hass).async_step_user(
                    {"host": "192.0.2.10", "port": 8080, "name": "Again"}
                )
            )
        finally:
            config_flow.async_resolve_host = original
        self.assertEqual(result["reason"], "already_configured")
        self.assertEqual(hass.session.urls, [])

    def test_invalid_host_form_error_does_not_poll(self):
        hass = FakeHass()
        result = asyncio.run(
            make_flow(hass).async_step_user(
                {"host": "http://192.0.2.10:80", "name": "Grid"}
            )
        )
        self.assertEqual(result["errors"], {"base": "invalid_host"})
        self.assertEqual(hass.session.urls, [])

    def test_simultaneous_add_flows_create_only_one(self):
        async def run():
            hass = FakeHass(session=FakeSession(delay=0.02))
            flows = [make_flow(hass), make_flow(hass)]
            results = await asyncio.gather(
                *(
                    flow.async_step_user(
                        {"host": "192.0.2.10", "port": 80, "name": "Grid"}
                    )
                    for flow in flows
                )
            )
            return hass, results

        hass, results = asyncio.run(run())
        self.assertEqual(
            sorted(result["type"] for result in results), ["abort", "create_entry"]
        )
        self.assertEqual(len(hass.session.urls), 1)

    def test_reconfigure_preserves_identity_and_does_not_explicitly_reload(self):
        entry = FakeEntry(
            data={
                "host": "192.0.2.10",
                "port": 80,
                "name": "Grid",
                "device_id": "stable-id",
                "channel_count": 1,
            },
            unique_id="stable-id",
            version=2,
        )
        hass = FakeHass([entry])
        result = asyncio.run(
            make_flow(hass, entry).async_step_reconfigure(
                {"host": "192.0.2.99", "port": 8080}
            )
        )
        self.assertEqual(result, {"type": "abort", "reason": "reconfigure_successful"})
        self.assertEqual(entry.unique_id, "stable-id")
        self.assertEqual(entry.data["device_id"], "stable-id")
        self.assertEqual(entry.data["host"], "192.0.2.99")
        self.assertEqual(entry.data["port"], 8080)
        self.assertEqual(hass.config_entries.reloads, [])

    def test_coordinator_channel_mismatch_fails_without_energy_update(self):
        entry = FakeEntry(
            data={"host": "192.0.2.10", "port": 80, "device_id": "stable-id"},
            unique_id="stable-id",
            version=2,
        )
        hass = FakeHass([entry])
        client = api.EyedroClient(hass.session, "192.0.2.10", 80)
        coordinator = coordinator_module.EyedroCoordinator(
            hass,
            entry,
            client,
            10,
            expected_channel_count=2,
            lock_hosts=("192.0.2.10",),
        )
        with self.assertRaises(_UpdateFailed):
            asyncio.run(coordinator._async_update_data())
        self.assertEqual(coordinator.energy.imported_kwh, 0)
        self.assertEqual(coordinator.consecutive_failures, 1)

    def test_sensor_unique_ids_use_stable_device_id_not_address(self):
        entry = FakeEntry(
            data={
                "host": "192.0.2.99",
                "port": 8080,
                "name": "Grid",
                "device_id": "stable-id",
                "channel_count": 1,
            },
            unique_id="stable-id",
            version=2,
        )
        hass = FakeHass([entry])
        client = api.EyedroClient(hass.session, "192.0.2.99", 8080)
        coordinator = coordinator_module.EyedroCoordinator(
            hass, entry, client, 10, expected_channel_count=1
        )
        aggregate = sensor.EyedroAggregateSensor(
            coordinator, entry, sensor.AGGREGATE_DESCRIPTIONS[0]
        )
        energy = sensor.EyedroEnergySensor(coordinator, entry, kind="imported")
        self.assertEqual(aggregate._attr_unique_id, "stable-id_total_power")
        self.assertEqual(energy._attr_unique_id, "stable-id_energy_imported")
        self.assertEqual(
            aggregate._attr_device_info["identifiers"], {("eyedro", "stable-id")}
        )


if __name__ == "__main__":
    unittest.main()
