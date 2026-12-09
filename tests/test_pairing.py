"""Pairing and network discovery, with the pymobiledevice3 layer faked out."""

import plistlib

import pytest

from sesame import engine
from sesame.engine import PairingError, pair_over_usb


class FakeMuxDevice:
    def __init__(self, serial, connection_type="USB"):
        self.serial = serial
        self.connection_type = connection_type


class FakeLockdown:
    def __init__(self, record, folder, serial, on_pair=None):
        self.pair_record = record
        self._folder = folder
        self._serial = serial
        self._on_pair = on_pair
        self.paired = 0
        self.saved = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def pair(self):
        self.paired += 1
        self.pair_record = {"WiFiMACAddress": "60:57:c8:92:6f:72"}
        if self._on_pair is not None:
            self._on_pair()

    async def save_pair_record(self):
        self.saved += 1
        if self.pair_record is not None:
            (self._folder / f"{self._serial}.plist").write_bytes(plistlib.dumps(self.pair_record))


@pytest.fixture
def usb(tmp_path, monkeypatch):
    """A device on the cable, with the pair-record folder redirected."""
    import pymobiledevice3.lockdown as lockdown_module
    import pymobiledevice3.usbmux as usbmux_module

    state = {"devices": [FakeMuxDevice("UDID-1")], "record": None, "lockdowns": []}
    monkeypatch.setattr(engine, "pair_record_folder", lambda: tmp_path)

    async def fake_list_devices():
        return state["devices"]

    async def fake_create(serial, **kwargs):
        made = FakeLockdown(state["record"], tmp_path, serial)
        state["lockdowns"].append(made)
        return made

    monkeypatch.setattr(usbmux_module, "list_devices", fake_list_devices)
    monkeypatch.setattr(lockdown_module, "create_using_usbmux", fake_create)
    state["folder"] = tmp_path
    return state


async def test_pairing_needs_a_cable(usb):
    usb["devices"] = []
    with pytest.raises(PairingError, match="USB"):
        await pair_over_usb()


async def test_a_network_device_does_not_count_as_a_cable(usb):
    # usbmuxd also reports Wi-Fi-synced devices; pairing has to be over USB.
    usb["devices"] = [FakeMuxDevice("UDID-1", connection_type="Network")]
    with pytest.raises(PairingError, match="USB"):
        await pair_over_usb()


async def test_an_existing_record_is_copied_rather_than_repaired(usb):
    # The usual case: trusted through Finder, so the record exists already and
    # merely has to be written where Wi-Fi discovery will look.
    usb["record"] = {"WiFiMACAddress": "60:57:c8:92:6f:72"}
    results = await pair_over_usb()

    assert results == [
        {
            "udid": "UDID-1",
            "wifiMac": "60:57:c8:92:6f:72",
            "record": str(usb["folder"] / "UDID-1.plist"),
        }
    ]
    assert usb["lockdowns"][0].paired == 0
    assert usb["lockdowns"][0].saved == 1


async def test_no_record_means_a_real_pairing(usb):
    usb["record"] = None
    results = await pair_over_usb()
    assert usb["lockdowns"][0].paired == 1
    assert results[0]["wifiMac"] == "60:57:c8:92:6f:72"


async def test_a_record_without_a_wifi_mac_is_re_paired(usb):
    # Such a record cannot ever match a Bonjour advertisement, so copying it
    # would report success on something that can never work.
    usb["record"] = {"HostID": "x"}
    await pair_over_usb()
    assert usb["lockdowns"][0].paired == 1


async def test_a_record_that_never_lands_is_an_error(usb, monkeypatch):
    usb["record"] = {"WiFiMACAddress": "60:57:c8:92:6f:72"}

    async def save_nothing(self):
        self.saved += 1

    monkeypatch.setattr(FakeLockdown, "save_pair_record", save_nothing)
    with pytest.raises(PairingError, match="No pairing record"):
        await pair_over_usb()


async def test_every_attached_device_gets_a_record(usb):
    usb["devices"] = [FakeMuxDevice("UDID-1"), FakeMuxDevice("UDID-2")]
    usb["record"] = {"WiFiMACAddress": "60:57:c8:92:6f:72"}
    results = await pair_over_usb()
    assert [entry["udid"] for entry in results] == ["UDID-1", "UDID-2"]


# -- discovery -------------------------------------------------------------


class FakeService:
    def __init__(self, identifier):
        self.remote_identifier = identifier
        self.closed = False

    async def close(self):
        self.closed = True


async def test_discoverable_udids_collects_and_closes(monkeypatch):
    import pymobiledevice3.remote.tunnel_service as tunnel_module

    services = [FakeService("UDID-1"), FakeService("UDID-1"), FakeService("UDID-2")]

    async def fake_services():
        return services

    monkeypatch.setattr(tunnel_module, "get_remote_pairing_tunnel_services", fake_services)
    assert await engine.discoverable_udids() == {"UDID-1", "UDID-2"}
    # Left open, these leak a socket per scan.
    assert all(service.closed for service in services)


