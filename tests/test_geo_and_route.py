"""Constant-speed traversal is the behaviour these tests exist to protect."""

import asyncio

import pytest

from sesame import engine
from sesame.engine import RouteRunner
from sesame.geo import Path, bearing, haversine, interpolate, offset

TAIPEI = (25.0330, 121.5654)


class RecordingSession:
    """Stands in for a connected device; records what would have been written."""

    def __init__(self) -> None:
        self.pushes: list[tuple[float, float]] = []

    def push(self, location, heading=0.0) -> None:
        self.pushes.append(location)


def test_path_length_matches_leg_sum():
    a, b, c = TAIPEI, (25.0430, 121.5654), (25.0430, 121.5800)
    path = Path.from_points([a, b, c])
    assert path.length == pytest.approx(haversine(a, b) + haversine(b, c), rel=1e-9)


def test_duplicate_points_are_dropped():
    path = Path.from_points([TAIPEI, TAIPEI, (25.0430, 121.5654)])
    assert len(path.points) == 2


def test_at_clamps_outside_the_path():
    path = Path.from_points([TAIPEI, (25.0430, 121.5654)])
    assert path.at(-100)[0] == pytest.approx(TAIPEI)
    assert path.at(path.length + 500)[0] == pytest.approx(path.points[-1])


def test_at_is_uniform_across_uneven_vertices():
    # A 2 m hop followed by a ~1 km leg: sampling by arc length must not care.
    path = Path.from_points([TAIPEI, (25.03302, 121.5654), (25.0430, 121.5654)])
    step = path.length / 200
    samples = [path.at(i * step)[0] for i in range(201)]
    gaps = [haversine(samples[i], samples[i + 1]) for i in range(len(samples) - 1)]
    assert max(gaps) - min(gaps) < 0.05  # meters


def test_interpolate_midpoint_is_equidistant():
    a, b = TAIPEI, (25.0430, 121.5800)
    middle = interpolate(a, b, 0.5)
    assert haversine(a, middle) == pytest.approx(haversine(middle, b), rel=1e-6)


def test_offset_moves_the_requested_distance():
    moved = offset(TAIPEI, 100.0, 45.0)
    assert haversine(TAIPEI, moved) == pytest.approx(100.0, abs=0.01)
    assert bearing(TAIPEI, moved) == pytest.approx(45.0, abs=0.01)


async def test_route_holds_the_requested_ground_speed():
    session = RecordingSession()
    runner = RouteRunner(session, tick_hz=20)
    await runner.start([TAIPEI, (25.03302, 121.5654), (25.0430, 121.5654)], speed_kmh=36.0)
    await asyncio.sleep(1.0)
    await runner.stop()

    # 36 km/h == 10 m/s; allow one tick of slack at each end.
    assert runner.status.distance_m == pytest.approx(10.0, abs=1.0)
    travelled = haversine(session.pushes[0], session.pushes[-1])
    assert travelled == pytest.approx(10.0, abs=1.0)


async def test_speed_change_applies_without_restart():
    runner = RouteRunner(RecordingSession(), tick_hz=20)
    await runner.start([TAIPEI, (25.0430, 121.5654)], speed_kmh=36.0)
    await asyncio.sleep(0.5)
    runner.set_speed(360.0)
    await asyncio.sleep(0.5)
    await runner.stop()
    # ~5 m at 10 m/s then ~50 m at 100 m/s.
    assert runner.status.distance_m == pytest.approx(55.0, abs=8.0)


async def test_pause_does_not_accumulate_distance():
    runner = RouteRunner(RecordingSession(), tick_hz=20)
    await runner.start([TAIPEI, (25.0430, 121.5654)], speed_kmh=360.0)
    await asyncio.sleep(0.3)
    runner.pause()
    paused_at = runner.status.distance_m
    await asyncio.sleep(0.6)
    assert runner.status.distance_m == paused_at

    runner.resume()
    await asyncio.sleep(0.3)
    await runner.stop()
    # Only the two ~0.3 s running windows count, not the pause between them.
    assert runner.status.distance_m == pytest.approx(60.0, abs=12.0)


