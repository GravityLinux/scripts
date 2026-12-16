# SPDX-License-Identifier: MIT
"""Unit tests covering all M4 board profiles in gravity_firmware.profiles."""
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

from gravity_firmware.profiles import available_profiles
from gravity_firmware.profiles import m4
from gravity_firmware.radio_calibration import BluetoothCalibration, WiFiCalibration
from gravity_firmware.update import update_firmware

ALL_EXPECTED_PROFILES = (
    "j575c",
    "j604",
    "j614c",
    "j614s",
    "j616c",
    "j616s",
    "j700",
    "j713",
    "j715",
    "j773g",
    "j773s",
    "j813",
    "j873s",
)

M4_BOARD_SPECS = [
    ("j575c", "aruba", False, True, False, False),
    ("j604", "guam", True, True, True, False),
    ("j614c", "mriya", True, True, True, False),
    ("j614s", "mriya", True, True, True, False),
    ("j616c", "hostomel", True, True, True, False),
    ("j616s", "hostomel", True, True, True, False),
    ("j713", "garden", True, False, True, False),
    ("j715", "kos", True, True, True, False),
    ("j773s", "sakhalin", False, True, False, True),
]


def _der(tag, data):
    size = len(data)
    if size < 128:
        length = bytes([size])
    elif size < 256:
        length = bytes([0x81, size])
    elif size < 65536:
        length = bytes([0x82]) + struct.pack(">H", size)
    else:
        length = bytes([0x83]) + struct.pack(">I", size)[1:]
    return bytes([tag]) + length + data


