# SPDX-License-Identifier: MIT
"""Unit tests covering M5 (j813) and M5 Pro (j873s) Centauri profiles."""
import hashlib
import json
import plistlib
import struct
import tarfile
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from gravity_firmware.centauri import (
    FTAB_BOOT_LAYOUT_KIND,
    FTAB_BOOT_LAYOUT_TAG,
    FTAB_ENTRY,
    FTAB_HEADER,
    FTAB_MAGIC,
    SPAY_TAG_NUMBER,
    extract_bwc3_calibration,
    make_antenna_nvram,
    make_ap_policy,
    parse_ftab,
    prepare_ftab_image,
    validate_prepared_ftab,
)
from gravity_firmware.profiles import available_profiles, m5
from gravity_firmware.update import update_firmware


def _der_len(size):
    if size < 128:
        return bytes([size])
    octets = []
    while size > 0:
        octets.insert(0, size & 0xFF)
        size >>= 8
    return bytes([0x80 | len(octets)] + octets)


def _der(tag, body):
    return bytes([tag]) + _der_len(len(body)) + body


def _der_high(tag_class, constructed, number, body):
    octets = [number & 0x7F]
    rem = number >> 7
    while rem > 0:
        octets.insert(0, 0x80 | (rem & 0x7F))
        rem >>= 7
    first = (tag_class << 6) | (0x20 if constructed else 0) | 0x1F
    return bytes([first] + octets) + _der_len(len(body)) + body


def _synthetic_bwc3(w2=b"synthetic-w2cs", wf=b"synthetic-wfcs", bt=b"synthetic-btcs"):
    items = []
    for name, payload in (("W2CS", w2), ("WFCS", wf), ("BTCS", bt)):
        fourcc_int = int.from_bytes(name.encode("ascii"), "little").to_bytes(4, "big")
        items.append(_der(0x30, _der(2, fourcc_int) + _der(0x16, b".") + _der(4, payload)))
    spay_set = _der(0x31, b"".join(items))
    spay = _der_high(3, True, SPAY_TAG_NUMBER, spay_set)
    body = _der(0x30, _der(2, b"\x33\x43\x57\x42") + _der(2, b"\x01") + spay)
    return _der(0x30, _der(0x16, b"IMG4") + _der(
        0x30, _der(0x16, b"IM4P") + _der(0x16, b"BWC3") + _der(0x16, b"synthetic") + _der(4, body)
    ))


def _synthetic_vendor_ftab():
    layout_table_end = FTAB_HEADER.size + 2 * FTAB_ENTRY.size
    layout = (
        FTAB_HEADER.pack(0, 1, FTAB_BOOT_LAYOUT_KIND, 0, 0, 0, 0, 0, FTAB_MAGIC, 2, 0)
        + FTAB_ENTRY.pack(b"msww", layout_table_end, 0x4000, 0)
        + FTAB_ENTRY.pack(b"mswb", layout_table_end + 0x4000, 0x8000, 0)
    )
    dummy = b"synthetic-opaque-payload"
    table_end = FTAB_HEADER.size + 2 * FTAB_ENTRY.size
    return (
        FTAB_HEADER.pack(0x1A001000, 1, 0, 0, 0, 0, 0, 0, FTAB_MAGIC, 2, 0)
        + FTAB_ENTRY.pack(b"rkos", table_end, len(dummy), 0)
        + FTAB_ENTRY.pack(FTAB_BOOT_LAYOUT_TAG, table_end + len(dummy), len(layout), 0)
        + dummy
        + layout
    )


def _write(root, rel, data):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sample_policy():
    return {
        "powerBackoff2G": [0, 1, 0, 1, 0, 1],
        "powerBackoff2GTemp": 65,
        "powerBackoff5G": [0, 1, 0, 1, 0, 1],
        "powerBackoff5GTemp": 65,
        "dutyCycle": [100, 50, 100, 50, 100, 50],
        "dutyCycleTemp": 85,
        "voltLow": 0x4039999A,
        "voltHigh": 0x40533333,
    }