async def test_loop_wraps_instead_of_stopping():
    runner = RouteRunner(RecordingSession(), tick_hz=20)
    # ~2.2 m path at 100 m/s wraps many times in well under a second.
    await runner.start([TAIPEI, (25.03302, 121.5654)], speed_kmh=360.0, loop=True)
    await asyncio.sleep(0.5)
    assert runner.status.running
    assert runner.status.distance_m <= runner.status.total_m
    await runner.stop()


async def test_run_ends_at_the_final_vertex():
    session = RecordingSession()
    runner = RouteRunner(session, tick_hz=20)
    end = (25.03302, 121.5654)
    await runner.start([TAIPEI, end], speed_kmh=360.0)
    await asyncio.sleep(0.5)
    assert not runner.status.running
    assert session.pushes[-1] == pytest.approx(end)


# -- device listing --------------------------------------------------------


class FakeRsd:
    """Enough of RemoteServiceDiscoveryService for the naming/transport logic."""

    def __init__(self, udid, name=None, all_values=None, properties=None, product_version="18.0"):
        self.udid = udid
        self.name = name
        self.all_values = all_values or {}
        self.peer_info = {"Properties": properties or {}}
        self.product_version = product_version
        self.closed = False

    async def close(self):
        self.closed = True


def test_device_name_prefers_the_lockdown_name():
    rsd = FakeRsd(
        "UDID-1", all_values={"DeviceName": "Peter 的 iPhone"}, properties={"ProductType": "iPhone16,2"}
    )
    assert engine.device_name(rsd) == "Peter 的 iPhone"


def test_device_name_falls_back_to_model_then_udid():
    # The RSD handshake carries no human name, which is why the UDID used to leak through.
    assert engine.device_name(FakeRsd("UDID-1", properties={"ProductType": "iPhone16,2"})) == "iPhone16,2"
    assert engine.device_name(FakeRsd("UDID-1")) == "UDID-1"


@pytest.mark.parametrize(
    ("interface", "expected"),
    [
        ("usbmux-00008130-001A2B3C-USB", "usb"),
        ("usbmux-00008130-001A2B3C-Network", "wifi"),
        ("mobdev2-00008130-001A2B3C-192.168.1.42", "wifi"),
        ("fe80::1c4d:aeff:fe12:3456%en5", "usb"),
        # A routable address exists only because the device is on the network.
        ("2601:647:4000:20d0:8de:249f:1232:ebd8", "wifi"),
        ("10.0.0.231", "wifi"),
        ("Peters-iPhone.local", "wifi"),
        (None, "unknown"),
    ],
)
def test_transport_of(interface, expected):
    assert engine.transport_of(interface) == expected


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "devices.json"
    monkeypatch.setattr(engine, "STORE_PATH", path)
    return path


async def test_list_devices_names_and_labels_transport(store, monkeypatch):
    rsd = FakeRsd(
        "UDID-1",
        name="usbmux-UDID-1-USB",
        all_values={"DeviceName": "測試機"},
        properties={"ProductType": "iPhone16,2"},
    )

    async def fake_tunneld_devices():
        return [rsd]

    monkeypatch.setattr(engine, "open_tunnels", fake_tunneld_devices)
    devices = await engine.list_devices()

    assert devices == [
        {
            "udid": "UDID-1",
            "name": "測試機",
            "iosVersion": "18.0",
            "productType": "iPhone16,2",
            "transport": "usb",
            "online": True,
        }
    ]
    assert rsd.closed


async def test_open_tunnels_skips_a_tunnel_that_fails_instead_of_dropping_all(monkeypatch):
    connected = []

    class FakeRemote:
        def __init__(self, address, name=None, auxiliary_metadata=None):
            self.name = name
            self.closed = False

        async def connect(self):
            if self.name == "stale":
                # A tunnel whose interface is gone; not a ConnectionError.
                raise OSError(65, "No route to host")
            connected.append(self.name)

        async def close(self):
            self.closed = True

    def fake_tunnels():
        return {
            "UDID-1": [{"tunnel-address": "fd00::1", "tunnel-port": 1, "interface": "stale"}],
            "UDID-2": [{"tunnel-address": "fd00::2", "tunnel-port": 2, "interface": "usbmux-UDID-2-USB"}],
        }

    monkeypatch.setattr(engine, "list_tunnels", fake_tunnels)
    monkeypatch.setattr(engine, "RemoteServiceDiscoveryService", FakeRemote)

    rsds = await engine.open_tunnels()
    assert [rsd.name for rsd in rsds] == ["usbmux-UDID-2-USB"]
    assert connected == ["usbmux-UDID-2-USB"]


