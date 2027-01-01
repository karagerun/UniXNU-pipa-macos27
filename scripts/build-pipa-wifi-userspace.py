#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Stage 4K-signed unixnu-wpa_supplicant (SW-PAC rewritten), LaunchDaemon plist,
and linux-firmware QCA6390 hw2.0 Wi-Fi blobs (WLAN.HST.1.0.1-05266) for Xiaomi Pad 6 (pipa)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import urllib.request

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path)
parser.add_argument("target", choices=("ios27", "macos27"))
parser.add_argument("--firmware", type=Path, default=root / ".cache/firmware/wifi/ath11k/QCA6390/hw2.0")
parser.add_argument("--page-size", choices=("4096", "16384"), default=os.environ.get("UNIXNU_PAGE_SIZE", "4096"))
args = parser.parse_args()

out = args.output.resolve()
out.mkdir(parents=True, exist_ok=True)
(out / "report.json").unlink(missing_ok=True)

candidates = [
    Path(os.environ["UNIXNU_ATH12K_DIR"]) if os.environ.get("UNIXNU_ATH12K_DIR") else None,
    root.parent / "unixnu-deps/Ath12kWifi",
    root / "drivers/Ath12kWifi",
]
component = next((c.resolve() for c in candidates if c is not None and (c / "tools/build-supplicant.py").is_file()), None)
if component is None:
    raise SystemExit("Ath12kWifi directory missing (set UNIXNU_ATH12K_DIR)")

# PipaWifiPcie.cpp preloadWifiFwFromAddon() reads from NGPUADD2 prefix "firmware/wifi/QCA6390/hw2.0/".
FIRMWARE_PREFIX = "firmware/wifi/QCA6390/hw2.0"
QCA6390_FILES = {
    "amss.bin": {"min_bytes": 1_000_000, "magic": b"\x7fELF"},
    "m3.bin": {"min_bytes": 100_000, "magic": b"\x7fELF"},
    "board-2.bin": {"min_bytes": 50_000, "magic": b"QCA-ATH11K-BOARD\x00"},
}
MIRRORS = [
    "https://gitlab.com/kernel-firmware/linux-firmware/-/raw/main/ath11k/QCA6390/hw2.0/{name}",
    "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/ath11k/QCA6390/hw2.0/{name}",
]
WOA_COEX_CLASH = b"WLAN.HST.1.0.1.c8-00400"

fw_out = out / "firmware"
shutil.rmtree(fw_out, ignore_errors=True)
fw_out.mkdir(parents=True)

for name, spec in QCA6390_FILES.items():
    cached = args.firmware / name
    data = None
    if cached.is_file():
        data = cached.read_bytes()
    else:
        last_err = None
        for tmpl in MIRRORS:
            url = tmpl.format(name=name)
            try:
                res = subprocess.run(
                    ["curl", "-fsSL", "--retry", "3", "--max-time", "90", "-A", "UniXNU-pipa-build", url],
                    check=True,
                    capture_output=True,
                )
                data = res.stdout
                break
            except Exception as exc:
                last_err = exc
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "UniXNU-pipa-build"})
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        data = resp.read()
                    break
                except Exception as exc2:
                    last_err = exc2
        if data is None:
            raise SystemExit(f"Failed to download QCA6390 {name}: {last_err}")
    if len(data) < spec["min_bytes"] or not data.startswith(spec["magic"]):
        raise SystemExit(f"Invalid QCA6390 firmware {name} ({len(data)} bytes)")
    if name == "amss.bin" and WOA_COEX_CLASH in data:
        raise SystemExit("Refusing WOA amss.bin (WLAN.HST.1.0.1.c8-00400 clashes with BT coex)")
    (fw_out / name).write_bytes(data)
    print(f"staged QCA6390 {name}: {len(data)} bytes sha256={hashlib.sha256(data).hexdigest()[:16]}")

if not (component / "out/source-identity.json").is_file():
    subprocess.run([sys.executable, str(component / "tools/fetch-sources.py")], check=True)

macos = args.target == "macos27"
supplicant_target = "macos" if macos else "ios"
env = os.environ.copy()
# Ensure Apple's /usr/bin/clang is picked ahead of conda-forge llvm-tools for macOS arm64e cross-linking.
env["PATH"] = "/usr/bin:" + env.get("PATH", "")
subprocess.run([sys.executable, str(component / "tools/build-supplicant.py"), "--target", supplicant_target], check=True, env=env)

for name in ("bin", "etc/wifi", "daemons"):
    (out / name).mkdir(parents=True, exist_ok=True)
binary = out / "bin/unixnu-wpa_supplicant"
shutil.copy2(component / f"out/wpa-{supplicant_target}/bin/wpa_supplicant", binary)
binary.chmod(0o755)

# Tier-1 SW-PAC rewrite for ARMv8.2-A SM8250 before 4K codesigning.
rewriter = root / "scripts/rewrite-arm64e-pac.py"
if rewriter.is_file():
    subprocess.run([sys.executable, str(rewriter), str(binary), "--in-place", "--allow-arm64", "--verify"], check=True)
    binary.chmod(0o755)

entitlements = out / "entitlements.plist"
entitlements.write_bytes(plistlib.dumps({} if macos else {"com.apple.private.security.no-container": True}))
subprocess.run(
    [
        "codesign", "--force", "--sign", "-", "--pagesize", args.page_size,
        "--identifier", "org.unixnu.wifi.supplicant", "--entitlements", str(entitlements), str(binary),
    ],
    check=True,
)
binary.chmod(0o755)
subprocess.run(["codesign", "--verify", "--strict", str(binary)], check=True)
detail = subprocess.run(["codesign", "--display", "--verbose=4", str(binary)], check=True, capture_output=True, text=True).stderr
match = re.search(r"^CDHash=([0-9a-f]{40})$", detail, re.M)
if not match:
    raise SystemExit("signed supplicant has no CDHash")

(out / "etc/wifi/wpa_supplicant.conf").write_text("# Networks arrive from the native Wi-Fi control channel.\nap_scan=1\n")

src_plist = root / "userland-shims/wifi/org.unixnu.wifi.supplicant.plist"
if macos and src_plist.is_file():
    shutil.copy2(src_plist, out / "daemons/org.unixnu.wifi.supplicant.plist")
else:
    job = {
        "Label": "org.unixnu.wifi.supplicant",
        "ProgramArguments": [
            "/private/var/ngpu/bin/unixnu-wpa_supplicant" if macos else "/usr/libexec/unixnu-wpa_supplicant",
            "-Dsheng", "-ien0", "-c/private/var/ngpu/etc/wifi/wpa_supplicant.conf", "-q", "-s",
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 3,
        "UserName": "root",
        "Umask": 0o77,
        "ProcessType": "Interactive",
    }
    (out / "daemons/org.unixnu.wifi.supplicant.plist").write_bytes(plistlib.dumps(job))

files = [p for d in ("bin", "etc/wifi", "daemons", "firmware") for p in sorted((out / d).rglob("*")) if p.is_file()]
(out / "report.json").write_text(
    json.dumps(
        {
            "built": True,
            "target": args.target,
            "cdhash": match[1],
            "hardware_verified": False,
            "firmware_prefix": FIRMWARE_PREFIX,
            "daemons_prefix": "Library/LaunchDaemons" if macos else "daemons",
            "files": {str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
            "supplicant": json.loads((component / f"out/wpa-{supplicant_target}/report.json").read_text()),
        },
        indent=2,
    )
    + "\n"
)
print(f"staged signed pipa Wi-Fi service + QCA6390 firmware: {out}; CDHash {match[1]}")
