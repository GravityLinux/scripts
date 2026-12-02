# SPDX-License-Identifier: MIT
"""Consume the Swift installer's version-1 j700 firmware archive on Linux.

Swift extracts the hardware-bound caches from BWC2 while macOS is available.
Linux verifies and repackages those caches; it does not probe a different Mac
or reimplement the factory-data conversion. Raw BWC2 and AID44 audio tuning
remain in the archive for future extraction tools.
"""
import hashlib
import json
import re
import struct

from ..core import FWFile
from ..multitouch import MultitouchFWCollection

WIFI_ALIASES = {
    "mediatek/W7932_2.bin": "IZUBA_W7932_2.bin",
    "mediatek/WIFI_MT7932_patch_mcu_1_2_hdr.bin": "IZUBA_WIFI_MT7932_patch_mcu_1_2_hdr.bin",
    "mediatek/EEPROM_MT7932_1.bin": "IZUBA_EEPROM_MT7932_1.bin",
    "mediatek/PPR_MT7932.bin": "IZUBA_PPR_MT7932.bin",
}
BLUETOOTH_NAME = "mediatek/mt793b/neo-25G72.bin"
BLUETOOTH_SHA256 = "9e23414afebeb5ed90aca1fe93a8384252861cbdff6406e09ed66961cbd09492"
CAMERA_NAME = "apple/isp_1925_03XX.dat"
CAMERA_SIZE = 0xcba8
CAMERA_MAGIC = 0x19250306


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def checked_file(root, name, digest, maximum):
    # Names here are constants or derived from the validated radio address,
    # never paths supplied by the metadata.
    path = root / name
    require(0 < path.stat().st_size <= maximum, f"Invalid saved j700 firmware size: {name}")
    data = path.read_bytes()
    require(sha256(data) == digest, f"Saved j700 firmware checksum mismatch: {name}")
    return data


def validate_calibration(data, kind, address, factory):
    mac = bytes.fromhex(address)
    magic, maximum = ((b"MT7932C1", 65536) if kind == "calibration"
                      else (b"MT7932P1", 409600))
    require(20 <= len(data) <= maximum and data[:8] == magic and data[8:14] == mac,
            "Saved j700 calibration belongs to another radio or has an invalid header")
    count = struct.unpack_from("<I" if kind == "calibration" else "<H", data,
                               16 if kind == "calibration" else 14)[0]
    require(1 <= count <= 128, "Invalid j700 calibration record count")
    if kind == "precal":
        require(struct.unpack_from("<I", data, 16)[0] == len(data), "Invalid j700 precal length")
    offset = 20
    for _ in range(count):
        header = 8 if kind == "calibration" else 20
        require(offset + header <= len(data), "Truncated j700 calibration record")
        length = struct.unpack_from("<I", data, offset + 4)[0]
        require(0 < length <= 1536 and offset + header + length <= len(data),
                "Invalid j700 calibration record bounds")
        body = data[offset + header:offset + header + length]
        cid, ext = data[offset:offset + 2]
        if kind == "precal":
            require({1: 1080, 2: 604, 3: 16}.get(cid) == length and ext == 0,
                    "Unsupported j700 operating calibration record")
            require(body in factory, "j700 operating calibration does not match factory data")
        else:
            require(data[offset + 2] <= 1 and data[offset + 3] <= 1,
                    "Invalid j700 calibration command flags")
            if cid == 0xd7:
                require(ext == 0 and length == 1, "Unsupported j700 calibration selector")
            elif cid == 0xed:
                require(ext == 0x21 and 4 <= length <= 1028 and body[0] == 3 and
                        struct.unpack_from("<H", body, 2)[0] == length - 4,
                        "Invalid j700 efuse calibration record")
                require(body[4:] in factory, "j700 efuse cache does not match factory data")
            elif cid == 0xd6:
                require(ext == 0 and length > 20 and body[0] <= 3,
                        "Unsupported j700 RF calibration record")
                require(body[20:] in factory, "j700 RF cache does not match factory data")
            else:
                raise ValueError("Unsupported command in j700 calibration cache")
        offset += header + length
    require(offset == len(data), "Unexpected trailing j700 calibration data")


