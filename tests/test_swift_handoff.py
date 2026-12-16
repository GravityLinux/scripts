# SPDX-License-Identifier: MIT
"""Cross-language tests using synthetic bundles exported by installer-next.

See docs/swift-firmware-handoff.md for the two commands that run both halves.
No Apple binaries or hardware-specific calibration are checked into either repo.
"""
import json
import os
import tarfile
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from gravity_firmware.profiles import j700, m4, m5
from gravity_firmware.update import update_firmware
from test_j700_firmware import cpio_files


def tar_files(path):
    with tarfile.open(path) as archive:
        return {entry.name: archive.extractfile(entry).read()
                for entry in archive if entry.isfile() or entry.islnk()}


@unittest.skipUnless(os.environ.get("GRAVITY_FIRMWARE_COMPAT_FIXTURES"),
                     "Export fixtures from installer-next to run the integration test")
class SwiftHandoffTests(unittest.TestCase):
    def test_swift_and_linux_firmware_match(self):
        root = Path(os.environ["GRAVITY_FIRMWARE_COMPAT_FIXTURES"])
        machines = ["j700", "j773g", "j713"]
        for extra in ("j813", "j873s"):
            if (root / extra).is_dir():
                machines.append(extra)
        for machine in machines:
            with self.subTest(machine=machine), tempfile.TemporaryDirectory() as temp:
                fixture, output = root / machine, Path(temp)
                context = nullcontext()
                fixture_meta_path = fixture / "fixture.json"
                if machine == "j700":
                    metadata = json.loads(fixture_meta_path.read_text())
                    self.assertIs(metadata["synthetic"], True)
                    context = patch.object(j700, "BLUETOOTH_SHA256", metadata["bluetooth_sha256"])
                elif machine == "j713":
                    isp_meta = fixture / "raw" / "isp" / "j713" / "isp-metadata.json"
                    if isp_meta.is_file():
                        meta = json.loads(isp_meta.read_text())
                        if meta.get("sha256") == meta.get("sourceSHA256"):
                            patched_isp = dict(m4.J616C_ISP_SETFILE, sha256=meta["sha256"])
                            context = patch.dict(m4.J616C_ISP_SETFILE, patched_isp)
                elif machine == "j813" and fixture_meta_path.is_file():
                    metadata = json.loads(fixture_meta_path.read_text())
                    self.assertIs(metadata["synthetic"], True)
                    patched_isp = dict(m5.J813_ISP_SETFILE, sha256=metadata["camera_sha256"])
                    context = patch.dict(m5.J813_ISP_SETFILE, patched_isp)
                with context:
                    update_firmware(fixture / "source", output, machine=machine)
                expected = fixture / "expected"
                self.assertEqual(tar_files(expected / "firmware.tar"), tar_files(output / "firmware.tar"))
                self.assertEqual(cpio_files(expected / "firmware.cpio"), cpio_files(output / "firmware.cpio"))
                self.assertEqual((expected / "manifest.txt").read_bytes(), (output / "manifest.txt").read_bytes())
                for name in ("u-boot",):
                    def files(base):
                        return {str(path.relative_to(base)): path.read_bytes()
                                for path in (base / name).rglob("*") if path.is_file()}
                    self.assertEqual(files(expected), files(output))


if __name__ == "__main__":
    unittest.main()
