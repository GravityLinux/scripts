# SPDX-License-Identifier: MIT
"""Pure-Python Centauri N1 prepared-FTAB assembler and input extractors.

Mirrors `CentauriFirmware.swift` in `GravityLinux/installer`. Only container
headers, DER data envelopes, and platform metadata are parsed; signed
manifests and executable payloads remain opaque.
"""
import struct
import zlib
from dataclasses import dataclass

FTAB_MAGIC = b"rkosftab"
FTAB_HEADER = struct.Struct("<8I8sII")
FTAB_ENTRY = struct.Struct("<4sIII")
FTAB_HEADER_BYTES = FTAB_HEADER.size
FTAB_ENTRY_BYTES = FTAB_ENTRY.size
FTAB_MAX_ENTRIES = 4096
FTAB_MAX_IMAGE_BYTES = 32 * 1024 * 1024
FTAB_BOOT_LAYOUT_TAG = b"2ftb"
FTAB_BOOT_LAYOUT_KIND = 0x42
FTAB_IMAGE_ALIGNMENT = 4096
FTAB_RADIO_REGION_ALIGNMENT = 0x4000
FTAB_DEVICE_INPUT_TAGS = (b"nvrm", b"_cal", b"_apb", b"_bpb")
FTAB_REQUIRED_DEVICE_INPUT_TAGS = FTAB_DEVICE_INPUT_TAGS[:3]
FTAB_RADIO_REGION_TAGS = (b"msww", b"mswb")

NVRAM_MAGIC = 0x4E767653
NVRAM_HEADER = struct.Struct("<6I")
NVRAM_ENTRY = struct.Struct("<4sIII")
NVRAM_HEADER_WORD16 = 1
NVRAM_HEADER_WORD20 = 1
NVRAM_ENTRY_WORD4 = 0
NVRAM_ENTRY_WORD12 = 2 << 16
NVRAM_SKU_TAG = b"wsku"
NVRAM_MAX_SKU_BYTES = 8

CALIBRATION_MAX_BYTES = 32 * 1024 * 1024
CALIBRATION_ALIGNMENT = 64
CALIBRATION_ORDER = ("W2CS", "WFCS", "BTCS")
SPAY_TAG_NUMBER = int.from_bytes(b"SPAY", "big")

AP_POLICY_BYTES = 512
AP_POLICY_TLV = 1
AP_PROFILE_TLV = 2
AP_BOOT_VARYING_TLV = 4
AP_END_TLV = 255
AP_PROFILE_VALUE = 1


def _require(condition, message):
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class FTABEntry:
    tag: bytes
    offset: int
    size: int
    flags: int


@dataclass(frozen=True)
class FTABDirectory:
    header_words: tuple
    reserved: int
    entries: tuple
    table_end: int
    data: bytes

    def entry(self, tag):
        for item in self.entries:
            if item.tag == tag:
                return item
        raise ValueError(f"Missing required Centauri FTAB tag {tag!r}")

    def opaque_payload(self, tag):
        found = self.entry(tag)
        end = found.offset + found.size
        _require(end <= len(self.data), "Centauri FTAB entry exceeds image size")
        return self.data[found.offset:end]


def parse_ftab(data, *, layout=False):
    _require(FTAB_HEADER_BYTES <= len(data) <= FTAB_MAX_IMAGE_BYTES, "Invalid Centauri FTAB size")
    *words, magic, count, reserved = FTAB_HEADER.unpack_from(data, 0)
    _require(magic == FTAB_MAGIC, "Invalid Centauri FTAB magic")
    _require(words[1] == 1, "Unsupported Centauri FTAB format version")
    _require(words[2] == (FTAB_BOOT_LAYOUT_KIND if layout else 0), "Unexpected Centauri FTAB kind")
    _require(1 <= count <= FTAB_MAX_ENTRIES, "Invalid Centauri FTAB entry count")
    table_end = FTAB_HEADER_BYTES + count * FTAB_ENTRY_BYTES
    _require(table_end <= len(data), "Centauri FTAB directory exceeds image bounds")
    entries = []
    seen = set()
    for index in range(count):
        tag, offset, size, flags = FTAB_ENTRY.unpack_from(data, FTAB_HEADER_BYTES + index * FTAB_ENTRY_BYTES)
        _require(tag not in seen, "Duplicate Centauri FTAB directory tag")
        seen.add(tag)
        if size != 0:
            _require(offset >= table_end, "Centauri FTAB entry overlaps directory")
        end = offset + size
        _require(end <= FTAB_MAX_IMAGE_BYTES, "Centauri FTAB entry exceeds transfer limit")
        if not layout:
            _require(end <= len(data), "Centauri FTAB entry exceeds image size")
        entries.append(FTABEntry(tag, offset, size, flags))
    return FTABDirectory(tuple(words), reserved, tuple(entries), table_end, data)


