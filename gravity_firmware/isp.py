# SPDX-License-Identifier: MIT
import struct, os, logging
from collections import namedtuple
from .core import FWFile

SetFile = namedtuple('SetFile', ['sensor', 'magic', 'name', 'size'])

ISP_PREFIX = "apple/isp_"
ISP_SETFILE_ALIGNMENT = 0x1000
ISP_SETFILES = [
    SetFile(0x248, 0x18200103, "1820_01XX", 0x442c),
    SetFile(0x248, 0x18220201, "1822_02XX", 0x442c),
    # SetFile(0x343, 0x52210211, "5221_02XX", 0x4870),
    # SetFile(0x354, 0x92510208, "9251_02XX", 0xa5ec),
    # SetFile(0x356, 0x48200107, "4820_01XX", 0x9324),
    # SetFile(0x356, 0x48200206, "4820_02XX", 0x9324),
    SetFile(0x364, 0x87200103, "8720_01XX", 0x36ac),
    SetFile(0x364, 0x87230101, "8723_01XX", 0x361c),
    # SetFile(0x372, 0x38200108, "3820_01XX", 0xfdb0),
    # SetFile(0x372, 0x38200205, "3820_02XX", 0xfdb0),
    # SetFile(0x372, 0x38201104, "3820_11XX", 0xfdb0),
    # SetFile(0x372, 0x38201204, "3820_12XX", 0xfdb0),
    # SetFile(0x405, 0x97200102, "9720_01XX", 0x92c8),
    # SetFile(0x405, 0x97210102, "9721_01XX", 0x9818),
    # SetFile(0x405, 0x97230101, "9723_01XX", 0x92c8),
    # SetFile(0x414, 0x25200102, "2520_01XX", 0xa444),
    # SetFile(0x503, 0x78200109, "7820_01XX", 0xb268),
    # SetFile(0x503, 0x78200206, "7820_02XX", 0xb268),
    # SetFile(0x505, 0x39210102, "3921_01XX", 0x89b0),
    # SetFile(0x514, 0x28200108, "2820_01XX", 0xa198),
    # SetFile(0x514, 0x28200205, "2820_02XX", 0xa198),
    # SetFile(0x514, 0x28200305, "2820_03XX", 0xa198),
    # SetFile(0x514, 0x28200405, "2820_04XX", 0xa198),
    SetFile(0x558, 0x19210106, "1921_01XX", 0xad40),
    SetFile(0x558, 0x19220201, "1922_02XX", 0xad40),
    # SetFile(0x603, 0x79200109, "7920_01XX", 0xad2c),
    # SetFile(0x603, 0x79200205, "7920_02XX", 0xad2c),
    # SetFile(0x603, 0x79210104, "7921_01XX", 0xad90),
    # SetFile(0x613, 0x49200108, "4920_01XX", 0x9324),
    # SetFile(0x613, 0x49200204, "4920_02XX", 0x9324),
    # SetFile(0x614, 0x29210107, "2921_01XX", 0xed6c),
    # SetFile(0x614, 0x29210202, "2921_02XX", 0xed6c),
    # SetFile(0x614, 0x29220201, "2922_02XX", 0xed6c),
    # SetFile(0x633, 0x36220111, "3622_01XX", 0x100d4),
    # SetFile(0x703, 0x77210106, "7721_01XX", 0x936c),
    # SetFile(0x703, 0x77220106, "7722_01XX", 0xac20),
    # SetFile(0x713, 0x47210107, "4721_01XX", 0x936c),
    # SetFile(0x713, 0x47220109, "4722_01XX", 0x9218),
    # SetFile(0x714, 0x20220107, "2022_01XX", 0xa198),
    # SetFile(0x772, 0x37210106, "3721_01XX", 0xfdf8),
    # SetFile(0x772, 0x37211106, "3721_11XX", 0xfe14),
    # SetFile(0x772, 0x37220104, "3722_01XX", 0xfca4),
    # SetFile(0x772, 0x37230106, "3723_01XX", 0xfca4),
    # SetFile(0x814, 0x21230101, "2123_01XX", 0xed54),
    # SetFile(0x853, 0x76220112, "7622_01XX", 0x247f8),
    # SetFile(0x913, 0x75230107, "7523_01XX", 0x247f8),
    # SetFile(0xd56, 0x62210102, "6221_01XX", 0x1b80),
    # SetFile(0xd56, 0x62220102, "6222_01XX", 0x1b80),
]
ISP_SETFILE_MAP = {s.magic: s for s in ISP_SETFILES}
ISP_SETFILE_COUNT = len(ISP_SETFILES)
assert len(ISP_SETFILE_MAP) == ISP_SETFILE_COUNT

log = logging.getLogger("gravity_firmware.isp")

def round_up(x, y):
    return ((x + (y - 1)) & (-y))

