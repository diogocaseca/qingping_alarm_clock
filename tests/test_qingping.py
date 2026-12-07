import asyncio
from types import SimpleNamespace

import pytest

from custom_components.qingping_alarm_clock.qingping.alarm import Alarm
from custom_components.qingping_alarm_clock.qingping.qingping import (
    ALARM_SLOTS_COUNT,
    CFG_READ_CHAR,
    Qingping,
)
from custom_components.qingping_alarm_clock.qingping.exceptions import NotConnectedError
from custom_components.qingping_alarm_clock.qingping.events import (
    DEVICE_CONNECT,
    DEVICE_DISCONNECT,
)


class _FakeServices:
    def __init__(self, available_characteristics):
        self._available_characteristics = set(available_characteristics)

    def get_characteristic(self, characteristic_uuid):
        if characteristic_uuid in self._available_characteristics:
            return object()
        return None


class _FakeClient:
    def __init__(self, services):
        self.services = services
        self._services = services
        self.is_connected = True
        self.get_services_called = False

    async def get_services(self):
        self.get_services_called = True
        return self._services


@pytest.fixture
def qingping_instance():
    return Qingping(hass=object(), mac="AA:BB:CC:DD:EE:FF", name="Test Clock")


@pytest.mark.asyncio
async def test_get_configuration_clears_event_before_wait(qingping_instance):
    write_calls = []

    async def fake_write_config(data):
        write_calls.append(data)

    qingping_instance.client = SimpleNamespace(is_connected=True)
    qingping_instance._write_config = fake_write_config
    qingping_instance._configuration_event.set()

    async def set_event_after_tick():
        await asyncio.sleep(0)
        qingping_instance._configuration_event.set()

    task = asyncio.create_task(set_event_after_tick())
    await qingping_instance.get_configuration()
    await task

    assert write_calls == [b"\x01\x02"]


@pytest.mark.asyncio
async def test_ensure_required_characteristics_uses_cached_services(qingping_instance):
    from custom_components.qingping_alarm_clock.qingping.qingping import REQUIRED_CHARS

    qingping_instance.client = _FakeClient(services=_FakeServices(REQUIRED_CHARS))

    await qingping_instance._ensure_required_characteristics()

    assert qingping_instance.client.get_services_called is False


@pytest.mark.asyncio
async def test_ensure_required_characteristics_fetches_services_when_missing(qingping_instance):
    from custom_components.qingping_alarm_clock.qingping.qingping import REQUIRED_CHARS

    qingping_instance.client = _FakeClient(services=_FakeServices(REQUIRED_CHARS))
    qingping_instance.client.services = None

    await qingping_instance._ensure_required_characteristics()

    assert qingping_instance.client.get_services_called is True


@pytest.mark.asyncio
async def test_ensure_required_characteristics_waits_for_late_discovery(qingping_instance):
    from custom_components.qingping_alarm_clock.qingping.qingping import REQUIRED_CHARS

    services = _FakeServices([])
    qingping_instance.client = _FakeClient(services=services)

    async def resolve_services_later():
        await asyncio.sleep(0.1)
        services._available_characteristics.update(REQUIRED_CHARS)

    task = asyncio.create_task(resolve_services_later())

    await qingping_instance._ensure_required_characteristics(timeout=5)
    await task

    assert qingping_instance.client.get_services_called is False


@pytest.mark.asyncio
async def test_ensure_required_characteristics_raises_after_timeout(qingping_instance):
    from custom_components.qingping_alarm_clock.qingping.qingping import REQUIRED_CHARS

    present = REQUIRED_CHARS[:1]
    missing = REQUIRED_CHARS[1:]
    qingping_instance.client = _FakeClient(services=_FakeServices(present))

    with pytest.raises(NotConnectedError) as exc_info:
        await qingping_instance._ensure_required_characteristics(timeout=0)

    message = str(exc_info.value)
    assert all(uuid in message for uuid in missing)
    assert present[0] not in message