def validate_prepared_ftab(data):
    directory = parse_ftab(data, layout=False)
    _require((len(data) & (FTAB_IMAGE_ALIGNMENT - 1)) == 0, "Prepared Centauri FTAB is not 4 KiB aligned")
    manifest_start = directory.header_words[4]
    manifest_bytes = directory.header_words[5]
    manifest_end = manifest_start + manifest_bytes
    _require(
        manifest_start == directory.table_end and manifest_bytes > 0 and manifest_end <= len(data),
        "Invalid Centauri FTAB manifest bounds",
    )
    for entry in directory.entries:
        if entry.size != 0:
            _require(entry.offset >= manifest_end, "Centauri FTAB entry overlaps signed manifest")
    for tag in FTAB_REQUIRED_DEVICE_INPUT_TAGS:
        _require(directory.entry(tag).size > 0, "Empty Centauri FTAB device input")
    layout_data = directory.opaque_payload(FTAB_BOOT_LAYOUT_TAG)
    allocation = parse_ftab(layout_data, layout=True)
    allocation_bytes = max([len(layout_data)] + [e.offset + e.size for e in allocation.entries])
    _require(allocation_bytes <= FTAB_MAX_IMAGE_BYTES, "Centauri runtime allocation exceeds limit")
    for tag in FTAB_RADIO_REGION_TAGS:
        region = allocation.entry(tag)
        _require(
            region.size > 0
            and (region.size & (FTAB_RADIO_REGION_ALIGNMENT - 1)) == 0
            and region.offset >= len(layout_data)
            and region.offset + region.size <= allocation_bytes,
            "Invalid Centauri radio region layout",
        )


def prepare_ftab_image(vendor, manifest, nvram, calibration, ap_policy, boot_parameters=None):
    directory = parse_ftab(vendor, layout=False)
    _require(
        directory.header_words[2] == 0 and directory.header_words[4] == 0 and directory.header_words[5] == 0,
        "Expected an unprepared Centauri vendor FTAB",
    )
    _require(bool(manifest), "Centauri signed manifest is empty")
    selected = [
        (FTAB_DEVICE_INPUT_TAGS[0], nvram),
        (FTAB_DEVICE_INPUT_TAGS[1], calibration),
        (FTAB_DEVICE_INPUT_TAGS[2], ap_policy),
    ]
    if boot_parameters is not None:
        _require(bool(boot_parameters), "Centauri boot parameters payload is empty")
        selected.append((FTAB_DEVICE_INPUT_TAGS[3], boot_parameters))
    for _, payload in selected:
        _require(bool(payload), "Centauri device input is empty")
    total_count = len(directory.entries) + len(selected)
    _require(total_count <= FTAB_MAX_ENTRIES, "Prepared Centauri FTAB exceeds entry limit")
    vendor_tags = {e.tag for e in directory.entries}
    _require(all(t not in vendor_tags for t in FTAB_DEVICE_INPUT_TAGS),
             "Vendor Centauri FTAB already contains device inputs")

    new_table_end = directory.table_end + len(selected) * FTAB_ENTRY_BYTES
    delta = (new_table_end - directory.table_end) + len(manifest)
    unpadded_size = len(vendor) + delta + sum(len(payload) for _, payload in selected)
    aligned_size = (unpadded_size + FTAB_IMAGE_ALIGNMENT - 1) & ~(FTAB_IMAGE_ALIGNMENT - 1)
    _require(aligned_size <= FTAB_MAX_IMAGE_BYTES, "Prepared Centauri FTAB exceeds 32 MiB transfer limit")

    words = list(directory.header_words)
    words[4] = new_table_end
    words[5] = len(manifest)

    out = bytearray()
    out.extend(FTAB_HEADER.pack(*words, FTAB_MAGIC, total_count, directory.reserved))
    for entry in directory.entries:
        out.extend(FTAB_ENTRY.pack(entry.tag, entry.offset + delta, entry.size, entry.flags))
    cursor = len(vendor) + delta
    for tag, payload in selected:
        out.extend(FTAB_ENTRY.pack(tag, cursor, len(payload), 0))
        cursor += len(payload)
    out.extend(manifest)
    out.extend(vendor[directory.table_end:])
    for _, payload in selected:
        out.extend(payload)
    out.extend(bytes(aligned_size - len(out)))
    result = bytes(out)
    validate_prepared_ftab(result)
    return result


