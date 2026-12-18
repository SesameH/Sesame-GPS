"""Entry point: ``uv run sesame`` / ``python -m sesame``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import math
import os
import plistlib
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

import uvicorn
from pymobiledevice3.tunneld.api import TUNNELD_DEFAULT_ADDRESS

from sesame import __version__
from sesame.engine import (
    discoverable_udids,
    pair_for_wifi,
    pair_record_folder,
    remote_pair_records,
    tunneld_tunnel_count,
    usb_udids,
)
from sesame.server import create_app

LAUNCHD_LABEL = "com.sesame.tunneld"
LAUNCHD_PLIST = Path("/Library/LaunchDaemons") / f"{LAUNCHD_LABEL}.plist"
LAUNCHD_LOG = "/var/log/sesame-tunneld.log"

WATCHDOG_LABEL = "com.sesame.watchdog"
WATCHDOG_PLIST = Path("/Library/LaunchDaemons") / f"{WATCHDOG_LABEL}.plist"
WATCHDOG_LOG = "/var/log/sesame-watchdog.log"
WATCHDOG_INTERVAL = 60
# Restarting cannot help more often than the daemon takes to find a device, and
# a tighter loop would just churn.
WATCHDOG_COOLDOWN = 300
WATCHDOG_STAMP = Path("/var/tmp/sesame-watchdog.stamp")
# What the watchdog found on its last pass. It runs as root and sees root's
# pairing records, which doctor -- run as the user -- cannot read itself.
WATCHDOG_STATUS = Path("/var/tmp/sesame-watchdog.json")
# How often one phone's stale pairing record is retried. Short, because the
# usual reason it fails is a locked phone that is about to be unlocked.
REPAIR_COOLDOWN = 120
# How long a "no tunnels" finding has to hold before it counts as stuck.
WATCHDOG_CONFIRM_SECONDS = 10

# Every Python process sesame starts as root runs out of the user's own install;
# see sesame._no_bytecode_as_root for why it must not write bytecode there.
ROOT_ENVIRONMENT = {"PYTHONDONTWRITEBYTECODE": "1"}

TUNNELD_STARTUP_TIMEOUT = 30.0
# The daemon enumerates its tunnels to answer, which on a busy machine has been
# measured at anywhere from 2.5 to over 10 seconds. Anything tighter reports a
# perfectly healthy daemon as dead.
TUNNELD_PROBE_TIMEOUT = 12.0


def pymobiledevice3_path() -> str | None:
    """The ``pymobiledevice3`` console script, preferring the one in this venv."""
    alongside = Path(sys.executable).parent / "pymobiledevice3"
    if alongside.exists():
        return str(alongside)
    return shutil.which("pymobiledevice3")


def tunneld_is_up(timeout: float = TUNNELD_PROBE_TIMEOUT, attempts: int = 2) -> bool:
    """Whether the tunnel daemon answers.

    Retried, because a single slow answer being read as "not running" makes
    everything downstream wrong: serve starts a second daemon and asks for a
    password, and the watchdog decides a stuck daemon is a dead one.
    """
    host, port = TUNNELD_DEFAULT_ADDRESS
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/", timeout=timeout):
                return True
        except (urllib.error.URLError, OSError):
            if attempt + 1 < attempts:
                time.sleep(0.5)
    return False


def applescript_string(value: str) -> str:
    """Quote a value for embedding in an AppleScript double-quoted literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def ensure_tunneld(gui_sudo: bool = False) -> bool:
    """Start tunneld if it is not already answering.

    tunneld needs root to create the tun interface, so this shells out through
    ``sudo`` and daemonizes it. It deliberately outlives sesame: the tunnel is
    shared, slow to rebuild, and losing it on every app restart is exactly the
    friction this avoids.

    :param gui_sudo: ask for the password through the macOS authentication
        dialog instead of the terminal. Used by the ``.app`` bundle, which has
        no tty to prompt on.
    """
    if tunneld_is_up():
        return True

    executable = pymobiledevice3_path()
    if executable is None:
        print("找不到 pymobiledevice3 執行檔。請先 `uv sync`。", file=sys.stderr)
        return False

    if gui_sudo:
        print("tunneld 沒在跑，跳出授權對話框啟動…", flush=True)
        # Two levels of quoting: shlex for the shell that `do shell script`
        # spawns, then AppleScript escaping for the literal it sits inside. A
        # pipx install lives under the home directory, so an account name with
        # a space in it splits the path without the first one.
        command = f"PYTHONDONTWRITEBYTECODE=1 {shlex.quote(executable)} remote tunneld --daemonize"
        launch = [
            "osascript",
            "-e",
            f'do shell script "{applescript_string(command)}" with administrator privileges',
        ]
    elif not sys.stdin.isatty():
        print(
            "tunneld 沒在跑，而且這裡不是終端機，沒辦法問 sudo 密碼。\n"
            f"請先自己開：sudo {executable} remote tunneld",
            file=sys.stderr,
        )
        return False
    else:
        print("tunneld 沒在跑，正在用 sudo 啟動（會問你密碼，只問這一次）…", flush=True)
        # sudo resets the environment, so the variable has to go through env.
        launch = [
            "sudo",
            "/usr/bin/env",
            "PYTHONDONTWRITEBYTECODE=1",
            executable,
            "remote",
            "tunneld",
            "--daemonize",
        ]

    try:
        subprocess.run(launch, capture_output=gui_sudo, text=True, check=True)
    except subprocess.CalledProcessError as error:
        # osascript reports a cancelled password prompt as -128 on stderr; with
        # no terminal to read, that has to become a dialog or it is invisible.
        detail = (error.stderr or "").strip() or str(error)
        if "-128" in detail:
            detail = "授權被取消。"
        alert(f"啟動 tunneld 失敗。\n\n{detail}", gui_sudo)
        return False
    except KeyboardInterrupt:
        print("啟動 tunneld 被中斷。", file=sys.stderr)
        return False

    deadline = time.monotonic() + TUNNELD_STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        if tunneld_is_up():
            print("tunneld 起來了。", flush=True)
            return True
        time.sleep(0.5)

    alert(
        f"tunneld 啟動後 {TUNNELD_STARTUP_TIMEOUT:.0f} 秒內沒有回應。\n\n"
        f"看看 {APP_LOG.replace('$HOME', str(Path.home()))} 有沒有線索。",
        gui_sudo,
    )
    return False