def isp_setfile_header_check(hdr):
    return (
        (hdr[2] == 0x0) and
        (hdr[3] == 0x0) and
        (hdr[4] & 0xff000000 == hdr[4]) and (hdr[4]) and
        (hdr[5] & 0xffff0000 == hdr[5]) and (hdr[5]) and
        (hdr[6] == 0x0) and
        (hdr[7] == 0x3c00000)
    )

class ISPFWCollection(object):
    def __init__(self, source_path):
        self.fwfiles = []
        self.load(source_path)

    def extract_isp(self, data):
        files = []
        found = 0
        for offset in range(0, len(data), ISP_SETFILE_ALIGNMENT):
            hdrdata = data[offset:offset + 8*4]
            if len(hdrdata) < 8*4:
                break

            # search for valid header and magic constant at 4K boundary
            header = struct.unpack(">8L", hdrdata)
            if not isp_setfile_header_check(header): continue
            setfile = ISP_SETFILE_MAP.get(header[0], None)
            if not setfile:
                continue

            size = round_up(setfile.size, 64)  # align to be safe
            dat = data[offset:offset + size]
            sensor_name = f"{setfile.sensor:x}_{setfile.name}"

            log.info(f"isp-extract: {found + 1}/{ISP_SETFILE_COUNT}: Found sensor {sensor_name} data at offset {offset:#x}")
            yield FWFile(f"apple/isp_{setfile.name}.dat", dat)

            found += 1

        if found != ISP_SETFILE_COUNT:
            log.warn(f"isp-extract: Found {found}/{ISP_SETFILE_COUNT} calibration files.")
        else:
            log.info(f"isp-extract: Found all {found}/{ISP_SETFILE_COUNT} sensor calibration files!")

    def load(self, source_path):
        if os.path.isdir(source_path):
            bin_path = os.path.join(source_path, "appleh13camerad")
        else:
            bin_path = source_path

        if not os.path.exists(bin_path):
            log.warn("appleh13camerad not found, cannot extract ISP camera calibration firmwares. Webcam output will be low quality.")
            return

        log.info(f"Extracting firmware from camera daemon at {bin_path}")

        with open(bin_path, "rb") as fd:
            data = fd.read()

        for fwf in self.extract_isp(data):
            self.fwfiles.append((fwf.name, fwf))

    def files(self):
        return self.fwfiles


# ---------------------------------------------------------------------------
# H16 (M4 / A18 / Neo) ISP setfile validation & 3-tier extraction fallback
# ---------------------------------------------------------------------------

H16_CAMERA_DAEMON_PATHS = (
    "usr/libexec/appleh16camerad",
    "usr/sbin/appleh16camerad",
)


def validate_h16_setfile_structure(data, setfile):
    """Validate structural header and section directory of an H16 ISP setfile."""
    size = setfile["size"]
    magic = setfile["magic"]
    sections = setfile.get("sections")
    if size < 20 or size > 1_048_576:
        raise ValueError("Invalid ISP setfile specification")
    if len(data) != size or struct.unpack_from(">I", data, 0)[0] != magic:
        raise ValueError(f"Invalid ISP setfile {setfile['name']} size or magic")
    if sections is not None:
        if sections <= 0 or sections > 1024:
            raise ValueError("Invalid ISP setfile specification")
        if struct.unpack_from("<Q", data, 8)[0] != 0 or struct.unpack_from("<I", data, 16)[0] != sections:
            raise ValueError(f"Invalid ISP setfile {setfile['name']} directory")
        pos = 20
        for _ in range(sections):
            if pos + 4 > len(data):
                raise ValueError(f"Truncated ISP setfile {setfile['name']} section")
            length = struct.unpack_from("<I", data, pos)[0]
            if length < 6 or length > len(data) - pos - 4:
                raise ValueError(f"Truncated ISP setfile {setfile['name']} section")
            pos += 4 + length
        if pos != len(data):
            raise ValueError(f"Unexpected bytes after ISP setfile {setfile['name']} sections")


def extract_h16_setfile_from_daemon(daemon_bytes, setfile):
    """Extract and SHA-256-verify an H16 ISP setfile from appleh16camerad bytes."""
    import hashlib

    size = setfile["size"]
    magic = setfile["magic"]
    marker = struct.pack(">I", magic)
    matches = []
    start = 0
    total = len(daemon_bytes)
    while start < total:
        offset = daemon_bytes.find(marker, start)
        if offset < 0:
            break
        start = offset + len(marker)
        if offset + size > total:
            continue
        candidate = daemon_bytes[offset:offset + size]
        try:
            validate_h16_setfile_structure(candidate, setfile)
            matches.append(candidate)
        except ValueError:
            continue
    if not matches:
        raise ValueError(f"ISP setfile {setfile['name']} not found in camera daemon")
    first = matches[0]
    if not all(m == first for m in matches):
        raise ValueError(f"Conflicting copies of ISP setfile {setfile['name']}")
    digest = hashlib.sha256(first).hexdigest()
    if digest != setfile["sha256"]:
        raise ValueError(f"Unqualified ISP setfile {setfile['name']} contents")
    return first


