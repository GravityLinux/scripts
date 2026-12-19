# SPDX-License-Identifier: GPL-2.0-or-later
"""Clean-room Apple Silicon speaker tuning extractor and compiler for beatdropd.

Reads ONLY Apple speaker tuning data files under `AID<n>/DSP/`:
  - `DSP/Graphs/builtin_speaker_out.dspg`
  - `DSP/Strips/builtin_speaker_out_general*.austrip`
  - `DSP/Strips/builtin_speaker_out_general.propstrip`
  - `DSP/Strips/*-appl.plist` (e.g. `*spp3*` prop 64003, `*flow*` prop 6632/6620)

Supports 3-tier tuning discovery with zero external Python dependencies:
  1. Saved `audio/AID<n>/` (or `neo-board-data/audio/AID<n>/`) inside
     `all_firmware.tar.gz` (all new Swift installs and MacBook Neo).
  2. Local macOS System volume (`--macos-root` or mounted volume).
  3. Targeted HTTP-Range fetch (~2-10 MB) from Apple's public macOS OTA CDN
     (`gdmf.apple.com` -> `updates.cdn-apple.com`) for existing Linux installs
     whose `all_firmware.tar.gz` predates universal audio tuning collection.

No Apple tuning data or binaries are bundled in this module.
"""

import base64
import hashlib
import http.client
import json
import logging
import lzma
import math
import os
import pathlib
import plistlib
import re
import ssl
import struct
import tempfile
import urllib.parse
import urllib.request
import zlib

from . import lzraven

log = logging.getLogger("gravity_firmware.beatdrop")

SR = 48000

STANDARD_TAPER_DB = [
    -63.5, -46.9476, -37.8181, -29.7513, -25.7843, -22.4406, -20.0914, -16.9915,
    -15.2184, -13.0622, -11.4469, -10.0656, -8.33814, -6.60816, -4.71946, -3.23231, 0.0,
]

KNOWN_LABELS = {
    "AID3": "Mac desktop/iMac 4ch atsp (Mac-AID3)",
    "AID4": "MacBook Air/Pro 13-inch M1 2ch atsp (Mac-0CFF9C7C2B63DF8D)",
    "AID5": "iMac 24-inch 4ch atsp (Mac-AID5)",
    "AID6": "Mac mini M1 1ch atsp (Mac-7BA5B2DFE22DDD8C)",
    "AID7": "iMac 24-inch 4ch atsp (Mac-AID7)",
    "AID8": "MacBook Pro 14-inch M1 Pro/Max 6ch spp3",
    "AID9": "MacBook Pro 16-inch M1 Pro/Max 6ch spp3",
    "AID10": "Mac Studio / Mac mini 1ch atsp (Mac-AID10)",
    "AID12": "Mac mini 1ch atsp (Mac-7BA5B2DFE22DDD8C)",
    "AID13": "MacBook Air 13-inch M2 4ch spp3",
    "AID14": "MacBook Pro 14-inch M2 Pro/Max 6ch spp3",
    "AID15": "MacBook Pro 16-inch M2 Pro/Max 6ch spp3",
    "AID18": "Mac desktop/iMac 4ch atsp (Mac-AID18)",
    "AID19": "MacBook 2ch HF/LF atsp (Mac-AID19)",
    "AID20": "MacBook Air 13-inch M3 4ch spp3",
    "AID21": "MacBook Air 15-inch M2 6ch spp3",
    "AID22": "iMac 24-inch M3 4ch atsp",
    "AID23": "iMac 24-inch M3 twin 4ch atsp",
    "AID24": "MacBook Pro 14-inch M3/M4 6ch spp3 (130C woofer)",
    "AID25": "Mac Studio / Mac mini 1ch atsp (Mac-AID25)",
    "AID26": "Mac mini 1ch atsp (Mac-AID26)",
    "AID27": "MacBook Air 15-inch M3 6ch spp3",
    "AID28": "MacBook Pro 14-inch M3 Pro/Max 6ch spp3",
    "AID29": "MacBook Pro 16-inch M3 Pro/Max 6ch spp3",
    "AID30": "MacBook Pro 14-inch M4 6ch spp3",
    "AID31": "iMac 24-inch M4 4ch atsp",
    "AID32": "Mac Studio M2/M4 1ch atsp",
    "AID33": "Mac Studio M2/M4 Ultra 1ch atsp",
    "AID34": "MacBook Pro 14-inch M4 Pro/Max 6ch spp3",
    "AID35": "MacBook Pro 16-inch M4 Pro/Max 6ch spp3",
    "AID36": "Mac mini M4/M4 Pro 1ch atsp",
    "AID37": "MacBook Air 13-inch M4/M5 4ch lsm2",
    "AID38": "MacBook Air 15-inch M4 6ch spp3",
    "AID39": "MacBook Pro 14-inch M4/M5 6ch spp3",
    "AID40": "MacBook Pro 14-inch M5 Pro/Max 6ch spp3",
    "AID41": "MacBook Pro 16-inch M5 Pro/Max 6ch spp3",
    "AID42": "MacBook Air 13/15-inch M4/M5 twin 4ch lsm2",
    "AID43": "MacBook Air 15-inch M5 6ch spp3",
    "AID44": "MacBook Neo 2ch lsm2",
    "AID47": "Mac Studio M5 1ch atsp",
    "AID48": "Mac mini M5 1ch atsp",
}

ACOUSTIC_ID_DT_CANDIDATES = (
    "chosen/apple,acoustic-id",
    "audio/acoustic-id",
    "arm-io/mca-switch/acoustic-id",
    "arm-io/aop/aop-audio/acoustic-id",
    "product/audio/acoustic-id",
    "acoustic-id",
)

GDMF_URL = "https://gdmf.apple.com/v2/assets"
GDMF_AUDIENCE_MACOS = "60b55e25-a8ed-4f45-826c-c1495a4ccc65"

# SoC compatible prefixes and Acoustic IDs pinned to macOS 27.3 (M5 / M6 family).
# M1-M4 / A18 Pro remain pinned to macOS 26.x.
_MACOS_27_SOC_PREFIXES = (
    "apple,t8142",
    "apple,t6050",
    "apple,t6051",
    "apple,t6052",
    "apple,t815",
    "apple,t606",
)
_MACOS_27_AIDS = frozenset((40, 41, 43, 47, 48))
_MAX_LZRAVEN_PROBE_BYTES = 12 + 512 * 1024 + 65536


def detect_preferred_ota_major(acoustic_id=None, dt_root=pathlib.Path("/proc/device-tree")):
    """Return preferred macOS major version ('27' for M5/M6, '26' for M1-M4/A18 Pro)."""
    compat_path = pathlib.Path(dt_root) / "compatible"
    if compat_path.is_file():
        try:
            compats = [
                c.decode("utf-8", "ignore")
                for c in compat_path.read_bytes().split(b"\x00")
                if c
            ]
            if any(c.startswith(_MACOS_27_SOC_PREFIXES) for c in compats):
                return "27"
        except OSError:
            pass
    if acoustic_id in _MACOS_27_AIDS:
        return "27"
    return "26"


# ---------------------------------------------------------------------------
# Device Tree acoustic-id reader
# ---------------------------------------------------------------------------

def detect_acoustic_id(dt_root=pathlib.Path("/proc/device-tree")):
    """Read big-endian u32 acoustic-id from Linux Device Tree, or return None."""
    dt_root = pathlib.Path(dt_root)
    for rel in ACOUSTIC_ID_DT_CANDIDATES:
        path = dt_root / rel
        if path.is_file():
            raw = path.read_bytes()
            if len(raw) != 4:
                raise ValueError(f"Invalid DT {rel}: expected 4 bytes, got {len(raw)}")
            return struct.unpack(">I", raw)[0]
    return None


# ---------------------------------------------------------------------------
# Pure-stdlib DSP primitives (no numpy dependency)
# ---------------------------------------------------------------------------

def _fft_radix2(x, inverse=False):
    """Iterative radix-2 Cooley-Tukey FFT/IFFT over complex list of power-of-2 length."""
    n = len(x)
    if n == 0 or (n & (n - 1)) != 0:
        raise ValueError(f"FFT length must be a power of 2, got {n}")
    a = list(x)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]

    sign = 1.0 if inverse else -1.0
    length = 2
    while length <= n:
        half = length >> 1
        ang_step = sign * 2.0 * math.pi / length
        twiddles = [complex(math.cos(ang_step * k), math.sin(ang_step * k)) for k in range(half)]
        for i in range(0, n, length):
            for k in range(half):
                u = a[i + k]
                v = a[i + k + half] * twiddles[k]
                a[i + k] = u + v
                a[i + k + half] = u - v
        length <<= 1

    if inverse:
        inv_n = 1.0 / n
        return [v * inv_n for v in a]
    return a


def _irfft(half_spec):
    """Real inverse FFT of length-N Hermitian spectrum given N//2 + 1 bins."""
    m = len(half_spec)
    n = (m - 1) * 2
    full = list(half_spec) + [half_spec[n - k].conjugate() for k in range(m, n)]
    td = _fft_radix2(full, inverse=True)
    return [v.real for v in td]


def _f32(val):
    return struct.unpack("<f", struct.pack("<f", float(val)))[0]


def _get_w_arr(val):
    if isinstance(val, (bytes, bytearray)):
        raw = zlib.decompress(val, -15)
        cnt = len(raw) // 4
        return [float(v) for v in struct.unpack(f"<{cnt}f", raw)]
    return [float(v) for v in val]


def _tukey_symmetric(n_len, alpha):
    """Exact float32 symmetric Tukey window matching AU `axtc` (length `n_len`)."""
    if alpha <= 0.0 or n_len <= 1:
        return [1.0] * n_len
    n1 = _f32(n_len - 1)
    a = _f32(alpha)
    half_a = _f32(a * 0.5)
    c_tuk = _f32(2.0 * math.pi / float(a))
    w = []
    for n in range(n_len):
        x = _f32(_f32(n) / n1)
        if x < half_a:
            w.append(_f32(0.5 * (1.0 + _f32(math.cos(_f32(c_tuk * _f32(x - half_a)))))))
        elif x > _f32(1.0 - half_a):
            w.append(_f32(0.5 * (1.0 + _f32(math.cos(_f32(c_tuk * _f32(_f32(x - 1.0) + half_a)))))))
        else:
            w.append(1.0)
    return w


# ---------------------------------------------------------------------------
# CoreAudio AUPreset & .dspg graph parsers
# ---------------------------------------------------------------------------

def _fourcc(n):
    if isinstance(n, str):
        return n
    return struct.pack(">I", int(n)).decode("ascii", errors="replace")


def parse_aupreset_dbgn(preset):
    """Read param 0 (gain dB) from standard CoreAudio AUPreset big-endian data blob."""
    data = preset.get("data", b"")
    if len(data) < 20:
        return 0.0
    cnt = struct.unpack(">I", data[8:12])[0]
    for i in range(cnt):
        off = 12 + i * 8
        if off + 8 > len(data):
            break
        pid, val = struct.unpack(">If", data[off:off + 8])
        if pid == 0:
            return float(val)
    return 0.0


def parse_aupreset_global_params(aupreset):
    """Parse global-scope (scope 0) big-endian (paramID, float32) pairs."""
    data = aupreset.get("data", b"")
    if len(data) < 12:
        return {}
    params = {}
    pos = 4
    if pos + 8 <= len(data):
        scope, cnt = struct.unpack(">II", data[pos:pos + 8])
        pos += 8
        if scope == 0 and pos + cnt * 8 <= len(data):
            for _ in range(cnt):
                pid, val = struct.unpack(">If", data[pos:pos + 8])
                params[pid] = float(val)
                pos += 8
    return params


def parse_vareq_banks(aupreset):
    """Parse VarEQ (vrq2) global params + 5 embedded AUNBandEQ banks."""
    data = aupreset.get("data", b"")
    gp = parse_aupreset_global_params(aupreset)
    banks = []
    for off in range(44, len(data) - 8, 4):
        if off + 12 > len(data):
            continue
        sc, elem, cnt = struct.unpack(">III", data[off:off + 12])
        if sc == 4 and cnt == 41 and off + 12 + 41 * 8 <= len(data):
            d = {}
            p = off + 12
            for _ in range(41):
                pid, val = struct.unpack(">If", data[p:p + 8])
                d[pid] = float(val)
                p += 8
            banks.append((elem, d))
    banks.sort(key=lambda x: x[0])
    return gp, [b[1] for b in banks]


def strip_comments_and_preprocess(text):
    """Remove ; comments, expand [def k v], evaluate [if [== [K] V] {..}{..}]."""
    lines = []
    for line in text.splitlines():
        if ";" in line:
            line = line[:line.index(";")]
        lines.append(line)
    s = "\n".join(lines)

    macros = {"fs": "48000", "DEVICE_BRING_UP": "0"}
    out_lines = []
    for line in s.splitlines():
        m = re.match(r"^\s*\[def\s+(\w+)\s+(.+)\]\s*$", line)
        if m:
            macros[m.group(1)] = m.group(2).strip()
        else:
            out_lines.append(line)
    s = "\n".join(out_lines)
    for _ in range(4):
        for k in list(macros.keys()):
            for mk, mv in macros.items():
                macros[k] = macros[k].replace(f"[{mk}]", mv)

    while True:
        m = re.search(r"\[if\s+\[==\s+\[(\w+)\]\s+(\w+)\]\s*\{", s)
        if not m:
            break
        var, val = m.group(1), m.group(2)
        cond = macros.get(var, "0") == val
        pos = m.end()
        depth = 1
        while pos < len(s) and depth > 0:
            if s[pos] == "{":
                depth += 1
            elif s[pos] == "}":
                depth -= 1
            pos += 1
        then_body = s[m.end():pos - 1]
        rest = pos
        while rest < len(s) and s[rest] in " \t\r\n":
            rest += 1
        else_body = ""
        if rest < len(s) and s[rest] == "{":
            e_start = rest + 1
            pos = e_start
            depth = 1
            while pos < len(s) and depth > 0:
                if s[pos] == "{":
                    depth += 1
                elif s[pos] == "}":
                    depth -= 1
                pos += 1
            else_body = s[e_start:pos - 1]
        while pos < len(s) and s[pos] != "]":
            pos += 1
        end_if = pos + 1
        chosen = then_body if cond else else_body
        s = s[:m.start()] + chosen + s[end_if:]

    for _ in range(3):
        for k, v in macros.items():
            s = s.replace(f"[{k}]", v)
    return s, macros