# -- launchd daemon --------------------------------------------------------


# Waits between bootstrap attempts, about fifteen seconds in all.
LAUNCHD_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0)


def launchd_replace(label: str, plist: Path) -> subprocess.CompletedProcess:
    """Replace whatever is registered as ``label`` with ``plist``.

    ``bootout`` returns before launchd has finished taking the old job down --
    tunneld closes each of its tunnels first, which takes a moment -- and a
    ``bootstrap`` issued in that window fails with "5: Input/output error".
    So bootstrap is retried until the old job is gone.
    """
    # Fails harmlessly when nothing is registered.
    subprocess.run(["launchctl", "bootout", f"system/{label}"], capture_output=True, check=False)
    command = ["launchctl", "bootstrap", "system", str(plist)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    for delay in LAUNCHD_RETRY_DELAYS:
        if result.returncode == 0:
            break
        time.sleep(delay)
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    return result


def daemon_install(watchdog: bool = True) -> int:
    """Install tunneld as a LaunchDaemon so it survives reboots.

    :param watchdog: also install a second daemon that notices tunneld getting
        stuck and restarts it, which otherwise needs a password every time.
    """
    if os.geteuid() != 0:
        print(f"要 root。請跑：sudo {sys.argv[0]} daemon install", file=sys.stderr)
        return 1

    executable = pymobiledevice3_path()
    if executable is None:
        print("找不到 pymobiledevice3 執行檔。", file=sys.stderr)
        return 1

    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [executable, "remote", "tunneld"],
        "EnvironmentVariables": ROOT_ENVIRONMENT,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": LAUNCHD_LOG,
        "StandardErrorPath": LAUNCHD_LOG,
    }
    with LAUNCHD_PLIST.open("wb") as handle:
        plistlib.dump(plist, handle)
    LAUNCHD_PLIST.chmod(0o644)

    result = launchd_replace(LAUNCHD_LABEL, LAUNCHD_PLIST)
    if result.returncode != 0:
        print(
            f"launchctl bootstrap 失敗（代碼 {result.returncode}）：{result.stderr.strip()}", file=sys.stderr
        )
        return result.returncode

    print(f"已安裝 {LAUNCHD_PLIST}。tunneld 現在開機就會自己跑，log 在 {LAUNCHD_LOG}。")

    if not watchdog:
        return 0
    return _install_watchdog()


def _install_watchdog() -> int:
    executable = Path(sys.executable).parent / "sesame"
    if not executable.exists():
        print(f"找不到 {executable}，跳過看門狗。", file=sys.stderr)
        return 1

    plist = {
        "Label": WATCHDOG_LABEL,
        "ProgramArguments": [str(executable), "daemon", "watchdog"],
        "EnvironmentVariables": ROOT_ENVIRONMENT,
        "RunAtLoad": True,
        "StartInterval": WATCHDOG_INTERVAL,
        "StandardOutPath": WATCHDOG_LOG,
        "StandardErrorPath": WATCHDOG_LOG,
    }
    with WATCHDOG_PLIST.open("wb") as handle:
        plistlib.dump(plist, handle)
    WATCHDOG_PLIST.chmod(0o644)

    result = launchd_replace(WATCHDOG_LABEL, WATCHDOG_PLIST)
    if result.returncode != 0:
        print(f"看門狗 bootstrap 失敗（代碼 {result.returncode}）：{result.stderr.strip()}", file=sys.stderr)
        return result.returncode

    print(f"已安裝看門狗。每 {WATCHDOG_INTERVAL} 秒檢查一次，tunneld 卡住就自動重啟，log 在 {WATCHDOG_LOG}。")
    return 0


