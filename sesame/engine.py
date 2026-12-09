"""Persistent location-simulation session and constant-speed route playback.

Two ideas carry this module:

* One DTX channel for the whole session.  ``LocationSimulation`` is opened once
  and every update is a plain ``set()`` on that live channel.  Nothing is torn
  down or rebuilt per coordinate, so rapid updates cost one RPC each instead of
  a fresh RSD + DVT handshake.
* A single-slot coalescing mailbox in front of it.  Producers overwrite the
  pending coordinate rather than queueing, so a fast producer can never
  outrun the device -- it just skips intermediate points.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import plistlib
import random
import time
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path as FilePath

from pymobiledevice3.exceptions import InvalidServiceError, TunneldConnectionError
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.tunneld.api import TUNNELD_DEFAULT_ADDRESS

from sesame.geo import LatLon, Path, offset

logger = logging.getLogger(__name__)

# How long the writer waits between two consecutive DTX writes.  iOS accepts
# updates far faster than this, but there is nothing to gain from it: CoreLocation
# coalesces anyway, and a tighter loop only makes the channel more likely to stall.
MIN_WRITE_INTERVAL = 0.1

# Delays between reconnect attempts. The last one repeats for as long as the
# device stays away: the session never gives up on its own, only a disconnect
# (or connecting somewhere else) ends it.
RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 4.0, 8.0)

# A DTX write that has not returned by now is a stalled channel, not a slow one.
# Without a bound the writer waits on it forever while the status says connected.
WRITE_TIMEOUT = 5.0
# Each step of opening the link: tunnel lookup, DVT handshake, channel open.
OPEN_TIMEOUT = 20.0
# Mounting downloads the image and has it signed by Apple the first time.
MOUNT_TIMEOUT = 180.0
# With nothing new to send, the current coordinate is re-sent this often. A
# link that died while idle is otherwise only noticed at the next move -- and
# on iOS 17+ the device drops a simulated location once its channel is gone.
KEEPALIVE_INTERVAL = 10.0
# tunneld enumerates its tunnels to answer, which has been measured at anywhere
# from 2.5 to over 10 seconds on a busy machine. pymobiledevice3 gives up after
# 5, and a daemon that is merely slow then reads as one holding no tunnels.
TUNNELD_TIMEOUT = 12.0


class State(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    ERROR = "error"


@dataclass
class SessionStatus:
    state: State = State.DISCONNECTED
    udid: str | None = None
    device_name: str | None = None
    ios_version: str | None = None
    location: LatLon | None = None
    heading: float = 0.0
    error: str | None = None
    writes: int = 0
    reconnects: int = 0

    def as_dict(self) -> dict:
        return {
            "state": self.state.value,
            "udid": self.udid,
            "deviceName": self.device_name,
            "iosVersion": self.ios_version,
            "lat": None if self.location is None else self.location[0],
            "lon": None if self.location is None else self.location[1],
            "heading": self.heading,
            "error": self.error,
            "writes": self.writes,
            "reconnects": self.reconnects,
        }


def device_properties(rsd: RemoteServiceDiscoveryService) -> dict:
    """``peer_info["Properties"]`` from the RSD handshake, or an empty dict."""
    if rsd.peer_info is None:
        return {}
    return rsd.peer_info.get("Properties", {})


def device_name(rsd: RemoteServiceDiscoveryService) -> str:
    """The name the user gave the device, e.g. "Peter's iPhone".

    The RSD handshake does *not* carry it -- ``peer_info["Properties"]`` holds
    only identifiers (``UniqueDeviceID``, ``ProductType``, ``OSVersion``, ...).
    The human name comes from the remote lockdown client that ``connect()``
    opens, so it lives in ``all_values``.  An untrusted lockdown may expose
    nothing, hence the walk down to the model and finally the UDID.
    """
    properties = device_properties(rsd)
    return (
        rsd.all_values.get("DeviceName")
        or properties.get("Name")
        or properties.get("ProductType")
        or rsd.udid
    )


def transport_of(interface: str | None) -> str:
    """Classify a tunnel by the interface name tunneld reports for it.

    tunneld keys each tunnel by how it found the device, and that key comes
    back as the ``interface`` field:

    ==========================  =========================================
    ``usbmux-<serial>-USB``     device on the cable, via usbmuxd
    ``usbmux-<serial>-Network`` device over Wi-Fi, via usbmuxd
    ``mobdev2-<udid>-<ip>``     paired device found over Wi-Fi (Bonjour)
    ``fdxx::…`` / ``fe80::…``   USB CDC-NCM interface
    ``<hostname>``              RemotePairing service over Wi-Fi
    ==========================  =========================================
    """
    if not interface:
        return "unknown"
    if interface.startswith("usbmux-"):
        return "usb" if interface.rsplit("-", 1)[-1].lower() == "usb" else "wifi"
    if interface.startswith("mobdev2-"):
        return "wifi"
    # Link-local is what the USB CDC-NCM interface uses. Any other IPv6 is a
    # routable address the device only has because it is on the network.
    if interface.lower().startswith("fe80:"):
        return "usb"
    return "wifi"


def list_tunnels(timeout: float = TUNNELD_TIMEOUT) -> dict[str, list[dict]]:
    """tunneld's table of tunnels, by UDID, without connecting to any of them.

    :raises TunneldConnectionError: tunneld did not answer in time.
    """
    host, port = TUNNELD_DEFAULT_ADDRESS
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/", timeout=timeout) as response:
            tunnels = json.load(response)
    except (OSError, ValueError) as error:
        raise TunneldConnectionError() from error
    return tunnels if isinstance(tunnels, dict) else {}


async def _connect_entry(entry: dict) -> RemoteServiceDiscoveryService | None:
    """An RSD connection over one tunnel tunneld listed, or None if it does not answer."""
    rsd = None
    try:
        rsd = RemoteServiceDiscoveryService(
            (entry["tunnel-address"], entry["tunnel-port"]),
            name=entry.get("interface"),
            auxiliary_metadata=entry.get("auxiliary-metadata"),
        )
        await rsd.connect()
    except Exception as error:
        logger.debug("skipping tunnel %s: %r", entry.get("interface"), error)
        if rsd is not None:
            with contextlib.suppress(Exception):
                await rsd.close()
        return None
    return rsd


async def open_tunnels() -> list[RemoteServiceDiscoveryService]:
    """A connected RSD for every tunnel tunneld holds, skipping any that fail.

    pymobiledevice3's ``get_tunneld_devices`` abandons the whole listing when
    one tunnel fails with anything but a timeout or a refused connection. A
    tunnel whose interface has just gone away answers "no route to host",
    which is enough to make every other device -- the one on the cable
    included -- vanish from the picker with it.

    :raises TunneldConnectionError: tunneld itself is not answering.
    """
    rsds: list[RemoteServiceDiscoveryService] = []
    for entries in (await asyncio.to_thread(list_tunnels)).values():
        for entry in entries:
            rsd = await _connect_entry(entry)
            if rsd is not None:
                rsds.append(rsd)
    return rsds


async def connect_tunnel(udid: str) -> RemoteServiceDiscoveryService | None:
    """An RSD connection to one device, over the cable if it has a tunnel there.

    :returns: None when tunneld holds no tunnel for it that answers.
    :raises TunneldConnectionError: tunneld itself is not answering.
    """
    entries = (await asyncio.to_thread(list_tunnels)).get(udid, [])
    # The cable survives the phone sleeping or roaming between access points.
    for entry in sorted(entries, key=lambda entry: transport_of(entry.get("interface")) != "usb"):
        rsd = await _connect_entry(entry)
        if rsd is not None:
            return rsd
    return None


async def list_devices() -> list[dict]:
    """Devices tunneld currently has a tunnel for, plus ones seen before.

    Devices that are not reachable right now are still listed, marked
    ``online: False``, so a phone that has been connected once stays
    recognisable by name instead of vanishing from the picker.
    """
    rsds = await open_tunnels()
    devices = []
    for rsd in rsds:
        try:
            devices.append(
                {
                    "udid": rsd.udid,
                    "name": device_name(rsd),
                    "iosVersion": rsd.product_version,
                    "productType": device_properties(rsd).get("ProductType"),
                    "transport": transport_of(rsd.name),
                    "online": True,
                }
            )
        finally:
            await rsd.close()

    # tunneld can advertise the same device on several interfaces; prefer the
    # cable, which survives the phone sleeping or roaming between APs.
    unique: dict[str, dict] = {}
    for device in devices:
        existing = unique.get(device["udid"])
        if existing is None or (existing["transport"] != "usb" and device["transport"] == "usb"):
            unique[device["udid"]] = device

    for device in unique.values():
        remember_device(device)

    known = load_known_devices()
    offline = [{**entry, "online": False} for udid, entry in known.items() if udid not in unique]
    offline.sort(key=lambda entry: entry.get("lastSeen", ""), reverse=True)
    return list(unique.values()) + offline


# -- pairing records -------------------------------------------------------


def pair_record_folder() -> FilePath:
    from pymobiledevice3.common import get_home_folder

    return get_home_folder()


def has_pair_record() -> bool:
    """Whether a Wi-Fi-capable pairing record exists.

    Wi-Fi discovery matches the Wi-Fi MAC a device broadcasts over Bonjour
    against ``WiFiMACAddress`` in a stored pairing record. usbmuxd keeps its
    own records elsewhere, so a device can work perfectly over the cable while
    Wi-Fi finds nothing at all -- there is simply nothing to match against.
    """
    try:
        folder = pair_record_folder()
        return any(p for p in folder.glob("*.plist") if not p.name.startswith("remote_"))
    except OSError:
        return False


def stored_wifi_macs() -> dict[str, str]:
    """Wi-Fi MAC to UDID, from the pairing records that carry one."""
    macs: dict[str, str] = {}
    try:
        paths = list(pair_record_folder().glob("*.plist"))
    except OSError:
        return macs
    for path in paths:
        if path.name.startswith("remote_"):
            continue
        try:
            record = plistlib.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        mac = record.get("WiFiMACAddress")
        if mac:
            macs[mac.lower()] = path.stem
    return macs


def is_private_mac(mac: str) -> bool:
    """Whether a MAC is locally administered, i.e. randomised rather than real.

    iOS calls this a "Private Wi-Fi Address". The distinction matters because a
    pairing record stores the *hardware* address the device reports over
    lockdown, while Bonjour carries whatever address it is currently using --
    so with the feature on, the two can never match.
    """
    try:
        first = int(mac.split(":")[0], 16)
    except (ValueError, IndexError):
        return False
    return bool(first & 0b10)


async def advertised_wifi_macs(timeout: float = 3.0) -> set[str]:
    """Wi-Fi MACs currently broadcasting the mobdev2 service on this network."""
    from pymobiledevice3.bonjour import browse_mobdev2

    found: set[str] = set()
    for answer in await browse_mobdev2(timeout=timeout):
        if "@" in answer.instance:
            found.add(answer.instance.split("@", 1)[0].lower())
    return found


def tunneld_tunnel_count() -> int | None:
    """How many tunnels the daemon currently holds, or None if it did not answer.

    None means "could not tell", which callers must not treat as zero: the
    watchdog once restarted a healthy daemon on exactly that confusion.
    """
    try:
        return sum(len(entries) for entries in list_tunnels().values())
    except Exception:
        return None


async def discoverable_udids(timeout: float = 4.0) -> set[str]:
    """Devices reachable on this network, independent of the tunnel daemon.

    Used to tell "nothing is there" apart from "the daemon is not picking up
    what is plainly there", which look identical in the device list.
    """
    from pymobiledevice3.remote.tunnel_service import get_remote_pairing_tunnel_services

    found: set[str] = set()
    try:
        services = await asyncio.wait_for(get_remote_pairing_tunnel_services(), timeout + 20)
    except Exception:
        return found
    for service in services:
        with contextlib.suppress(Exception):
            found.add(service.remote_identifier)
        with contextlib.suppress(Exception):
            await service.close()
    return found


async def diagnose_wifi() -> dict:
    """Why Wi-Fi discovery can or cannot find anything right now.

    Returns a machine-readable ``code`` rather than a message, because the same
    finding has to be phrased for the terminal and for the interface, in
    whichever language the reader chose.

    ==================== ==========================================
    ``ok``               a tunnel exists; nothing to investigate
    ``stuck-daemon``     device reachable, daemon holding no tunnel
    ``no-record``        never paired, so nothing can ever match
    ``nothing-advertised`` no device broadcasting on this network
    ``private-address``  record holds a hardware address, the air
                         carries randomised ones; pairing cannot fix
    ``rotated-address``  both randomised; the device changed address
    ==================== ==========================================
    """
    stored = stored_wifi_macs()
    advertised = await advertised_wifi_macs(4.0)
    reachable = await discoverable_udids()
    tunnels = tunneld_tunnel_count()
    detail = {
        "storedMacs": sorted(stored),
        "advertisedMacs": sorted(advertised),
        "reachableUdids": sorted(reachable),
        "tunnelCount": tunnels,
    }

    if tunnels:
        return {**detail, "ok": True, "code": "ok"}

    if reachable and tunnels == 0:
        return {**detail, "ok": False, "code": "stuck-daemon"}

    if not stored:
        return {**detail, "ok": False, "code": "no-record"}

    if stored.keys() & advertised:
        return {**detail, "ok": True, "code": "ok"}

    if not advertised:
        return {**detail, "ok": False, "code": "nothing-advertised"}

    if any(not is_private_mac(mac) for mac in stored) and all(is_private_mac(mac) for mac in advertised):
        return {**detail, "ok": False, "code": "private-address"}

    return {**detail, "ok": False, "code": "rotated-address"}


async def mount_developer_image(provider: RemoteServiceDiscoveryService) -> None:
    """Mount the Developer Disk Image, which DVT needs and a reboot removes.

    Goes over the RSD tunnel rather than a usbmux lockdown: from iOS 27 the
    image can only be installed that way, and it also works over Wi-Fi.
    """
    from pymobiledevice3.exceptions import AlreadyMountedError
    from pymobiledevice3.services.mobile_image_mounter import auto_mount

    with contextlib.suppress(AlreadyMountedError):
        await auto_mount(provider)


async def usb_udids() -> set[str]:
    """Devices usbmuxd sees on the cable right now, whether or not tunneld does."""
    from pymobiledevice3.usbmux import list_devices as list_mux_devices

    try:
        return {device.serial for device in await list_mux_devices() if device.connection_type == "USB"}
    except Exception:
        return set()


def remote_pair_records() -> dict[str, tuple[FilePath, bool]]:
    """RemotePairing records by UDID: where each one is, and whether Wi-Fi can use it.

    Wi-Fi discovery matches a phone's Bonjour advertisement against the altIRK
    in its record. Records written by older pymobiledevice3 lack it, so such a
    phone is never found over Wi-Fi, however long tunneld keeps looking. Reads
    the records of whoever calls it -- for tunneld's own, that has to be root.
    """
    from pymobiledevice3.pair_records import iter_remote_pair_records_by_identifier
    from pymobiledevice3.remote.tunnel_service import PEER_ALT_IRK_KEY

    records: dict[str, tuple[FilePath, bool]] = {}
    try:
        for identifier, path, record in iter_remote_pair_records_by_identifier():
            records[identifier] = (path, PEER_ALT_IRK_KEY in record)
    except OSError:
        pass
    return records


async def pair_for_wifi(udid: str) -> None:
    """Write a RemotePairing record Wi-Fi can use, by pairing over the cable.

    Pairing over the lockdown connection of a device that already trusts this
    Mac is promptless, so this needs no one at the phone. A stale record is
    moved aside first, because pairing is skipped for as long as it still
    verifies, and put back if pairing fails. The backup's name must not start
    with ``remote_``, or pymobiledevice3 would read it as a record.

    :raises RuntimeError: pairing finished but the device gave no altIRK.
    """
    from pymobiledevice3 import pair_records
    from pymobiledevice3.exceptions import RemotePairingCompletedError
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.remote.tunnel_service import PEER_ALT_IRK_KEY, RemotePairingLockdownService

    record = pair_records.get_home_folder() / (
        f"{pair_records.get_remote_pairing_record_filename(udid)}.{pair_records.PAIRING_RECORD_EXT}"
    )
    backup = record.with_name(f"stale-{record.stem}.bak")
    had_record = record.exists()
    if had_record:
        record.replace(backup)
    try:
        # autopair=False: an untrusted device must not get a Trust prompt from a
        # background job; it fails here instead and the old record comes back.
        lockdown = await create_using_usbmux(serial=udid, autopair=False)
        async with lockdown:
            service = await RemotePairingLockdownService.create(lockdown)
            try:
                await service.connect(autopair=True)
            except RemotePairingCompletedError:
                pass  # the device hangs up once pairing is done
            finally:
                await service.close()
        if not record.exists():
            raise RuntimeError(f"pairing with {udid} wrote no record")
    except BaseException:
        if had_record and not record.exists():
            backup.replace(record)
        raise
    backup.unlink(missing_ok=True)
    if PEER_ALT_IRK_KEY not in plistlib.loads(record.read_bytes()):
        raise RuntimeError(f"{udid} paired but gave no altIRK, so Wi-Fi still cannot match it")


class PairingError(RuntimeError):
    """Pairing could not produce a record Wi-Fi discovery can use.

    ``code`` is ``no-cable`` when there is nothing to pair with, and
    ``unusable-record`` when a record was written but cannot serve Wi-Fi
    discovery.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def pair_over_usb() -> list[dict]:
    """Write a Wi-Fi-capable pairing record for every device on the cable.

    A device trusted through Finder is already paired, and that record lives
    with usbmuxd. Connecting over USB loads it but does not write it to our own
    cache folder -- the only place Wi-Fi discovery looks. So the usual case is
    not pairing at all, it is copying a record we already have to where it can
    be used. Pairing afresh is the fallback for a record carrying no Wi-Fi MAC,
    since one built here always does.

    :raises PairingError: no device on the cable, or the record still lacks a
        Wi-Fi MAC afterwards.
    """
    import plistlib

    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.usbmux import list_devices

    devices = [device for device in await list_devices() if device.connection_type == "USB"]
    if not devices:
        raise PairingError(
            "no-cable",
            "No device found on USB. Pairing has to happen over the cable — "
            "that is exactly what lets Wi-Fi find it afterwards.",
        )

    results = []
    for device in devices:
        lockdown = await create_using_usbmux(serial=device.serial)
        async with lockdown:
            record = lockdown.pair_record
            if record is None or not record.get("WiFiMACAddress"):
                # Needs the trust dialog on the device.
                await lockdown.pair()
            await lockdown.save_pair_record()

        written = pair_record_folder() / f"{device.serial}.plist"
        if not written.exists():
            raise PairingError("unusable-record", f"No pairing record was written at {written}")
        mac = plistlib.loads(written.read_bytes()).get("WiFiMACAddress")
        if not mac:
            raise PairingError(
                "unusable-record",
                f"The record at {written} carries no WiFiMACAddress, so Wi-Fi discovery still cannot work.",
            )
        results.append({"udid": device.serial, "wifiMac": mac, "record": str(written)})
    return results