def compile_graph_plan(aid_dir, aid, strip_variant="builtin_speaker_out_general.austrip"):
    """Parse `.dspg` + `.austrip` + `.propstrip` inside `aid_dir` into an execution plan."""
    aid_dir = pathlib.Path(aid_dir)
    dsp_dir = aid_dir / "DSP"
    graph_path = dsp_dir / "Graphs" / "builtin_speaker_out.dspg"
    strip_path = dsp_dir / "Strips" / strip_variant
    prop_path = dsp_dir / "Strips" / "builtin_speaker_out_general.propstrip"
    if not prop_path.is_file():
        prop_path = None

    raw = graph_path.read_text(encoding="utf-8", errors="replace")
    text, macros = strip_comments_and_preprocess(raw)

    with open(strip_path, "rb") as f:
        strip_pl = plistlib.load(f)
    eff_by_name = {e["displayname"]: e for e in strip_pl["strips"][0]["effects"]}

    props_by_box = {}
    if prop_path is not None:
        with open(prop_path, "rb") as f:
            ppl = plistlib.load(f)
        for b in ppl.get("Boxes", []):
            props_by_box[b["Name"]] = b.get("Properties", [])

    formats = {}
    for m in re.finditer(r"^\s*format\s+(\S+)\s+\(\s*48000\s+(\d+)i?", text, re.M):
        formats[m.group(1)] = int(m.group(2))

    boxes = {}
    for m in re.finditer(r"^\s*box\s+(\S+)\s+(?:\(([^)]+)\)|(\S+))\s+(\d+)\s+(\d+)", text, re.M):
        name = m.group(1)
        spec = (m.group(2) or m.group(3)).strip()
        parts = spec.split()
        if len(parts) == 2:
            kind = "au"
            au_type, au_sub = parts[0], parts[1]
        else:
            kind = parts[0]
            au_type, au_sub = "", ""
        boxes[name] = {
            "name": name,
            "kind": kind,
            "au_type": au_type,
            "au_sub": au_sub,
            "n_in_ports": int(m.group(4)),
            "n_out_ports": int(m.group(5)),
        }

    def parse_ep(tok):
        tok = tok.strip()
        if tok.startswith("("):
            p = tok[1:-1].split()
            return p[0], int(p[1])
        return tok, 0

    wires = []
    wire_re = re.compile(
        r"^\s*wire\s+(\([^)]+\)|\S+)\s+(\([^)]+\)|\S+)\s+(\([^)]+\)|\S+)",
        re.M,
    )
    for m in wire_re.finditer(text):
        src, sp = parse_ep(m.group(1))
        dst, dp = parse_ep(m.group(2))
        fmt_tok = m.group(3).strip()
        if fmt_tok.startswith("("):
            fp = fmt_tok[1:-1].split()
            ch = int(re.match(r"(\d+)", fp[1]).group(1))
        else:
            ch = formats.get(fmt_tok, int(macros.get("numChansOut", "2")))
        wires.append({"src": src, "src_port": sp, "dst": dst, "dst_port": dp, "ch": ch})

    graph_params = {}
    for m in re.finditer(r"^\s*param\s+(\S+)\s+([-0-9.]+)", text, re.M):
        graph_params[m.group(1)] = float(m.group(2))

    wire_graph_params = []
    for m in re.finditer(r"^\s*wireGraphParam\s+(\S+)\s+\(([^)]+)\)", text, re.M):
        gp = m.group(1)
        toks = m.group(2).split()
        bname = toks[0]
        pid = int(toks[1]) if toks[1].isdigit() else -1
        if pid >= 0:
            wire_graph_params.append({"graph_param": gp, "box": bname, "param_id": pid})

    wire_params = []
    for m in re.finditer(r"^\s*wireParam\s+\(([^)]+)\)\s+\(([^)]+)\)", text, re.M):
        st = m.group(1).split()
        dt = m.group(2).split()
        wire_params.append({
            "src_box": st[0],
            "src_param": int(st[1]),
            "dst_box": dt[0],
            "dst_param": int(dt[1]),
        })

    adj = {}
    in_wires = {}
    for w in wires:
        adj.setdefault(w["src"], []).append(w)
        in_wires.setdefault(w["dst"], []).append(w)

    reachable = set()
    q = ["in"]
    while q:
        u = q.pop(0)
        if u in reachable:
            continue
        reachable.add(u)
        for w in adj.get(u, []):
            if w["dst"] != "ref":
                q.append(w["dst"])

    audio_nodes = [n for n in reachable if n not in ("in", "out", "ref")]
    indeg = {n: 0 for n in audio_nodes}
    for n in audio_nodes:
        for w in in_wires.get(n, []):
            if w["src"] in indeg:
                indeg[n] += 1
    order = []
    ready = [n for n in audio_nodes if indeg[n] == 0]
    while ready:
        ready.sort()
        u = ready.pop(0)
        order.append(u)
        for w in adj.get(u, []):
            v = w["dst"]
            if v in indeg:
                indeg[v] -= 1
                if indeg[v] == 0:
                    ready.append(v)

    if len(order) != len(audio_nodes):
        raise ValueError(f"Cycle or unreached nodes in {aid}: {set(audio_nodes) - set(order)}")

    buf_map = {}
    buf_ch = {}

    def get_buf(src, sp, ch):
        key = (src, sp)
        if key not in buf_map:
            bid = len(buf_map)
            buf_map[key] = bid
            buf_ch[bid] = ch
        return buf_map[key]

    num_in = int(macros.get("numChansIn", "2"))
    num_out = int(macros.get("numChansOut", "2"))
    in_buf = get_buf("in", 0, num_in)

    steps = []
    for n in order:
        b = boxes[n]
        iw = sorted([w for w in in_wires.get(n, []) if w["src"] in reachable], key=lambda w: w["dst_port"])
        ow = sorted([w for w in adj.get(n, []) if w["dst"] != "ref"], key=lambda w: w["src_port"])
        in_bufs = [get_buf(w["src"], w["src_port"], w["ch"]) for w in iw]
        out_ports = {}
        for w in ow:
            out_ports[w["src_port"]] = w["ch"]
        out_bufs = [get_buf(n, p, out_ports[p]) for p in sorted(out_ports.keys())]

        step = {
            "name": n,
            "kind": b["kind"],
            "in_bufs": in_bufs,
            "out_bufs": out_bufs,
            "in_ch": (sum(buf_ch[bi] for bi in in_bufs) if b["kind"] in ("join", "sum")
                      else (buf_ch[in_bufs[0]] if in_bufs else 0)),
            "out_ch": (sum(buf_ch[bo] for bo in out_bufs) if b["kind"] == "split"
                       else (buf_ch[out_bufs[0]] if out_bufs else 0)),
        }
        if b["kind"] == "au":
            eff = eff_by_name.get(n)
            step["au_type"] = b["au_type"]
            step["au_sub"] = b["au_sub"]
            step["au_mfr"] = _fourcc(eff["unit"]["manufacturer"]) if eff else "appl"
            step["in_buses"] = b["n_in_ports"]
            step["bypass"] = int(eff.get("bypass", 0)) if eff else 0
            step["props"] = props_by_box.get(n, [])
            if b["n_in_ports"] > 1:
                tw = [w for w in in_wires.get(n, []) if w["dst_port"] == 1]
                step["telemetry_ch"] = tw[0]["ch"] if tw else 0
        elif b["kind"] == "dbgn":
            eff = eff_by_name.get(n)
            step["static_gain_db"] = parse_aupreset_dbgn(eff["aupreset"]) if eff else 0.0
        steps.append(step)

    out_w = in_wires["out"][0]
    out_buf = get_buf(out_w["src"], out_w["src_port"], out_w["ch"])

    plan = {
        "aid": aid,
        "aid_dir": str(aid_dir),
        "graph_path": str(graph_path),
        "strip_path": str(strip_path),
        "prop_path": str(prop_path) if prop_path is not None else None,
        "num_in": num_in,
        "num_out": num_out,
        "n_bufs": len(buf_map),
        "buf_ch": [buf_ch[i] for i in range(len(buf_map))],
        "in_buf": in_buf,
        "out_buf": out_buf,
        "steps": steps,
        "wire_graph_params": wire_graph_params,
        "wire_params": wire_params,
        "default_graph_params": graph_params,
    }
    return plan, eff_by_name


# ---------------------------------------------------------------------------
# Stage extractors (bit-compatible with beatdropd DeviceConfig schema v1)
# ---------------------------------------------------------------------------

def _extract_norm(pm):
    sc_en = int(round(pm.get(10, 1)))
    sc_hp = float(pm.get(11, 80.0)) if sc_en else 20.0
    sc_lp_en = int(round(pm.get(39, 0)))
    sc_lp = float(pm.get(41, 15000.0)) if sc_lp_en else 0.0
    use_dn_rat = bool(int(round(pm.get(37, 0))))
    dn_rat = float(pm.get(38, 1.0)) if use_dn_rat else 0.0
    la_samp = min(144, max(0, int(round(pm.get(6, 3.0) * SR / 1000.0))))
    return {
        "type": "norm",
        "lookahead_samples": la_samp,
        "sidechain_hpf_hz": max(20.0, sc_hp),
        "sidechain_lpf_hz": max(0.0, sc_lp),
        "target_lkfs": float(pm.get(2, -12.0)),
        "max_gain_db": float(pm.get(4, 8.0)),
        "upwards_range_db": float(pm.get(9, 0.0)),
        "downwards_range_db": float(pm.get(5, 0.0)),
        "use_downward_ratio": use_dn_rat,
        "downward_ratio": max(0.0, dn_rat),
        "expected_reset_lkfs": float(pm.get(28, -18.0)),
        "algo_version": int(round(pm.get(13, 3))),
        "input_gain_db": float(pm.get(55, 0.0)),
        "output_gain_db": float(pm.get(56, 0.0)),
    }


def _extract_virt_bass(pm, in_ch=2):
    del in_ch
    fc = float(pm.get(2, 115.0))
    ord_v = float(pm.get(3, 4.0))
    return {
        "type": "virt_bass",
        "crossover_hz": fc,
        "crossover_order": ord_v,
        "wet_high_hz": float(pm.get(4, 160.0)),
        "wet_lo_order": float(pm.get(6, 4.0)),
        "wet_hi_order": float(pm.get(5, 4.0)),
        "harmonic_gain_db": float(pm.get(7, -15.0)),
        "low_end_blend_db": float(min(0.0, max(-100.0, pm.get(8, 0.0)))),
        "alc_enabled": bool(int(round(pm.get(0, 1)))),
        "nld_type": int(round(pm.get(9, 3))),
        "input_gain_db": float(pm.get(13, 0.0)),
        "output_gain_db": float(pm.get(14, 0.0)),
    }


def _extract_tone_bank(pm, n_ch, morph_from_taper_db=False):
    tp_map = {
        0: "band_shelf",
        1: "peaking",
        2: "first_order_shelf",
        3: "low_pass",
        4: "high_pass",
        7: "tilt",
        9: "scalar_gain",
        11: "low_shelf",
        12: "high_shelf",
        14: "resonant_high_pass",
        15: "dynamic_peaking",
        17: "dynamic_low_shelf",
        18: "dynamic_high_shelf",
    }

    grp_bypass = int(round(pm.get(1, 0)))
    ch_mute = int(round(pm.get(11, 0)))
    all_mask = (1 << n_ch) - 1
    slots = []
    dyn_k = 0
    for slot in range(50):
        base = 14 + slot * 10
        st = int(round(pm.get(base, 0)))
        if not (st & 2):
            continue
        grp = int(round(pm.get(base + 9, 0)))
        if grp_bypass & (1 << grp):
            continue
        tp = int(round(pm.get(base + 1, 0)))
        if tp not in tp_map:
            continue
        gain = float(pm.get(base + 2, 0.0))
        f0 = float(pm.get(base + 3, 1000.0))
        q_val = float(pm.get(base + 4, 1.0))
        order = float(pm.get(base + 5, 2.0))
        thresh = float(pm.get(base + 6, -20.0))
        ch_mask = int(round(pm.get(base + 7, all_mask))) & (~ch_mute & all_mask)
        if ch_mask == 0:
            continue

        morph_points = []
        for abase in range(516, 616, 10):
            tgt = int(round(pm.get(abase, -1)))
            ast = int(round(pm.get(abase + 1, 0)))
            if tgt == slot and ast == 2:
                p_a = pm.get(abase + 2, 0.0)
                p_b = pm.get(abase + 3, 1.0)
                if abs(p_b - p_a) < 1e-6:
                    continue
                g_b = pm.get(abase + 4, gain)
                f_b = pm.get(abase + 5, f0)
                m_en = int(round(pm.get(abase + 6, 0)))
                p_m = pm.get(abase + 7, 0.5)
                g_m = pm.get(abase + 8, gain)
                f_m = pm.get(abase + 9, f0)
                pts = [
                    {"mvsc": float(p_a), "gain_db": float(gain), "freq_hz": float(max(f0, 10.0))},
                    {"mvsc": float(p_b), "gain_db": float(g_b), "freq_hz": float(max(f_b, 10.0))},
                ]
                if m_en and min(p_a, p_b) < p_m < max(p_a, p_b):
                    pts.append({"mvsc": float(p_m), "gain_db": float(g_m), "freq_hz": float(max(f_m, 10.0))})
                pts.sort(key=lambda d: d["mvsc"])
                morph_points = pts

        if tp in (15, 17, 18):
            ar_base = 616 + 3 * dyn_k
            slot_atk = float(pm.get(ar_base, 0.0))
            slot_rel = float(pm.get(ar_base + 1, 0.0))
            slot_ar_en = bool(int(round(pm.get(ar_base + 2, 0.0))))
            dyn_k += 1
        else:
            slot_atk = None
            slot_rel = None
            slot_ar_en = None

        slots.append({
            "filter_type": tp_map[tp],
            "channel_mask": ch_mask,
            "freq_hz": f0,
            "q": q_val,
            "gain_db": gain,
            "order": order,
            "threshold_db": thresh,
            "attack_ms": slot_atk,
            "release_ms": slot_rel,
            "enable_ar": slot_ar_en,
            "morph_points": morph_points,
        })
    return {
        "type": "tone_bank",
        "phase_flip_mask": int(round(pm.get(9, 0))),
        "input_gain_db": float(pm.get(4, 0.0)),
        "output_gain_db": float(pm.get(13, 0.0)),
        "morph_from_taper_db": bool(morph_from_taper_db),
        "slots": slots,
    }


def _extract_xtc(pm, ap):
    w_dict = ap.get("DspLibXTC_customFilterDictionary", {}).get("Setup_0", {}).get("W", {})
    if not w_dict:
        hll = [1.0]
        hrl = [0.0]
        gd_pct = 0.0
    else:
        w11_re = _get_w_arr(w_dict["W11real"])
        w11_im = _get_w_arr(w_dict["W11imag"])
        w12_re = _get_w_arr(w_dict["W12real"])
        w12_im = _get_w_arr(w_dict["W12imag"])
        lp_f = _f32(pm.get(4, 9000.0))
        lp_o = _f32(pm.get(5, 4.0))
        hp_f = _f32(pm.get(6, 800.0))
        hp_o = _f32(pm.get(7, 4.0))
        bypass_xover = int(round(pm.get(10, 0.0))) != 0
        bypass_fir_opt = int(round(pm.get(11, 0.0))) != 0
        n_fir = min(128, max(1, int(math.ceil(pm.get(12, 2.0) * SR / 2000.0)) * 2 - 1))
        tuk_a = _f32(pm.get(13, 0.2))
        gd_pct = float(pm.get(14, 10.48))
        delay = min(n_fir - 1, max(0, int(math.ceil(_f32(_f32(n_fir) * _f32(gd_pct) / 100.0 - 0.5)))))
        sr_f = _f32(SR)
        delay_f = _f32(_f32(_f32(delay) / sr_f) * sr_f)
        mix = _f32(_f32(pm.get(18, 50.0)) / 100.0)
        gain_trim_db = _f32(pm.get(21, 0.0))
        trim = 1.0 if gain_trim_db == 0.0 else _f32(10.0 ** (gain_trim_db / 20.0))

        n2 = len(w12_re)
        nfft = n2 * 2
        ph_r = [0.0] * n2
        ph_i = [0.0] * n2
        ph_r[0] = 1.0
        ph_i[0] = -1.0 if (delay & 1) else 1.0
        for k in range(1, n2):
            ang = -2.0 * math.pi * float(k) * float(delay_f) / float(nfft)
            ph_r[k] = _f32(math.cos(ang))
            ph_i[k] = _f32(math.sin(ang))

        m_resp = [0.0] * n2
        for k in range(1, n2):
            if bypass_xover:
                m_resp[k] = mix
            else:
                ff = _f32(_f32(k) * sr_f / _f32(nfft))
                m_hp = _f32(1.0 / (1.0 + _f32(math.exp(_f32(hp_o * _f32(math.log(_f32(hp_f / ff))))))))
                m_lp = _f32(1.0 - _f32(1.0 / (1.0 + _f32(math.exp(_f32(lp_o * _f32(math.log(_f32(lp_f / ff)))))))))
                m_resp[k] = _f32(mix * _f32(m_hp * m_lp))

        win = _tukey_symmetric(n_fir, tuk_a)

        def _synth_one(wr, wi, is_same):
            half_spec = [0.0j] * (n2 + 1)
            r_last = 0.0
            i_last = 0.0
            for k in range(1, n2):
                mk = m_resp[k]
                if is_same:
                    er = _f32(_f32(mk * wr[k]) + _f32(1.0 - mk))
                    ei = _f32(mk * wi[k])
                else:
                    er = _f32(mk * wr[k])
                    ei = _f32(mk * wi[k])
                rk = _f32(_f32(er * ph_r[k]) - _f32(ei * ph_i[k]))
                ik = _f32(_f32(er * ph_i[k]) + _f32(ei * ph_r[k]))
                half_spec[k] = complex(rk, ik)
                if k == n2 - 1:
                    r_last = rk
                    i_last = ik
            half_spec[0] = complex(1.0 if is_same else 0.0, 0.0)
            nyq = (-1.0 if i_last < 0.0 else 1.0) * _f32(math.hypot(r_last, i_last))
            half_spec[n2] = complex(nyq, 0.0)

            h1k = [_f32(v) for v in _irfft(half_spec)]
            h_win = [_f32(h1k[i] * win[i]) for i in range(n_fir)]
            if not bypass_fir_opt:
                dc = _f32(_f32(sum(h1k) - sum(h_win)) / _f32(n_fir))
                h_win = [_f32(v + dc) for v in h_win]
            if trim != 1.0:
                h_win = [_f32(v * trim) for v in h_win]
            return h_win

        hll = _synth_one(w11_re, w11_im, True)
        hrl = _synth_one(w12_re, w12_im, False)
    return {
        "type": "xtc",
        "speaker_spacing_cm": float(pm.get(35, 19.0)),
        "listening_distance_cm": float(pm.get(36, 60.0)),
        "opening_angle_deg": float(pm.get(37, 60.0)),
        "group_delay_percent": float(gd_pct),
        "wet_mix_percent": float(pm.get(18, 50.0)),
        "h_same": hll,
        "h_cross": hrl,
    }