def validate_oca2(data, factory):
    require(16 <= len(data) <= 409600 and data[:4] == b"BLOB",
            "Invalid j700 OCA2 calibration blob")
    header, version, count, reserved = struct.unpack_from(">IHHI", data, 4)
    require(version == 12 and 1 <= count <= 1024 and header == 16 + count * 20
            and header <= len(data) and reserved == 0,
            "Unsupported j700 OCA2 table")
    expected_off = header
    seen = set()
    for index in range(count):
        at = 16 + index * 20
        sec_id, sec_ver, sec_off, sec_len, sec_sum, sec_res = struct.unpack_from(">HHIIII", data, at)
        require(sec_ver == 12 and sec_res == 0 and sec_off == expected_off
                and sec_len >= 8 and sec_off + sec_len <= len(data) and sec_id not in seen,
                "Invalid j700 OCA2 section table")
        body = data[sec_off:sec_off + sec_len]
        b_id, b_ver, b_len = struct.unpack_from(">HHI", body, 0)
        require(b_id == sec_id and b_ver == 12 and b_len == sec_len,
                "Invalid j700 OCA2 section header")
        require(sum(body) == sec_sum, "j700 OCA2 section checksum mismatch")
        seen.add(sec_id)
        expected_off += sec_len
    require(expected_off == len(data), "Unexpected trailing j700 OCA2 bytes")
    require(data in factory, "j700 OCA2 calibration does not match factory data")


def validate_wcal(data, factory):
    require(16 <= len(data) <= 1024 and data[:4] == b"BLOB",
            "Invalid j700 WCAL calibration overlay")
    require(data in factory, "j700 WCAL calibration does not match factory data")


def _parse_bwc2_nodes(data):
    nodes = []
    pos = 0
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag & 31 == 31:
            count = 0
            while pos < len(data) and count < 6:
                val = data[pos]
                pos += 1
                count += 1
                if val & 128 == 0:
                    break
        if pos >= len(data):
            return None
        length = data[pos]
        pos += 1
        if length & 128:
            nbytes = length & 127
            if not (1 <= nbytes <= 4) or pos + nbytes > len(data):
                return None
            length = int.from_bytes(data[pos:pos + nbytes], "big")
            pos += nbytes
        if pos + length > len(data):
            return None
        nodes.append((tag, data[pos:pos + length]))
        pos += length
    return nodes


def _extract_bwc2_raw_records(factory):
    """Extract OCA2 and WCAL payloads from a valid BWC2 IMG4 container, or return None."""
    outer = _parse_bwc2_nodes(factory)
    if not outer or len(outer) != 1 or outer[0][0] != 0x30:
        return None
    top = _parse_bwc2_nodes(outer[0][1])
    if not top or len(top) < 2 or top[0][1] != b"IMG4" or top[1][0] != 0x30:
        return None
    im4p = _parse_bwc2_nodes(top[1][1])
    if not im4p or len(im4p) != 4 or im4p[0][1] != b"IM4P" or im4p[1][1] != b"BWC2" or im4p[3][0] != 4:
        return None
    roots = _parse_bwc2_nodes(im4p[3][1])
    if not roots or len(roots) != 1 or roots[0][0] != 0x30:
        return None
    fields = _parse_bwc2_nodes(roots[0][1])
    if not fields or len(fields) < 3:
        return None
    records = {}
    targets = {int.from_bytes(name, "big"): name.decode("ascii") for name in (b"OCA2", b"WCAL")}

    def visit(entries, depth):
        if depth > 8 or entries is None:
            return
        for tag, payload in entries:
            if not (tag & 32):
                continue
            children = _parse_bwc2_nodes(payload)
            if tag == 0x30 and children and len(children) == 3 and children[0][0] == 2 and children[1][0] == 0x16 and children[2][0] == 4:
                ident = int.from_bytes(children[0][1], "big")
                if ident in targets:
                    records[targets[ident]] = children[2][1]
                    continue
            visit(children, depth + 1)

    visit(fields, 0)
    if "OCA2" in records and "WCAL" in records:
        return records["OCA2"], records["WCAL"]
    return None