@pytest.mark.asyncio
async def test_ensure_required_characteristics_requires_connection(qingping_instance):
    qingping_instance.client = None

    with pytest.raises(NotConnectedError):
        await qingping_instance._ensure_required_characteristics()


@pytest.mark.asyncio
async def test_alarm_notification_sets_event_only_after_full_set(qingping_instance):
    sender = SimpleNamespace(uuid=CFG_READ_CHAR)

    received_updates = []

    async def alarms_listener(alarms):
        received_updates.append(alarms)

    qingping_instance.eventbus.add_listener(
        "qingping_alarms_updated",
        alarms_listener,
    )

    first_payload = bytes.fromhex("1106000000050300000f1e6001000f000300")
    await qingping_instance._notification_handler(sender, first_payload)

    assert qingping_instance._alarms_event.is_set() is False

    for slot_offset in (3, 6, 9, 12, 15, 18):
        payload = b"\x11\x06" + bytes([slot_offset])
        payload += bytes.fromhex("ffffffffff")
        payload += bytes.fromhex("ffffffffff")
        payload += bytes.fromhex("ffffffffff")
        await qingping_instance._notification_handler(sender, payload)

    await asyncio.sleep(0)

    assert qingping_instance._alarms_event.is_set() is True
    assert len(qingping_instance.alarms) == ALARM_SLOTS_COUNT
    assert all(isinstance(alarm, Alarm) for alarm in qingping_instance.alarms)
    assert len(received_updates) >= 1


@pytest.mark.asyncio
async def test_malformed_alarm_payload_is_ignored(qingping_instance):
    sender = SimpleNamespace(uuid=CFG_READ_CHAR)

    payload = b"\x11\x06\x00\xff\xff"
    await qingping_instance._notification_handler(sender, payload)

    assert qingping_instance._alarms_event.is_set() is False
    assert qingping_instance.alarms == []


@pytest.mark.asyncio
async def test_connect_succeeds_when_alarm_preload_fails(monkeypatch, qingping_instance):
    class _ConnectClient:
        def __init__(self):
            self.is_connected = True
            self.services = _FakeServices(set())
            self.notify_calls = []
            self.disconnected = False

        async def start_notify(self, uuid, callback):
            self.notify_calls.append((uuid, callback))

        async def write_gatt_char(self, uuid, data):
            return None

        async def disconnect(self):
            self.disconnected = True

    fake_client = _ConnectClient()

    async def fake_establish_connection(*args, **kwargs):
        return fake_client

    async def fake_get_configuration():
        return None

    async def fake_get_alarms():
        raise asyncio.TimeoutError("alarm preload timeout")

    async def fake_ensure_required_characteristics():
        return None

    connected_events = []

    async def on_connected(instance):
        connected_events.append(instance)

    qingping_instance.eventbus.add_listener(DEVICE_CONNECT, on_connected)

    import custom_components.qingping_alarm_clock.qingping.qingping as qingping_module

    monkeypatch.setattr(qingping_module, "async_ble_device_from_address", lambda *args, **kwargs: object())
    monkeypatch.setattr(qingping_module, "establish_connection", fake_establish_connection)
    monkeypatch.setattr(qingping_instance, "get_configuration", fake_get_configuration)
    monkeypatch.setattr(qingping_instance, "get_alarms", fake_get_alarms)
    monkeypatch.setattr(qingping_instance, "_ensure_required_characteristics", fake_ensure_required_characteristics)

    result = await qingping_instance.connect()
    await asyncio.sleep(0)

    assert result is True
    assert fake_client.disconnected is False
    assert len(fake_client.notify_calls) == 1
    assert len(connected_events) == 1