# -- remembered devices ----------------------------------------------------

STORE_PATH = FilePath.home() / ".sesame" / "devices.json"


def load_known_devices() -> dict[str, dict]:
    """Devices seen in earlier sessions, keyed by UDID."""
    try:
        with STORE_PATH.open() as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember_device(device: dict) -> None:
    """Record a device so it stays in the picker once it goes away."""
    known = load_known_devices()
    known[device["udid"]] = {
        "udid": device["udid"],
        "name": device["name"],
        "iosVersion": device.get("iosVersion"),
        "productType": device.get("productType"),
        "transport": device.get("transport"),
        "lastSeen": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    try:
        STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with STORE_PATH.open("w") as handle:
            json.dump(known, handle, indent=2)
    except OSError as error:
        logger.debug("could not persist known devices: %r", error)


class DeviceSession:
    """Owns the long-lived tunnel + DVT + LocationSimulation triple for one device."""

    def __init__(self, on_change: Callable[[], Awaitable[None]] | None = None) -> None:
        self.status = SessionStatus()
        self._on_change = on_change
        self._rsd: RemoteServiceDiscoveryService | None = None
        self._provider: DvtProvider | None = None
        self._simulation: LocationSimulation | None = None
        self._writer: asyncio.Task | None = None
        # Single-slot mailbox: newest coordinate wins, older pending ones are dropped.
        self._pending: LatLon | None = None
        self._pending_heading: float = 0.0
        self._wakeup = asyncio.Event()
        self._lock = asyncio.Lock()
        self._closing = False

    # -- lifecycle ---------------------------------------------------------

    async def connect(self, udid: str) -> None:
        async with self._lock:
            await self._teardown()
            self._closing = False
            # A coordinate left over from an earlier session must not be the
            # first thing a freshly connected device is told.
            self._pending = None
            self._pending_heading = 0.0
            self._wakeup.clear()
            self.status = SessionStatus(state=State.CONNECTING, udid=udid)
            await self._notify()
            try:
                await self._open(udid)
            except Exception as error:
                self.status.state = State.ERROR
                self.status.error = f"{type(error).__name__}: {error}"
                await self._notify()
                raise
            self.status.state = State.CONNECTED
            self.status.error = None
            self._writer = asyncio.create_task(self._writer_loop(), name="sesame-writer")
            await self._notify()

    async def disconnect(self) -> None:
        async with self._lock:
            self._closing = True
            await self._teardown()
            self.status = SessionStatus(state=State.DISCONNECTED)
            await self._notify()

    async def _open(self, udid: str) -> None:
        await self._open_tunnel(udid)
        try:
            await self._open_dvt()
        except InvalidServiceError:
            # iOS 17+ offers the instruments service only while the Developer
            # Disk Image is mounted, and every reboot unmounts it. The service
            # list is fixed at the RSD handshake, so the tunnel is reopened to
            # see what the mount just added.
            logger.info("instruments service missing on %s; mounting the developer disk image", udid)
            assert self._rsd is not None
            await asyncio.wait_for(mount_developer_image(self._rsd), MOUNT_TIMEOUT)
            await self._close_transport()
            await self._open_tunnel(udid)
            await self._open_dvt()

        simulation = LocationSimulation(self._provider)
        await asyncio.wait_for(simulation.__aenter__(), OPEN_TIMEOUT)
        self._simulation = simulation

    async def _open_tunnel(self, udid: str) -> None:
        rsd = await asyncio.wait_for(connect_tunnel(udid), OPEN_TIMEOUT)
        if rsd is None:
            # tunneld either holds no tunnel for the device or holds one that no
            # longer answers; from here the two are indistinguishable.
            raise RuntimeError(
                f"no tunnel for {udid} that answers. Unlock the phone and replug the cable; "
                "if that does not help: sudo $(which sesame) daemon restart"
            )
        self._rsd = rsd
        self.status.device_name = device_name(rsd)
        self.status.ios_version = rsd.product_version

    async def _open_dvt(self) -> None:
        provider = DvtProvider(self._rsd)
        await asyncio.wait_for(provider.__aenter__(), OPEN_TIMEOUT)
        self._provider = provider

    async def _teardown(self) -> None:
        if self._writer is not None:
            self._writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._writer
            self._writer = None
        await self._close_transport()

    async def _close_transport(self) -> None:
        for resource in (self._simulation, self._provider, self._rsd):
            if resource is None:
                continue
            with contextlib.suppress(Exception):
                if resource is self._rsd:
                    await resource.close()
                else:
                    await resource.__aexit__(None, None, None)
        self._simulation = self._provider = self._rsd = None

    # -- writing -----------------------------------------------------------

    def push(self, location: LatLon, heading: float = 0.0) -> None:
        """Queue a coordinate, replacing any coordinate not yet written."""
        self._pending = location
        self._pending_heading = heading
        self._wakeup.set()

    async def clear(self) -> None:
        """Hand GPS control back to the device."""
        self._pending = None
        if self._simulation is not None:
            await self._simulation.clear()
        self.status.location = None
        await self._notify()

    async def _writer_loop(self) -> None:
        last_write = 0.0
        while True:
            keepalive = False
            try:
                await asyncio.wait_for(self._wakeup.wait(), KEEPALIVE_INTERVAL)
            except TimeoutError:
                if self._pending is None and self.status.location is not None:
                    self._pending = self.status.location
                    self._pending_heading = self.status.heading
                    keepalive = True
            self._wakeup.clear()

            elapsed = time.monotonic() - last_write
            if elapsed < MIN_WRITE_INTERVAL:
                await asyncio.sleep(MIN_WRITE_INTERVAL - elapsed)

            location = self._pending
            if location is None:
                continue
            # Take the freshest value available at the moment we actually write.
            self._pending = None
            heading = self._pending_heading

            try:
                await self._write(location)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("location write failed: %r", error)
                # Keep the coordinate so it is replayed once the link is back,
                # unless something newer arrived while this one was failing.
                if self._pending is None:
                    self._pending = location
                    self._pending_heading = heading
                if not await self._reconnect():
                    return
                continue

            last_write = time.monotonic()
            if keepalive:
                # Nothing changed for the interface; counting these would only
                # make the write counter tick while the device stands still.
                continue
            self.status.location = location
            self.status.heading = heading
            self.status.writes += 1
            await self._notify()

    async def _write(self, location: LatLon) -> None:
        if self._simulation is None:
            raise RuntimeError("not connected")
        await asyncio.wait_for(self._simulation.set(location[0], location[1]), WRITE_TIMEOUT)

    async def _reconnect(self) -> bool:
        """Rebuild the DVT channel in place, keeping the session alive.

        Keeps trying for as long as the device stays away -- a phone that went
        to sleep, roamed, or was unplugged for a moment comes back on its own.
        Returns ``False`` only when the session is being shut down, in which
        case the writer loop exits.
        """
        udid = self.status.udid
        if udid is None or self._closing:
            return False

        self.status.state = State.RECONNECTING
        await self._notify()

        attempt = 0
        while not self._closing:
            delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
            attempt += 1
            await self._close_transport()
            await asyncio.sleep(delay)
            if self._closing:
                return False
            try:
                await self._open(udid)
            except Exception as error:
                logger.warning("reconnect attempt %d failed: %r", attempt, error)
                self.status.error = f"{type(error).__name__}: {error}"
                await self._notify()
                continue
            self.status.state = State.CONNECTED
            self.status.error = None
            self.status.reconnects += 1
            self._wakeup.set()
            await self._notify()
            return True
        return False

    async def _notify(self) -> None:
        """Tell the interface something changed.

        Failures are swallowed: a listener that throws must not take the writer
        task down with it, which would leave a session that looks connected but
        never sends another coordinate.
        """
        if self._on_change is None:
            return
        try:
            await self._on_change()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("status listener failed")


@dataclass
class RouteStatus:
    running: bool = False
    paused: bool = False
    speed_kmh: float = 5.0
    distance_m: float = 0.0
    total_m: float = 0.0
    loop: bool = False
    jitter_m: float = 0.0

    def as_dict(self) -> dict:
        progress = 0.0 if self.total_m <= 0 else min(1.0, self.distance_m / self.total_m)
        return {
            "running": self.running,
            "paused": self.paused,
            "speedKmh": round(self.speed_kmh, 2),
            "distanceM": round(self.distance_m, 1),
            "totalM": round(self.total_m, 1),
            "progress": progress,
            "loop": self.loop,
            "jitterM": self.jitter_m,
            "etaSeconds": self._eta(),
        }

    def _eta(self) -> float | None:
        speed_mps = self.speed_kmh / 3.6
        if not self.running or speed_mps <= 0 or self.loop:
            return None
        return max(0.0, (self.total_m - self.distance_m) / speed_mps)


class RouteRunner:
    """Walks a :class:`Path` at a constant ground speed.

    Position is integrated as ``distance += speed * dt`` on every tick and then
    resolved against the path's arc length, so the speed the device reports is
    the speed that was asked for regardless of how the polyline was drawn --
    two vertices or two thousand.  Changing the speed mid-run takes effect on
    the next tick without restarting anything.
    """

    def __init__(self, session: DeviceSession, tick_hz: float = 10.0) -> None:
        self._session = session
        self._interval = 1.0 / tick_hz
        self._path: Path | None = None
        self._task: asyncio.Task | None = None
        self._resume = asyncio.Event()
        self._resume.set()
        # Paused by hold() rather than by the user, so release() may undo it.
        self._held = False
        self.status = RouteStatus()

    async def start(
        self,
        points: list[LatLon],
        speed_kmh: float,
        loop: bool = False,
        jitter_m: float = 0.0,
    ) -> None:
        await self.stop()
        path = Path.from_points(points)
        if path.length <= 0:
            raise ValueError("route has zero length")
        self._path = path
        self.status = RouteStatus(
            running=True,
            paused=False,
            speed_kmh=max(0.0, speed_kmh),
            distance_m=0.0,
            total_m=path.length,
            loop=loop,
            jitter_m=max(0.0, jitter_m),
        )
        self._resume.set()
        self._task = asyncio.create_task(self._run(), name="sesame-route")

    async def stop(self) -> None:
        self._held = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.status.running = False
        self.status.paused = False

    def pause(self) -> None:
        self._held = False
        if self.status.running:
            self.status.paused = True
            self._resume.clear()

    def resume(self) -> None:
        self._held = False
        if self.status.running:
            self.status.paused = False
            self._resume.set()

    def hold(self) -> None:
        """Pause because the device link is down, not because the user asked.

        Walking on while nothing reaches the device would make it jump ahead
        by however far the route got in the meantime once the link is back.
        """
        if self.status.running and not self.status.paused:
            self.pause()
            self._held = True

    def release(self) -> None:
        """Undo :meth:`hold`; a pause the user chose is left alone."""
        if self._held:
            self.resume()

    def set_speed(self, speed_kmh: float) -> None:
        self.status.speed_kmh = max(0.0, speed_kmh)

    def seek(self, fraction: float) -> None:
        if self._path is not None:
            self.status.distance_m = max(0.0, min(1.0, fraction)) * self._path.length

    async def _run(self) -> None:
        try:
            await self._traverse()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Anything unexpected would otherwise leave the interface showing a
            # route that is still advancing while nothing moves.
            logger.exception("route stopped unexpectedly")
            self.status.running = False
            raise

    async def _traverse(self) -> None:
        assert self._path is not None
        path = self._path
        previous = time.monotonic()

        # Emit the starting point immediately so the device jumps to the route
        # head instead of waiting out the first tick.
        location, heading = path.at(0.0)
        self._session.push(self._jittered(location), heading)

        while True:
            await asyncio.sleep(self._interval)

            if not self._resume.is_set():
                await self._resume.wait()
                # Time spent paused must not count as travelled distance, so the
                # clock restarts rather than resuming from the pre-pause stamp.
                previous = time.monotonic()
                continue

            now = time.monotonic()
            dt = now - previous
            previous = now

            self.status.distance_m += (self.status.speed_kmh / 3.6) * dt

            if self.status.distance_m >= path.length:
                if self.status.loop:
                    self.status.distance_m = math.fmod(self.status.distance_m, path.length)
                else:
                    self.status.distance_m = path.length
                    location, heading = path.at(path.length)
                    self._session.push(location, heading)
                    self.status.running = False
                    return

            location, heading = path.at(self.status.distance_m)
            self._session.push(self._jittered(location), heading)

    def _jittered(self, location: LatLon) -> LatLon:
        if self.status.jitter_m <= 0:
            return location
        return offset(
            location,
            random.uniform(0.0, self.status.jitter_m),
            random.uniform(0.0, 360.0),
        )