def collect(raw, source, package, open_firmware):
    saved = raw / "neo-board-data"
    metadata = json.loads((saved / "metadata.json").read_text())
    require(metadata.get("version") == 1 and metadata.get("board") == "j700" and
            metadata.get("calibration_generated_locally") is True,
            "Invalid saved j700 firmware metadata")
    address = metadata.get("wifi_address", "")
    require(isinstance(address, str) and re.fullmatch(r"[0-9a-f]{12}", address) is not None,
            "Invalid j700 radio address")
    require(address not in ("000000000000", "ffffffffffff") and int(address[:2], 16) & 1 == 0,
            "Invalid j700 radio address")
    records = list((saved / "factory").iterdir())
    require(len(records) == 1 and records[0].name.startswith("BWC2-"),
            "Missing or ambiguous saved j700 factory calibration")
    factory = checked_file(saved / "factory", records[0].name,
                           metadata["factory_sha256"], 1_048_576)
    require(len(factory) >= 100, "Invalid saved j700 factory calibration size")
    expected = metadata.get("calibration", [])
    legacy_names = [f"mediatek/mt7932/{kind}-{address}.bin" for kind in ("calibration", "precal")]
    raw_names = [f"mediatek/mt7932/{kind}-{address}.bin" for kind in ("oca2", "wcal")]
    full_names = legacy_names + raw_names
    require(isinstance(expected, list) and all(isinstance(item, dict) for item in expected),
            "Missing or duplicate saved j700 calibration files")
    expected_names = {item.get("name") for item in expected}
    require(len(expected) == len(expected_names) and
            expected_names in (set(legacy_names), set(full_names)),
            "Missing or duplicate saved j700 calibration files")
    digests = {item["name"]: item["sha256"] for item in expected}
    files = []
    for name, source_name in sorted(WIFI_ALIASES.items()):
        data = (raw / "neo-wifi" / source_name).read_bytes()
        require(bool(data), f"Empty j700 Wi-Fi firmware: {source_name}")
        files.append((name, FWFile(name, data)))
    for kind, name in zip(("calibration", "precal"), legacy_names):
        data = checked_file(saved, name, digests[name], 409600)
        validate_calibration(data, kind, address, factory)
        files.append((name, FWFile(name, data)))
    if expected_names == set(full_names):
        oca2_data = checked_file(saved, raw_names[0], digests[raw_names[0]], 409600)
        validate_oca2(oca2_data, factory)
        wcal_data = checked_file(saved, raw_names[1], digests[raw_names[1]], 1024)
        validate_wcal(wcal_data, factory)
        files.append((raw_names[0], FWFile(raw_names[0], oca2_data)))
        files.append((raw_names[1], FWFile(raw_names[1], wcal_data)))
    else:
        # Legacy v1 archives only recorded calibration/precal in metadata.json.
        # Derive oca2/wcal directly from the checksum-verified BWC2 container when present.
        extracted = _extract_bwc2_raw_records(factory)
        if extracted is not None:
            oca2_data, wcal_data = extracted
            validate_oca2(oca2_data, factory)
            validate_wcal(wcal_data, factory)
            files.append((raw_names[0], FWFile(raw_names[0], oca2_data)))
            files.append((raw_names[1], FWFile(raw_names[1], wcal_data)))
    bluetooth = checked_file(saved, BLUETOOTH_NAME, metadata["bluetooth_sha256"], 4_194_304)
    require(sha256(bluetooth) == BLUETOOTH_SHA256, "Unqualified saved j700 Bluetooth payload")
    files.append((BLUETOOTH_NAME, FWFile(BLUETOOTH_NAME, bluetooth)))
    camera = checked_file(saved, CAMERA_NAME, metadata["camera_sha256"], CAMERA_SIZE)
    require(len(camera) == CAMERA_SIZE and struct.unpack_from(">I", camera)[0] == CAMERA_MAGIC,
            "Invalid saved j700 camera setfile")
    files.append((CAMERA_NAME, FWFile(CAMERA_NAME, camera)))
    multitouch = sorted(MultitouchFWCollection(str(raw / "fud_firmware")).files())
    require(any(name == "apple/tpmtfw-j700.bin" for name, _ in multitouch),
            "Missing trackpad firmware for j700")
    files.extend(multitouch)
    # j700 has no ASMedia controller or bundled open firmware. In particular,
    # do not apply the j773g kernelcache collector to this board.
    package.add_files(files)