def daemon_start() -> int:
    """Run tunneld in the foreground.

    For people who would rather manage the daemon themselves than let ``serve``
    start it. The point of routing it through here is that the
    ``pymobiledevice3`` console script lives inside whatever environment sesame
    was installed into -- for a pipx or uv install that is not on ``PATH``, so
    there is otherwise no obvious command to type.
    """
    executable = pymobiledevice3_path()
    if executable is None:
        print("找不到 pymobiledevice3 執行檔。", file=sys.stderr)
        return 1
    if os.geteuid() != 0:
        print(f"要 root。請跑：sudo {sys.argv[0]} daemon start", file=sys.stderr)
        return 1
    return subprocess.run([executable, "remote", "tunneld"], check=False).returncode


def daemon_restart() -> int:
    """Stop any running tunnel daemon and start a fresh one.

    tunneld tries each discovered address once and keeps the failed attempt in
    its table, so it stops retrying that address for the life of the process.
    A long-running daemon can end up holding no tunnels at all while devices
    are plainly reachable; restarting is the only way out.
    """
    if os.geteuid() != 0:
        print(f"要 root。請跑：sudo {sys.argv[0]} daemon restart", file=sys.stderr)
        return 1

    if LAUNCHD_PLIST.exists():
        # launchd owns this one. Killing it by hand and starting another would
        # race KeepAlive, which respawns its own copy onto the same port.
        subprocess.run(["launchctl", "kickstart", "-k", f"system/{LAUNCHD_LABEL}"], check=False)
        return _wait_for_restarted_tunneld()

    subprocess.run(["pkill", "-f", "remote tunneld"], check=False, capture_output=True)
    for _ in range(20):
        if not tunneld_is_up():
            break
        time.sleep(0.25)

    executable = pymobiledevice3_path()
    if executable is None:
        print("找不到 pymobiledevice3 執行檔。", file=sys.stderr)
        return 1

    subprocess.run([executable, "remote", "tunneld", "--daemonize"], check=False)
    return _wait_for_restarted_tunneld()


def _wait_for_restarted_tunneld() -> int:
    deadline = time.monotonic() + TUNNELD_STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        if tunneld_is_up():
            print("tunneld 重啟完成。", flush=True)
            return 0
        time.sleep(0.5)

    print("tunneld 重啟後沒有回應。", file=sys.stderr)
    return 1


def _restarted_recently() -> bool:
    try:
        age = time.time() - WATCHDOG_STAMP.stat().st_mtime
    except OSError:
        return False
    return age < WATCHDOG_COOLDOWN