async def test_open_tunnels_still_reports_an_unreachable_tunneld(monkeypatch):
    from pymobiledevice3.exceptions import TunneldConnectionError

    def unreachable():
        raise TunneldConnectionError()

    monkeypatch.setattr(engine, "list_tunnels", unreachable)
    with pytest.raises(TunneldConnectionError):
        await engine.open_tunnels()


async def test_list_devices_prefers_usb_over_wifi_for_one_device(store, monkeypatch):
    over_wifi = FakeRsd("UDID-1", name="mobdev2-UDID-1-192.168.1.9", all_values={"DeviceName": "測試機"})
    over_usb = FakeRsd("UDID-1", name="usbmux-UDID-1-USB", all_values={"DeviceName": "測試機"})

    async def fake_tunneld_devices():
        return [over_wifi, over_usb]

    monkeypatch.setattr(engine, "open_tunnels", fake_tunneld_devices)
    devices = await engine.list_devices()
    assert len(devices) == 1
    assert devices[0]["transport"] == "usb"


async def test_remembered_devices_survive_going_offline(store, monkeypatch):
    seen = FakeRsd("UDID-1", name="usbmux-UDID-1-USB", all_values={"DeviceName": "測試機"})

    async def with_device():
        return [seen]

    async def without_device():
        return []

    monkeypatch.setattr(engine, "open_tunnels", with_device)
    await engine.list_devices()

    monkeypatch.setattr(engine, "open_tunnels", without_device)
    devices = await engine.list_devices()

    assert len(devices) == 1
    assert devices[0]["name"] == "測試機"
    assert devices[0]["online"] is False
    assert devices[0]["lastSeen"]


async def test_online_device_is_not_duplicated_by_its_stored_copy(store, monkeypatch):
    seen = FakeRsd("UDID-1", name="usbmux-UDID-1-USB", all_values={"DeviceName": "測試機"})

    async def fake_tunneld_devices():
        return [seen]

    monkeypatch.setattr(engine, "open_tunnels", fake_tunneld_devices)
    await engine.list_devices()
    devices = await engine.list_devices()
    assert [device["udid"] for device in devices] == ["UDID-1"]


def test_unreadable_store_is_treated_as_empty(store):
    store.write_text("{ not json")
    assert engine.load_known_devices() == {}


def test_has_pair_record_sees_a_wifi_capable_record(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "pair_record_folder", lambda: tmp_path)
    assert engine.has_pair_record() is False

    # RemotePairing records live alongside but carry no WiFiMACAddress, so they
    # cannot make Wi-Fi discovery work and must not be counted.
    (tmp_path / "remote_something.plist").write_text("")
    assert engine.has_pair_record() is False

    (tmp_path / "00008130-000479CA0C90001C.plist").write_text("")
    assert engine.has_pair_record() is True


def test_has_pair_record_survives_an_unreadable_folder(monkeypatch):
    def boom():
        raise OSError("no home directory")

    monkeypatch.setattr(engine, "pair_record_folder", boom)
    assert engine.has_pair_record() is False


def test_stored_wifi_macs_reads_only_usable_records(tmp_path, monkeypatch):
    import plistlib

    monkeypatch.setattr(engine, "pair_record_folder", lambda: tmp_path)

    (tmp_path / "UDID-1.plist").write_bytes(plistlib.dumps({"WiFiMACAddress": "0E:98:D2:BB:D3:15"}))
    # RemotePairing records are skipped, and a record with no MAC is useless
    # for matching a Bonjour advertisement.
    (tmp_path / "remote_UDID-2.plist").write_bytes(plistlib.dumps({"WiFiMACAddress": "3e:a2:7c:3c:13:d4"}))
    (tmp_path / "UDID-3.plist").write_bytes(plistlib.dumps({"HostID": "x"}))
    (tmp_path / "UDID-4.plist").write_bytes(b"not a plist")

    # Lower-cased so it can be compared with what Bonjour reports.
    assert engine.stored_wifi_macs() == {"0e:98:d2:bb:d3:15": "UDID-1"}


