# SPDX-License-Identifier: MIT
"""Reusable Linux firmware consumer for M5 / M5 Pro (Centauri N1) boards.

Mirrors `M5Firmware.swift` and `CentauriFirmware.swift` in
`GravityLinux/installer`. Rebuilds the prepared Centauri FTAB from archived
raw inputs, plus optional laptop trackpad (`apple/tpmtfw-<board>.bin`) and
ISP setfile (`apple/isp/j813-imx958.dat`), without Broadcom or ASMedia payloads.
"""
import hashlib
import json
import pathlib

from ..centauri import (
    extract_bwc3_calibration,
    make_antenna_nvram,
    make_ap_policy,
    prepare_ftab_image,
)
from ..core import FWFile
from ..multitouch import MultitouchFWCollection
from .m4 import J616C_ISP_SETFILE, collect_saved_isp

DEFAULT_CENTAURI_FIRMWARE_NAME = "apple/centauri/experimental-prepared.ftab"

J813_ISP_SETFILE = dict(
    J616C_ISP_SETFILE,
    firmware_name="apple/isp/j813-imx958.dat",
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _decode_record4_hex(hex_str):
    _require(
        isinstance(hex_str, str)
        and len(hex_str) == 8
        and all(ch in "0123456789abcdef" for ch in hex_str),
        "Invalid saved Centauri AP policy record4 hex",
    )
    return bytes.fromhex(hex_str)


def collect_saved_centauri(raw, board, firmware_name=DEFAULT_CENTAURI_FIRMWARE_NAME):
    saved = pathlib.Path(raw) / "centauri"
    meta_path = saved / "metadata.json"
    _require(meta_path.is_file(), f"Saved Centauri metadata is missing for {board}")
    meta = json.loads(meta_path.read_text())

    device_class = meta.get("deviceClass")
    manifest_name = meta.get("manifestName")
    factory_name = meta.get("factoryRecordName")
    _require(
        meta.get("version") == 1
        and meta.get("board") == board
        and meta.get("firmwareName") == firmware_name
        and isinstance(device_class, str)
        and device_class == f"{board}ap",
        f"Saved Centauri metadata does not match {board}",
    )
    _require(manifest_name == f"centauri.{device_class}.im4m", "Unexpected saved Centauri manifest name")
    _require(
        isinstance(factory_name, str) and "/" not in factory_name and factory_name.startswith("BWC3-"),
        "Invalid saved Centauri factory record name",
    )

    vendor = (saved / "ftab.bin").read_bytes()
    _require(_sha256(vendor) == meta.get("vendorFTABSHA256"), "Saved Centauri vendor FTAB checksum mismatch")
    manifest = (saved / manifest_name).read_bytes()
    _require(_sha256(manifest) == meta.get("manifestSHA256"), "Saved Centauri manifest checksum mismatch")
    factory_data = (saved / "factory" / factory_name).read_bytes()
    _require(_sha256(factory_data) == meta.get("factoryRecordSHA256"),
             "Saved Centauri factory calibration checksum mismatch")

    nvram = make_antenna_nvram(meta.get("antennaSKU", ""))
    calibration = extract_bwc3_calibration(factory_data)
    ap_policy = make_ap_policy(meta.get("apPolicy", {}), _decode_record4_hex(meta.get("apPolicyRecord4Hex")))
    prepared = prepare_ftab_image(vendor, manifest, nvram, calibration, ap_policy)
    _require(_sha256(prepared) == meta.get("preparedSHA256"), "Rebuilt Centauri prepared FTAB checksum mismatch")
    return [(firmware_name, FWFile(firmware_name, prepared))]


def collect_m5(
    board,
    raw,
    source,
    package,
    open_firmware,
    *,
    trackpad=False,
    camera=None,
    firmware_name=DEFAULT_CENTAURI_FIRMWARE_NAME,
    macos_root=None,
    fetch_apple=False,
    apple_ota_url=None,
):
    del source, open_firmware
    raw = pathlib.Path(raw)

    package.add_files(collect_saved_centauri(raw, board, firmware_name=firmware_name))

    multitouch = sorted(MultitouchFWCollection(str(raw / "fud_firmware")).files())
    if trackpad:
        _require(
            any(name == f"apple/tpmtfw-{board}.bin" for name, _ in multitouch),
            f"Missing trackpad firmware for {board}",
        )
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
