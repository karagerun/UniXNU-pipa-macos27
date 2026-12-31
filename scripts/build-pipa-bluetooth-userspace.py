#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Stage 4K-signed QcaBluetooth userland (BlueTool, patched bluetoothd, QcaBTType0.dylib)
and LaunchDaemon reloader shim for Xiaomi Pad 6 (pipa, SM8250-AC) macOS 27.3."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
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