def test_stored_wifi_macs_survives_a_missing_folder(monkeypatch):
    def boom():
        raise OSError("no home directory")

    monkeypatch.setattr(engine, "pair_record_folder", boom)
    assert engine.stored_wifi_macs() == {}


async def test_advertised_wifi_macs_extracts_and_lowercases(monkeypatch):
    class Advertisement:
        def __init__(self, instance):
            self.instance = instance

    async def fake_browse(timeout):
        return [
            Advertisement("0E:98:D2:BB:D3:15@fe80::1-supportsRP-24"),
            Advertisement("3e:a2:7c:3c:13:d4@fe80::2-supportsRP-24"),
            Advertisement("malformed-instance-without-at"),
        ]

    import pymobiledevice3.bonjour

    monkeypatch.setattr(pymobiledevice3.bonjour, "browse_mobdev2", fake_browse)
    assert await engine.advertised_wifi_macs() == {
        "0e:98:d2:bb:d3:15",
        "3e:a2:7c:3c:13:d4",
    }


@pytest.fixture
def offline_network(monkeypatch):
    """Keep diagnose tests off the real network; each one overrides what it needs."""

    async def nothing():
        return set()

    monkeypatch.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: nothing())
    monkeypatch.setattr(engine, "discoverable_udids", lambda timeout=4.0: nothing())
    # Diagnosis only runs when nothing is working, so no tunnels is the baseline.
    monkeypatch.setattr(engine, "tunneld_tunnel_count", lambda: 0)
    return monkeypatch


@pytest.mark.parametrize(
    ("mac", "private"),
    [
        ("60:57:c8:92:6f:72", False),  # Apple hardware address
        ("0e:98:d2:bb:d3:15", True),  # iOS Private Wi-Fi Address
        ("3e:a2:7c:3c:13:d4", True),
        ("not-a-mac", False),
        ("", False),
    ],
)
def test_is_private_mac(mac, private):
    assert engine.is_private_mac(mac) is private