def _extract_var_eq(ap):
    tp_map = {
        0: "parametric",
        1: "low_pass",
        2: "high_pass",
        3: "resonant_low_pass",
        4: "resonant_high_pass",
        5: "band_pass",
        6: "band_stop",
        7: "low_shelf",
        8: "high_shelf",
        9: "resonant_low_shelf",
        10: "resonant_high_shelf",
    }
    gp, banks_raw = parse_vareq_banks(ap)
    if not banks_raw:
        return None
    breakpoints = [float(gp.get(i, 0.2 * i)) for i in (1, 2, 3, 4)]
    banks = []
    for bk in banks_raw:
        bands = []
        for b in range(8):
            if bk.get(1000 + b, 1.0) >= 0.5:
                continue
            tp = int(round(bk.get(2000 + b, 0)))
            bands.append({
                "filter_type": tp_map.get(tp, "parametric"),
                "freq_hz": float(bk.get(3000 + b, 1000.0)),
                "gain_db": float(bk.get(4000 + b, 0.0)),
                "bandwidth_oct": float(max(bk.get(5000 + b, 0.5), 0.05)),
            })
        banks.append({"global_gain_db": float(bk.get(0, 0.0)), "bands": bands})
    return {
        "type": "var_eq",
        "pre_gain_db": float(gp.get(7, 0.0)),
        "breakpoints": breakpoints,
        "banks": banks,
    }


def _bspline3_eval(ctrl, t):
    """Evaluate a uniform cubic B-spline with 7 control points at t in [0, 4]."""
    seg = min(3, max(0, int(math.floor(t))))
    u = t - seg
    u2 = u * u
    u3 = u2 * u
    b0 = ((1.0 - u) ** 3) / 6.0
    b1 = (3.0 * u3 - 6.0 * u2 + 4.0) / 6.0
    b2 = (-3.0 * u3 + 3.0 * u2 + 3.0 * u + 1.0) / 6.0
    b3 = u3 / 6.0
    return b0 * ctrl[seg] + b1 * ctrl[seg + 1] + b2 * ctrl[seg + 2] + b3 * ctrl[seg + 3]


def _extract_volt(pm):
    pre_gain = float(pm.get(5, 0.0))
    offs = [float(pm.get(3072 + k, 0.0)) for k in range(5)]
    ctrl = [offs[0], offs[0], offs[1], offs[2], offs[3], offs[4], offs[4]]
    curve = []
    for i in range(17):
        base = float(pm.get(1024 + i, -63.5 + i * 3.96875))
        spline_off = _bspline3_eval(ctrl, i / 4.0)
        curve.append(round(base + pre_gain + spline_off, 6))
    return {
        "type": "volume_taper",
        "curve_db": curve,
    }


def _extract_mstk(pm, ap):
    algo = int(round(pm.get(70, 0)))
    rel_ms = max(pm.get(62, 50.0), 5.0)
    ovs = bool(int(round(pm.get(69, 1 if algo == 3 else 0))))
    auto = ap.get("automation", {}).get("0", {})
    auto_pids = {0: "4", 1: "29", 2: "54", 3: "79"}
    bands = []
    for k in range(4):
        base = 10 + 13 * k
        pts_raw = auto.get(auto_pids[k], [])
        auto_pts = [[float(x[0]), float(x[1])] for x in pts_raw]
        b_sat_en = bool(int(round(pm.get(71 + 2 * k, 0))))
        b_sat_fl = int(round(pm.get(72 + 2 * k, 1)))
        bands.append({
            "enabled": bool(int(round(pm.get(base + 0, 1)))),
            "bypassed": bool(int(round(pm.get(base + 1, 0)))),
            "muted": bool(int(round(pm.get(base + 3, 0)))),
            "input_gain_db": float(pm.get(65 + k, 0.0)),
            "makeup_gain_db": float(pm.get(base + 12, 0.0)),
            "threshold_db": float(pm.get(base + 4, -10.0)),
            "ratio": float(max(pm.get(base + 5, 1.0), 1.0)),
            "max_cut_db": float(min(pm.get(base + 6, -10.0), 0.0)),
            "knee_db": 28.0,
            "det_offset_db": 0.0,
            "attack_ms": 0.5,
            "release_ms": float(rel_ms),
            "up_threshold_db": float(pm.get(base + 7, -40.0)),
            "up_ratio": float(max(pm.get(base + 8, 1.0), 1.0)),
            "up_max_boost_db": float(max(pm.get(base + 9, 0.0), 0.0)),
            "exp_threshold_db": float(pm.get(base + 10, -70.0)),
            "auto_thresholds_db": auto_pts,
            "saturation_enabled": b_sat_en,
            "saturation_flavor": b_sat_fl,
        })
    any_sat = any(b["saturation_enabled"] for b in bands)
    sat_fl = next((b["saturation_flavor"] for b in bands if b["saturation_enabled"]), 1)
    return {
        "type": "mb_comp",
        "input_gain_db": float(pm.get(1, 0.0)),
        "output_gain_db": float(pm.get(2, 0.0)),
        "bandwidth_comp": bool(int(round(pm.get(3, 1)))),
        "algo_version": algo,
        "crossover_hz": [float(pm.get(4, 200.0)), float(pm.get(6, 1000.0)), float(pm.get(8, 8000.0))],
        "crossover_orders": [float(pm.get(5, 4.0)), float(pm.get(7, 4.0)), float(pm.get(9, 4.0))],
        "overshoot_comp": ovs,
        "saturation_enabled": any_sat,
        "saturation_flavor": sat_fl,
        "max_saturation_db": 0.5,
        "bands": bands,
    }


def _extract_cfrk(pm, channel_mask):
    lim_en = bool(int(round(pm.get(14, 1))))
    return {
        "type": "control_freak",
        "channel_mask": int(channel_mask),
        "lookahead_samples": max(1, int(round(pm.get(7, 0.5) * SR / 1000.0))),
        "limiter_enabled": lim_en,
        "limiter_threshold_db": float(pm.get(3, 0.0)),
        "release_ms": float(pm.get(5, 10.0)),
        "oversampling_mode": int(round(pm.get(1, 0))),
        "saturation_enabled": bool(int(round(pm.get(16, 0)))),
        "saturation_flavor": int(round(pm.get(10, 0))),
        "max_saturation_db": float(pm.get(17, 1.0)),
        "input_gain_db": float(pm.get(2, 0.0)) if int(round(pm.get(11, 1))) else 0.0,
        "output_gain_db": float(pm.get(8, 0.0)) if int(round(pm.get(15, 1))) else 0.0,
        "true_peak": bool(int(round(pm.get(6, 1)))),
        "de_esser_hz": float(pm.get(18, 10000.0)),
        "de_esser_db": float(pm.get(19, 0.0)),
        "de_esser_q": float(pm.get(20, 1.0)),
    }


def _extract_pchr(pm):
    return {
        "type": "matrix",
        "matrix": [
            [float(pm.get(0, 1.0)), float(pm.get(1, 0.0))],
            [float(pm.get(2, 0.0)), float(pm.get(3, 1.0))],
        ],
    }


def _extract_lsm_resonators(pm, n_ch):
    comp_global = int(round(pm.get(1048587, 1)))
    lat_samp = max(0, int(round(pm.get(1048576, 7.333333) * SR / 1000.0)))
    by_cfg = {}
    for c in range(n_ch):
        tid = int(round(pm.get(2052 + c, 0)))
        tb = (15 + tid) * 1024
        use_comp = int(round(pm.get(tb + 24, 0)))
        if comp_global and use_comp:
            rdc = pm.get(tb + 1, 4.0)
            bl = pm.get(tb + 4, 0.7)
            mms = pm.get(tb + 5, 0.75) * 1e-3
            rms = pm.get(tb + 6, 0.8)
            kms = pm.get(tb + 7, 8000.0)
            f_des = pm.get(tb + 25, 300.0)
            q_des = pm.get(tb + 26, 1.4)
            max_dc = pm.get(tb + 27, 1.2)
            f0 = math.sqrt(kms / mms) / (2.0 * math.pi)
            q0 = math.sqrt(kms * mms) / (rms + (bl * bl) / rdc)
            fp = max(f_des, f0 * (10.0 ** (-max_dc / 40.0)))
            qp = q_des
            w0 = 2.0 * math.pi * f0
            wp = 2.0 * math.pi * fp
            c2 = 2.0 * SR
            b0 = c2 * c2 + (w0 / q0) * c2 + w0 * w0
            b1 = -2.0 * c2 * c2 + 2.0 * w0 * w0
            b2 = c2 * c2 - (w0 / q0) * c2 + w0 * w0
            a0 = c2 * c2 + (wp / qp) * c2 + wp * wp
            a1 = -2.0 * c2 * c2 + 2.0 * wp * wp
            a2 = c2 * c2 - (wp / qp) * c2 + wp * wp
            b = (round(b0 / a0, 12), round(b1 / a0, 12), round(b2 / a0, 12))
            a = (1.0, round(a1 / a0, 12), round(a2 / a0, 12))
        else:
            b = (1.0, 0.0, 0.0)
            a = (1.0, 0.0, 0.0)
        key = (lat_samp, b, a)
        by_cfg[key] = by_cfg.get(key, 0) | (1 << c)

    configs = []
    for (d_samp, b, a), mask in by_cfg.items():
        configs.append({
            "channel_mask": mask,
            "delay_samples": d_samp,
            "b": list(b),
            "a": list(a),
        })
    return {"type": "lsm_resonators", "configs": configs}


def _resolve_prop_plist(aid_dir, raw_path):
    """Resolve a propstrip macOS path strictly inside `aid_dir` (or sibling `aid_dir.parent`)."""
    aid_dir = pathlib.Path(aid_dir).resolve()
    base = os.path.basename(raw_path)
    candidates = []
    for raw_cand in (aid_dir / "DSP" / "Strips" / base, aid_dir / "DSP" / "Graphs" / base):
        resolved = raw_cand.resolve()
        try:
            resolved.relative_to(aid_dir)
            candidates.append(resolved)
        except ValueError:
            pass
    prefix = "/System/Library/Audio/Tunings/"
    if raw_path.startswith(prefix):
        rel = pathlib.PurePosixPath(raw_path[len(prefix):])
        if not rel.is_absolute() and ".." not in rel.parts:
            cand = (aid_dir.parent / pathlib.Path(*rel.parts)).resolve()
            try:
                cand.relative_to(aid_dir.parent)
                candidates.append(cand)
            except ValueError:
                pass
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _compute_band_spl_offset_db(ir_bytes, gain_v, f_lo, f_hi):
    """Mean acoustic SPL sensitivity (dB SPL at 0 dBFS RMS) over [f_lo, f_hi] Hz from a float32 Pa/V IR."""
    if not ir_bytes or len(ir_bytes) < 4:
        return None
    n = len(ir_bytes) // 4
    h = struct.unpack(f"<{n}f", ir_bytes[: n * 4])
    f_lo_c = max(200.0, float(f_lo))
    f_hi_c = min(0.48 * SR, max(f_lo_c + 100.0, float(f_hi)))
    steps = 25
    mags = []
    for k in range(steps):
        f = f_lo_c + (f_hi_c - f_lo_c) * (k / max(1, steps - 1))
        w = -2.0 * math.pi * f / float(SR)
        re = 0.0
        im = 0.0
        for idx, tap in enumerate(h):
            ang = w * idx
            re += tap * math.cos(ang)
            im += tap * math.sin(ang)
        mags.append(math.hypot(re, im))
    mean_pa_per_v = sum(mags) / max(1, len(mags))
    if mean_pa_per_v <= 1e-12 or gain_v <= 0.0:
        return None
    return 20.0 * math.log10((mean_pa_per_v * gain_v) / 20e-6)


def _extract_lsid_vi_scales(eff_by_name):
    """Extract (v_full_scale, i_full_scale) per speaker type from sibling `lsid` (`SysID`) preset."""
    for eff in eff_by_name.values():
        ap = eff.get("aupreset", {})
        if ap.get("subtype") == 1819502948:  # 'lsid'
            lpm = parse_aupreset_global_params(ap)
            scales = {}
            # spk_type 0 (woofer): pid 2049 (V), 2048 (I); spk_type 1 (tweeter): pid 9217 (V), 9216 (I)
            for stype, (i_pid, v_pid) in ((0, (2048, 2049)), (1, (9216, 9217))):
                v_fs = lpm.get(v_pid)
                i_fs = lpm.get(i_pid)
                if v_fs is not None and i_fs is not None and v_fs > 0.0 and i_fs > 0.0:
                    scales[stype] = (float(v_fs), float(i_fs))
            return scales
    return {}