def _write(root, rel, data):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _populate_m4_archive(root, board, module, *, trackpad, include_fallbacks, has_isp, has_cal):
    raw = root / "raw"
    source = root / "source"
    raw.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)

    _write(raw, "board-profile.json", json.dumps({"version": 1, "boardProfileID": board}).encode())

    wifi_base = raw / "apple_bcmwlan_firmware" / "C-4388__s-C2"
    _write(wifi_base, f"{module}.trx", f"{module}-trx".encode())
    _write(wifi_base, f"{module}.sig", f"{module}-sig".encode())
    for sku in ("ID", "X0", "X2", "X3"):
        for ext in ("trx", "clmb", "txcb"):
            _write(wifi_base, f"{module}-{sku}.{ext}", f"{module}-{sku}-{ext}".encode())
        for vendor in ("a", "u"):
            _write(
                wifi_base,
                f"P-{module}-{sku}_M-WLMT_V-{vendor}__m-4.9.txt",
                f"boardrev =0x14\nsku={sku}\nvendor={vendor}\n".encode(),
            )
    if include_fallbacks:
        for ext in ("clmb", "txcb"):
            _write(wifi_base, f"{module}.{ext}", f"{module}-fb-{ext}".encode())
        for vendor in ("a", "u"):
            _write(
                wifi_base,
                f"P-{module}_M-WLMT_V-{vendor}__m-4.9.txt",
                f"boardrev =0x14\nvendor={vendor}\n".encode(),
            )

    bt_base = raw / "firmware" / "bluetooth"
    for vendor in ("AMKOR", "USI"):
        for ext in ("bin", "ptb"):
            _write(
                bt_base,
                f"BCM4388C2_23.5_PCIE_macOS_Willamette_{module.capitalize()}_CLPC_{vendor}_20251203.{ext}",
                f"{module}-{vendor}-{ext}".encode(),
            )

    if trackpad:
        cfg = {
            "C1FD0,0": [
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
        isp_blob = struct.pack(">I", m4.J616C_ISP_SETFILE["magic"]) + bytes(m4.J616C_ISP_SETFILE["size"] - 4)
        isp_sha = hashlib.sha256(isp_blob).hexdigest()
        _write(raw, f"isp/{board}/{m4.J616C_ISP_SETFILE['firmware_name']}", isp_blob)
        meta = {
            "version": 1,
            "board": board,
            "name": m4.J616C_ISP_SETFILE["firmware_name"],
            "bytes": len(isp_blob),
            "sha256": isp_sha,
            "source": "usr/libexec/appleh16camerad",
            "sourceSHA256": "a" * 64,
            "stage": "extracted-template",
            "requiresModuleCalibration": True,
        }
        _write(raw, f"isp/{board}/isp-metadata.json", json.dumps(meta).encode())

    if has_cal:
        for cls, tag in ((BluetoothCalibration, "bt"), (WiFiCalibration, "wifi")):
            cls("021122334455", f"BLOB-{tag}".encode(), []).write_raw(raw)

    asm_payload = b"2214A_RCFG" + bytes(0x2F - 10) + struct.pack("<I", 0x18000) + (b"\x42" * 0x18000)
    kern = _der(0x30, _der(0x16, b"IM4P") + _der(0x16, b"krnl") + _der(0x16, b"synthetic") + _der(4, asm_payload))
    _write(source, "kernelcache.fixture", kern)

    with tarfile.open(source / "all_firmware.tar.gz", "w:gz") as tf:
        for path in sorted(raw.iterdir()):
            tf.add(path, arcname=path.name)
    return source, isp_blob


class M4BoardProfileTests(unittest.TestCase):
    def test_all_eleven_profiles_discovered(self):
        self.assertEqual(available_profiles(), ALL_EXPECTED_PROFILES)

    def test_every_m4_profile_extracts_cleanly(self):
        for board, module, trackpad, include_fallbacks, has_isp, has_cal in M4_BOARD_SPECS:
            with self.subTest(board=board), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source, isp_blob = _populate_m4_archive(
                    root, board, module,
                    trackpad=trackpad,
                    include_fallbacks=include_fallbacks,
                    has_isp=has_isp,
                    has_cal=has_cal,
                )
                dest = root / "dest"
                if has_isp:
                    patched = dict(m4.J616C_ISP_SETFILE, sha256=hashlib.sha256(isp_blob).hexdigest())
                    with patch.dict(m4.J616C_ISP_SETFILE, patched):
                        update_firmware(source, dest, machine=board)
                else:
                    update_firmware(source, dest, machine=board)

                with tarfile.open(dest / "firmware.tar") as tf:
                    names = set(tf.getnames())
                self.assertIn(f"brcm/brcmfmac4388c0-pcie.apple,{module}.bin", names)
                self.assertIn(f"brcm/brcmfmac4388c2-pcie.apple,{module}.bin", names)
                self.assertIn(f"brcm/brcmbt4388c2-apple,{module}-a.bin", names)
                self.assertIn(f"brcm/brcmbt4388c2-apple,{module}-u.ptb", names)
                self.assertIn("asmedia/asm2214a-apple.bin", names)
                if include_fallbacks:
                    self.assertIn(f"brcm/brcmfmac4388c0-pcie.apple,{module}.clm_blob", names)
                    self.assertIn(f"brcm/brcmfmac4388c2-pcie.apple,{module}.clm_blob", names)
                else:
                    self.assertNotIn(f"brcm/brcmfmac4388c0-pcie.apple,{module}.clm_blob", names)
                    self.assertNotIn(f"brcm/brcmfmac4388c2-pcie.apple,{module}.clm_blob", names)
                if trackpad:
                    self.assertIn(f"apple/tpmtfw-{board}.bin", names)
                if has_isp:
                    self.assertIn(m4.J616C_ISP_SETFILE["firmware_name"], names)
                if has_cal:
                    self.assertIn("brcm/brcmbt4388-021122334455-bf.bin", names)
                    self.assertIn("brcm/brcmfmac4388-021122334455-cal.bin", names)

    def test_laptop_profile_rejects_missing_trackpad(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, _ = _populate_m4_archive(
                root, "j715", "kos", trackpad=False, include_fallbacks=True, has_isp=False, has_cal=False
            )
            with self.assertRaisesRegex(ValueError, "Missing trackpad firmware"):
                update_firmware(source, root / "dest", machine="j715")

    def test_pro_max_laptop_rejects_unqualified_isp_setfile(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, _ = _populate_m4_archive(
                root, "j616c", "hostomel", trackpad=True, include_fallbacks=True, has_isp=True, has_cal=False
            )
            with self.assertRaisesRegex(ValueError, "Unqualified saved j616c ISP setfile"):
                update_firmware(source, root / "dest", machine="j616c")

    def test_legacy_archive_recovers_isp_from_macos_root_and_ota_fallback(self):
        # Build a structurally valid 32-section synthetic H16 setfile.
        sections = m4.J616C_ISP_SETFILE["sections"]
        size = m4.J616C_ISP_SETFILE["size"]
        table = bytearray(struct.pack(">I", m4.J616C_ISP_SETFILE["magic"]))
        table += struct.pack("<IQI", 1, 0, sections)
        for idx in range(sections):
            length = (size - len(table) - 4) if idx == sections - 1 else 6
            table += struct.pack("<I", length) + (b"\x5a" * length)
        table = bytes(table)
        self.assertEqual(len(table), size)
        table_sha = hashlib.sha256(table).hexdigest()
        daemon_bytes = b"\xa5" * 13 + table + b"\x33" * 29 + table

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Legacy j713 archive without isp/j713/
            source, _ = _populate_m4_archive(
                root, "j713", "garden", trackpad=True, include_fallbacks=False, has_isp=False, has_cal=False
            )
            macos_root = root / "macos"
            _write(macos_root, "usr/libexec/appleh16camerad", daemon_bytes)
            dest = root / "dest_t2"
            patched = dict(m4.J616C_ISP_SETFILE, sha256=table_sha)
            with patch.dict(m4.J616C_ISP_SETFILE, patched):
                update_firmware(source, dest, machine="j713", macos_root=macos_root)
            with tarfile.open(dest / "firmware.tar") as tf:
                self.assertEqual(tf.extractfile(m4.J616C_ISP_SETFILE["firmware_name"]).read(), table)

            # Tier 3 OTA fallback mock
            dest_ota = root / "dest_t3"
            with patch.dict(m4.J616C_ISP_SETFILE, patched), \
                 patch("gravity_firmware.isp.fetch_h16_daemon_from_apple_ota", return_value=daemon_bytes):
                update_firmware(source, dest_ota, machine="j713", fetch_apple=True)
            with tarfile.open(dest_ota / "firmware.tar") as tf:
                self.assertEqual(tf.extractfile(m4.J616C_ISP_SETFILE["firmware_name"]).read(), table)

    def test_saved_als_calibration_round_trip_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, isp_blob = _populate_m4_archive(
                root, "j715", "kos", trackpad=True, include_fallbacks=True, has_isp=True, has_cal=False
            )
            als_data = b"ALS-CAL-SYNTHETIC-PAYLOAD-0123456789"
            raw = root / "raw"
            _write(raw, "als/apple/aop-als-cal.bin", als_data)
            _write(
                raw,
                "als/aop-als-cal.json",
                json.dumps({
                    "version": 1,
                    "name": "apple/aop-als-cal.bin",
                    "bytes": len(als_data),
                    "sha256": hashlib.sha256(als_data).hexdigest(),
                }).encode(),
            )
            with tarfile.open(source / "all_firmware.tar.gz", "w:gz") as tf:
                for path in sorted(raw.iterdir()):
                    tf.add(path, arcname=path.name)

            dest = root / "dest_als"
            patched = dict(m4.J616C_ISP_SETFILE, sha256=hashlib.sha256(isp_blob).hexdigest())
            with patch.dict(m4.J616C_ISP_SETFILE, patched):
                update_firmware(source, dest, machine="j715")
            with tarfile.open(dest / "firmware.tar") as tf:
                self.assertEqual(tf.extractfile("apple/aop-als-cal.bin").read(), als_data)

            # Tamper ALS payload -> fail closed
            _write(raw, "als/apple/aop-als-cal.bin", als_data[:-1] + b"X")
            with tarfile.open(source / "all_firmware.tar.gz", "w:gz") as tf:
                for path in sorted(raw.iterdir()):
                    tf.add(path, arcname=path.name)
            with patch.dict(m4.J616C_ISP_SETFILE, patched):
                with self.assertRaisesRegex(ValueError, "ALS calibration checksum mismatch"):
                    update_firmware(source, root / "dest_bad_als", machine="j715")


if __name__ == "__main__":
    unittest.main()