async def test_diagnose_reports_a_missing_record(offline_network):
    offline_network.setattr(engine, "stored_wifi_macs", dict)

    async def advertising():
        return {"0e:98:d2:bb:d3:15"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    result = await engine.diagnose_wifi()
    assert result["ok"] is False
    assert result["code"] == "no-record"


async def test_diagnose_is_happy_when_a_record_matches(offline_network):
    offline_network.setattr(engine, "stored_wifi_macs", lambda: {"0e:98:d2:bb:d3:15": "UDID-1"})

    async def advertising():
        return {"0e:98:d2:bb:d3:15", "3e:a2:7c:3c:13:d4"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    assert (await engine.diagnose_wifi())["ok"] is True


async def test_diagnose_calls_out_private_addresses(offline_network):
    # The record holds a hardware address, the air carries randomised ones:
    # pairing again writes the same hardware address and changes nothing.
    offline_network.setattr(engine, "stored_wifi_macs", lambda: {"60:57:c8:92:6f:72": "UDID-1"})

    async def advertising():
        return {"0e:98:d2:bb:d3:15", "3e:a2:7c:3c:13:d4"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    result = await engine.diagnose_wifi()
    assert result["ok"] is False
    # Pairing again would write the same hardware address, so the caller must
    # be able to tell this apart from a rotation.
    assert result["code"] == "private-address"


async def test_diagnose_reports_an_empty_network(offline_network):
    offline_network.setattr(engine, "stored_wifi_macs", lambda: {"60:57:c8:92:6f:72": "UDID-1"})

    async def nothing():
        return set()

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: nothing())
    result = await engine.diagnose_wifi()
    assert result["ok"] is False
    assert result["code"] == "nothing-advertised"


async def test_diagnose_suggests_repairing_a_rotated_address(offline_network):
    # Both sides private: the phone rotated, and re-pairing does help.
    offline_network.setattr(engine, "stored_wifi_macs", lambda: {"0e:11:22:33:44:55": "UDID-1"})

    async def advertising():
        return {"3e:a2:7c:3c:13:d4"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    result = await engine.diagnose_wifi()
    assert result["ok"] is False
    assert result["code"] == "rotated-address"


async def test_diagnose_blames_a_stuck_daemon_before_anything_else(offline_network):
    # A device is plainly reachable yet the daemon holds nothing: no amount of
    # pairing advice helps, and it must outrank the MAC checks.
    offline_network.setattr(engine, "stored_wifi_macs", dict)

    async def advertising():
        return set()

    async def reachable():
        return {"UDID-1"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    offline_network.setattr(engine, "discoverable_udids", lambda timeout=4.0: reachable())
    offline_network.setattr(engine, "tunneld_tunnel_count", lambda: 0)

    result = await engine.diagnose_wifi()
    assert result["ok"] is False
    assert result["code"] == "stuck-daemon"


async def test_diagnose_does_not_blame_the_daemon_when_it_holds_tunnels(offline_network):
    offline_network.setattr(engine, "stored_wifi_macs", dict)

    async def advertising():
        return set()

    async def reachable():
        return {"UDID-1"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    offline_network.setattr(engine, "discoverable_udids", lambda timeout=4.0: reachable())
    offline_network.setattr(engine, "tunneld_tunnel_count", lambda: 1)

    assert (await engine.diagnose_wifi())["code"] != "stuck-daemon"


def test_tunneld_tunnel_count_is_none_when_unreachable(monkeypatch):
    from pymobiledevice3.exceptions import TunneldConnectionError

    def unreachable():
        raise TunneldConnectionError()

    monkeypatch.setattr(engine, "list_tunnels", unreachable)
    assert engine.tunneld_tunnel_count() is None


def test_tunneld_tunnel_count_sums_every_interface(monkeypatch):
    # One device advertised on two interfaces still counts as two tunnels.
    monkeypatch.setattr(engine, "list_tunnels", lambda: {"UDID-1": [{}, {}], "UDID-2": [{}]})
    assert engine.tunneld_tunnel_count() == 3


def test_a_slow_tunneld_is_given_longer_than_pymobiledevice3_allows(monkeypatch):
    seen = {}

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, *_):
            return b'{"UDID-1": []}'

    def fake_urlopen(url, timeout):
        seen["timeout"] = timeout
        return Answer()

    monkeypatch.setattr(engine.urllib.request, "urlopen", fake_urlopen)
    assert engine.list_tunnels() == {"UDID-1": []}
    # pymobiledevice3 waits 5 s; tunneld has been measured taking over 10.
    assert seen["timeout"] >= 10


def test_an_unanswering_tunneld_is_reported_as_such(monkeypatch):
    from pymobiledevice3.exceptions import TunneldConnectionError

    def timed_out(url, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(engine.urllib.request, "urlopen", timed_out)
    with pytest.raises(TunneldConnectionError):
        engine.list_tunnels()


async def test_connect_tunnel_prefers_the_cable(monkeypatch):
    tried = []

    class FakeRemote:
        def __init__(self, address, name=None, auxiliary_metadata=None):
            self.name = name

        async def connect(self):
            tried.append(self.name)

        async def close(self):
            pass

    monkeypatch.setattr(
        engine,
        "list_tunnels",
        lambda: {
            "UDID-1": [
                {"tunnel-address": "fd00::1", "tunnel-port": 1, "interface": "mobdev2-UDID-1-192.168.1.9"},
                {"tunnel-address": "fd00::2", "tunnel-port": 2, "interface": "usbmux-UDID-1-USB"},
            ]
        },
    )
    monkeypatch.setattr(engine, "RemoteServiceDiscoveryService", FakeRemote)

    rsd = await engine.connect_tunnel("UDID-1")
    assert rsd.name == "usbmux-UDID-1-USB"
    assert tried == ["usbmux-UDID-1-USB"]
    assert await engine.connect_tunnel("UDID-2") is None


async def test_diagnose_is_satisfied_by_a_working_tunnel(offline_network):
    # Several paths can produce a tunnel. Once one has, auditing the mobdev2
    # MAC is noise: it reports a fault for a route that is not being used.
    offline_network.setattr(engine, "stored_wifi_macs", lambda: {"60:57:c8:92:6f:72": "UDID-1"})

    async def advertising():
        return {"0e:98:d2:bb:d3:15"}

    offline_network.setattr(engine, "advertised_wifi_macs", lambda timeout=3.0: advertising())
    offline_network.setattr(engine, "tunneld_tunnel_count", lambda: 1)

    result = await engine.diagnose_wifi()
    assert result["ok"] is True
    assert result["code"] == "ok"
