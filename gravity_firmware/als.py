# SPDX-License-Identifier: MIT
import hashlib
import json
import logging
import os
import pathlib
import plistlib
import subprocess

from .core import FWFile

log = logging.getLogger("gravity_firmware.als")
FACTORY_DIR = "/System/Volumes/Hardware/FactoryData/System/Library/Caches/com.apple.factorydata"
FILENAME = "apple/aop-als-cal.bin"
ARCHIVE_DIR = "als"
METADATA_NAME = "aop-als-cal.json"
MAX_CALIBRATION_SIZE = 65_536


def _find_calibration_data(tree):
    matches = []

    def visit(obj):
        if isinstance(obj, dict):
            if "CalibrationData" in obj:
                val = obj["CalibrationData"]
                if not isinstance(val, (bytes, bytearray)) or not (1 <= len(val) <= MAX_CALIBRATION_SIZE):
                    raise ValueError("Invalid ALS CalibrationData property")
                matches.append(bytes(val))
            children = obj.get("IORegistryEntryChildren")
            if children is not None:
                visit(children)
        elif isinstance(obj, list):
            for item in obj:
                visit(item)

    visit(tree)
    if not matches:
        return None
    if not all(m == matches[0] for m in matches):
        raise ValueError("Conflicting ALS CalibrationData entries in IORegistry")
    return matches[0]


def collect_saved_als(raw):
    """Collect saved `apple/aop-als-cal.bin` from an unpacked `all_firmware.tar.gz`.

    Supports both the structured `als/` directory (with JSON checksum provenance
    matching Swift's `ALSCalibration`) and legacy `apple/aop-als-cal.bin`.
    Returns `[]` cleanly when the archive carries no ALS calibration (e.g.
    desktops or legacy archives).
    """
    raw = pathlib.Path(raw)
    saved = raw / ARCHIVE_DIR
    payload = saved / FILENAME
    if payload.is_file():
        size = payload.stat().st_size
        if not (1 <= size <= MAX_CALIBRATION_SIZE):
            raise ValueError(f"Invalid saved ALS calibration size: {size}")
        data = payload.read_bytes()
        meta_path = saved / METADATA_NAME
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text())
            digest = hashlib.sha256(data).hexdigest()
            if (
                meta.get("version") != 1
                or meta.get("name") != FILENAME
                or meta.get("bytes") != len(data)
                or meta.get("sha256") != digest
            ):
                raise ValueError("Saved ALS calibration checksum mismatch")
        return [(FILENAME, FWFile(FILENAME, data))]

    legacy = raw / FILENAME
    if legacy.is_file():
        size = legacy.stat().st_size
        if not (1 <= size <= MAX_CALIBRATION_SIZE):
            raise ValueError(f"Invalid legacy ALS calibration size: {size}")
        return [(FILENAME, FWFile(FILENAME, legacy.read_bytes()))]

    return []


class AlsFWCollection(object):
    def __init__(self, path=None):
        self.fwfiles = []
        if path is None:
            self.load()
        else:
            self.update(path)

    def files(self):
        return self.fwfiles

    def copy_raw(self, path):
        try:
            for f in sorted(os.listdir(path)):
                if not f.startswith("HmCA"):
                    continue
                with open(f"{path}/{f}", "rb") as fd:
                    data = fd.read()
                name = f"apple/{f}"
                fw = FWFile(name, data)
                self.fwfiles.append((name, fw))
        except OSError:
            log.warning("Unable to find raw ambient light sensor calibration data")
            return

    def update(self, path):
        saved = collect_saved_als(path)
        if not saved:
            log.warning("Unable to find ambient light sensor calibration data")
            return
        self.fwfiles.extend(saved)
        for factory_dir in (f"{path}/{ARCHIVE_DIR}/factory", f"{path}/com.apple.factorydata"):
            if os.path.isdir(factory_dir):
                self.copy_raw(factory_dir)
                break

    def load(self):
        ioreg = subprocess.run(["ioreg", "-r", "-a", "-n", "als", "-l"], capture_output=True)
        if ioreg.returncode != 0:
            log.warning("Unable to run ioreg, ambient light sensor calibration will not be saved")
            return
        if len(ioreg.stdout) == 0:
            log.info("ioreg without 'als' object. Possibly a device without ambient light sensor.")
            return
        tree = plistlib.loads(ioreg.stdout)
        try:
            cal_data = _find_calibration_data(tree)
        except ValueError as exc:
            log.warning("Invalid ambient light sensor calibration data: %s", exc)
            return
        if cal_data is None:
            log.warning("Unable to find ambient light sensor calibration data")
            return
        fw = FWFile(FILENAME, cal_data)
        self.fwfiles.append((FILENAME, fw))
        log.info("  Collected %s", FILENAME)
        self.copy_raw(FACTORY_DIR)
