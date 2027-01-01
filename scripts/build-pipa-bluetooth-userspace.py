#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Stage 4K-signed, Tier-1 SW-PAC-rewritten QcaBluetooth userland (BlueTool, patched bluetoothd,
QcaBTType0.dylib) and LaunchDaemon reloader shim for Xiaomi Pad 6 (pipa, SM8250-AC) macOS 27.3."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path)
parser.add_argument("target", choices=("ios27", "macos27"))
parser.add_argument("--os-root", type=Path, required=True)
parser.add_argument("--component", type=Path, help="resolved QcaBluetooth checkout")
parser.add_argument("--pagesize", choices=("4096", "16384"), default=os.environ.get("UNIXNU_PAGE_SIZE", "4096"))
args = parser.parse_args()

out = args.output.resolve()
out.mkdir(parents=True, exist_ok=True)
(out / "report.json").unlink(missing_ok=True)

candidates = [
    args.component,
    Path(os.environ["QCA_BLUETOOTH_DIR"]) if os.environ.get("QCA_BLUETOOTH_DIR") else None,
    root.parent / "unixnu-deps/QcaBluetooth",
    root / "drivers/QcaBluetooth",
]
component = next((c.resolve() for c in candidates if c is not None and (c / "include/qbt.h").is_file()), None)
if component is None:
    parser.error("QcaBluetooth module directory missing (set QCA_BLUETOOTH_DIR)")

userland = out / "userland"
subprocess.run(
    [
        sys.executable,
        str(component / "tools/build-userland.py"),
        str(userland),
        "--bluetoothd",
        str(args.os_root / "usr/sbin/bluetoothd"),
        "--os",
        args.target,
        "--pagesize",
        args.pagesize,
    ],
    check=True,
)
report = json.loads((userland / "report.json").read_text())

# Tier-1 SW-PAC static rewrite for ARMv8.2-A SM8250: eliminates billions of runtime EL0 PAC traps
# in bluetoothd (~54k PAC/LDAPR instructions) while preserving Apple identifier & entitlements.
rewriter = root / "scripts/rewrite-arm64e-pac.py"
if rewriter.is_file():
    for relative in ("bin/BlueTool", "bin/bluetoothd", "lib/QcaBTType0.dylib"):
        target_bin = userland / relative
        if not target_bin.is_file():
            continue
        subprocess.run(
            [sys.executable, str(rewriter), str(target_bin), "--in-place", "--allow-arm64", "--verify", "--stats"],
            check=True,
        )
        target_bin.chmod(0o755)
        subprocess.run(
            [
                "codesign", "--force", "--sign", "-", "--pagesize", args.pagesize,
                "--preserve-metadata=identifier,entitlements,flags", str(target_bin),
            ],
            check=True,
        )
        target_bin.chmod(0o755)
        subprocess.run(["codesign", "--verify", "--strict", str(target_bin)], check=True)
        detail = subprocess.run(
            ["codesign", "--display", "--verbose=4", str(target_bin)],
            check=True, capture_output=True, text=True,
        ).stderr
        cdhash = re.search(r"^CDHash=([0-9a-f]{40})$", detail, re.M)
        ident = re.search(r"^Identifier=(.+)$", detail, re.M)
        if not cdhash or not ident:
            raise SystemExit(f"Missing code signature identity after SW-PAC rewrite: {relative}")
        report["files"][relative] = {
            "cdhash": cdhash[1],
            "identifier": ident[1],
            "sha256": hashlib.sha256(target_bin.read_bytes()).hexdigest(),
            "bytes": target_bin.stat().st_size,
        }
    report["sw_pac_rewritten"] = True
    (userland / "report.json").write_text(json.dumps(report, indent=2) + "\n")

# Pipa embeds QCA6390 BT firmware (htbtfw20.tlv / htnv20.bin) inside the kernel, so no BT firmware blobs are staged here.
# On macOS 27.3, also stage the LaunchDaemon reloader so launchd runs our ad-hoc signed BlueTool & bluetoothd cleanly.
names = ("sbin", "lib") if args.target == "macos27" else ("bluetooth-bin", "bluetooth-lib")
directories = {
    names[0]: "userland/bin",
    names[1]: "userland/lib",
}

if args.target == "macos27":
    bt_bin = out / "bt-bin"
    bt_daemons = out / "bt-daemons"
    bt_bin.mkdir(exist_ok=True)
    bt_daemons.mkdir(exist_ok=True)
    src_start = root / "userland-shims/bluetooth/start.sh"
    if src_start.is_file():
        dst_start = bt_bin / "unixnu-bt-start.sh"
        dst_start.write_bytes(src_start.read_bytes())
        dst_start.chmod(0o755)
        job = {
            "Label": "org.unixnu.bluetooth",
            "ProgramArguments": ["/bin/sh", "/private/var/ngpu/bin/unixnu-bt-start.sh"],
            "RunAtLoad": True,
            "UserName": "root",
        }
        (bt_daemons / "org.unixnu.bluetooth.plist").write_bytes(plistlib.dumps(job))
        directories["bin"] = "bt-bin"
        directories["Library/LaunchDaemons"] = "bt-daemons"

report["directories"] = directories
marker = dict(
    native_input_sha256=report["native_input_sha256"],
    files={name: item["sha256"] for name, item in report["files"].items()},
)
(userland / "bin/QcaBluetooth.runtime").write_text(json.dumps(marker, sort_keys=True) + "\n")
report["runtime_marker_sha256"] = hashlib.sha256((userland / "bin/QcaBluetooth.runtime").read_bytes()).hexdigest()
(out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
print("Staged pipa Bluetooth runtime: " + str(out))