def read_watchdog_status() -> dict:
    try:
        data = json.loads(WATCHDOG_STATUS.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def ensure_wifi_pairings() -> None:
    """Give every phone on the cable a RemotePairing record Wi-Fi can use.

    tunneld finds phones over Wi-Fi by those records, and nothing else ever
    writes them where it looks -- root's home, since it runs as root. A record
    from older pymobiledevice3 is no better than none. Plugging the phone in is
    all it takes: the next pass pairs it, without a prompt. Records still
    stale afterwards are written down for doctor.
    """
    records = remote_pair_records()
    usable = {udid for udid, (_, ok) in records.items() if ok}
    attempts = read_watchdog_status().get("repairAttempts", {})
    now = time.time()
    for udid in sorted(asyncio.run(usb_udids()) - usable):
        if now - attempts.get(udid, 0) < REPAIR_COOLDOWN:
            continue
        attempts[udid] = now
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            asyncio.run(pair_for_wifi(udid))
        except Exception as error:
            print(f"{stamp} could not pair {udid} for Wi-Fi: {type(error).__name__}: {error}", flush=True)
        else:
            print(f"{stamp} paired {udid} for Wi-Fi", flush=True)

    records = remote_pair_records()
    usable = {udid for udid, (_, ok) in records.items() if ok}
    status = {
        "checkedAt": datetime.now().isoformat(timespec="seconds"),
        "staleRemotePairings": sorted(udid for udid, (_, ok) in records.items() if not ok),
        "repairAttempts": {udid: when for udid, when in attempts.items() if udid not in usable},
    }
    with contextlib.suppress(OSError):
        WATCHDOG_STATUS.write_text(json.dumps(status))
        WATCHDOG_STATUS.chmod(0o644)


def _holds_tunnels_or_cannot_tell() -> bool:
    # Restarting kills every tunnel tunneld holds, so it needs a definite zero:
    # a daemon too busy to answer in time is not a daemon holding nothing.
    count = tunneld_tunnel_count()
    return count is None or count > 0


def daemon_watchdog() -> int:
    """One pass of the stuck-daemon check, run by launchd rather than by hand.

    tunneld tries each address it discovers once and keeps the failed attempt,
    so it never retries and can sit holding nothing while a device is plainly
    reachable. Restarting is the only way out, and noticing needs to happen
    without a person watching.
    """
    # First, and regardless of how tunneld is doing: the phone is most likely
    # on the cable exactly when tunneld is fine, holding a USB tunnel for it.
    try:
        ensure_wifi_pairings()
    except Exception as error:
        print(f"pairing check failed: {type(error).__name__}: {error}", flush=True)

    if not tunneld_is_up():
        return 0  # KeepAlive covers a daemon that actually died
    if _holds_tunnels_or_cannot_tell():
        return 0
    if _restarted_recently():
        return 0
    # The cable is checked first: it is instant, where browsing the network
    # takes seconds. A phone on USB that tunneld has no tunnel for is the
    # same stuck daemon as one on Wi-Fi.
    reachable = asyncio.run(usb_udids()) or asyncio.run(discoverable_udids())
    if not reachable:
        return 0  # nothing to reach, so nothing is wrong
    # A phone plugged in a moment ago is reachable before tunneld has finished
    # building its tunnel. Stuck means still nothing after giving it time.
    time.sleep(WATCHDOG_CONFIRM_SECONDS)
    if _holds_tunnels_or_cannot_tell():
        return 0

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(
        f"{stamp} tunneld holds no tunnels with {', '.join(sorted(reachable))} reachable; restarting",
        flush=True,
    )
    with contextlib.suppress(OSError):
        WATCHDOG_STAMP.parent.mkdir(parents=True, exist_ok=True)
        WATCHDOG_STAMP.touch()
    return daemon_restart()


def daemon_uninstall() -> int:
    if os.geteuid() != 0:
        print(f"要 root。請跑：sudo {sys.argv[0]} daemon uninstall", file=sys.stderr)
        return 1

    for label, plist in ((LAUNCHD_LABEL, LAUNCHD_PLIST), (WATCHDOG_LABEL, WATCHDOG_PLIST)):
        subprocess.run(["launchctl", "bootout", f"system/{label}"], capture_output=True, check=False)
        plist.unlink(missing_ok=True)
    # Left behind, doctor would keep reporting what a watchdog that no longer
    # runs found long ago.
    WATCHDOG_STATUS.unlink(missing_ok=True)
    print(f"已移除 {LAUNCHD_LABEL} 與 {WATCHDOG_LABEL}。")
    return 0


def daemon_status() -> int:
    installed = LAUNCHD_PLIST.exists()
    print(f"LaunchDaemon: {'已安裝' if installed else '未安裝'}（{LAUNCHD_PLIST}）")
    print(
        f"看門狗:       {'已安裝' if WATCHDOG_PLIST.exists() else '未安裝'}（每 {WATCHDOG_INTERVAL} 秒檢查）"
    )
    print(
        f"tunneld:      {'有回應' if tunneld_is_up() else '沒有回應'}"
        f"（http://{TUNNELD_DEFAULT_ADDRESS[0]}:{TUNNELD_DEFAULT_ADDRESS[1]}）"
    )
    return 0


# -- pairing ---------------------------------------------------------------


def doctor() -> int:
    """Report whether everything Wi-Fi discovery depends on is in place.

    Each of these fails in the same way from the outside -- an empty device
    list -- so the point is to say which one it is.
    """
    import asyncio

    from sesame.engine import diagnose_wifi, tunneld_tunnel_count

    problems = 0

    # The first thing to know about a report from someone else's machine.
    print(f"· sesame {__version__}")

    if tunneld_is_up():
        print("✓ tunneld 有回應")
    else:
        problems += 1
        print("✗ tunneld 沒在跑。開 Sesame 會自動啟動，或跑 sudo sesame daemon start")

    if LAUNCHD_PLIST.exists():
        print("✓ LaunchDaemon 已安裝，Mac 重開機後 tunneld 會自己起來")
    else:
        print("· LaunchDaemon 未安裝：Mac 每次重開機都要重新授權一次")
        print("  裝起來就不用再輸密碼：sudo sesame daemon install")

    for udid in read_watchdog_status().get("staleRemotePairings", []):
        problems += 1
        print(f"✗ {udid} 的 WiFi 配對記錄是舊格式，WiFi 永遠對不上它")
        print("  插上 USB 並解鎖手機，看門狗一兩分鐘內會自動重新配對（不會跳信任視窗）")

    tunnels = tunneld_tunnel_count()
    if tunnels is not None:
        print(f"· tunneld 目前持有 {tunnels} 個 tunnel")

    if tunnels:
        # Several paths can produce a tunnel; the one that did is not worth
        # auditing further, and the mobdev2 MAC check below would only confuse.
        print("✓ WiFi 探索正常運作")
        return 1 if problems else 0

    finding = asyncio.run(diagnose_wifi())
    if finding["ok"]:
        print("✓ WiFi 探索正常運作")
        return 1 if problems else 0

    problems += 1
    stored = ", ".join(finding["storedMacs"]) or "（無）"
    advertised = ", ".join(finding["advertisedMacs"]) or "（無）"

    if finding["code"] == "stuck-daemon":
        print(f"✗ 網路上找得到裝置（{', '.join(finding['reachableUdids'])}）但 tunneld 一個 tunnel 都沒有")
        print("  它卡住了。重啟：sudo sesame daemon restart")
    elif finding["code"] == "no-record":
        print(f"✗ 沒有配對記錄（{pair_record_folder()}）—— WiFi 一定找不到裝置")
        print("  插上 USB 跑一次：sesame pair")
    elif finding["code"] == "nothing-advertised":
        print("✗ 這個網路上沒有裝置在廣播")
        print("  解鎖手機，並確認它跟這台電腦在同一個 WiFi。")
    elif finding["code"] == "private-address":
        print("✗ 配對記錄跟正在廣播的位址對不上")
        print(f"  記錄裡：{stored}")
        print(f"  廣播中：{advertised}")
        print("  記錄存的是真實硬體位址，廣播的全是私人位址 —— 重新配對沒有用。")
        print("  手機上：設定 → WiFi → 網路旁的 ⓘ → 私人 WiFi 位址 → 關閉，再重新連線")
    else:
        print("✗ 配對記錄跟正在廣播的位址對不上，手機換過位址了")
        print(f"  記錄裡：{stored}")
        print(f"  廣播中：{advertised}")
        print("  插上 USB 重新配對一次：sesame pair")

    return 1 if problems else 0


def pair() -> int:
    """Write the pairing record Wi-Fi discovery needs, from a device on the cable."""
    import asyncio

    from sesame.engine import PairingError, pair_over_usb

    try:
        results = asyncio.run(pair_over_usb())
    except PairingError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception as error:
        print(f"配對失敗：{type(error).__name__}: {error}", file=sys.stderr)
        return 1

    for result in results:
        print(f"✓ {result['udid']}")
        print(f"  記錄：{result['record']}")
        print(f"  WiFi MAC：{result['wifiMac']}")
    print("可以拔線了。跑 sesame doctor 確認。")
    return 0


def setup(build_app: bool = True) -> int:
    """Do everything a fresh machine needs, in one command.

    Only the daemon install needs root, so that single step is re-run through
    ``sudo`` rather than making the whole command privileged. ``sys.argv[0]``
    is an absolute path, which matters because ``sudo`` resets ``PATH`` and
    would not find the command by name.
    """
    import asyncio

    from sesame.engine import PairingError, pair_over_usb

    failures = 0

    print("1/3  安裝 tunnel daemon 與看門狗（需要密碼）…", flush=True)
    if os.geteuid() == 0:
        code = daemon_install()
    else:
        code = subprocess.run(["sudo", sys.argv[0], "daemon", "install"], check=False).returncode
    if code != 0:
        failures += 1
        print("     失敗。之後可以自己跑：sudo $(which sesame) daemon install", file=sys.stderr)

    if build_app:
        print("2/3  產生 Sesame.app…", flush=True)
        destination = Path.home() / "Applications"
        destination.mkdir(parents=True, exist_ok=True)
        if app_build(destination, port=8765) != 0:
            failures += 1
    else:
        print("2/3  跳過 .app", flush=True)

    print("3/3  配對…", flush=True)
    try:
        for result in asyncio.run(pair_over_usb()):
            print(f"     ✓ {result['udid']}  WiFi MAC {result['wifiMac']}")
    except PairingError:
        print("     沒有裝置插在 USB 上。之後插上線跑一次 sesame pair，WiFi 才找得到它。")
    except Exception as error:
        failures += 1
        print(f"     配對失敗：{type(error).__name__}: {error}", file=sys.stderr)

    print()
    if failures:
        print(f"完成，但有 {failures} 個步驟失敗。跑 sesame doctor 看細節。", file=sys.stderr)
        return 1
    print("好了。開 Sesame.app，或跑 sesame --open。")
    return 0


# -- .app bundle -----------------------------------------------------------

APP_NAME = "Sesame"
APP_BUNDLE_ID = "com.sesame.app"
APP_LOG = "$HOME/Library/Logs/sesame.log"

LAUNCHER_TEMPLATE = """#!/bin/bash
# Generated by `sesame app build`. Rebuild after moving the project.
exec >>"{log}" 2>&1
echo "--- $(date '+%Y-%m-%d %H:%M:%S') 啟動 sesame"
exec {executable} serve --open --gui-sudo --quit-on-close
"""


# macOS wants every one of these; iconutil rejects an incomplete iconset.
ICONSET_FILES = (
    (16, "icon_16x16.png"),
    (32, "icon_16x16@2x.png"),
    (32, "icon_32x32.png"),
    (64, "icon_32x32@2x.png"),
    (128, "icon_128x128.png"),
    (256, "icon_128x128@2x.png"),
    (256, "icon_256x256.png"),
    (512, "icon_256x256@2x.png"),
    (512, "icon_512x512.png"),
    (1024, "icon_512x512@2x.png"),
)

# Inside the package so it survives an install, not just a source checkout.
DEFAULT_ICON = Path(__file__).parent / "assets" / "icon.png"

# Apple's macOS icon grid: the artwork fills 824 of a 1024 canvas, the rest is
# transparent margin. Matching it is what makes an icon sit at the same visual
# size as everything else in the Dock.
ICON_CONTENT_RATIO = 824 / 1024
# macOS corners are a superellipse, not a rounded rectangle; n=5 is the shape
# Apple's own icons follow.
SQUIRCLE_EXPONENT = 5.0


def squircle_mask(size: int, supersample: int = 4):
    """An antialiased macOS-style rounded-corner mask.

    Drawn as a polygon at several times the target resolution and scaled down,
    which is both far faster than testing the superellipse per pixel and gives
    the corners clean antialiasing.
    """
    from PIL import Image, ImageDraw

    resolution = size * supersample
    radius = resolution / 2
    points = []
    for step in range(720):
        angle = 2 * math.pi * step / 720
        cosine, sine = math.cos(angle), math.sin(angle)
        x = math.copysign(abs(cosine) ** (2 / SQUIRCLE_EXPONENT), cosine)
        y = math.copysign(abs(sine) ** (2 / SQUIRCLE_EXPONENT), sine)
        points.append((radius + x * (radius - 1), radius + y * (radius - 1)))

    mask = Image.new("L", (resolution, resolution), 0)
    ImageDraw.Draw(mask).polygon(points, fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def write_iconset(source: Path, iconset: Path, rounded: bool = True) -> None:
    """Fill an ``.iconset`` directory with every size macOS asks for.

    Scaling is nearest-neighbour on purpose: the icon is pixel art, and every
    smooth filter (``sips`` included) turns its hard edges into mush. The
    corner mask is the one thing that *is* antialiased -- a hard-edged
    superellipse would look ragged at small sizes.
    """
    from PIL import Image, ImageChops

    with Image.open(source) as image:
        square = image.convert("RGBA")
        for size, name in ICONSET_FILES:
            if not rounded:
                square.resize((size, size), Image.Resampling.NEAREST).save(iconset / name)
                continue

            inner = max(1, round(size * ICON_CONTENT_RATIO))
            art = square.resize((inner, inner), Image.Resampling.NEAREST)
            art.putalpha(ImageChops.multiply(art.getchannel("A"), squircle_mask(inner)))

            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            offset = (size - inner) // 2
            canvas.paste(art, (offset, offset))
            canvas.save(iconset / name)


def build_icns(source: Path, destination: Path, rounded: bool = True) -> bool:
    """Convert a square image into the bundle's ``.icns``."""
    try:
        import PIL  # noqa: F401
    except ImportError:
        print("轉 icon 需要 Pillow。跑 `uv sync` 之後再試。", file=sys.stderr)
        return False

    with tempfile.TemporaryDirectory() as workspace:
        iconset = Path(workspace) / f"{APP_NAME}.iconset"
        iconset.mkdir()
        write_iconset(source, iconset, rounded=rounded)

        result = subprocess.run(
            ["iconutil", "--convert", "icns", str(iconset), "--output", str(destination)],
            capture_output=True,
            text=True,
            check=False,
        )

    if result.returncode != 0:
        print(f"iconutil 失敗：{result.stderr.strip()}", file=sys.stderr)
        return False
    return True


LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
)


def refresh_launch_services(bundle: Path) -> None:
    """Make Finder notice a rebuilt bundle straight away.

    Finder caches icons per bundle, so a rebuild that only swaps the artwork
    otherwise keeps showing the old (or default) icon until something evicts
    the cache. Bumping the mtime and re-registering with Launch Services does
    that without the usual ``killall Finder`` sledgehammer.
    """
    bundle.touch()
    if Path(LSREGISTER).exists():
        subprocess.run([LSREGISTER, "-f", str(bundle)], check=False, capture_output=True)


def bundle_version(package_version: str) -> str:
    """The numeric release part, e.g. ``0.1.1`` from ``0.1.1.dev142+g9e6b07c``.

    macOS expects ``CFBundleVersion`` to be dot-separated integers.
    """
    numbers = []
    for part in package_version.split("."):
        if not part.isdigit():
            break
        numbers.append(part)
    return ".".join(numbers) or "0"


def app_build(destination: Path, port: int, icon: Path | None = None, rounded: bool = True) -> int:
    """Generate a double-clickable ``.app`` that launches the server.

    The bundle is a launcher, not a frozen copy: it points at this checkout's
    console script, so the project must stay where it is. That keeps the build
    instant and avoids shipping pymobiledevice3's native dependencies, which
    would need signing and notarisation to run on another Mac anyway.
    """
    executable = Path(sys.executable).parent / "sesame"
    if not executable.exists():
        print(f"找不到 {executable}。請先 `uv sync`。", file=sys.stderr)
        return 1

    bundle = destination / f"{APP_NAME}.app"
    macos = bundle / "Contents" / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    (bundle / "Contents" / "Resources").mkdir(parents=True, exist_ok=True)

    launcher = macos / APP_NAME
    command = shlex.quote(str(executable))
    if port != 8765:
        command += f" --port {port}"
    launcher.write_text(LAUNCHER_TEMPLATE.format(log=APP_LOG, executable=command))
    launcher.chmod(0o755)

    icon_source = icon or DEFAULT_ICON
    icon_installed = icon_source.exists() and build_icns(
        icon_source, bundle / "Contents" / "Resources" / f"{APP_NAME}.icns", rounded=rounded
    )
    if icon is not None and not icon_source.exists():
        print(f"找不到 icon：{icon_source}", file=sys.stderr)
        return 1

    info = {
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleIdentifier": APP_BUNDLE_ID,
        "CFBundleExecutable": APP_NAME,
        "CFBundlePackageType": "APPL",
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleShortVersionString": bundle_version(__version__),
        "CFBundleVersion": bundle_version(__version__),
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "13.0",
    }
    if icon_installed:
        info["CFBundleIconFile"] = APP_NAME
    with (bundle / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump(info, handle)

    refresh_launch_services(bundle)

    print(f"已產生 {bundle}")
    if not icon_installed:
        print(f"（沒有 icon，把 PNG 放到 {DEFAULT_ICON} 再跑一次就會套上）")
    print(f"雙擊開啟。log 在 {APP_LOG.replace('$HOME', str(Path.home()))}")
    return 0


# -- serve -----------------------------------------------------------------


def alert(message: str, gui: bool) -> None:
    """Report a fatal startup problem where the user will actually see it.

    Launched from the ``.app`` there is no terminal, so stderr goes to a log
    file nobody reads; a dialog is the only visible channel.
    """
    print(message, file=sys.stderr, flush=True)
    if gui:
        subprocess.run(
            [
                "osascript",
                "-e",
                f'display dialog "{applescript_string(message)}" '
                'with title "Sesame" buttons {"OK"} default button 1 with icon caution',
            ],
            check=False,
            capture_output=True,
        )


def sesame_already_serving(url: str, attempts: int = 3, timeout: float = 2.5) -> bool:
    """Whether the address is answering as a sesame instance rather than something else.

    Retried, because an instance that is still starting up answers late and
    being wrong here turns into a "port is taken" dialog for what is really
    just the app the user already had open.
    """
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(f"{url}/api/status", timeout=timeout) as response:
                return "session" in json.load(response)
        except (urllib.error.URLError, OSError, ValueError):
            if attempt + 1 < attempts:
                time.sleep(0.5)
    return False


def port_is_free(host: str, port: int) -> tuple[bool, str]:
    """Probe the address by binding it, reporting why if that fails."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Match uvicorn, which sets this before binding; without it the probe can
    # refuse a port that uvicorn would have taken happily.
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind((host, port))
    except OSError as error:
        return False, str(error)
    finally:
        probe.close()
    return True, ""


def port_holder(port: int) -> str | None:
    """Name of the process holding a port, for a message the user can act on."""
    try:
        listed = subprocess.run(["lsof", "-ti", f":{port}"], capture_output=True, text=True, check=False)
        pids = listed.stdout.split()
        if not pids:
            return None
        described = subprocess.run(
            ["ps", "-o", "comm=", "-p", pids[0]], capture_output=True, text=True, check=False
        )
        # `ps -o comm=` gives a full path on macOS; the basename is what reads.
        name = Path(described.stdout.strip()).name
        return f"{name} (pid {pids[0]})" if name else f"pid {pids[0]}"
    except OSError:
        return None


# One window per device: the sessions are per-server, so several phones need
# several servers. Eight is well past anyone's cable drawer and keeps a typo
# from launching hundreds.
MAX_INSTANCES = 8

PORT_SEARCH_SPAN = 100


def free_ports(host: str, first: int, count: int, span: int = PORT_SEARCH_SPAN) -> list[int]:
    """Up to ``count`` bindable ports, counting up from ``first``.

    Ports in use are stepped over rather than reported: with several instances
    the numbers themselves do not matter, only that nothing collides. A short
    list means the span ran out, which is the caller's to explain.
    """
    found: list[int] = []
    for port in range(first, first + span):
        if len(found) == count:
            break
        free, _ = port_is_free(host, port)
        if free:
            found.append(port)
    return found


class Instance(uvicorn.Server):
    """A server whose signals the launcher handles.

    uvicorn installs a handler per server and the last one installed wins, so
    several of them in one process would leave all but the last running on
    Ctrl-C. These capture nothing; :func:`run_instances` stops them together.
    """

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def make_instance(host: str, port: int, quit_on_close: bool) -> Instance:
    """A server and the app it serves, wired so the app can stop its own server.

    Built by hand rather than through ``uvicorn.run`` so that closing the last
    browser on one instance ends that instance only -- the others say nothing
    about each other.
    """
    instance: Instance

    def request_shutdown() -> None:
        instance.should_exit = True

    app = create_app(on_idle=request_shutdown if quit_on_close else None)
    instance = Instance(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    return instance


def run_instances(servers: list[Instance]) -> None:
    """Run every instance in this process until they are all done."""

    def stop(_signal: int, _frame) -> None:
        for server in servers:
            # A second Ctrl-C means the user is done waiting, which is also
            # what uvicorn's own handler does with one.
            if server.should_exit:
                server.force_exit = True
            server.should_exit = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        asyncio.run(_serve_all(servers))
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def _serve_all(servers: list[Instance]) -> None:
    await asyncio.gather(*(server.serve() for server in servers))


def serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    count = getattr(args, "instances", 1)
    if not 1 <= count <= MAX_INSTANCES:
        print(f"--instances 要在 1 到 {MAX_INSTANCES} 之間。", file=sys.stderr)
        return 1

    url = f"http://{args.host}:{args.port}"

    # Double-clicking a second time should land on the running instance rather
    # than dying on a port collision the user never sees. Asking for several
    # instances is a deliberate "give me more windows", so it starts them even
    # when one is already up -- the search below simply steps over its port.
    if count == 1 and sesame_already_serving(url):
        print(f"已經有一個 sesame 在 {url}，直接開過去。", flush=True)
        webbrowser.open(url)
        return 0

    if args.tunneld and not ensure_tunneld(gui_sudo=args.gui_sudo):
        print("沒有 tunneld 就抓不到裝置，但介面還是會開著。", file=sys.stderr)

    # uvicorn swallows a bind failure and calls sys.exit(), so the collision has
    # to be caught here to be reportable.
    if count == 1:
        free, reason = port_is_free(args.host, args.port)
        if not free:
            # Starting tunneld can take half a minute, which is long enough for
            # an instance to have finished starting since the check at the top.
            if sesame_already_serving(url):
                print(f"已經有一個 sesame 在 {url}，直接開過去。", flush=True)
                webbrowser.open(url)
                return 0
            holder = port_holder(args.port)
            blame = f"佔用它的是 {holder}。" if holder else reason
            alert(
                f"開不起來：{args.host}:{args.port} 被別的程式佔用了。\n\n{blame}\n\n"
                f"換一個連接埠：sesame --port 8766",
                args.gui_sudo,
            )
            return 1
        ports = [args.port]
    else:
        ports = free_ports(args.host, args.port, count)
        if len(ports) < count:
            alert(
                f"找不到 {count} 個空的連接埠（從 {args.port} 往上找了 {PORT_SEARCH_SPAN} 個）。\n\n"
                f"換一個起點：sesame --instances {count} --port 9000",
                args.gui_sudo,
            )
            return 1

    servers = [make_instance(args.host, port, args.quit_on_close) for port in ports]

    for port in ports:
        instance_url = f"http://{args.host}:{port}"
        print(f"sesame listening on {instance_url}", flush=True)
        if args.open:
            webbrowser.open(instance_url)

    run_instances(servers)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="sesame", description=__doc__)
    parser.add_argument("--version", action="version", version=f"sesame {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    serve_parser = subparsers.add_parser("serve", help="啟動網頁介面（預設）")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    serve_parser.add_argument("--open", action="store_true", help="啟動後自動開瀏覽器")
    serve_parser.add_argument(
        "--instances",
        type=int,
        default=1,
        metavar="N",
        help=(
            f"同時開 N 個獨立的介面，一台手機一個（1-{MAX_INSTANCES}，預設 1）。"
            "連接埠從 --port 往上找沒被佔用的"
        ),
    )
    serve_parser.add_argument(
        "--no-tunneld",
        dest="tunneld",
        action="store_false",
        help="不要自動啟動 tunneld（自己另外開）",
    )
    serve_parser.add_argument(
        "--gui-sudo",
        action="store_true",
        help="用 macOS 授權對話框而不是終端機問 sudo 密碼（.app 用）",
    )
    serve_parser.add_argument(
        "--quit-on-close",
        action="store_true",
        help="關掉最後一個瀏覽器分頁就結束 server（.app 預設開啟）",
    )
    serve_parser.add_argument("--verbose", action="store_true")

    daemon_parser = subparsers.add_parser("daemon", help="把 tunneld 裝成開機自動啟動的服務")
    daemon_parser.add_argument(
        "--no-watchdog",
        dest="watchdog",
        action="store_false",
        help="install 時不要一併安裝看門狗",
    )
    daemon_parser.add_argument(
        "action", choices=["start", "restart", "install", "uninstall", "status", "watchdog"]
    )

    subparsers.add_parser("pair", help="用 USB 配對一次，之後 WiFi 才找得到裝置")
    subparsers.add_parser("doctor", help="檢查 WiFi 探索需要的每個環節")

    setup_parser = subparsers.add_parser("setup", help="一次裝好：daemon、看門狗、.app，並配對")
    setup_parser.add_argument("--no-app", dest="build_app", action="store_false", help="不要產生 .app")

    app_parser = subparsers.add_parser("app", help="產生可雙擊開啟的 .app")
    app_parser.add_argument("action", choices=["build"])
    app_parser.add_argument(
        "--dest",
        type=Path,
        default=Path.home() / "Applications",
        help="放 .app 的資料夾（預設 ~/Applications）",
    )
    app_parser.add_argument("--port", type=int, default=8765)
    app_parser.add_argument(
        "--icon",
        type=Path,
        default=None,
        help=f"icon 用的方形圖（預設 {DEFAULT_ICON}，動畫 GIF 取第一格）",
    )
    app_parser.add_argument(
        "--square",
        dest="rounded",
        action="store_false",
        help="不要套 macOS 圓角，直接用原圖的方形",
    )

    # Bare `sesame --open` keeps working: fall through to the serve subcommand.
    argv = sys.argv[1:]
    commands = {"serve", "daemon", "app", "pair", "doctor", "setup", "-h", "--help", "--version"}
    if not argv or argv[0] not in commands:
        argv = ["serve", *argv]
    args = parser.parse_args(argv)

    if args.command == "pair":
        raise SystemExit(pair())

    if args.command == "doctor":
        raise SystemExit(doctor())

    if args.command == "setup":
        raise SystemExit(setup(args.build_app))

    if args.command == "app":
        args.dest.mkdir(parents=True, exist_ok=True)
        raise SystemExit(app_build(args.dest, args.port, args.icon, args.rounded))

    if args.command == "daemon":
        raise SystemExit(
            {
                "start": daemon_start,
                "restart": daemon_restart,
                "watchdog": daemon_watchdog,
                "install": lambda: daemon_install(args.watchdog),
                "uninstall": daemon_uninstall,
                "status": daemon_status,
            }[args.action]()
        )

    raise SystemExit(serve(args))


if __name__ == "__main__":
    main()