def make_antenna_nvram(sku):
    if isinstance(sku, str):
        sku_bytes = sku.encode("utf-8")
    else:
        sku_bytes = bytes(sku)
    _require(1 <= len(sku_bytes) <= NVRAM_MAX_SKU_BYTES, "Centauri antenna SKU must be 1 to 8 ASCII bytes")
    _require(all(1 <= b <= 127 for b in sku_bytes), "Centauri antenna SKU must be printable ASCII without NUL")
    entry = NVRAM_ENTRY.pack(NVRAM_SKU_TAG, NVRAM_ENTRY_WORD4, len(sku_bytes), NVRAM_ENTRY_WORD12) + sku_bytes
    size = NVRAM_HEADER.size + len(entry)
    crc = zlib.crc32(entry) & 0xFFFFFFFF
    return NVRAM_HEADER.pack(NVRAM_MAGIC, crc, size, size, NVRAM_HEADER_WORD16, NVRAM_HEADER_WORD20) + entry


def _parse_der(data):
    nodes = []
    pos = 0
    total = len(data)
    while pos < total:
        first = data[pos]
        pos += 1
        tag_class = first >> 6
        constructed = bool(first & 0x20)
        number = first & 0x1F
        if number == 0x1F:
            number = 0
            for idx in range(5):
                _require(pos < total, "Truncated DER tag")
                octet = data[pos]
                pos += 1
                _require(idx > 0 or (octet & 0x7F) != 0, "Noncanonical DER tag")
                number = (number << 7) | (octet & 0x7F)
                if not (octet & 0x80):
                    _require(number >= 31 and number <= 0xFFFFFFFF, "Invalid DER high tag number")
                    break
            else:
                raise ValueError("DER tag number is too large")
        _require(pos < total, "Truncated DER length")
        length = data[pos]
        pos += 1
        if length & 0x80:
            nbytes = length & 0x7F
            _require(1 <= nbytes <= 4 and pos + nbytes <= total, "Invalid DER length")
            length = int.from_bytes(data[pos:pos + nbytes], "big")
            pos += nbytes
            _require(length >= 128, "Noncanonical DER length")
        _require(pos + length <= total, "Truncated DER value")
        nodes.append((tag_class, constructed, number, data[pos:pos + length]))
        pos += length
    return nodes


def _der_sequence(data):
    nodes = _parse_der(data)
    _require(len(nodes) == 1 and nodes[0][:3] == (0, True, 16), "Expected one DER sequence")
    return _parse_der(nodes[0][3])


def _der_ia5(node, expected=None):
    _require(node[:3] == (0, False, 22), "Expected DER IA5String")
    text = node[3].decode("ascii")
    if expected is not None:
        _require(text == expected, f"Expected DER IA5String {expected!r}")
    return text