def find_h16_daemon_in_macos(macos_root):
    """Locate usr/{libexec,sbin}/appleh16camerad under a local macOS root."""
    import pathlib

    if macos_root is None:
        return None
    root = pathlib.Path(macos_root)
    for rel in H16_CAMERA_DAEMON_PATHS:
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def fetch_h16_daemon_from_apple_ota(ota_url=None, timeout=60):
    """Fetch usr/{libexec,sbin}/appleh16camerad via HTTP Range from Apple OTA."""
    from . import beatdrop

    url = ota_url or beatdrop.query_apple_ota_url(timeout=timeout)
    log.info("Fetching appleh16camerad via HTTP Range from Apple OTA")
    targets = (
        ("usr/libexec/", ("appleh16camerad",)),
        ("usr/sbin/", ("appleh16camerad",)),
    )
    with beatdrop._RangeClient(url, timeout=timeout) as client:
        payloads, links_entry = beatdrop._list_ota_entries(client)
        if not payloads:
            raise RuntimeError("No payloadv2 entries found in Apple OTA archive")

        # appleh16camerad is ~14 MB and resides in one of the payloadv2 buckets.
        for idx, comp, lhoff in reversed(payloads):
            chunks = beatdrop._pbzx_chunks_for_payload(client, lhoff, comp)
            if not chunks:
                continue
            for prefix, wanted in targets:
                target_path = prefix + wanted[0]
                lo, hi = 0, len(chunks) - 1
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    fp = beatdrop._probe_pbzx_chunk_first_path(
                        client, chunks[mid][0], chunks[mid][2], chunks[mid][1]
                    )
                    if fp and fp <= target_path:
                        lo = mid
                    else:
                        hi = mid - 1
                fp_lo = beatdrop._probe_pbzx_chunk_first_path(
                    client, chunks[lo][0], chunks[lo][2], chunks[lo][1]
                )
                if fp_lo and fp_lo > target_path:
                    continue
                stream = bytearray()
                # A ~14 MB binary can span up to 2 consecutive 16 MB pbzx or 3 8 MB pbzm chunks.
                for cidx in range(lo, min(len(chunks), lo + 4)):
                    if cidx > lo:
                        nfp = beatdrop._probe_pbzx_chunk_first_path(
                            client, chunks[cidx][0], chunks[cidx][2], chunks[cidx][1]
                        )
                        if nfp and nfp > target_path + "\xff":
                            break
                    c_off, c_unc, c_len = chunks[cidx]
                    raw_chunk = client.get(c_off, c_off + c_len - 1)
                    dec = beatdrop._decompress_pbzx_chunk(raw_chunk, expected_unc=c_unc)
                    stream.extend(dec)
                    if cidx == lo and b"appleh16camerad" not in dec:
                        if cidx + 1 < len(chunks):
                            nfp = beatdrop._probe_pbzx_chunk_first_path(
                                client, chunks[cidx + 1][0], chunks[cidx + 1][2], chunks[cidx + 1][1]
                            )
                            if nfp and nfp > target_path + "\xff":
                                break
                found = beatdrop._extract_yaa_files(bytes(stream), prefix, wanted)
                if found:
                    data = next(iter(found.values()))
                    if data:
                        log.info("Extracted %s (%d bytes) from payload.%03d chunk %d",
                                 target_path, len(data), idx, lo)
                        return data
    raise FileNotFoundError("Could not extract appleh16camerad from Apple OTA")


def extract_h16_isp_from_fallback(board, setfile, *, macos_root=None,
                                  fetch_apple=False, apple_ota_url=None):
    """Tier 2 (local macOS) -> Tier 3 (Apple OTA) fallback for H16 ISP setfiles."""
    import pathlib

    candidates = [macos_root] if macos_root is not None else [
        pathlib.Path("/mnt/macos"),
    ]
    for root in candidates:
        daemon_path = find_h16_daemon_in_macos(root)
        if daemon_path is not None:
            data = extract_h16_setfile_from_daemon(daemon_path.read_bytes(), setfile)
            log.info("Extracted %s for %s from local macOS volume (%s)",
                     setfile["firmware_name"], board, daemon_path)
            return [(setfile["firmware_name"], FWFile(setfile["firmware_name"], data))]

    if fetch_apple:
        daemon_bytes = fetch_h16_daemon_from_apple_ota(ota_url=apple_ota_url)
        data = extract_h16_setfile_from_daemon(daemon_bytes, setfile)
        log.info("Extracted %s for %s from Apple macOS OTA CDN",
                 setfile["firmware_name"], board)
        return [(setfile["firmware_name"], FWFile(setfile["firmware_name"], data))]

    return None
