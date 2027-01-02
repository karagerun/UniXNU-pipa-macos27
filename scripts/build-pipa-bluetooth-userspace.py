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

    # Auto-landscape (270 deg, camera/pen strip on top) + runtime `rot` CLI for Xiaomi Pad 6.
    # WindowServer rotates PipaMacHidInput absolute coordinates in lockstep with SLSSetDisplayRotation,
    # so kernel pipa-rot stays 0 and both finger touch and stylus align 1:1 in Landscape and Portrait.
    rot_script = """#!/bin/sh
DEG="${1:-270}"
KEEP="${2:-keep}"
run_rot() {
  /usr/bin/osascript -l JavaScript -e "
    ObjC.import('CoreGraphics');
    ObjC.bindFunction('SLSSetDisplayRotation', ['int', ['uint32', 'uint32']]);
    var d = \\$.CGMainDisplayID();
    var before = \\$.CGDisplayBounds(d);
    var rc = \\$.SLSSetDisplayRotation(d, $1);
    var after = \\$.CGDisplayBounds(d);
    var ok = (rc === 0 && after.size.width > after.size.height) ? 'OK' : 'NO';
    ok + ' id=' + d + ' rc=' + rc + ' ' + before.size.width + 'x' + before.size.height + ' -> ' + after.size.width + 'x' + after.size.height;
  "
}
if [ "$KEEP" = "auto" ]; then
  n=0
  while [ $n -lt 30 ]; do
    out=$(run_rot "$DEG" 2>/dev/null)
    case "$out" in
      OK*) exit 0 ;;
    esac
    /bin/sleep 1
    n=$((n+1))
  done
  exit 0
fi
run_rot "$DEG"
if [ "$DEG" != "0" ] && [ "$KEEP" != "keep" ]; then
  echo "Reverting to 0 in 15s (pass '$DEG keep' to stay)..."
  /bin/sleep 15
  run_rot 0
fi
"""
    rot_path = userland / "bin/rot"
    rot_path.write_bytes(rot_script.encode("utf-8"))
    rot_path.chmod(0o755)

    launch_agents = out / "launch-agents"
    launch_agents.mkdir(exist_ok=True)
    landscape_agent = {
        "Label": "org.unixnu.landscape",
        "LimitLoadToSessionType": ["Aqua", "LoginWindow"],
        "ProgramArguments": ["/private/var/ngpu/sbin/rot", "270", "auto"],
        "RunAtLoad": True,
    }
    (launch_agents / "org.unixnu.landscape.plist").write_bytes(plistlib.dumps(landscape_agent))
    directories["Library/LaunchAgents"] = "launch-agents"

    # Auto-bootstrap com.apple.MenuBarAgent (macOS 27.3 skips it when MenuBar/MenuBarQFA flag is absent)
    # and ensure AppCryptex symlink stays wired so Safari never turns into a '?' Dock icon.
    menubar_sh = """#!/bin/sh
if [ -d /Volumes/AppCryptex/System/Applications/Safari.app ] && [ ! -L /private/var/ngpu/preboot/Cryptexes/App ]; then
  /bin/rmdir /private/var/ngpu/preboot/Cryptexes/App 2>/dev/null && /bin/ln -s /Volumes/AppCryptex /private/var/ngpu/preboot/Cryptexes/App 2>/dev/null
fi
n=0
while [ $n -lt 45 ]; do
  if /usr/bin/pgrep -x ControlCenter >/dev/null 2>&1; then
    break
  fi
  /bin/sleep 1
  n=$((n+1))
done
/bin/launchctl enable gui/501/com.apple.MenuBarAgent >/dev/null 2>&1
/bin/launchctl bootstrap gui/501 /System/Library/LaunchAgents/com.apple.MenuBarAgent.plist >/dev/null 2>&1
/usr/bin/su -l unixnu -c '/usr/bin/defaults write com.apple.controlcenter AutoHideMenuBarOption -int 0; /usr/bin/defaults write -g _HIHideMenuBar -bool false' >/dev/null 2>&1
/bin/sleep 1
/usr/bin/killall ControlCenter SystemUIServer >/dev/null 2>&1
exit 0
"""
    mb_path = bt_bin / "unixnu-menubar-fix.sh"
    mb_path.write_bytes(menubar_sh.encode("utf-8"))
    mb_path.chmod(0o755)
    mb_job = {
        "Label": "org.unixnu.menubarfix",
        "ProgramArguments": ["/bin/sh", "/private/var/ngpu/bin/unixnu-menubar-fix.sh"],
        "RunAtLoad": True,
        "UserName": "root",
    }
    (bt_daemons / "org.unixnu.menubarfix.plist").write_bytes(plistlib.dumps(mb_job))

report["directories"] = directories
marker = dict(
    native_input_sha256=report["native_input_sha256"],
    files={name: item["sha256"] for name, item in report["files"].items()},
)
(userland / "bin/QcaBluetooth.runtime").write_text(json.dumps(marker, sort_keys=True) + "\n")
report["runtime_marker_sha256"] = hashlib.sha256((userland / "bin/QcaBluetooth.runtime").read_bytes()).hexdigest()
(out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
print("Staged pipa Bluetooth runtime: " + str(out))