def _populate_m5_archive(root, board, *, trackpad, has_isp):
    raw = root / "raw"
    source = root / "source"
    raw.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)

    device_class = f"{board}ap"
    _write(raw, "board-profile.json", json.dumps({"version": 1, "boardProfileID": board}).encode())

    vendor = _synthetic_vendor_ftab()
    manifest = b"synthetic-signed-manifest"
    bwc3 = _synthetic_bwc3()
    policy = _sample_policy()
    record4_hex = "00000000"
    prepared = prepare_ftab_image(
        vendor,
        manifest,
        make_antenna_nvram("X0"),
        extract_bwc3_calibration(bwc3),
        make_ap_policy(policy, bytes.fromhex(record4_hex)),
    )

    manifest_name = f"centauri.{device_class}.im4m"
    factory_name = "BWC3-00002026-fixture"
    _write(raw, "centauri/ftab.bin", vendor)
    _write(raw, f"centauri/{manifest_name}", manifest)
    _write(raw, f"centauri/factory/{factory_name}", bwc3)
    centauri_meta = {
        "version": 1,
        "board": board,
        "deviceClass": device_class,
        "firmwareName": m5.DEFAULT_CENTAURI_FIRMWARE_NAME,
        "antennaSKU": "X0",
        "apPolicy": policy,
        "apPolicyRecord4Hex": record4_hex,
        "vendorFTABSHA256": hashlib.sha256(vendor).hexdigest(),
        "manifestName": manifest_name,
        "manifestSHA256": hashlib.sha256(manifest).hexdigest(),
        "factoryRecordName": factory_name,
        "factoryRecordSHA256": hashlib.sha256(bwc3).hexdigest(),
        "preparedSHA256": hashlib.sha256(prepared).hexdigest(),
    }
    _write(raw, "centauri/metadata.json", json.dumps(centauri_meta).encode())

    if trackpad:
        cfg = {
            "C1FD1,4": [
                {"Type": "Config", "Config": {"Interface Config": [{"bInterfaceNumber": 1}]}},
                {"Type": "Binary", "Payload": b"synthetic-trackpad", "Address": 4096},
            ]
        }
        tree = ET.fromstring(plistlib.dumps(cfg, sort_keys=False))
        im4p = _der(0x30, _der(0x16, b"IM4P") + _der(0x16, b"mtfw") + _der(0x16, b"synthetic") + _der(4, ET.tostring(tree[0])))
        _write(raw, f"fud_firmware/{board}/Multitouch.im4p", im4p)
    else:
        (raw / "fud_firmware").mkdir(parents=True, exist_ok=True)

    isp_blob = None
    if has_isp:
        isp_blob = struct.pack(">I", m5.J813_ISP_SETFILE["magic"]) + bytes(m5.J813_ISP_SETFILE["size"] - 4)
        isp_sha = hashlib.sha256(isp_blob).hexdigest()
        _write(raw, f"isp/{board}/{m5.J813_ISP_SETFILE['firmware_name']}", isp_blob)
        meta = {
            "version": 1,
            "board": board,
            "name": m5.J813_ISP_SETFILE["firmware_name"],
            "bytes": len(isp_blob),
            "sha256": isp_sha,
            "source": "usr/libexec/appleh16camerad",
            "sourceSHA256": "a" * 64,
            "stage": "extracted-template",
            "requiresModuleCalibration": True,
        }
        _write(raw, f"isp/{board}/isp-metadata.json", json.dumps(meta).encode())

    with tarfile.open(source / "all_firmware.tar.gz", "w:gz") as tf:
        for path in sorted(raw.iterdir()):
            tf.add(path, arcname=path.name)
    return source, prepared, isp_blob


class M5BoardProfileTests(unittest.TestCase):
    def test_m5_profiles_discovered(self):
        profiles = available_profiles()
        self.assertIn("j813", profiles)
        self.assertIn("j873s", profiles)

    def test_centauri_nvram_and_policy_reference_vectors(self):
        nvram = make_antenna_nvram("X0")
        self.assertEqual(len(nvram), 42)
        self.assertEqual(struct.unpack_from("<4I", nvram, 0), (0x4E767653, 0xD475F9CD, 42, 42))
        self.assertEqual(nvram[40:42], b"X0")

        pol = make_ap_policy({
            "powerBackoff2G": [1, 2, 3, 4, 5, 6],
            "powerBackoff2GTemp": 51,
            "powerBackoff5G": [7, 8, 9, 10, 11, 12],
            "powerBackoff5GTemp": 61,
            "dutyCycle": [91, 81, 71, 61, 51, 41],
            "dutyCycleTemp": 71,
            "voltLow": 0x40000000,
            "voltHigh": 0x40800000,
        }, b"test")
        self.assertEqual(len(pol), 512)
        self.assertEqual(pol[:2], bytes((1, 31)))
        self.assertEqual(pol[31:42], bytes((2, 3, 1, 4, 6)) + b"test" + bytes((255, 2)))
        self.assertEqual(pol[42:], bytes(470))

    def test_j813_and_j873s_extract_cleanly(self):
        for board, trackpad, has_isp in (("j813", True, True), ("j873s", False, False)):
            with self.subTest(board=board), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source, prepared, isp_blob = _populate_m5_archive(root, board, trackpad=trackpad, has_isp=has_isp)
                dest = root / "dest"
                if has_isp:
                    patched = dict(m5.J813_ISP_SETFILE, sha256=hashlib.sha256(isp_blob).hexdigest())
                    with patch.dict(m5.J813_ISP_SETFILE, patched):
                        update_firmware(source, dest, machine=board)
                else:
                    update_firmware(source, dest, machine=board)

                with tarfile.open(dest / "firmware.tar") as tf:
                    names = set(tf.getnames())
                    ftab_out = tf.extractfile(m5.DEFAULT_CENTAURI_FIRMWARE_NAME).read()
                self.assertEqual(ftab_out, prepared)
                validate_prepared_ftab(ftab_out)
                self.assertEqual(f"apple/tpmtfw-{board}.bin" in names, trackpad)
                self.assertEqual("apple/isp/j813-imx958.dat" in names, has_isp)
                self.assertFalse(any(n.startswith("asmedia/") or n.startswith("brcm/") for n in names))

    def test_j813_rejects_missing_trackpad_and_tampered_centauri(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, _, _ = _populate_m5_archive(root, "j813", trackpad=False, has_isp=False)
            with self.assertRaisesRegex(ValueError, "Missing trackpad firmware"):
                update_firmware(source, root / "dest_notp", machine="j813")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, _, _ = _populate_m5_archive(root, "j873s", trackpad=False, has_isp=False)
            raw = root / "raw"
            (raw / "centauri/ftab.bin").write_bytes((raw / "centauri/ftab.bin").read_bytes()[:-1] + b"\xff")
            with tarfile.open(source / "all_firmware.tar.gz", "w:gz") as tf:
                for path in sorted(raw.iterdir()):
                    tf.add(path, arcname=path.name)
            with self.assertRaisesRegex(ValueError, "vendor FTAB checksum mismatch"):
                update_firmware(source, root / "dest_bad", machine="j873s")


if __name__ == "__main__":
    unittest.main()
