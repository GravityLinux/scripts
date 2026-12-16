# SPDX-License-Identifier: MIT
"""Reusable Linux firmware consumer for M4-generation Broadcom boards.

Mirrors `M4Firmware.swift`, `BroadcomRadioFirmware.swift`, and `ISPData.swift`
in `GravityLinux/installer-next`. Individual board files under
`gravity_firmware/profiles/j<product>.py` declare only their board parameters.
"""
import hashlib
import json
import logging
import pathlib
import struct

from ..core import FWFile
from ..isp import extract_h16_isp_from_fallback
from ..kernel import KernelFWCollection
from ..multitouch import MultitouchFWCollection
from ..radio_calibration import BluetoothCalibration, WiFiCalibration

log = logging.getLogger("gravity_firmware.profiles.m4")

CAMERA_DAEMON_PATHS = (
    "usr/libexec/appleh16camerad",
    "usr/sbin/appleh16camerad",
    "usr/libexec/appleh17camerad",
    "usr/sbin/appleh17camerad",
)

# Qualified against appleh16camerad in macOS 26.6.2 (25G83).
J616C_ISP_SETFILE = {
    "name": "2224_01XX",
    "firmware_name": "apple/isp_2224_01XX.dat",
    "magic": 0x22240106,
    "size": 0x6FF4,
    "sections": 32,
    "sha256": "1e25d89b7acc3b62fcb64c5102503ba289c3cb000ca6abe812c3249ac6349f77",
    "requires_module_calibration": True,
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _wifi_aliases(module, include_fallbacks=True):
    prefix = "C-4388__s-C2/"
    aliases = {}
    # Emit both 4388c2 (Linux >= 7.3 bits/080-wifi rev 6) and 4388c0
    # (legacy compatibility). FWPackage deduplicates identical payloads via hardlinks.
    for stepping in ("4388c0", "4388c2"):
        output = f"brcm/brcmfmac{stepping}-pcie.apple,{module}"
        aliases[f"{output}.bin"] = f"{prefix}{module}.trx"
        aliases[f"{output}.sig"] = f"{prefix}{module}.sig"
        for sku in ("ID", "X0", "X2", "X3"):
            for ext, src_ext in (("bin", "trx"), ("clm_blob", "clmb"), ("txcap_blob", "txcb")):
                aliases[f"{output}-{sku}.{ext}"] = f"{prefix}{module}-{sku}.{src_ext}"
            for vendor in ("a", "u"):
                aliases[f"{output}-WLMT-{vendor}-4.9-{sku}.txt"] = (
                    f"{prefix}P-{module}-{sku}_M-WLMT_V-{vendor}__m-4.9.txt"
                )
        if include_fallbacks:
            for ext, src_ext in (("clm_blob", "clmb"), ("txcap_blob", "txcb")):
                aliases[f"{output}.{ext}"] = f"{prefix}{module}.{src_ext}"
            for vendor in ("a", "u"):
                aliases[f"{output}-WLMT-{vendor}-4.9.txt"] = (
                    f"{prefix}P-{module}_M-WLMT_V-{vendor}__m-4.9.txt"
                )
    return aliases


def collect_broadcom_wifi(wifi_root, module, include_fallbacks=True):
    wifi_root = pathlib.Path(wifi_root)
    files = []
    for name, rel in sorted(_wifi_aliases(module, include_fallbacks=include_fallbacks).items()):
        path = wifi_root / rel
        if not path.is_file():
            raise FileNotFoundError(f"Missing {module} Wi-Fi firmware: {rel}")
        data = path.read_bytes()
        _require(bool(data), f"Empty {module} Wi-Fi firmware: {rel}")
        if name.endswith(".txt"):
            try:
                text = data.decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Invalid {module} Wi-Fi NVRAM") from exc
            lines = []
            for line in text.split("\n"):
                if not line:
                    continue
                if "=" not in line:
                    raise ValueError(f"Invalid {module} NVRAM entry")
                key, value = line.split("=", 1)
                lines.append(key.strip() + "=" + value + "\n")
            data = "".join(lines).encode("utf-8")
        files.append((name, FWFile(name, data)))
    return files


def collect_broadcom_bluetooth(bt_root, module):
    bt_root = pathlib.Path(bt_root)
    expected = sorted(
        f"brcm/brcmbt4388c2-apple,{module}-{vendor}.{ext}"
        for vendor in ("a", "u")
        for ext in ("bin", "ptb")
    )
    result = {}
    for path in sorted(bt_root.iterdir(), key=lambda p: str(p)):
        ext = path.suffix.lstrip(".")
        if ext not in ("bin", "ptb"):
            continue
        stem = path.stem
        if "_DEV" in stem:
            continue
        parts = stem.split("_")
        if not parts or parts[0].lower() != "bcm4388c2" or "PCIE" not in parts:
            continue
        board_idx = parts.index("PCIE") + 1
        if board_idx < len(parts) and parts[board_idx] == "macOS":
            board_idx += 1
        if board_idx < len(parts) and parts[board_idx] == "Willamette":
            board_idx += 1
        if board_idx >= len(parts):
            continue
        if parts[board_idx].replace("ES2", "").lower() != module:
            continue
        vendors = [v for v in ("AMKOR", "MUR", "USI", "GEN") if v in parts]
        if len(vendors) != 1 or vendors[0] not in ("AMKOR", "USI"):
            continue
        vendor = "a" if vendors[0] == "AMKOR" else "u"
        dest = f"brcm/brcmbt4388c2-apple,{module}-{vendor}.{ext}"
        if dest not in result:
            data = path.read_bytes()
            _require(bool(data), f"Empty {module} Bluetooth firmware")
            result[dest] = data
    for name in expected:
        if name not in result:
            raise FileNotFoundError(f"Missing Bluetooth firmware: {name}")
    return [(name, FWFile(name, result[name])) for name in expected]


def collect_saved_isp(raw, board, setfile, *, macos_root=None, fetch_apple=False, apple_ota_url=None):
    saved = pathlib.Path(raw) / "isp" / board
    fw_name = setfile["firmware_name"]
    if not saved.exists():
        # Legacy all_firmware.tar.gz predating ISP archival for this board:
        # try Tier 2 (local macOS volume) -> Tier 3 (Apple OTA CDN).
        try:
            fallback = extract_h16_isp_from_fallback(
                board,
                setfile,
                macos_root=macos_root,
                fetch_apple=fetch_apple,
                apple_ota_url=apple_ota_url,
            )
            if fallback is not None:
                return fallback
        except Exception as exc:
            log.warning("Fallback ISP extraction failed for %s: %s", board, exc)
        log.warning(
            "Saved ISP setfile %s absent for %s (legacy archive); "
            "re-run gravity-fwupdate with network access or --macos-root to fetch it",
            fw_name,
            board,
        )
        return []
    data = (saved / fw_name).read_bytes()
    _require(len(data) == setfile["size"] and struct.unpack_from(">I", data)[0] == setfile["magic"],
             f"Invalid saved {board} ISP setfile")
    _require(_sha256(data) == setfile["sha256"], f"Unqualified saved {board} ISP setfile")
    meta_path = saved / "isp-metadata.json"
    _require(meta_path.is_file(), f"Saved ISP setfile provenance is missing for {board}")
    meta = json.loads(meta_path.read_text())
    src_sha = meta.get("sourceSHA256", "")
    _require(
        meta.get("version") == 1
        and meta.get("board") == board
        and meta.get("name") == fw_name
        and meta.get("bytes") == setfile["size"]
        and meta.get("stage") == "extracted-template"
        and meta.get("requiresModuleCalibration") is setfile["requires_module_calibration"]
        and meta.get("source") in CAMERA_DAEMON_PATHS
        and isinstance(src_sha, str) and len(src_sha) == 64
        and all(ch in "0123456789abcdefABCDEF" for ch in src_sha),
        f"Saved ISP setfile metadata does not match {board}",
    )
    _require(meta.get("sha256") == _sha256(data), f"Saved ISP setfile checksum mismatch for {board}")
    return [(fw_name, FWFile(fw_name, data))]


def collect_m4(
    board,
    module,
    raw,
    source,
    package,
    open_firmware,
    *,
    trackpad=False,
    include_fallbacks=True,
    camera=None,
    collect_factory_calibration=False,
    macos_root=None,
    fetch_apple=False,
    apple_ota_url=None,
):
    del open_firmware
    raw = pathlib.Path(raw)
    source = pathlib.Path(source)

    wifi = next((p for p in (raw / "apple_bcmwlan_firmware", raw / "firmware" / "wifi") if p.is_dir()), None)
    if wifi is None:
        raise FileNotFoundError(f"Could not find raw Wi-Fi firmware for {board}")
    package.add_files(collect_broadcom_wifi(wifi, module, include_fallbacks=include_fallbacks))
    package.add_files(collect_broadcom_bluetooth(raw / "firmware" / "bluetooth", module))

    if collect_factory_calibration:
        for kind in (BluetoothCalibration, WiFiCalibration):
            calibration = kind.from_archive(raw)
            if calibration is not None:
                package.add_files(calibration.files())

    multitouch = sorted(MultitouchFWCollection(str(raw / "fud_firmware")).files())
    if trackpad:
        _require(any(name == f"apple/tpmtfw-{board}.bin" for name, _ in multitouch),
                 f"Missing trackpad firmware for {board}")
    package.add_files(multitouch)

    if camera is not None:
        package.add_files(collect_saved_isp(
            raw,
            board,
            camera,
            macos_root=macos_root,
            fetch_apple=fetch_apple,
            apple_ota_url=apple_ota_url,
        ))

    kernels = [p for p in source.iterdir() if p.name.startswith("kernelcache")]
    _require(len(kernels) == 1, f"Missing or ambiguous saved kernel cache for {board}")
    package.add_files(sorted(KernelFWCollection(str(kernels[0])).files()))