async def test_discoverable_udids_survives_a_browse_failure(monkeypatch):
    import pymobiledevice3.remote.tunnel_service as tunnel_module

    async def broken():
        raise OSError("no route to host")

    monkeypatch.setattr(tunnel_module, "get_remote_pairing_tunnel_services", broken)
    assert await engine.discoverable_udids() == set()


async def test_discoverable_udids_gives_up_rather_than_hanging(monkeypatch):
    import asyncio

    import pymobiledevice3.remote.tunnel_service as tunnel_module

    async def never():
        await asyncio.sleep(60)

    monkeypatch.setattr(tunnel_module, "get_remote_pairing_tunnel_services", never)
    assert await engine.discoverable_udids(timeout=-19.9) == set()


def test_device_properties_without_a_handshake():
    class Bare:
        peer_info = None

    assert engine.device_properties(Bare()) == {}


# -- RemotePairing records ---------------------------------------------------


@pytest.fixture
def remote_records(tmp_path, monkeypatch):
    import pymobiledevice3.pair_records as pair_records_module

    monkeypatch.setattr(pair_records_module, "get_home_folder", lambda: tmp_path)
    return tmp_path


def test_records_report_whether_wifi_can_use_them(remote_records):
    (remote_records / "remote_OLD.plist").write_bytes(plistlib.dumps({"public_key": b"k"}))
    (remote_records / "remote_NEW.plist").write_bytes(
        plistlib.dumps({"public_key": b"k", "peer_alt_irk": b"i"})
    )
    (remote_records / "OLD.plist").write_bytes(plistlib.dumps({"WiFiMACAddress": "aa:bb"}))  # lockdown record

    assert engine.remote_pair_records() == {
        "OLD": (remote_records / "remote_OLD.plist", False),
        "NEW": (remote_records / "remote_NEW.plist", True),
    }


def test_the_backup_is_never_read_as_a_record(remote_records):
    # pymobiledevice3 globs remote_*; a backup named that way would come back as a record.
    (remote_records / "stale-remote_UDID-1.bak").write_bytes(plistlib.dumps({"public_key": b"old"}))
    assert engine.remote_pair_records() == {}


@pytest.fixture
def usb_pairing(remote_records, monkeypatch):
    """A device on the cable that pairs when asked; ``behaviour`` decides how."""
    import pymobiledevice3.lockdown as lockdown_module
    import pymobiledevice3.remote.tunnel_service as tunnel_module
    from pymobiledevice3.exceptions import RemotePairingCompletedError

    state = {"behaviour": "pairs", "autopair": None, "record": remote_records / "remote_UDID-1.plist"}

    class FakeLockdown:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    async def fake_create_using_usbmux(serial=None, autopair=True, **kwargs):
        state["autopair"] = autopair
        return FakeLockdown()

    class FakeService:
        @classmethod
        async def create(cls, lockdown):
            return cls()

        async def connect(self, autopair=True):
            if state["behaviour"] == "fails":
                raise ConnectionError("device is locked")
            record = {"public_key": b"new"}
            if state["behaviour"] == "pairs":
                record["peer_alt_irk"] = b"irk"
            state["record"].write_bytes(plistlib.dumps(record))
            raise RemotePairingCompletedError()

        async def close(self):
            pass

    monkeypatch.setattr(lockdown_module, "create_using_usbmux", fake_create_using_usbmux)
    monkeypatch.setattr(tunnel_module, "RemotePairingLockdownService", FakeService)
    return state


async def test_pairing_replaces_a_stale_record(remote_records, usb_pairing):
    usb_pairing["record"].write_bytes(plistlib.dumps({"public_key": b"old"}))

    await engine.pair_for_wifi("UDID-1")

    assert plistlib.loads(usb_pairing["record"].read_bytes())["peer_alt_irk"] == b"irk"
    # No leftover backup, and never a Trust prompt from a background job.
    assert sorted(path.name for path in remote_records.iterdir()) == ["remote_UDID-1.plist"]
    assert usb_pairing["autopair"] is False


async def test_pairing_writes_a_record_where_there_was_none(remote_records, usb_pairing):
    await engine.pair_for_wifi("UDID-1")
    assert engine.remote_pair_records() == {"UDID-1": (usb_pairing["record"], True)}


async def test_a_failed_pairing_puts_the_old_record_back(remote_records, usb_pairing):
    usb_pairing["record"].write_bytes(plistlib.dumps({"public_key": b"old"}))
    usb_pairing["behaviour"] = "fails"

    with pytest.raises(ConnectionError):
        await engine.pair_for_wifi("UDID-1")
    assert plistlib.loads(usb_pairing["record"].read_bytes()) == {"public_key": b"old"}
    assert sorted(path.name for path in remote_records.iterdir()) == ["remote_UDID-1.plist"]


async def test_a_failed_pairing_with_no_record_leaves_none(remote_records, usb_pairing):
    usb_pairing["behaviour"] = "fails"
    with pytest.raises(ConnectionError):
        await engine.pair_for_wifi("UDID-1")
    assert list(remote_records.iterdir()) == []


async def test_a_pairing_that_still_gives_no_alt_irk_says_so(remote_records, usb_pairing):
    usb_pairing["behaviour"] = "pairs-without-irk"
    with pytest.raises(RuntimeError, match="altIRK"):
        await engine.pair_for_wifi("UDID-1")