@pytest.mark.asyncio
async def test_connected_state_tracks_connect_shortcut_and_disconnect(qingping_instance):
    events = []

    async def on_connect(instance):
        events.append(DEVICE_CONNECT)

    async def on_disconnect(instance):
        events.append(DEVICE_DISCONNECT)

    qingping_instance.eventbus.add_listener(DEVICE_CONNECT, on_connect)
    qingping_instance.eventbus.add_listener(DEVICE_DISCONNECT, on_disconnect)

    # Already-connected shortcut path still announces the connection once.
    qingping_instance.client = SimpleNamespace(is_connected=True)
    assert await qingping_instance.connect() is True
    await asyncio.sleep(0)
    assert qingping_instance.connected is True
    assert events == [DEVICE_CONNECT]

    # A second call while still connected must not re-announce.
    assert await qingping_instance.connect() is True
    await asyncio.sleep(0)
    assert events == [DEVICE_CONNECT]

    # The Bleak disconnect callback flips state and announces exactly once.
    qingping_instance._on_disconnect(qingping_instance.client)
    await asyncio.sleep(0)
    assert qingping_instance.connected is False
    assert qingping_instance.client is None
    assert events == [DEVICE_CONNECT, DEVICE_DISCONNECT]


@pytest.mark.asyncio
async def test_failed_connect_does_not_emit_phantom_disconnect(monkeypatch, qingping_instance):
    events = []

    async def on_disconnect(instance):
        events.append(DEVICE_DISCONNECT)

    qingping_instance.eventbus.add_listener(DEVICE_DISCONNECT, on_disconnect)

    import custom_components.qingping_alarm_clock.qingping.qingping as qingping_module

    async def fail_establish(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(qingping_module, "async_ble_device_from_address", lambda *a, **k: object())
    monkeypatch.setattr(qingping_module, "establish_connection", fail_establish)

    assert await qingping_instance.connect() is False
    await asyncio.sleep(0)
    assert qingping_instance.connected is False
    assert events == []


@pytest.mark.asyncio
async def test_alarm_notification_completes_when_stream_ends_at_slot_15(qingping_instance):
    sender = SimpleNamespace(uuid=CFG_READ_CHAR)

    packets = [
        bytes.fromhex("1106000000050300000f1e6001000f000300"),
        bytes.fromhex("1106030003050000ffffffffffffffffffff"),
        bytes.fromhex("110606ffffffffffffffffffffffffffffff"),
        bytes.fromhex("110609ffffffffffffffffffffffffffffff"),
        bytes.fromhex("11060cffffffffffffffffffffffffffffff"),
        bytes.fromhex("11060fffffffffffffffffffffffffffffff"),
    ]

    for packet in packets:
        await qingping_instance._notification_handler(sender, packet)

    assert qingping_instance._alarms_event.is_set() is True
    assert len(qingping_instance.alarms) == ALARM_SLOTS_COUNT


@pytest.mark.asyncio
async def test_alarm_notification_completes_when_stream_ends_early(qingping_instance):
    sender = SimpleNamespace(uuid=CFG_READ_CHAR)

    # Slot 0 and 3 carry data, slot 6 all-empty indicates terminal chunk.
    packets = [
        bytes.fromhex("1106000000050300000f1e6001000f000300"),
        bytes.fromhex("1106030003050000ffffffffffffffffffff"),
        bytes.fromhex("110606ffffffffffffffffffffffffffffff"),
    ]

    for packet in packets:
        await qingping_instance._notification_handler(sender, packet)

    assert qingping_instance._alarms_event.is_set() is True
    assert len(qingping_instance.alarms) == ALARM_SLOTS_COUNT


@pytest.mark.asyncio
async def test_connect_failure_records_reason_and_logs_warning(qingping_instance, monkeypatch, caplog):
    from custom_components.qingping_alarm_clock.qingping import qingping as module

    async def failing_establish_connection(*args, **kwargs):
        raise TimeoutError("proxy did not answer")

    monkeypatch.setattr(module, "async_ble_device_from_address", lambda *a, **k: object())
    monkeypatch.setattr(module, "establish_connection", failing_establish_connection)

    with caplog.at_level("WARNING"):
        assert await qingping_instance.connect() is False

    assert "establish connection" in qingping_instance._last_connect_error
    assert "proxy did not answer" in qingping_instance._last_connect_error
    assert "proxy did not answer" in caplog.text


@pytest.mark.asyncio
async def test_repeated_connect_failures_do_not_spam_warnings(qingping_instance, monkeypatch, caplog):
    from custom_components.qingping_alarm_clock.qingping import qingping as module

    async def failing_establish_connection(*args, **kwargs):
        raise TimeoutError("boom")

    monkeypatch.setattr(module, "async_ble_device_from_address", lambda *a, **k: object())
    monkeypatch.setattr(module, "establish_connection", failing_establish_connection)

    with caplog.at_level("WARNING"):
        for _ in range(3):
            await qingping_instance.connect()

    assert caplog.text.count("failed at 'establish connection'") == 1


def test_unexpected_disconnect_logs_warning(qingping_instance, caplog):
    qingping_instance._connected = True

    with caplog.at_level("WARNING"):
        qingping_instance._on_disconnect(None)

    assert "lost unexpectedly" in caplog.text
    assert qingping_instance.connected is False


def test_expected_disconnect_is_not_a_warning(qingping_instance, caplog):
    qingping_instance._connected = True
    qingping_instance._expected_disconnect = True

    with caplog.at_level("WARNING"):
        qingping_instance._on_disconnect(None)

    assert "lost unexpectedly" not in caplog.text
    assert qingping_instance._expected_disconnect is False


@pytest.mark.asyncio
async def test_connect_if_needed_skips_while_connect_in_progress(qingping_instance, monkeypatch):
    calls = 0

    async def fake_connect():
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(qingping_instance, "connect", fake_connect)

    async with qingping_instance._connect_lock:
        assert await qingping_instance.connect_if_needed() is False

    assert calls == 0


@pytest.mark.asyncio
async def test_connect_if_needed_backs_off_after_failure(qingping_instance, monkeypatch):
    calls = 0

    async def failing_connect():
        nonlocal calls
        calls += 1
        return False

    monkeypatch.setattr(qingping_instance, "connect", failing_connect)

    assert await qingping_instance.connect_if_needed() is False
    assert await qingping_instance.connect_if_needed() is False
    assert await qingping_instance.connect_if_needed() is False

    assert calls == 1

    # Once the backoff has elapsed, it tries again.
    qingping_instance._next_auto_connect = 0.0
    await qingping_instance.connect_if_needed()
    assert calls == 2


@pytest.mark.asyncio
async def test_connect_if_needed_does_not_back_off_after_success(qingping_instance, monkeypatch):
    calls = 0

    async def ok_connect():
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(qingping_instance, "connect", ok_connect)

    assert await qingping_instance.connect_if_needed() is True
    assert await qingping_instance.connect_if_needed() is True
    assert calls == 2


@pytest.mark.asyncio
async def test_user_actions_ignore_auto_connect_backoff(qingping_instance, monkeypatch):
    async def failing_connect():
        return False

    monkeypatch.setattr(qingping_instance, "connect", failing_connect)
    await qingping_instance.connect_if_needed()
    assert qingping_instance._next_auto_connect > 0

    attempts = 0

    async def connect_on_second_try():
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            qingping_instance.client = SimpleNamespace(is_connected=True)
            return True
        return False

    async def no_sleep(_):
        return None

    from custom_components.qingping_alarm_clock.qingping import qingping as module

    monkeypatch.setattr(qingping_instance, "connect", connect_on_second_try)
    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

    await qingping_instance._ensure_connected()
    assert attempts == 2


@pytest.mark.asyncio
async def test_unreachable_device_is_not_an_error_log(qingping_instance, caplog):
    with caplog.at_level("ERROR"):
        assert await qingping_instance.connect() is False

    assert "No adapters can reach" not in caplog.text
    assert qingping_instance._last_connect_error == "no adapter/proxy can reach the device"