def extract_bwc3_calibration(data):
    _require(100 <= len(data) <= CALIBRATION_MAX_BYTES, "Invalid BWC3 factory calibration size")
    outer = _der_sequence(data)
    _require(len(outer) >= 2 and outer[1][:3] == (0, True, 16), "Expected IMG4 container for BWC3 factory calibration")
    _der_ia5(outer[0], "IMG4")
    payload = _parse_der(outer[1][3])
    _require(len(payload) == 4 and payload[3][:3] == (0, False, 4), "Expected uncompressed BWC3 IM4P payload")
    _der_ia5(payload[0], "IM4P")
    _der_ia5(payload[1], "BWC3")
    _der_ia5(payload[2])
    body = _der_sequence(payload[3][3])
    _require(len(body) >= 3 and body[0][:3] == (0, False, 2) and body[1][:3] == (0, False, 2),
             "Missing BWC3 integer header fields")
    spay_nodes = [n for n in body[2:] if n[:3] == (3, True, SPAY_TAG_NUMBER)]
    _require(len(spay_nodes) == 1, "Missing or duplicate BWC3 SPAY section")
    contents = _parse_der(spay_nodes[0][3])
    _require(len(contents) == 1 and contents[0][:3] == (0, True, 17), "Expected BWC3 SPAY DER SET")
    components = {}
    for item in _parse_der(contents[0][3]):
        _require(item[:3] == (0, True, 16), "Expected BWC3 calibration component sequence")
        fields = _parse_der(item[3])
        _require(
            len(fields) == 3
            and fields[0][:3] == (0, False, 2)
            and len(fields[0][3]) == 4
            and (fields[0][3][0] & 0x80) == 0
            and fields[2][:3] == (0, False, 4)
            and bool(fields[2][3]),
            "Unsupported BWC3 calibration component fields",
        )
        _der_ia5(fields[1], ".")
        name = int.from_bytes(fields[0][3], "big").to_bytes(4, "little").decode("ascii")
        _require(name not in components, f"Duplicate BWC3 calibration component {name}")
        components[name] = fields[2][3]
    _require(set(components) == set(CALIBRATION_ORDER), "Unsupported BWC3 calibration component set")

    header_bytes = CALIBRATION_ALIGNMENT * (1 + len(CALIBRATION_ORDER))
    total_size = header_bytes + sum(len(components[name]) for name in CALIBRATION_ORDER)
    _require(total_size <= CALIBRATION_MAX_BYTES, "Centauri calibration exceeds supported bounds")
    output = bytearray(total_size)
    struct.pack_into("<I", output, 0, len(CALIBRATION_ORDER))
    cursor = header_bytes
    for index, name in enumerate(CALIBRATION_ORDER):
        value = components[name]
        descriptor = CALIBRATION_ALIGNMENT * (index + 1)
        struct.pack_into("<II", output, descriptor + 8, cursor, len(value))
        output[cursor:cursor + len(value)] = value
        cursor += len(value)
    return bytes(output)


def _tlv(kind, payload):
    _require(len(payload) <= 253, "Centauri AP policy TLV payload too large")
    return bytes((kind, len(payload) + 2)) + payload


def make_ap_policy(properties, record4):
    _require(isinstance(record4, (bytes, bytearray)) and len(record4) == 4,
             "Centauri AP policy record4 must be 4 bytes")
    body = bytearray()
    for table_key, temp_key in (
        ("powerBackoff2G", "powerBackoff2GTemp"),
        ("powerBackoff5G", "powerBackoff5GTemp"),
        ("dutyCycle", "dutyCycleTemp"),
    ):
        table = properties.get(table_key)
        temp = properties.get(temp_key)
        _require(isinstance(table, list) and len(table) == 6
                 and all(type(v) is int and 0 <= v <= 255 for v in table),
                 f"Invalid Centauri AP policy table {table_key}")
        _require(type(temp) is int and 0 <= temp <= 255,
                 f"Invalid Centauri AP policy threshold {temp_key}")
        body.extend(bytes(table))
        body.append(temp)
    for volt_key in ("voltLow", "voltHigh"):
        volt = properties.get(volt_key)
        _require(type(volt) is int and 0 <= volt <= 0xFFFFFFFF,
                 f"Invalid Centauri AP policy voltage {volt_key}")
        body.extend(struct.pack("<I", volt))
    encoded = (
        _tlv(AP_POLICY_TLV, bytes(body))
        + _tlv(AP_PROFILE_TLV, bytes((AP_PROFILE_VALUE,)))
        + _tlv(AP_BOOT_VARYING_TLV, bytes(record4))
        + _tlv(AP_END_TLV, b"")
    )
    _require(len(encoded) <= AP_POLICY_BYTES, "Centauri AP policy exceeds 512 bytes")
    return encoded + bytes(AP_POLICY_BYTES - len(encoded))