def _build_safety_config(aid, plan, eff_by_name):
    n_out = plan["num_out"]
    prot_steps = [s for s in plan["steps"] if s.get("au_sub") in ("lsm2", "spp3", "atsp")]
    if len(prot_steps) != 1:
        raise ValueError(f"{aid}: expected 1 protection box, got {len(prot_steps)}")
    ps = prot_steps[0]
    sub = ps["au_sub"]
    eff = eff_by_name[ps["name"]]
    pm = parse_aupreset_global_params(eff.get("aupreset", {}))

    if sub == "lsm2":
        la_samp = max(1, int(round(pm.get(1048576, 7.333333) * SR / 1000.0)))
        slow_rel_s = max(1.0, float(pm.get(1048578, 100000.0)) / 1000.0)
        ctrl_pk = bool(int(round(pm.get(1048580, 1))))
        ctrl_dsp = bool(int(round(pm.get(1048581, 0))))
        ctrl_vel = bool(int(round(pm.get(1048582, 1))))
        ctrl_pwr = bool(int(round(pm.get(1048583, 0))))
        link_slow = bool(int(round(pm.get(1048586, 1))))
        enable_cl = bool(int(round(pm.get(1, 0))))

        lsid_scales = _extract_lsid_vi_scales(eff_by_name)

        # Prop 6632 (`*-aufx-flow-appl.plist`) provides tweeter/woofer acoustic sensitivity
        # used by LSM2's psychoacoustic rub-and-buzz masking curve. When the board's propstrip
        # declares prop 6632, fail closed if the referenced plist is missing rather than
        # silently compiling a degraded config with a mismatched SHA-256.
        flow_ch_data = []
        for pr in ps.get("props", []):
            if pr.get("Number") == 6632 and "Path" in pr:
                resolved = _resolve_prop_plist(plan["aid_dir"], pr["Path"])
                if resolved is None:
                    raise FileNotFoundError(
                        f"{aid}: missing prop 6632 plist {os.path.basename(pr['Path'])} in {plan['aid_dir']}"
                    )
                with open(resolved, "rb") as f:
                    flow_pl = plistlib.load(f)
                flow_ch_data = flow_pl.get("ChannelData", [])
                break

        power_rail = None
        if ctrl_pwr:
            pb = 1025 << 10
            power_rail = {
                "enabled": True,
                "time_scales_s": [float(pm.get(pb + 13 + k, v)) for k, v in enumerate((0.001, 0.1, 1.0, 60.0))],
                "hard_limits_w": [float(pm.get(pb + 17 + k, v)) for k, v in enumerate((100.0, 10.0, 2.8154, 2.5))],
                "max_attenuation_db": float(pm.get(pb + 25, 3.0)),
                "low_rail_power_ratio": float(pm.get(pb + 2, 1.0)),
                "low_rail_idle_power_w": float(max(0.0, pm.get(pb + 1, 0.0))),
            }

        # Map SystemNumber -> tweeter channel index (for cross-channel tweeter->woofer masking)
        sys_tweeter = {}
        for c in range(n_out):
            cb_c = (1034 + c) << 10
            bw_c = int(round(pm.get(cb_c + 29, 0)))
            st_c = int(round(pm.get(21504 + c, 0)))
            sn_c = int(round(pm.get(cb_c + 30, 0)))
            if (bw_c == 2) or (st_c == 1):
                sys_tweeter[sn_c] = c

        drivers = []
        default_names_4 = ["lw", "rw", "lt", "rt"]
        default_names_2 = ["l", "r"]
        for c in range(n_out):
            cb = (1034 + c) << 10
            tid = int(round(pm.get(2052 + c, 0)))
            tb = (15 + tid) * 1024
            spk_type = int(round(pm.get(21504 + c, 0)))
            thb = (18 + spk_type) << 10

            vfs = float(pm.get(cb + 0, 11.9))
            rpar = float(max(0.0, pm.get(cb + 1, 0.1)))
            xmax_m = float(max(1e-4, pm.get(cb + 2, 0.0004)))
            thard = float(pm.get(cb + 3, 135.0))
            tsoft = float(pm.get(cb + 4, 120.0))
            vlims = [float(pm.get(cb + 9 + k, 0.05)) for k in range(3)]
            mask_e = [float(pm.get(cb + 12 + k, v)) for k, v in enumerate((20.0, 30.0, 40.0, 60.0))]
            vlim0 = vlims[0]
            bands = [float(pm.get(cb + 17 + k, v)) for k, v in enumerate((160.0, 400.0, 600.0, 900.0, 2000.0))]
            max_vel_att = float(pm.get(cb + 22, 12.0))
            ign_lo = bool(int(round(pm.get(cb + 23, 1))))
            ign_hi = bool(int(round(pm.get(cb + 24, 1))))
            headroom = float(pm.get(cb + 26, 5.0))
            bw_enum = int(round(pm.get(cb + 29, 0)))
            sys_num = int(round(pm.get(cb + 30, 0)))

            is_tw = (bw_enum == 2) or (spk_type == 1)
            r_coil = float(pm.get(thb + 3, 32.1))
            tau_coil = float(pm.get(thb + 4, 4.7))
            r_mag = float(pm.get(thb + 5, 20.0))
            tau_mag = float(pm.get(thb + 6, 66.5))
            ambient = float(pm.get(thb + 7, 50.0))
            alpha_20c = float(pm.get(thb + 8, 0.0037004))

            rdc = float(pm.get(tb + 1, 4.2))
            bl = float(pm.get(tb + 4, 0.74))
            mms_kg = float(pm.get(tb + 5, 0.5)) * 1e-3
            rms = float(pm.get(tb + 6, 0.5))
            kms = float(pm.get(tb + 7, 4000.0))

            vel_lo = 0.5 * (bands[0] + bands[1]) if ign_lo else max(40.0, bands[0])
            vel_hi = 0.5 * (bands[3] + bands[4]) if ign_hi else bands[4]
            # Cover Bands 0..2 when displacement control is active (e.g. Neo peaks at 250-522 Hz).
            disp_hz = max(140.0, 0.5 * (bands[2] + bands[3]) if ctrl_dsp else 220.0)

            vel_masking = None
            if ctrl_vel and (not is_tw) and vlims[0] > 0.0 and vlims[2] >= vlims[0]:
                src_ch = sys_tweeter.get(sys_num, c)
                cb_src = (1034 + src_ch) << 10
                mask_f_lo = float(pm.get(cb_src + 5, 8000.0))
                mask_f_hi = float(pm.get(cb_src + 6, 12000.0))
                mask_atk = float(max(1e-3, pm.get(cb_src + 7, 0.01)))
                mask_rel = float(max(1e-3, pm.get(cb_src + 8, 0.1)))
                mask_atk_fast = float(max(1e-4, pm.get(cb_src + 27, 15.0) * 1e-3))
                mask_atk_range = float(max(1.0, pm.get(cb_src + 28, 75.0)))
                spl_off = None
                ir_taps = []
                if c < len(flow_ch_data):
                    fcd = flow_ch_data[c]
                    if src_ch != c and "TweeterResponse" in fcd:
                        raw_ir = fcd["TweeterResponse"]
                        spl_off = _compute_band_spl_offset_db(
                            raw_ir,
                            float(fcd.get("TweeterGain", vfs)),
                            mask_f_lo,
                            mask_f_hi,
                        )
                        n_ir = min(1024, len(raw_ir) // 4)
                        ir_taps = [float(v) for v in struct.unpack(f"<{n_ir}f", raw_ir[: n_ir * 4])]
                    elif "PressureResponse" in fcd:
                        raw_ir = fcd["PressureResponse"]
                        spl_off = _compute_band_spl_offset_db(
                            raw_ir,
                            float(fcd.get("AnalogGain", vfs)),
                            mask_f_lo,
                            mask_f_hi,
                        )
                        n_ir = min(1024, len(raw_ir) // 4)
                        ir_taps = [float(v) for v in struct.unpack(f"<{n_ir}f", raw_ir[: n_ir * 4])]
                if spl_off is None:
                    # Fallback nominal 85 dB SPL @ 0 dBFS for full-range drivers without prop 6632.
                    spl_off = 85.0
                vel_masking = {
                    "velocity_limits_m_s": [round(v, 6) for v in vlims],
                    "mask_energy_db": [round(e, 4) for e in mask_e],
                    "mask_band_hz": [round(mask_f_lo, 2), round(mask_f_hi, 2)],
                    "mask_attack_s": round(mask_atk, 5),
                    "mask_release_s": round(mask_rel, 5),
                    "mask_attack_fast_s": round(mask_atk_fast, 5),
                    "mask_attack_range_db": round(mask_atk_range, 3),
                    "source_channel": int(src_ch),
                    "spl_offset_db": round(float(spl_off), 3),
                    "tweeter_ir": ir_taps,
                }

            dname = default_names_4[c] if n_out == 4 else (default_names_2[c] if n_out == 2 else f"ch{c}")
            spts_key = f"spA{c}" if enable_cl else None
            sense_mode = "closed_loop" if enable_cl else "open_loop"

            amp_cfg = {
                "volts_full_scale": vfs,
                "sense_mode": sense_mode,
                "r_min_ohms": round(rdc, 4),
            }
            if enable_cl and spk_type in lsid_scales:
                amp_cfg["vi_v_full_scale"] = lsid_scales[spk_type][0]
                amp_cfg["vi_i_full_scale"] = lsid_scales[spk_type][1]

            drivers.append({
                "name": dname,
                "spts_key": spts_key,
                "link_group": None,
                "thermal_link_group": 0 if link_slow else sys_num,
                "thermal": {
                    "r_coil_k_per_w": r_coil,
                    "tau_coil_s": tau_coil,
                    "r_magnet_k_per_w": r_mag,
                    "tau_magnet_s": tau_mag,
                    "ambient_c": ambient,
                    "soft_limit_c": tsoft,
                    "hard_limit_c": thard,
                    "alpha_20c": alpha_20c,
                    "parasitic_r_ohms": rpar,
                    "headroom_c": headroom,
                    "slow_release_s": slow_rel_s,
                    "use_back_emf_power": (not is_tw),
                },
                "mechanical": {
                    "rdc_ohms": rdc,
                    "bl_tm": bl,
                    "mms_kg": mms_kg,
                    "rms_kg_per_s": rms,
                    "kms_n_per_m": kms,
                    "x_max_m": xmax_m,
                    "amplitude_limit": float(pm.get(cb + 16, 1.0)),
                    "control_displacement": ctrl_dsp and (not is_tw),
                    "control_velocity": ctrl_vel and (not is_tw),
                    "control_sample_peak": ctrl_pk,
                    "velocity_limit_m_s": vlim0 if (ctrl_vel and not is_tw) else 0.0,
                    "max_velocity_attenuation_db": max_vel_att,
                    "velocity_band_hz": [float(vel_lo), float(vel_hi)],
                    "band_centers_hz": [round(b, 4) for b in bands],
                    "velocity_ignore_low_band": ign_lo,
                    "velocity_ignore_high_band": ign_hi,
                    "velocity_masking": vel_masking,
                    "displacement_band_hz": float(disp_hz),
                    "pilot_headroom": 0.015848932,
                },
                "amp": amp_cfg,
                "calibration_bounds": {
                    "r_min_ohms": float(pm.get(thb + 12, 2.5 if enable_cl else round(rdc * 0.6, 3))),
                    "r_max_ohms": float(pm.get(thb + 13, 6.0 if enable_cl else round(rdc * 1.6, 3))),
                    "t_min_c": float(pm.get(thb + 10, 10.0)),
                    "t_max_c": float(pm.get(thb + 11, 70.0)),
                    "default_t_ref_c": 25.0,
                    "default_r_ref_ohms": rdc,
                    "uncalibrated_margin_c": 0.0,
                },
            })
        fast_rel_ms = float(max(1.0, pm.get(1048577, 100.0)))
        return sub, {
            "lookahead_samples": la_samp,
            "fast_attack_ms": 0.5,
            "fast_release_ms": fast_rel_ms,
            "thermal_release_ms": 500.0,
            "power_rail": power_rail,
            "drivers": drivers,
        }

    if sub == "spp3":
        p64 = None
        for pr in ps.get("props", []):
            if pr.get("Number") == 64003 and "Path" in pr:
                resolved = _resolve_prop_plist(plan["aid_dir"], pr["Path"])
                if resolved is not None:
                    with open(resolved, "rb") as f:
                        p64 = plistlib.load(f)
                    break
        if p64 is None:
            raise FileNotFoundError(f"{aid}: missing prop 64003 plist in {plan['aid_dir']}")

        tamb = float(p64.get("Thermal_AmbientTemp", 50.0))
        slow_rel_s = float(p64.get("Thermal_GainReleaseTime_s", 20.0))
        ctrl_dsp = bool(p64.get("EnableDisplacementControl", False))
        csp = p64.get("ChannelSpecificParams", {})

        drivers = []
        for c in range(n_out):
            cd = csp[f"Channel{c}"]
            th = cd.get("OL_thermal", {})
            dp = cd.get("OL_disp", {})
            cl = cd.get("CL", {})
            sname = str(cd.get("SpeakerName", f"ch{c}"))
            sgrp = int(cd.get("SpeakerGroup", 0))

            rdc = float(th.get("Reb_ref", 3.5))
            t_lim = float(th.get("TemperatureLimit", 140.0))
            hard_c = min(t_lim, 145.0)
            soft_c = min(t_lim, 140.0) - 5.0

            rmin = float(cl.get("RebRangeMin", rdc * 0.75))
            rmax = float(cl.get("RebRangeMax", rdc * 1.8))
            tmin = float(cl.get("CalTempRangeMin", 10.0))
            tmax = float(cl.get("CalTempRangeMax", 50.0))

            drivers.append({
                "name": sname.lower(),
                "spts_key": f"spA{c}",
                "link_group": None,
                "thermal_link_group": sgrp,
                "thermal": {
                    "r_coil_k_per_w": float(th.get("T_sett_vc", 30.0)),
                    "tau_coil_s": float(th.get("tau_Tvc", 3.0)),
                    "r_magnet_k_per_w": float(th.get("T_sett_mg", 30.0)),
                    "tau_magnet_s": float(th.get("tau_Tmg", 100.0)),
                    "ambient_c": tamb,
                    "soft_limit_c": soft_c,
                    "hard_limit_c": hard_c,
                    "alpha_20c": float(cl.get("a_t_20C", 0.00375)),
                    "parasitic_r_ohms": float(th.get("Rshunt", 0.0)),
                    "headroom_c": float(th.get("HardTempLimitHeadroom", 10.0)),
                    "slow_release_s": slow_rel_s,
                    "use_back_emf_power": False,
                },
                "mechanical": {
                    "rdc_ohms": rdc,
                    "bl_tm": float(max(0.1, dp.get("phi", 0.76))),
                    "mms_kg": float(max(1e-5, dp.get("mt", 0.0002))),
                    "rms_kg_per_s": float(max(0.01, dp.get("ct", 0.25))),
                    "kms_n_per_m": float(max(100.0, dp.get("kt", 3000.0))),
                    "x_max_m": float(max(1e-4, float(dp.get("x_lim", 0.3)) * 1e-3)),
                    "amplitude_limit": 1.0,
                    "control_displacement": ctrl_dsp,
                    "control_velocity": False,
                    "control_sample_peak": True,
                    "velocity_limit_m_s": 0.0,
                    "max_velocity_attenuation_db": 12.0,
                    "velocity_band_hz": [350.0, 1100.0],
                    "displacement_band_hz": 220.0,
                    "pilot_headroom": 0.015848932,
                },
                "amp": {
                    "volts_full_scale": float(dp.get("ag", 11.89)),
                    "sense_mode": "closed_loop",
                    "r_min_ohms": round(rdc, 4),
                    "vi_v_full_scale": float(cl.get("VMONScale", 14.0)),
                    "vi_i_full_scale": float(cl.get("IMONScale", 3.75)),
                },
                "calibration_bounds": {
                    "r_min_ohms": rmin,
                    "r_max_ohms": rmax,
                    "t_min_c": tmin,
                    "t_max_c": tmax,
                    "default_t_ref_c": 25.0,
                    "default_r_ref_ohms": rdc,
                    "uncalibrated_margin_c": 0.0,
                },
            })
        return sub, {
            "lookahead_samples": 16,
            "fast_attack_ms": 0.5,
            "fast_release_ms": 100.0,
            "thermal_release_ms": 500.0,
            "power_rail": None,
            "drivers": drivers,
        }

    # atsp
    glink_all = int(round(pm.get(40, 0)))
    groups = []
    for g in range(3):
        b = 1 + g * 13
        mask = int(round(pm.get(b + 12, 0)))
        if mask != 0:
            groups.append((g, mask, b))

    drivers = []
    for c in range(n_out):
        matched = None
        for g, mask, b in groups:
            if mask & (1 << c):
                matched = (g, b)
                break
        if matched is None:
            g, _, b = groups[0]
        else:
            g, b = matched

        vfs = float(pm.get(b + 0, 12.0))
        rdc = float(pm.get(b + 1, 5.0))
        r_vc = float(pm.get(b + 2, 35.0))
        tau_vc = float(pm.get(b + 3, 3.0))
        r_mg = float(pm.get(b + 4, 50.0))
        tau_mg = float(pm.get(b + 5, 150.0))
        tamb = float(pm.get(b + 6, 50.0))
        tlim = float(pm.get(b + 7, 130.0))
        rel_s = max(1.0, float(pm.get(b + 9, 20000.0)) / 1000.0)
        hr = float(pm.get(b + 10, 10.0))
        grp_link = int(round(pm.get(b + 11, 0)))

        soft_c = min(tlim, 150.0)
        hard_c = min(soft_c + max(hr, 5.0), 180.0)
        th_link = 0 if glink_all else (g if grp_link else None)

        dname = f"g{g}_ch{c}" if n_out > 1 else "mono"
        drivers.append({
            "name": dname,
            "spts_key": None,
            "link_group": None,
            "thermal_link_group": th_link,
            "thermal": {
                "r_coil_k_per_w": r_vc,
                "tau_coil_s": tau_vc,
                "r_magnet_k_per_w": r_mg,
                "tau_magnet_s": tau_mg,
                "ambient_c": tamb,
                "soft_limit_c": soft_c,
                "hard_limit_c": hard_c,
                "alpha_20c": 0.00393,
                "parasitic_r_ohms": 0.0,
                "headroom_c": max(5.0, min(hr, 15.0)),
                "slow_release_s": rel_s,
                "use_back_emf_power": False,
            },
            "mechanical": {
                "rdc_ohms": rdc,
                "bl_tm": 0.5,
                "mms_kg": 0.0005,
                "rms_kg_per_s": 0.5,
                "kms_n_per_m": 4000.0,
                "x_max_m": 0.0005,
                "amplitude_limit": 1.0,
                "control_displacement": False,
                "control_velocity": False,
                "control_sample_peak": True,
                "velocity_limit_m_s": 0.0,
                "max_velocity_attenuation_db": 12.0,
                "velocity_band_hz": [350.0, 1100.0],
                "displacement_band_hz": 220.0,
                "pilot_headroom": 0.015848932,
            },
            "amp": {
                "volts_full_scale": vfs,
                "sense_mode": "open_loop",
                "r_min_ohms": round(rdc, 4),
            },
            "calibration_bounds": {
                "r_min_ohms": round(rdc * 0.6, 3),
                "r_max_ohms": round(rdc * 1.6, 3),
                "t_min_c": 10.0,
                "t_max_c": 70.0,
                "default_t_ref_c": 25.0,
                "default_r_ref_ohms": rdc,
                "uncalibrated_margin_c": 0.0,
            },
        })
    return sub, {
        "lookahead_samples": 16,
        "fast_attack_ms": 0.5,
        "fast_release_ms": 100.0,
        "thermal_release_ms": 500.0,
        "power_rail": None,
        "drivers": drivers,
    }


def _compile_dsp_stages(aid, plan, eff_by_name):
    mvol_boxes = set()
    bal_ramp_boxes = set()
    for wgp in plan["wire_graph_params"]:
        gp = wgp["graph_param"]
        b = wgp["box"]
        if gp == "mvol":
            for s in plan["steps"]:
                if s["name"] == b and s["kind"] == "dbgn":
                    mvol_boxes.add(b)
        elif gp in ("lbal", "rbal", "rpss"):
            bal_ramp_boxes.add(b)

    taper_morph_boxes = set()
    for wp in plan["wire_params"]:
        if wp["src_param"] == 100 and wp["dst_param"] == 3:
            taper_morph_boxes.add(wp["dst_box"])

    bus_ch = plan["num_in"]
    buf_state = {plan["in_buf"]: [[(c, 1.0)] for c in range(bus_ch)]}
    buf_mvol = {plan["in_buf"]: False}

    def is_identity_mapping(mapping, expected_n):
        return len(mapping) == expected_n and all(
            len(taps) == 1 and taps[0][0] == i and abs(taps[0][1] - 1.0) < 1e-9
            for i, taps in enumerate(mapping)
        )

    def ensure_bus_layout(mapping, stages):
        nonlocal bus_ch
        if is_identity_mapping(mapping, bus_ch):
            return [[(c, 1.0)] for c in range(bus_ch)]
        outputs = [[{"src": int(src), "gain": float(g)} for src, g in ch_taps] for ch_taps in mapping]
        stages.append({"type": "route", "outputs": outputs})
        bus_ch = len(mapping)
        return [[(c, 1.0)] for c in range(bus_ch)]

    def subset_channels(mapping):
        chs = []
        for ch_taps in mapping:
            if len(ch_taps) != 1 or abs(ch_taps[0][1] - 1.0) >= 1e-9:
                raise ValueError(f"{aid}: non-trivial tap in subset: {mapping}")
            chs.append(ch_taps[0][0])
        return chs

    def make_mask(chs):
        m = 0
        for c in chs:
            m |= (1 << c)
        return m

    stages = []
    for s in plan["steps"]:
        k = s["kind"]
        nm = s["name"]
        ib = s["in_bufs"]
        ob = s["out_bufs"]
        if not ob and k != "au":
            continue

        if k in ("nfnp", "reblocker", "srlconverter"):
            if ib and ob:
                buf_state[ob[0]] = buf_state[ib[0]]
                buf_mvol[ob[0]] = buf_mvol.get(ib[0], False)
        elif k == "split":
            src = buf_state[ib[0]]
            mv = buf_mvol.get(ib[0], False)
            for p, out_b in enumerate(ob):
                buf_state[out_b] = [src[p]]
                buf_mvol[out_b] = mv
        elif k == "join":
            joined = []
            for in_b in ib:
                joined.extend(buf_state[in_b])
            buf_state[ob[0]] = joined
            if ib and all(buf_mvol.get(b, False) for b in ib):
                new_st = ensure_bus_layout(buf_state[ob[0]], stages)
                buf_state[ob[0]] = new_st
                stages.append({"type": "volume_taper", "curve_db": list(STANDARD_TAPER_DB)})
            buf_mvol[ob[0]] = False
        elif k == "sum":
            n_src = len(ib)
            w = 1.0 / float(n_src)
            taps = []
            for in_b in ib:
                for ch_taps in buf_state[in_b]:
                    for sc, sw in ch_taps:
                        taps.append((sc, sw * w))
            buf_state[ob[0]] = [taps]
            buf_mvol[ob[0]] = False
        elif k == "dbgn":
            if nm in bal_ramp_boxes:
                buf_state[ob[0]] = buf_state[ib[0]]
                buf_mvol[ob[0]] = buf_mvol.get(ib[0], False)
            elif nm in mvol_boxes:
                if s["in_ch"] == bus_ch and is_identity_mapping(buf_state[ib[0]], bus_ch):
                    stages.append({"type": "volume_taper", "curve_db": list(STANDARD_TAPER_DB)})
                    buf_state[ob[0]] = buf_state[ib[0]]
                    buf_mvol[ob[0]] = False
                else:
                    buf_state[ob[0]] = buf_state[ib[0]]
                    buf_mvol[ob[0]] = True
            else:
                g_db = float(s.get("static_gain_db", 0.0))
                if abs(g_db) > 1e-6:
                    chs = subset_channels(buf_state[ib[0]])
                    mask = 0xFFFFFFFF if len(chs) == bus_ch else make_mask(chs)
                    stages.append({"type": "gain", "channel_mask": mask, "gain_db": g_db})
                buf_state[ob[0]] = buf_state[ib[0]]
                buf_mvol[ob[0]] = buf_mvol.get(ib[0], False)
        elif k == "au":
            sub = s["au_sub"]
            if not ob:
                continue
            mapping = buf_state[ib[0]]

            if sub in ("atsp", "spp3"):
                buf_state[ob[0]] = ensure_bus_layout(mapping, stages)
                continue

            if sub == "lsm2":
                buf_state[ob[0]] = ensure_bus_layout(mapping, stages)
                eff = eff_by_name[nm]
                pm = parse_aupreset_global_params(eff.get("aupreset", {}))
                stages.append(_extract_lsm_resonators(pm, bus_ch))
                continue

            if s.get("bypass", 0):
                buf_state[ob[0]] = mapping
                continue

            eff = eff_by_name[nm]
            ap = eff.get("aupreset", {})
            pm = parse_aupreset_global_params(ap)

            if sub in ("cfrk", "cdly", "buzk") and s["in_ch"] < bus_ch:
                chs = subset_channels(mapping)
                mask = make_mask(chs)
                if sub == "cfrk":
                    stages.append(_extract_cfrk(pm, mask))
                elif sub == "cdly":
                    d_samps = [max(0, int(round(pm.get(c, 0.0) * SR / 1000.0))) for c in range(len(chs))]
                    if any(d > 0 for d in d_samps):
                        stages.append({"type": "delay", "channel_mask": mask, "delays_samples": d_samps})
                elif sub == "buzk":
                    la = max(0, int(round(pm.get(2, 15.0) * SR / 1000.0)) - 1)
                    if la > 0:
                        stages.append({"type": "buzz", "channel_mask": mask, "delay_samples": la})
                buf_state[ob[0]] = mapping
                continue

            ensure_bus_layout(mapping, stages)
            buf_state[ob[0]] = [[(c, 1.0)] for c in range(bus_ch)]

            if sub == "ldnm":
                stages.append(_extract_norm(pm))
            elif sub == "vben":
                stages.append(_extract_virt_bass(pm, s["in_ch"]))
            elif sub == "tmst":
                stages.append(_extract_tone_bank(pm, bus_ch, morph_from_taper_db=(nm in taper_morph_boxes)))
            elif sub == "axtc":
                stages.append(_extract_xtc(pm, ap))
            elif sub == "vrq2":
                ve = _extract_var_eq(ap)
                if ve:
                    stages.append(ve)
            elif sub == "volt":
                stages.append(_extract_volt(pm))
            elif sub == "mstk":
                stages.append(_extract_mstk(pm, ap))
            elif sub == "cfrk":
                stages.append(_extract_cfrk(pm, (1 << bus_ch) - 1))
            elif sub == "pchr":
                stages.append(_extract_pchr(pm))
            elif sub == "cdly":
                d_samps = [max(0, int(round(pm.get(c, 0.0) * SR / 1000.0))) for c in range(bus_ch)]
                if any(d > 0 for d in d_samps):
                    stages.append({"type": "delay", "channel_mask": (1 << bus_ch) - 1, "delays_samples": d_samps})
            elif sub == "buzk":
                la = max(0, int(round(pm.get(2, 15.0) * SR / 1000.0)) - 1)
                if la > 0:
                    stages.append({"type": "buzz", "channel_mask": (1 << bus_ch) - 1, "delay_samples": la})
            elif sub == "flow":
                la = 384 if int(round(pm.get(5, 3.0))) >= 4 else 256
                stages.append({"type": "low_flow", "channel_mask": (1 << bus_ch) - 1, "delay_samples": la})
            else:
                raise ValueError(f"{aid}: unsupported AU subtype {sub}")

    ensure_bus_layout(buf_state[plan["out_buf"]], stages)
    if bus_ch != plan["num_out"]:
        raise ValueError(f"{aid}: final bus_ch={bus_ch} != num_out={plan['num_out']}")
    if buf_mvol.get(plan["out_buf"], False):
        raise ValueError(f"{aid}: unclosed mvol flag on out_buf")
    return stages


def compile_aid_dir(aid_dir, acoustic_id):
    """Compile all speaker strip variants in `aid_dir` into deterministic JSON bytes.

    Returns dict mapping filename (`AID<n>.json`, `AID<n>_spk<m>.json`) to UTF-8 bytes.
    """
    aid_dir = pathlib.Path(aid_dir)
    aid = f"AID{acoustic_id}"
    strips_dir = aid_dir / "DSP" / "Strips"
    graph_path = aid_dir / "DSP" / "Graphs" / "builtin_speaker_out.dspg"
    if not graph_path.is_file():
        raise FileNotFoundError(f"Missing {graph_path}")

    variants = [(None, "builtin_speaker_out_general.austrip")]
    if not (strips_dir / "builtin_speaker_out_general.austrip").is_file():
        raise FileNotFoundError(f"Missing {strips_dir / 'builtin_speaker_out_general.austrip'}")
    for m_str in ("0", "1", "2", "3", "4"):
        cand = f"builtin_speaker_out_general_{m_str}.austrip"
        if (strips_dir / cand).is_file():
            variants.append((int(m_str), cand))

    outputs = {}
    base_label = KNOWN_LABELS.get(aid, f"Apple Silicon Mac {aid}")
    for spk_id, strip_name in variants:
        plan, eff_by_name = compile_graph_plan(aid_dir, aid, strip_name)
        stages = _compile_dsp_stages(aid, plan, eff_by_name)
        _, safety_cfg = _build_safety_config(aid, plan, eff_by_name)
        label = base_label if spk_id is None else f"{base_label} (vendor speaker-id {spk_id})"
        cfg = {
            "schema_version": 1,
            "acoustic_id": int(acoustic_id),
            "speaker_id": spk_id,
            "model_label": label,
            "sample_rate_hz": SR,
            "input_channels": plan["num_in"],
            "output_channels": plan["num_out"],
            "safety": safety_cfg,
            "dsp": {"stages": stages},
        }
        fname = f"{aid}.json" if spk_id is None else f"{aid}_spk{spk_id}.json"
        outputs[fname] = json.dumps(cfg, indent=2, sort_keys=True).encode("utf-8")
    return outputs


# ---------------------------------------------------------------------------
# Tier 1 & Tier 2 local discovery
# ---------------------------------------------------------------------------

def _is_valid_aid_dir(path):
    path = pathlib.Path(path)
    return (
        (path / "DSP" / "Graphs" / "builtin_speaker_out.dspg").is_file()
        and (path / "DSP" / "Strips" / "builtin_speaker_out_general.austrip").is_file()
    )


def find_tuning_dir_in_raw(raw_dir, acoustic_id):
    """Locate saved `AID<n>` directory inside an extracted `all_firmware.tar.gz`."""
    if raw_dir is None:
        return None
    raw_dir = pathlib.Path(raw_dir)
    aid = f"AID{acoustic_id}"
    for cand in (
        raw_dir / "audio" / aid,
        raw_dir / "neo-board-data" / "audio" / aid,
    ):
        if _is_valid_aid_dir(cand):
            return cand
    return None


def find_tuning_dir_in_macos(macos_root, acoustic_id):
    """Locate `AID<n>` directory inside a macOS System volume or tunings root."""
    if macos_root is None:
        return None
    root = pathlib.Path(macos_root)
    aid = f"AID{acoustic_id}"
    for cand in (
        root / "System" / "Library" / "Audio" / "Tunings" / aid,
        root / "Audio" / "Tunings" / aid,
        root / aid,
    ):
        if _is_valid_aid_dir(cand):
            return cand
    return None


# ---------------------------------------------------------------------------
# Tier 3: Targeted HTTP-Range extraction from Apple's public macOS OTA CDN
# ---------------------------------------------------------------------------

_APPLE_ROOT_CA_PEM = """\
# subject= /C=US/O=Apple Inc./OU=Apple Certification Authority/CN=Apple Root CA
-----BEGIN CERTIFICATE-----
MIIEuzCCA6OgAwIBAgIBAjANBgkqhkiG9w0BAQUFADBiMQswCQYDVQQGEwJVUzET
MBEGA1UEChMKQXBwbGUgSW5jLjEmMCQGA1UECxMdQXBwbGUgQ2VydGlmaWNhdGlv
biBBdXRob3JpdHkxFjAUBgNVBAMTDUFwcGxlIFJvb3QgQ0EwHhcNMDYwNDI1MjE0
MDM2WhcNMzUwMjA5MjE0MDM2WjBiMQswCQYDVQQGEwJVUzETMBEGA1UEChMKQXBw
bGUgSW5jLjEmMCQGA1UECxMdQXBwbGUgQ2VydGlmaWNhdGlvbiBBdXRob3JpdHkx
FjAUBgNVBAMTDUFwcGxlIFJvb3QgQ0EwggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAw
ggEKAoIBAQDkkakJH5HbHkdQ6wXtXnmELes2oldMVeyLGYne+Uts9QerIjAC6Bg+
+FAJ039BqJj50cpmnCRrEdCju+QbKsMflZ56DKRHi1vUFjczy8QPTc4UadHJGXL1
XQ7Vf1+b8iUDulWPTV0N8WQ1IxVLFVkds5T39pyez1C6wVhQZ48ItCD3y6wsIG9w
tj8BMIy3Q88PnT3zK0koGsj+zrW5DtleHNbLPbU6rfQPDgCSC7EhFi501TwN22IW
q6NxkkdTVcGvL0Gz+PvjcM3mo0xFfh9Ma1CWQYnEdGILEINBhzOKgbEwWOxaBDKM
aLOPHd5lc/9nXmW8Sdh2nzMUZaF3lMktAgMBAAGjggF6MIIBdjAOBgNVHQ8BAf8E
BAMCAQYwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4EFgQUK9BpR5R2Cf70a40uQKb3
R01/CF4wHwYDVR0jBBgwFoAUK9BpR5R2Cf70a40uQKb3R01/CF4wggERBgNVHSAE
ggEIMIIBBDCCAQAGCSqGSIb3Y2QFATCB8jAqBggrBgEFBQcCARYeaHR0cHM6Ly93
d3cuYXBwbGUuY29tL2FwcGxlY2EvMIHDBggrBgEFBQcCAjCBthqBs1JlbGlhbmNl
IG9uIHRoaXMgY2VydGlmaWNhdGUgYnkgYW55IHBhcnR5IGFzc3VtZXMgYWNjZXB0
YW5jZSBvZiB0aGUgdGhlbiBhcHBsaWNhYmxlIHN0YW5kYXJkIHRlcm1zIGFuZCBj
b25kaXRpb25zIG9mIHVzZSwgY2VydGlmaWNhdGUgcG9saWN5IGFuZCBjZXJ0aWZp
Y2F0aW9uIHByYWN0aWNlIHN0YXRlbWVudHMuMA0GCSqGSIb3DQEBBQUAA4IBAQBc
NplMLXi37Yyb3PN3m/J20ncwT8EfhYOFG5k9RzfyqZtAjizUsZAS2L70c5vu0mQP
y3lPNNiiPvl4/2vIB+x9OYOLUyDTOMSxv5pPCmv/K/xZpwUJfBdAVhEedNO3iyM7
R6PVbyTi69G3cN8PReEnyvFteO3ntRcXqNx+IjXKJdXZD9Zr1KIkIxH3oayPc4Fg
xhtbCS+SsvhESPBgOJ4V9T0mZyCKM2r3DYLP3uujL/lTaltkwGMzd/c6ByxW69oP
IQ7aunMZT7XZNn/Bh1XZp5m5MkL72NVxnn6hUrcbvZNCJBIqxw8dtk2cXmPIS4AX
UKqK1drk/NAJBzewdXUh
-----END CERTIFICATE-----
# subject= /CN=Apple Root CA - G2/OU=Apple Certification Authority/O=Apple Inc./C=US
-----BEGIN CERTIFICATE-----
MIIFkjCCA3qgAwIBAgIIAeDltYNno+AwDQYJKoZIhvcNAQEMBQAwZzEbMBkGA1UE
AwwSQXBwbGUgUm9vdCBDQSAtIEcyMSYwJAYDVQQLDB1BcHBsZSBDZXJ0aWZpY2F0
aW9uIEF1dGhvcml0eTETMBEGA1UECgwKQXBwbGUgSW5jLjELMAkGA1UEBhMCVVMw
HhcNMTQwNDMwMTgxMDA5WhcNMzkwNDMwMTgxMDA5WjBnMRswGQYDVQQDDBJBcHBs
ZSBSb290IENBIC0gRzIxJjAkBgNVBAsMHUFwcGxlIENlcnRpZmljYXRpb24gQXV0
aG9yaXR5MRMwEQYDVQQKDApBcHBsZSBJbmMuMQswCQYDVQQGEwJVUzCCAiIwDQYJ
KoZIhvcNAQEBBQADggIPADCCAgoCggIBANgREkhI2imKScUcx+xuM23+TfvgHN6s
XuI2pyT5f1BrTM65MFQn5bPW7SXmMLYFN14UIhHF6Kob0vuy0gmVOKTvKkmMXT5x
ZgM4+xb1hYjkWpIMBDLyyED7Ul+f9sDx47pFoFDVEovy3d6RhiPw9bZyLgHaC/Yu
OQhfGaFjQQscp5TBhsRTL3b2CtcM0YM/GlMZ81fVJ3/8E7j4ko380yhDPLVoACVd
J2LT3VXdRCCQgzWTxb+4Gftr49wIQuavbfqeQMpOhYV4SbHXw8EwOTKrfl+q04tv
ny0aIWhwZ7Oj8ZhBbZF8+NfbqOdfIRqMM78xdLe40fTgIvS/cjTf94FNcX1RoeKz
8NMoFnNvzcytN31O661A4T+B/fc9Cj6i8b0xlilZ3MIZgIxbdMYs0xBTJh0UT8TU
gWY8h2czJxQI6bR3hDRSj4n4aJgXv8O7qhOTH11UL6jHfPsNFL4VPSQ08prcdUFm
IrQB1guvkJ4M6mL4m1k8COKWNORj3rw31OsMiANDC1CvoDTdUE0V+1ok2Az6DGOe
HwOx4e7hqkP0ZmUoNwIx7wHHHtHMn23KVDpA287PT0aLSmWaasZobNfMmRtHsHLD
d4/E92GcdB/O/WuhwpyUgquUoue9G7q5cDmVF8Up8zlYNPXEpMZ7YLlmQ1A/bmH8
DvmGqmAMQ0uVAgMBAAGjQjBAMB0GA1UdDgQWBBTEmRNsGAPCe8CjoA1/coB6HHcm
jTAPBgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBBjANBgkqhkiG9w0BAQwF
AAOCAgEAUabz4vS4PZO/Lc4Pu1vhVRROTtHlznldgX/+tvCHM/jvlOV+3Gp5pxy+
8JS3ptEwnMgNCnWefZKVfhidfsJxaXwU6s+DDuQUQp50DhDNqxq6EWGBeNjxtUVA
eKuowM77fWM3aPbn+6/Gw0vsHzYmE1SGlHKy6gLti23kDKaQwFd1z4xCfVzmMX3z
ybKSaUYOiPjjLUKyOKimGY3xn83uamW8GrAlvacp/fQ+onVJv57byfenHmOZ4VxG
/5IFjPoeIPmGlFYl5bRXOJ3riGQUIUkhOb9iZqmxospvPyFgxYnURTbImHy99v6Z
SYA7LNKmp4gDBDEZt7Y6YUX6yfIjyGNzv1aJMbDZfGKnexWoiIqrOEDCzBL/FePw
N983csvMmOa/orz6JopxVtfnJBtIRD6e/J/JzBrsQzwBvDR4yGn1xuZW7AYJNpDr
FEobXsmII9oDMJELuDY++ee1KG++P+w8j2Ud5cAeh6Squpj9kuNsJnfdBrRkBof0
Tta6SqoWqPQFZ2aWuuJVecMsXUmPgEkrihLHdoBR37q9ZV0+N0djMenl9MU/S60E
inpxLK8JQzcPqOMyT/RFtm2XNuyE9QoB6he7hY1Ck3DDUOUUi78/w0EP3SIEIwiK
um1xRKtzCTrJ+VKACd+66eYWyi4uTLLT3OUEVLLUNIAytbwPF+E=
-----END CERTIFICATE-----
# subject= /CN=Apple Root CA - G3/OU=Apple Certification Authority/O=Apple Inc./C=US
-----BEGIN CERTIFICATE-----
MIICQzCCAcmgAwIBAgIILcX8iNLFS5UwCgYIKoZIzj0EAwMwZzEbMBkGA1UEAwwS
QXBwbGUgUm9vdCBDQSAtIEczMSYwJAYDVQQLDB1BcHBsZSBDZXJ0aWZpY2F0aW9u
IEF1dGhvcml0eTETMBEGA1UECgwKQXBwbGUgSW5jLjELMAkGA1UEBhMCVVMwHhcN
MTQwNDMwMTgxOTA2WhcNMzkwNDMwMTgxOTA2WjBnMRswGQYDVQQDDBJBcHBsZSBS
b290IENBIC0gRzMxJjAkBgNVBAsMHUFwcGxlIENlcnRpZmljYXRpb24gQXV0aG9y
aXR5MRMwEQYDVQQKDApBcHBsZSBJbmMuMQswCQYDVQQGEwJVUzB2MBAGByqGSM49
AgEGBSuBBAAiA2IABJjpLz1AcqTtkyJygRMc3RCV8cWjTnHcFBbZDuWmBSp3ZHtf
TjjTuxxEtX/1H7YyYl3J6YRbTzBPEVoA/VhYDKX1DyxNB0cTddqXl5dvMVztK517
IDvYuVTZXpmkOlEKMaNCMEAwHQYDVR0OBBYEFLuw3qFYM4iapIqZ3r6966/ayySr
MA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQDAgEGMAoGCCqGSM49BAMDA2gA
MGUCMQCD6cHEFl4aXTQY2e3v9GwOAEZLuN+yRhHFD/3meoyhpmvOwgPUnPWTxnS4
at+qIxUCMG1mihDK1A3UT82NQz60imOlM27jbdoXt2QfyFMm+YhidDkLF1vLUagM
6BgD56KyKA==
-----END CERTIFICATE-----
"""


def _apple_tls_context():
    """Return a strict TLS context trusting system CAs plus Apple's public Root CAs.

    gdmf.apple.com chains to Apple Root CA, which is not in Linux/Fedora's default
    ca-certificates trust store. Loading Apple's public Root CAs (G1/G2/G3) on top
    of the system trust store keeps full certificate and hostname verification on.
    """
    ctx = ssl.create_default_context()
    ctx.load_verify_locations(cadata=_APPLE_ROOT_CA_PEM)
    return ctx


def query_apple_ota_url(timeout=20, os_major=None):
    """Query Apple's public MobileAsset endpoint for a macOS OTA ZIP URL.

    When ``os_major == "27"`` (M5/M6 family), requests and prefers macOS 27.3
    (pbzm/LZRAVEN). Otherwise requests and prefers macOS 26.x (M1-M4/A18 Pro).
    """
    want_27 = str(os_major) == "27"
    if want_27:
        query_payload = {
            "ClientVersion": 2,
            "AssetType": "com.apple.MobileAsset.MacSoftwareUpdate",
            "AssetAudience": GDMF_AUDIENCE_MACOS,
            "ProductVersion": "27.3",
            "Build": "26C62",
            "HWModelStr": "J873sAP",
            "ProductType": "Mac17,16",
            "CompatibilityVersion": 20,
        }
    else:
        query_payload = {
            "ClientVersion": 2,
            "AssetType": "com.apple.MobileAsset.MacSoftwareUpdate",
            "AssetAudience": GDMF_AUDIENCE_MACOS,
            "ProductVersion": "26.6.2",
            "Build": "25G83",
            "HWModelStr": "J700AP",
            "ProductType": "Mac17,2",
            "CompatibilityVersion": 20,
        }
    body = json.dumps(query_payload).encode("utf-8")
    req = urllib.request.Request(
        GDMF_URL,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "MobileAsset/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_apple_tls_context()) as resp:
        token = resp.read().decode("utf-8", "replace")
    parts = token.split(".")
    if len(parts) < 2:
        raise RuntimeError("Unexpected response from Apple GDMF asset service")
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    obj = json.loads(base64.urlsafe_b64decode(payload_b64))
    assets = [a for a in obj.get("Assets", []) if a.get("__BaseURL") and a.get("__RelativePath")]
    if want_27:
        exact = [a for a in assets if str(a.get("OSVersion", "")) == "27.3"]
        preferred = exact or [a for a in assets if str(a.get("OSVersion", "")).startswith("27.")]
    else:
        preferred = [a for a in assets if str(a.get("OSVersion", "")).startswith("26.")]
    candidates = preferred or assets
    if not candidates:
        raise RuntimeError("No macOS OTA asset URL returned by Apple GDMF")
    chosen = candidates[0]
    return chosen["__BaseURL"].rstrip("/") + "/" + chosen["__RelativePath"].lstrip("/")


class _RangeClient:
    """Persistent HTTP/1.1 keep-alive Range reader (also supports local file:// URLs for tests)."""

    def __init__(self, url, timeout=30):
        self.url = url
        self.timeout = timeout
        self._parsed = urllib.parse.urlsplit(url)
        self._conn = None
        self._file = None
        if self._parsed.scheme == "file":
            self._file = open(urllib.request.url2pathname(self._parsed.path), "rb")

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        if self._file is not None:
            self._file.close()
            self._file = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def _connect(self):
        if self._conn is None:
            host = self._parsed.hostname
            port = self._parsed.port
            if self._parsed.scheme == "https":
                self._conn = http.client.HTTPSConnection(
                    host, port, timeout=self.timeout, context=_apple_tls_context()
                )
            else:
                self._conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        return self._conn

    def _path(self):
        p = self._parsed.path or "/"
        if self._parsed.query:
            p += "?" + self._parsed.query
        return p

    def size(self):
        if self._file is not None:
            return os.fstat(self._file.fileno()).st_size
        for _ in range(2):
            conn = self._connect()
            try:
                conn.request("HEAD", self._path(), headers={"Connection": "keep-alive"})
                resp = conn.getresponse()
                resp.read()
                if resp.status in (200, 206) and resp.getheader("Content-Length"):
                    return int(resp.getheader("Content-Length"))
                if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                    self.close()
                    self.url = urllib.parse.urljoin(self.url, resp.getheader("Location"))
                    self._parsed = urllib.parse.urlsplit(self.url)
                    continue
                raise RuntimeError(f"HEAD {self.url} failed with HTTP {resp.status}")
            except (http.client.HTTPException, OSError):
                self.close()
        raise RuntimeError(f"HEAD {self.url} failed after retry")

    def get(self, start, end):
        if self._file is not None:
            self._file.seek(start)
            return self._file.read(end - start + 1)
        for _ in range(3):
            conn = self._connect()
            try:
                conn.request(
                    "GET",
                    self._path(),
                    headers={"Range": f"bytes={start}-{end}", "Connection": "keep-alive"},
                )
                resp = conn.getresponse()
                data = resp.read()
                if resp.status in (200, 206):
                    return data
                if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                    self.close()
                    self.url = urllib.parse.urljoin(self.url, resp.getheader("Location"))
                    self._parsed = urllib.parse.urlsplit(self.url)
                    continue
                raise RuntimeError(f"Range GET {start}-{end} failed with HTTP {resp.status}")
            except (http.client.HTTPException, OSError):
                self.close()
        raise RuntimeError(f"Range GET {start}-{end} failed after retry")


def _parse_zip64_extra(extra, comp, uncomp, lhoff):
    pos = 0
    while pos + 4 <= len(extra):
        hid, hsz = struct.unpack_from("<HH", extra, pos)
        if hid == 1:
            q = pos + 4
            if uncomp == 0xFFFFFFFF:
                uncomp = struct.unpack_from("<Q", extra, q)[0]
                q += 8
            if comp == 0xFFFFFFFF:
                comp = struct.unpack_from("<Q", extra, q)[0]
                q += 8
            if lhoff == 0xFFFFFFFF:
                lhoff = struct.unpack_from("<Q", extra, q)[0]
                q += 8
        pos += 4 + hsz
    return comp, uncomp, lhoff


def _list_ota_entries(client):
    """Read ZIP64 central directory via Range client.

    Returns (payloads, links_entry) where payloads is sorted list of (idx, comp, lhoff)
    for uncompressed payload.NNN entries and links_entry is (method, comp, lhoff) or None.
    """
    size = client.size()
    tail = client.get(max(0, size - 65536), size - 1)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError("Invalid OTA ZIP: EOCD not found")
    z64loc = tail.rfind(b"PK\x06\x07", 0, eocd)
    if z64loc >= 0:
        z64_off = struct.unpack_from("<Q", tail, z64loc + 8)[0]
        z64 = client.get(z64_off, z64_off + 55)
        cd_size, cd_off = struct.unpack_from("<QQ", z64, 40)
    else:
        cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
    cd = client.get(cd_off, cd_off + cd_size - 1)

    payloads = []
    links_entry = None
    pos = 0
    while pos + 46 <= len(cd):
        if cd[pos:pos + 4] != b"PK\x01\x02":
            break
        method = struct.unpack_from("<H", cd, pos + 10)[0]
        comp, uncomp, nlen, elen, clen = struct.unpack_from("<IIHHH", cd, pos + 20)
        lhoff = struct.unpack_from("<I", cd, pos + 42)[0]
        name = cd[pos + 46:pos + 46 + nlen].decode("utf-8", "replace")
        extra = cd[pos + 46 + nlen:pos + 46 + nlen + elen]
        comp, uncomp, lhoff = _parse_zip64_extra(extra, comp, uncomp, lhoff)
        if name == "AssetData/payloadv2/links.txt":
            links_entry = (method, comp, lhoff)
        elif (method == 0 and name.startswith("AssetData/payloadv2/payload.")
                and not name.endswith(".ecc")):
            suffix = name.rsplit(".", 1)[-1]
            if suffix.isdigit():
                payloads.append((int(suffix), comp, lhoff))
        pos += 46 + nlen + elen + clen
    payloads.sort()
    return payloads, links_entry


def _read_ota_links_for_aid(client, links_entry, prefix, wanted_suffixes):
    """Parse `AssetData/payloadv2/links.txt` and return {canonical_path: [rel_dest, ...]} for `prefix`."""
    if links_entry is None:
        return {}
    method, comp, lhoff = links_entry
    lh = client.get(lhoff, lhoff + 256)
    ln, le = struct.unpack_from("<HH", lh, 26)
    data_off = lhoff + 30 + ln + le
    raw = client.get(data_off, data_off + comp - 1)
    text = (zlib.decompress(raw, -15) if method == 8 else raw).decode("utf-8", "replace")
    canonical = None
    needed = {}
    for line in text.splitlines():
        if line.startswith("="):
            canonical = line[1:]
        elif line.startswith("+") and canonical is not None:
            target = line[1:]
            if target.startswith(prefix) and any(target.endswith(sfx) for sfx in wanted_suffixes):
                rel = target[len(prefix):]
                needed.setdefault(canonical, []).append(rel)
    return needed


def _parse_yaa_header(buf, pos):
    """Parse one YAA1 header at `buf[pos:]`. Returns (next_header_pos, path, data_size, entry_type) or None."""
    if pos + 6 > len(buf) or buf[pos:pos + 4] != b"YAA1":
        return None
    hsz = struct.unpack_from("<H", buf, pos + 4)[0]
    if hsz < 6 or pos + hsz > len(buf):
        return None
    cur = pos + 6
    end = pos + hsz
    path = None
    entry_type = None
    data_size = 0
    total_blobs = 0
    data_offset_in_blobs = 0
    seen_data = False
    while cur + 4 <= end:
        tag = buf[cur:cur + 3]
        kind = chr(buf[cur + 3])
        cur += 4
        if kind == "1":
            if cur + 1 > end:
                return None
            if tag == b"TYP":
                entry_type = chr(buf[cur])
            cur += 1
        elif kind == "2":
            if cur + 2 > end:
                return None
            cur += 2
        elif kind == "4":
            if cur + 4 > end:
                return None
            cur += 4
        elif kind == "8":
            if cur + 8 > end:
                return None
            cur += 8
        elif kind == "S":
            if cur + 8 > end:
                return None
            cur += 8
        elif kind == "T":
            if cur + 12 > end:
                return None
            cur += 12
        elif kind == "F":
            pass
        elif kind == "P":
            if cur + 2 > end:
                return None
            slen = struct.unpack_from("<H", buf, cur)[0]
            cur += 2
            if cur + slen > end:
                return None
            if tag == b"PAT":
                path = buf[cur:cur + slen].decode("utf-8", "replace")
            cur += slen
        elif kind in ("A", "B", "C"):
            sz_fmt = {"A": ("<H", 2), "B": ("<I", 4), "C": ("<Q", 8)}[kind]
            if cur + sz_fmt[1] > end:
                return None
            blen = struct.unpack_from(sz_fmt[0], buf, cur)[0]
            cur += sz_fmt[1]
            if tag == b"DAT":
                data_offset_in_blobs = total_blobs
                data_size = blen
                seen_data = True
            total_blobs += blen
        elif kind == "H":
            cur += 4
        elif kind == "I":
            cur += 16
        elif kind == "J":
            cur += 20
        elif kind == "K":
            cur += 32
        else:
            return None
    if cur != end:
        return None
    return (end, total_blobs, path, entry_type, data_offset_in_blobs if seen_data else None, data_size)


def _first_yaa_path(buf):
    pos = buf.find(b"YAA1")
    while pos >= 0:
        parsed = _parse_yaa_header(buf, pos)
        if parsed is not None and parsed[2]:
            return parsed[2]
        pos = buf.find(b"YAA1", pos + 4)
    return ""


def _extract_yaa_files(buf, prefix, wanted_suffixes, hardlink_map=None):
    """Extract regular files matching `prefix` + `wanted_suffixes` or `hardlink_map` from a YAA1 stream."""
    hardlink_map = hardlink_map or {}
    extracted = {}
    pos = buf.find(b"YAA1")
    while pos >= 0:
        parsed = _parse_yaa_header(buf, pos)
        if parsed is None:
            pos = buf.find(b"YAA1", pos + 4)
            continue
        blob_start, total_blobs, path, entry_type, data_off, data_size = parsed
        if entry_type == "F" and path and data_off is not None and blob_start + data_off + data_size <= len(buf):
            if path.startswith(prefix) and any(path.endswith(sfx) for sfx in wanted_suffixes):
                extracted[path[len(prefix):]] = buf[blob_start + data_off:blob_start + data_off + data_size]
            if path in hardlink_map:
                data = buf[blob_start + data_off:blob_start + data_off + data_size]
                for rel in hardlink_map[path]:
                    extracted[rel] = data
        next_pos = blob_start + total_blobs
        if next_pos <= pos or next_pos > len(buf):
            pos = buf.find(b"YAA1", pos + 4)
        else:
            pos = buf.find(b"YAA1", next_pos)
    return extracted


def _decompress_pbzx_chunk(raw, expected_unc=None):
    if raw[:6] == b"\xfd7zXZ\x00":
        return lzma.decompress(raw)
    if lzraven.is_lzraven_stream(raw):
        return lzraven.decode_pbzm_chunk(raw, expected_unc=expected_unc)
    return raw


def _probe_pbzx_chunk_first_path(client, c_off, c_len, expected_unc=None):
    raw = client.get(c_off, c_off + min(c_len, 65536) - 1)
    if raw[:6] == b"\xfd7zXZ\x00":
        dec = lzma.LZMADecompressor().decompress(raw, max_length=262144)
    elif lzraven.is_lzraven_stream(raw) and not (expected_unc and c_len == expected_unc):
        if len(raw) >= 12:
            bhdr = struct.unpack_from("<I", raw, 8)[0]
            if bhdr != 0:
                first_block_end = min(c_len, _MAX_LZRAVEN_PROBE_BYTES, 12 + (bhdr >> 12))
                if first_block_end > len(raw):
                    raw += client.get(c_off + len(raw), c_off + first_block_end - 1)
        dec = lzraven.decode_lzraven_prefix(raw, max_length=262144)
    else:
        dec = raw
    return _first_yaa_path(dec)


def _pbzx_chunks_for_payload(client, lhoff, comp):
    lh = client.get(lhoff, lhoff + 256)
    ln, le = struct.unpack_from("<HH", lh, 26)
    base = lhoff + 30 + ln + le
    end = base + comp
    magic = client.get(base, base + 11)
    if magic[:4] not in (b"pbzx", lzraven.PBZM_MAGIC):
        return []
    chunks = []
    off = base + 12
    while off + 16 <= end:
        c_flags, c_len = struct.unpack(">QQ", client.get(off, off + 15))
        chunks.append((off + 16, c_flags, c_len))
        off += 16 + c_len
    return chunks


def _required_tuning_files_complete(extracted, aid, required_speaker_ids=None):
    """Check whether extracted relative paths satisfy DSP/Graphs + Strips + vendor strips + propstrip refs."""
    dspg_data = extracted.get("DSP/Graphs/builtin_speaker_out.dspg")
    if not dspg_data:
        return False
    if "DSP/Strips/builtin_speaker_out_general.austrip" not in extracted:
        return False
    if required_speaker_ids:
        for sid in required_speaker_ids:
            if f"DSP/Strips/builtin_speaker_out_general_{sid}.austrip" not in extracted:
                return False
    prop_data = extracted.get("DSP/Strips/builtin_speaker_out_general.propstrip")
    if prop_data is None:
        # All spp3 (prop 64003) and real lsm2 (prop 6632) boards require builtin_speaker_out_general.propstrip.
        if b"spp3" in dspg_data or b"lsm2" in dspg_data:
            return False
        return True
    try:
        ppl = plistlib.loads(prop_data)
    except Exception:
        return False
    for box in ppl.get("Boxes", []):
        for pr in box.get("Properties", []):
            raw_path = pr.get("Path")
            if isinstance(raw_path, str) and raw_path:
                base = os.path.basename(raw_path)
                if f"DSP/Strips/{base}" not in extracted and f"DSP/Graphs/{base}" not in extracted:
                    return False
    return True


def fetch_tuning_dir_from_apple_ota(
    acoustic_id,
    dest_dir,
    ota_url=None,
    timeout=30,
    required_speaker_ids=None,
    os_major=None,
):
    """Fetch ONLY `System/Library/Audio/Tunings/AID<n>/DSP/...` via HTTP Range from Apple OTA.

    Downloads only the few matching pbzx/pbzm chunks (~2-12 MB out of ~18 GB).
    Returns `dest_dir / f"AID{acoustic_id}"`.
    """
    aid = f"AID{acoustic_id}"
    prefix = f"System/Library/Audio/Tunings/{aid}/"
    wanted_suffixes = (
        "DSP/Graphs/builtin_speaker_out.dspg",
        "DSP/Strips/builtin_speaker_out_general.austrip",
        "DSP/Strips/builtin_speaker_out_general_0.austrip",
        "DSP/Strips/builtin_speaker_out_general_1.austrip",
        "DSP/Strips/builtin_speaker_out_general_2.austrip",
        "DSP/Strips/builtin_speaker_out_general_3.austrip",
        "DSP/Strips/builtin_speaker_out_general_4.austrip",
        "DSP/Strips/builtin_speaker_out_general.propstrip",
        "-appl.plist",
    )

    if ota_url is not None:
        url = ota_url
    else:
        if os_major is None:
            os_major = detect_preferred_ota_major(acoustic_id=acoustic_id)
        url = query_apple_ota_url(timeout=timeout, os_major=os_major)
    log.info("Fetching %s speaker tunings via HTTP Range from Apple OTA", aid)
    extracted = {}
    tunings_prefix = "System/Library/Audio/Tunings/"
    tunings_end = tunings_prefix + "\xff"
    with _RangeClient(url, timeout=timeout) as client:
        payloads, links_entry = _list_ota_entries(client)
        if not payloads:
            raise RuntimeError("No payloadv2 entries found in Apple OTA archive")

        hardlink_map = _read_ota_links_for_aid(client, links_entry, prefix, wanted_suffixes)
        # Small/medium file buckets sit at the end of payloadv2 (sorted alphabetically within each bucket).
        # Scan all small buckets (up to 10) before stopping so optional/sibling files such as
        # `.propstrip`, vendor `_0`/`_3` `.austrip` variants, or `*-aufx-flow-appl.plist` that
        # reside in a later bucket than `general.austrip` are never dropped by an early break.
        small_buckets = [p for p in reversed(payloads) if p[1] <= 180_000_000][:10]
        candidate_buckets = small_buckets + [p for p in reversed(payloads) if p not in small_buckets]
        min_buckets_to_scan = len(small_buckets)
        scanned = 0

        for idx, comp, lhoff in candidate_buckets:
            chunks = _pbzx_chunks_for_payload(client, lhoff, comp)
            if not chunks:
                scanned += 1
                continue
            lo, hi = 0, len(chunks) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                fp = _probe_pbzx_chunk_first_path(client, chunks[mid][0], chunks[mid][2], chunks[mid][1])
                if fp and fp <= tunings_prefix:
                    lo = mid
                else:
                    hi = mid - 1

            fp_lo = _probe_pbzx_chunk_first_path(client, chunks[lo][0], chunks[lo][2], chunks[lo][1])
            if fp_lo and fp_lo > tunings_end:
                scanned += 1
                if scanned >= min_buckets_to_scan and _required_tuning_files_complete(
                    extracted, aid, required_speaker_ids=required_speaker_ids
                ):
                    break
                continue

            # Fetch chunks from `lo` while they can still contain `System/Library/Audio/Tunings/`
            stream = bytearray()
            for cidx in range(lo, min(len(chunks), lo + 32)):
                if cidx > lo:
                    nfp = _probe_pbzx_chunk_first_path(client, chunks[cidx][0], chunks[cidx][2], chunks[cidx][1])
                    if nfp and nfp > tunings_end:
                        break
                c_off, c_unc, c_len = chunks[cidx]
                raw = client.get(c_off, c_off + c_len - 1)
                dec = _decompress_pbzx_chunk(raw, expected_unc=c_unc)
                stream.extend(dec)
                if cidx == lo and b"Audio/Tunings/" not in dec:
                    if cidx + 1 < len(chunks):
                        nfp = _probe_pbzx_chunk_first_path(
                            client, chunks[cidx + 1][0], chunks[cidx + 1][2], chunks[cidx + 1][1]
                        )
                        if nfp and nfp > tunings_end:
                            break

            found = _extract_yaa_files(bytes(stream), prefix, wanted_suffixes, hardlink_map=hardlink_map)
            if found:
                log.info("Extracted %d tuning files for %s from payload.%03d chunk %d", len(found), aid, idx, lo)
                extracted.update(found)
            scanned += 1
            if scanned >= min_buckets_to_scan and _required_tuning_files_complete(
                extracted, aid, required_speaker_ids=required_speaker_ids
            ):
                break

    if not _required_tuning_files_complete(extracted, aid, required_speaker_ids=required_speaker_ids):
        raise FileNotFoundError(
            f"Could not extract complete speaker tunings for {aid} from Apple OTA "
            f"(found: {sorted(extracted)})"
        )

    aid_dir = pathlib.Path(dest_dir) / aid
    for rel, data in sorted(extracted.items()):
        # Strictly reject traversal
        rel_path = pathlib.PurePosixPath(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ValueError(f"Invalid relative tuning path: {rel}")
        out_path = aid_dir / pathlib.Path(*rel_path.parts)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
    return aid_dir


# ---------------------------------------------------------------------------
# High-level 3-tier orchestrator
# ---------------------------------------------------------------------------

# Embedded expected SHA-256 hashes of compiled per-model JSON configs (mirrors
# beatdropd/src/config.rs EXPECTED_CONFIG_HASHES). Contains zero Apple tuning data.
EXPECTED_CONFIG_HASHES = {
    (3, None): ("5527fddd69942dbfe87572a3fb0a3914148ba1909171c29c293dd2aa79d11576",),
    (4, None): ("10dbc79a6855bf0fdb0ffbb4e8d8a4a82197c84b3507a0aadfd8f0d80b157bd1",),
    (5, None): ("3e795f92b635c449b202ec75a42d483fcd20bab6e02cd2a16cafff270fdf37de",),
    (6, None): ("e309dc16b88e97a4721d05b1fd763e59c1b1a3d88e14598a99a3a6530da0dd45",),
    (7, None): ("c42a7015f827324289f6e82ef376167292ce86ee89093f27d00757c34eb5e5fd",),
    (8, 0): ("370fabf73846dec255d641e4433d9f41abc8739611cdbcd9496806841617a19b",),
    (8, 3): ("b0df9db4d92a4a5d4b122948201d4320023645deb6ce328fb121c32301a9ee4c",),
    (9, 0): ("c105ae5672ca0324771a5c8aa5c5a5fd831baf441ef7c1240c52f6114ce3680a",),
    (9, 3): ("b2510f90b84611ea0902bc1f08c1db85b1c0e70cd4bff6cd711fe2e521d4e06c",),
    (10, None): ("97cb0b8e23dd7fd2f9eae40ae2c5ecec6c197d485046f70357523bc3291be7db",),
    (12, None): ("bc24824156dca673b9ad60fee6691d8b83953a4fb69aadb2bcd875c7980faff9",),
    (13, None): ("91ce35b98961139d0228bcc76ffe2942eeb5456eb9bc8ae7b4d3c62066d388e1",),
    (14, 0): ("988a12b40ad743d7e2c91a266998e507f6e121bb5248321de42aad4ec8277d23",),
    (14, 3): ("bde579cccf982adb626cbf807f28afc264248d84e8a4b575401f965e42975063",),
    (15, 0): ("3769c73dc683e0d6402bdcf63784ba8916e7cf044ec43eab7eb9042c0c07ade8",),
    (15, 3): ("2c65b8a16c4db4af4ca475cf78758185adbef2e8c5ab5160c6eaa8f9094a3bbd",),
    (18, None): ("1681b22eedfda85f6e443a07d6c618743f6e92b96796a92304e32c50c5aabd2f",),
    (19, None): ("62664241d3059da43b54604ffa932ff3dec5ad306aecbfdfb406a72f94a86965",),
    (19, 0): ("1ca2a420c921f8f5bb37ebb87cea3fcbeb8198a91f4ea83b30c1117b168e8f7c",),
    (19, 3): ("3905daa34702c1dbecc75eaafd03dad2724b50ea3ec3ad3557b1a3203880299a",),
    (20, None): ("dca2868d82a823d5e0be042ffcc488f70ab62b9e794e7928ac7148cf95f16ada",),
    (21, 0): ("cdfd7a7e1690d4087a1f83959511d84a61be6b074c4c7bdd2af46d616947bfcf",),
    (21, 3): ("106974187fe938fb4561c14520cf699ce8b855977a954d7022b00b15d094ad30",),
    (22, None): ("5af71e054b04460162d27e95c8495047f71792b65ed424128846ae294dae490d",),
    (22, 0): ("2b46f35c852e45212f1c0e6a105afaed0e4080c30fd37c4633cfa547fc0e09e7",),
    (22, 3): ("346e4b91ff411379af882a1a33f2953604af89f342214b012702c7cd4162bcd4",),
    (23, None): ("66f4a7ef89f0242cd73d01347fb7ae495ade439eb069c8cd7bd94965915eb518",),
    (23, 0): ("a78716536a2fb6794059d72670ee057a34c3e0da95368ecd9cc8ec123587dff8",),
    (23, 3): ("56deca1e1cecce0a702b5793bbfd8ba5e09a88d232eefc3803c62d72f5f06c22",),
    (24, 0): ("66f3cdefe39209cb1e2aa98947f0ad7f571959baf0e6552026a6e063eaf64f59",),
    (24, 3): ("da3b04b5d7765b4603fc9159c17015f2b0feec1358e83a7a72d820846f18cf0c",),
    (25, None): ("60b543d6211b2936385af77acf2c544069fb56ae719dfd4b7e230a75a2689313",),
    (25, 0): ("f77e0136ac5264dbf20cd181355144715a5695d6a539eb73fdf1d078b6f261a5",),
    (25, 3): ("7440ff06e4cf248a23177fffe9601cebf721674badfcb0f71bb1eae5ea8a9833",),
    (26, None): ("f9651f14aca2c426255c0bd9cf760d72a8bcaecfbb432e4b37347e3c71ce637f",),
    (27, 0): ("5620fda94bb8266ff4439e6f3f430f14c8a3f4a23282d4e37383cdced05dd9c1",),
    (27, 3): ("205df889b372e26439151c9093349ab0059336248309aea110f564467142c203",),
    (28, 0): ("61490507c8f01028863516e0efa7c8b8b6978e7d541435e29de48a65cf8f7067",),
    (28, 3): ("5aae7a79307f52eb5109830dd68e9b912a628277d157cfa719b3f10c09b27ca3",),
    (29, None): ("56c335b5548ed589b92ec7da97802457a4ec4043d7106b9bbfce631864e46f0c",),
    (29, 0): ("c17348e5df2a65e8cf25c56408d052f9fcd2f4b0be4f741c47c6846f056b439f",),
    (29, 3): ("38d926fb42a2b2687d8c3ee9da54ecdd05f7c7d17525f7c49b4c6ccaee62a2f9",),
    (30, 0): ("42020d822792eaa9b56da36de0f0962dba5a87de2292e8e171b5e7fa2a5a0329",),
    (30, 3): ("1e9abcf352cbefc41430fd559082c4dade4dc6d6bfc0b15a3ca305e9120f785b",),
    (31, None): ("20f66a8c55475095f742718348993476a9340f6b8dc276b9f193feaf57cda74f",),
    (32, None): ("ebbd4890ef91ed195f588236685e9335b4f9f9692d68d43940b41910c2a40df5",),
    (32, 0): ("34dd88a3f80416c80cd15c2b9e45b745a82858645d1d621a835b803200426b7e",),
    (32, 3): ("c28d887e4ff11e13ec25d6f6f856cf0e873a545803e8c1eeff5e45189aa94c3c",),
    (33, None): ("431038fe1a050542afad1a01f58afd909c7978509599e29686aa17edd2ba7b79",),
    (33, 0): ("a79fac17bcff1fe5f78ffb1df8e1b4f8f20823094b39ead96cd61e2f7d225005",),
    (33, 3): ("e3d9c2ab7dbcf741767945dce3033e95fe3ffea64d6dea678653ad06d9e6beab",),
    (34, 0): ("bebc620cd316fc5229a0607aef13721ccf5ab058e5cd40bbaf9b436b521988f3",),
    (34, 3): ("7971e969f4ea0dac48b83f31b4685f8e4d4b3e09cedc6a5352cd0b3266a33148",),
    (35, 0): ("0fd6a08e41fa0f4900fa5bb124f882e672a038ff14115e00039bae7761957022",),
    (35, 3): ("ac3e34bdf8016ebcf6148cdd764ccb3ec12789ac0bbe87d4467e2495c84e693c",),
    (36, None): ("6f37faffb4c3ce4bedcc822a57c4b69d1e7450082091dfc2cc4687d11ba1a697",),
    (36, 0): ("e8bd399df7f1b912701d1169a6afd6440c6793fe6d7ec55707e89dea621a1556",),
    (36, 3): ("39384b7d428f63dfe56aca477c38ac8b480f872b67e88104a4b7769da32e1caf",),
    (37, None): ("179750bd6d24c8d7a33c2e6c5424e5e9fa410b3afad7fd33c5376ac09547c008",),
    (38, 0): ("a35679e06f9dce857b1882f97274b08497c7532b2f6092d942820fa64e504eec",),
    (38, 3): ("13d66283c9c4c412ea41f2b31883fd4fcebeb20a6f97b199d27577b2945ffd37",),
    (39, 0): ("3aa008dad627cd9d198a399b8a756aae517c8eee81e906553c06439f09f48275",),
    (39, 3): ("1c8ddcd2efd952cf7212a319a8669ce6c7690915242ef14001d7ce27d00bb660",),
    (40, 0): ("33da126678e66123f2ccc574254a326d9fcc310905138d29a28ff4e55d9ebc5d",),
    (40, 3): ("91c928daa64d6c901b0fa3b7106cf40e6bc899567bf2005902eccf8c915cd2bb",),
    (41, 0): ("139d148d397057296bd84d0c50288a61b60e45c070bf1e1541e7558bbe15e711",),
    (41, 3): ("e417b58bc7c1eb5ab3711525d708b672642c5fc2a84a0e980c59dab6f3a59f84",),
    (42, None): ("5ae16d7a6e01559c1c66cccb474c3b85f627478919dfcfb2c5cb379175742f38",),
    (43, 0): ("d17aa5e99cd89ba4302b7fd5e53ca46c8edbe655c31a90512b07a9c1c56b8f3f",),
    (43, 3): ("77b1a174b5639d26e93ce8634f2c48933fe065256d828a9e6f80eb38bd6315c5",),
    (44, None): ("4d1cae03616312f0a65e1f8ea8fc15d0f2e430eee15e98bf28c17e35d43bb5db",),
    (47, None): ("d40a161aea3e01f3c23f1f72d073f3c79c4be2ebfdab41355b69a2041c75a0d5",),
    (47, 0): ("09c10005c58d78e40b4f25e9e41cc0d8c462c832f0b1396665b1ef1eb0c4e676",),
    (47, 3): ("7dd85a7f95757d616fd298b887c3f52b788751063c3f5e0cb4cacd7cded204fa",),
    (48, None): ("5e85271a942dca1b3dda60d7b200de8fe8b802a760b145c01fa8ca9aadf69ec4",),
    (48, 0): ("8b6e1c6eb959729c275c01aa9ba4645bd5d0e8f39ca91415d3cb44bb29dc0dbe",),
    (48, 3): ("9482d830bbeeb5b8456e3621a183b0c4a64125f9d903c9fb76fb3f7d7b06adde",),
}


def expected_files_for_aid(acoustic_id, expected_hashes=None):
    """Return `{filename: (sha256_hex, ...)}` expected for `acoustic_id`."""
    table = EXPECTED_CONFIG_HASHES if expected_hashes is None else expected_hashes
    out = {}
    for (aid, sid), allow in table.items():
        if aid == acoustic_id:
            fname = f"AID{aid}.json" if sid is None else f"AID{aid}_spk{sid}.json"
            out[fname] = tuple(h.lower() for h in allow)
    return out


def has_valid_configs(output_dir, acoustic_id, expected_hashes=None):
    """Return True iff every expected `AID<n>*.json` exists in `output_dir` with a matching SHA-256."""
    output_dir = pathlib.Path(output_dir)
    if not output_dir.is_dir():
        return False
    expected = expected_files_for_aid(acoustic_id, expected_hashes=expected_hashes)
    if not expected:
        return False
    for fname, allow in expected.items():
        path = output_dir / fname
        if not path.is_file():
            return False
        try:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return False
        if actual not in allow:
            return False
    return True


def _purge_mismatched_configs(output_dir, acoustic_id, expected_hashes=None):
    """Delete any existing `AID<n>*.json` in `output_dir` whose SHA-256 does not match."""
    output_dir = pathlib.Path(output_dir)
    if not output_dir.is_dir():
        return []
    expected = expected_files_for_aid(acoustic_id, expected_hashes=expected_hashes)
    removed = []
    candidates = set()
    for pat in (f"AID{acoustic_id}.json", f"AID{acoustic_id}_spk*.json", f"AID{acoustic_id}-*.json"):
        candidates.update(output_dir.glob(pat))
    for path in sorted(candidates):
        if path.is_dir() or not (path.is_file() or path.is_symlink()):
            continue
        allow = expected.get(path.name)
        try:
            actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        except OSError:
            actual = None
        if allow is None or actual is None or actual not in allow:
            log.warning(
                "Deleting malformed/mismatched speaker config %s (sha256=%s, expected=%s)",
                path,
                actual,
                list(allow) if allow else None,
            )
            try:
                path.unlink()
                removed.append(path)
            except OSError as exc:
                log.warning("Failed to delete %s: %s", path, exc)
    return removed


def _verify_compiled_configs(acoustic_id, compiled, expected_hashes=None):
    """Verify compiled `{fname: bytes}` matches expected SHA-256s; return verified subset."""
    expected = expected_files_for_aid(acoustic_id, expected_hashes=expected_hashes)
    if not expected:
        raise ValueError(f"AID{acoustic_id}: no expected SHA-256 hashes registered")
    verified = {}
    for fname, allow in sorted(expected.items()):
        if fname not in compiled:
            raise ValueError(
                f"AID{acoustic_id}: missing expected compiled config {fname} "
                f"(produced: {sorted(compiled)})"
            )
        raw = compiled[fname]
        actual = hashlib.sha256(raw).hexdigest()
        if actual not in allow:
            raise ValueError(
                f"AID{acoustic_id}: SHA-256 mismatch for {fname}: "
                f"got {actual}, expected one of {list(allow)}"
            )
        verified[fname] = raw
    return verified


def _write_atomic(path, data, mode=0o644):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _normalize_tar_path(raw_name):
    """Validate a tar path has no absolute prefix or '..' traversal and strip literal './' prefixes."""
    raw = pathlib.PurePosixPath(raw_name)
    if raw.is_absolute() or ".." in raw.parts:
        raise ValueError(f"Invalid archive member path: {raw_name}")
    norm = raw_name
    while norm.startswith("./"):
        norm = norm[2:]
    rel = pathlib.PurePosixPath(norm)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Invalid archive member path: {raw_name}")
    return norm, rel


def extract_beatdrop_configs(
    output_dir,
    acoustic_id=None,
    raw_dir=None,
    all_firmware_tar=None,
    macos_root=None,
    fetch_apple=False,
    apple_ota_url=None,
    dt_root=pathlib.Path("/proc/device-tree"),
    verify_hashes=True,
    expected_hashes=None,
):
    """Discover `AID<n>` tunings (Tier 1 -> Tier 2 -> Tier 3), compile, verify SHA-256, and write to `output_dir`.

    When `verify_hashes` is enabled (the default), any pre-existing `AID<n>*.json` in `output_dir`
    with a mismatched SHA-256 is deleted before regenerating, and tiers that produce mismatched
    configs automatically fall through to subsequent tiers (e.g., Tier 1 -> Tier 2 -> Tier 3).

    Returns list of `(pathlib.Path, sha256_hex)` tuples written.
    """
    if acoustic_id is None:
        acoustic_id = detect_acoustic_id(dt_root=dt_root)
    if acoustic_id is None:
        raise FileNotFoundError(
            f"Unable to determine acoustic-id from {dt_root}; pass --acoustic-id explicitly"
        )

    output_dir = pathlib.Path(output_dir)
    if verify_hashes:
        _purge_mismatched_configs(output_dir, acoustic_id, expected_hashes=expected_hashes)

    compiled = None
    source_tier = None
    last_error = None

    def _try_compile_and_verify(aid_dir, tier_name):
        nonlocal compiled, source_tier, last_error
        try:
            cand = compile_aid_dir(aid_dir, acoustic_id)
            if verify_hashes:
                cand = _verify_compiled_configs(acoustic_id, cand, expected_hashes=expected_hashes)
            compiled = cand
            source_tier = tier_name
            return True
        except Exception as exc:
            log.warning("Tier '%s' failed for AID%s: %s", tier_name, acoustic_id, exc)
            last_error = exc
            return False

    with tempfile.TemporaryDirectory(prefix="gravity-beatdrop-") as tmpdir:
        tmp_path = pathlib.Path(tmpdir)
        if raw_dir is None and all_firmware_tar is not None:
            tar_path = pathlib.Path(all_firmware_tar)
            if tar_path.is_file():
                import tarfile
                aid_tag = f"AID{acoustic_id}"
                unpack_dir = tmp_path / "raw"
                unpack_dir.mkdir(parents=True, exist_ok=True)
                try:
                    with tarfile.open(tar_path, "r:*") as tf:
                        wanted_prefixes = (
                            f"audio/{aid_tag}/",
                            f"neo-board-data/audio/{aid_tag}/",
                        )
                        all_members = tf.getmembers()
                        file_members = {}
                        for m in all_members:
                            if m.isfile():
                                try:
                                    m_norm, _ = _normalize_tar_path(m.name)
                                except ValueError:
                                    continue
                                file_members[m.name] = m
                                file_members[m_norm] = m
                        for member in all_members:
                            if not (member.isfile() or member.islnk()):
                                continue
                            norm, rel = _normalize_tar_path(member.name)
                            if any(norm.startswith(p) for p in wanted_prefixes):
                                src_member = member
                                if member.islnk():
                                    link_norm, _ = _normalize_tar_path(member.linkname)
                                    src_member = file_members.get(member.linkname) or file_members.get(link_norm)
                                    if src_member is None:
                                        continue
                                dest_file = unpack_dir / pathlib.Path(*rel.parts)
                                dest_file.parent.mkdir(parents=True, exist_ok=True)
                                src_f = tf.extractfile(src_member)
                                if src_f is not None:
                                    dest_file.write_bytes(src_f.read())
                    raw_dir = unpack_dir
                except Exception as exc:
                    log.warning("Failed to inspect firmware archive %s for AID%s: %s", tar_path, acoustic_id, exc)
                    last_error = exc

        # Tier 1: firmware archive
        aid_dir = find_tuning_dir_in_raw(raw_dir, acoustic_id)
        if aid_dir is not None:
            _try_compile_and_verify(aid_dir, "firmware archive")

        # Tier 2: local macOS volume
        if compiled is None:
            for candidate_root in ([macos_root] if macos_root is not None else [
                pathlib.Path("/"),
                pathlib.Path("/mnt/macos"),
            ]):
                aid_dir = find_tuning_dir_in_macos(candidate_root, acoustic_id)
                if aid_dir is not None:
                    if _try_compile_and_verify(aid_dir, f"local macOS volume ({candidate_root})"):
                        break

        # Tier 3: Apple macOS OTA CDN
        if compiled is None and fetch_apple:
            req_sids = None
            if verify_hashes:
                table = EXPECTED_CONFIG_HASHES if expected_hashes is None else expected_hashes
                req_sids = sorted(sid for (a, sid) in table if a == acoustic_id and sid is not None) or None
            try:
                aid_dir = fetch_tuning_dir_from_apple_ota(
                    acoustic_id,
                    tmp_path / "ota",
                    ota_url=apple_ota_url,
                    required_speaker_ids=req_sids,
                    os_major=detect_preferred_ota_major(acoustic_id=acoustic_id, dt_root=dt_root),
                )
            except Exception as exc:
                log.warning("Tier 'Apple macOS OTA CDN' fetch failed for AID%s: %s", acoustic_id, exc)
                last_error = exc
            else:
                _try_compile_and_verify(aid_dir, "Apple macOS OTA CDN")

        if compiled is None:
            if last_error is not None:
                raise last_error
            raise FileNotFoundError(
                f"Audio tunings for AID{acoustic_id} not found in firmware archive or local macOS volume "
                "(pass --fetch-apple to fetch from Apple CDN)"
            )

    written = []
    expected = expected_files_for_aid(acoustic_id, expected_hashes=expected_hashes) if verify_hashes else {}
    for fname, raw_json in sorted(compiled.items()):
        dest = output_dir / fname
        _write_atomic(dest, raw_json, mode=0o644)
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if verify_hashes and digest not in expected.get(fname, ()):
            try:
                dest.unlink()
            except OSError:
                pass
            raise ValueError(f"Post-write SHA-256 verification failed for {dest}: got {digest}")
        written.append((dest, digest))
        log.info("Wrote %s (sha256=%s) from %s", dest, digest[:12], source_tier)
    return written


def main(argv=None):
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser(
        description="Extract and compile Apple Silicon speaker tuning JSON configs for beatdropd"
    )
    parser.add_argument(
        "--output-dir",
        type=pathlib.Path,
        default=pathlib.Path("/var/lib/beatdropd"),
        help="Destination directory for compiled AID<n>.json files (default: /var/lib/beatdropd)",
    )
    parser.add_argument(
        "--acoustic-id",
        type=int,
        help="Override acoustic-id instead of reading /proc/device-tree",
    )
    parser.add_argument(
        "--raw-dir",
        type=pathlib.Path,
        help="Extracted all_firmware.tar.gz directory (Tier 1)",
    )
    parser.add_argument(
        "--all-firmware",
        type=pathlib.Path,
        help="Path to all_firmware.tar.gz tarball (Tier 1)",
    )
    parser.add_argument(
        "--macos-root",
        type=pathlib.Path,
        help="Mounted macOS System root or tunings directory (Tier 2)",
    )
    parser.add_argument(
        "--fetch-apple",
        action="store_true",
        help="Fetch missing tunings via HTTP Range from Apple's public macOS OTA CDN (Tier 3)",
    )
    parser.add_argument(
        "--apple-ota-url",
        help="Explicit Apple macOS OTA ZIP URL for Tier 3 fallback",
    )
    parser.add_argument(
        "--dt-root",
        type=pathlib.Path,
        default=pathlib.Path("/proc/device-tree"),
        help="Device tree root (default: /proc/device-tree)",
    )
    parser.add_argument(
        "--no-verify-hashes",
        action="store_true",
        help="Skip embedded SHA-256 verification (for development/qualification only)",
    )
    args = parser.parse_args(argv)
    written = extract_beatdrop_configs(
        output_dir=args.output_dir,
        acoustic_id=args.acoustic_id,
        raw_dir=args.raw_dir,
        all_firmware_tar=args.all_firmware,
        macos_root=args.macos_root,
        fetch_apple=args.fetch_apple,
        apple_ota_url=args.apple_ota_url,
        dt_root=args.dt_root,
        verify_hashes=not args.no_verify_hashes,
    )
    for path, digest in written:
        print(f"{digest}  {path}")


if __name__ == "__main__":
    main()
