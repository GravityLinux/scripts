# SPDX-License-Identifier: GPL-2.0-or-later
"""Offline unit tests for gravity_firmware.beatdrop (zero Apple data)."""
import hashlib
import json
import lzma
import plistlib
import struct
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from gravity_firmware.beatdrop import (
    compile_aid_dir,
    detect_acoustic_id,
    extract_beatdrop_configs,
)


def _make_aupreset(params):
    buf = bytearray(struct.pack(">III", 0, 0, len(params)))
    for pid, val in sorted(params.items()):
        buf.extend(struct.pack(">If", pid, float(val)))
    return {"data": bytes(buf)}


def _write_synthetic_aid(root, aid, prot="lsm2", with_spk_variant=False):
    aid_dir = root / aid
    graphs = aid_dir / "DSP" / "Graphs"
    strips = aid_dir / "DSP" / "Strips"
    graphs.mkdir(parents=True, exist_ok=True)
    strips.mkdir(parents=True, exist_ok=True)

    if prot == "lsm2":
        dspg = """
[def numChansIn 2]
[def numChansOut 2]
format fmtIn (48000 2i)
format fmtOut (48000 2i)
box VolTaper (aufx volt) 1 1
box Prot (aufx lsm2) 1 1
wire in VolTaper fmtIn
wire VolTaper Prot fmtIn
wire Prot out fmtOut
"""
        prot_params = {
            1: 0.0,
            1048576: 7.333333,
            1048578: 100000.0,
            1048580: 1.0,
            1048582: 1.0,
            1048586: 1.0,
            1048587: 1.0,
            2052: 0.0,
            2053: 0.0,
            21504: 0.0,
            21505: 0.0,
            (15 * 1024) + 1: 4.0,
            (15 * 1024) + 4: 0.7,
            (15 * 1024) + 5: 0.5,
            (15 * 1024) + 6: 0.5,
            (15 * 1024) + 7: 4000.0,
            (15 * 1024) + 24: 1.0,
            (18 << 10) + 3: 32.0,
            (18 << 10) + 4: 4.5,
            (18 << 10) + 5: 20.0,
            (18 << 10) + 6: 65.0,
            (18 << 10) + 7: 50.0,
            (18 << 10) + 8: 0.0037,
        }
        effects = [
            {
                "displayname": "VolTaper",
                "bypass": 0,
                "unit": {"manufacturer": 0x6170706C},
                "aupreset": _make_aupreset({1024 + i: -63.5 + i * 3.96875 for i in range(17)}),
            },
            {
                "displayname": "Prot",
                "bypass": 0,
                "unit": {"manufacturer": 0x6170706C},
                "aupreset": _make_aupreset(prot_params),
            },
        ]
        (graphs / "builtin_speaker_out.dspg").write_text(dspg, encoding="utf-8")
        strip = {"strips": [{"effects": effects}]}
        (strips / "builtin_speaker_out_general.austrip").write_bytes(plistlib.dumps(strip))
        if with_spk_variant:
            (strips / "builtin_speaker_out_general_3.austrip").write_bytes(plistlib.dumps(strip))
    elif prot == "spp3":
        dspg = """
[def numChansIn 2]
[def numChansOut 2]
format fmtIn (48000 2i)
format fmtOut (48000 2i)
box Prot (aufx spp3) 1 1
wire in Prot fmtIn
wire Prot out fmtOut
"""
        (graphs / "builtin_speaker_out.dspg").write_text(dspg, encoding="utf-8")
        strip = {
            "strips": [{
                "effects": [{
                    "displayname": "Prot",
                    "bypass": 0,
                    "unit": {"manufacturer": 0x6170706C},
                    "aupreset": _make_aupreset({}),
                }]
            }]
        }
        (strips / "builtin_speaker_out_general.austrip").write_bytes(plistlib.dumps(strip))
        spp_name = f"{aid.lower()}-aufx-spp3-appl.plist"
        propstrip = {
            "Boxes": [{
                "Name": "Prot",
                "Properties": [{
                    "Number": 64003,
                    "Path": f"/System/Library/Audio/Tunings/{aid}/DSP/Strips/{spp_name}",
                }],
            }]
        }
        (strips / "builtin_speaker_out_general.propstrip").write_bytes(plistlib.dumps(propstrip))
        p64 = {
            "Thermal_AmbientTemp": 50.0,
            "Thermal_SafeTlim": 100.0,
            "Thermal_SafeTlimOffset": -15.0,
            "Thermal_GainReleaseTime_s": 20.0,
            "Thermal_LookaheadDelay_ms": 2.0,
            "EnableDisplacementControl": True,
            "ChannelSpecificParams": {
                f"Channel{c}": {
                    "SpeakerName": f"W_{c}",
                    "SpeakerGroup": 1,
                    "OL_thermal": {"Reb_ref": 3.5, "TemperatureLimit": 135.0, "T_sett_vc": 30.0,
                                   "tau_Tvc": 3.0, "T_sett_mg": 30.0, "tau_Tmg": 100.0},
                    "OL_disp": {"phi": 0.76, "mt": 0.0002, "ct": 0.25, "kt": 3000.0, "x_lim": 0.3, "ag": 11.89},
                    "CL": {"a_t_20C": 0.00375, "RebRangeMin": 2.5, "RebRangeMax": 6.0,
                           "CalTempRangeMin": 10.0, "CalTempRangeMax": 50.0},
                }
                for c in range(2)
            },
        }
        (strips / spp_name).write_bytes(plistlib.dumps(p64))
    return aid_dir


def _build_yaa_record(path, data):
    path_b = path.encode("utf-8")
    body = bytearray()
    body.extend(b"TYP1F")
    body.extend(b"PATP" + struct.pack("<H", len(path_b)) + path_b)
    if len(data) < 65536:
        body.extend(b"DATA" + struct.pack("<H", len(data)))
    else:
        body.extend(b"DATB" + struct.pack("<I", len(data)))
    hsz = 6 + len(body)
    return b"YAA1" + struct.pack("<H", hsz) + bytes(body) + data


def _build_pbzx(chunks):
    out = bytearray(b"pbzx" + struct.pack(">Q", 0x800000))
    for raw in chunks:
        comp = lzma.compress(raw)
        out.extend(struct.pack(">QQ", len(raw), len(comp)))
        out.extend(comp)
    return bytes(out)


class BeatdropExtractorTests(unittest.TestCase):
    def test_detect_acoustic_id_priority_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            dt = Path(td)
            self.assertIsNone(detect_acoustic_id(dt))
            (dt / "product" / "audio").mkdir(parents=True)
            (dt / "product" / "audio" / "acoustic-id").write_bytes(struct.pack(">I", 36))
            self.assertEqual(detect_acoustic_id(dt), 36)
            (dt / "chosen").mkdir()
            (dt / "chosen" / "apple,acoustic-id").write_bytes(struct.pack(">I", 44))
            self.assertEqual(detect_acoustic_id(dt), 44)
            (dt / "chosen" / "apple,acoustic-id").write_bytes(b"\x00\x00")
            with self.assertRaises(ValueError):
                detect_acoustic_id(dt)

    def test_tier1_archive_and_tarball_and_spp3_relative_propstrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw = root / "raw"
            _write_synthetic_aid(raw / "audio", "AID35", prot="spp3")
            out_dir = root / "out"
            written = extract_beatdrop_configs(
                output_dir=out_dir,
                acoustic_id=35,
                raw_dir=raw,
                macos_root=root / "nonexistent",
                fetch_apple=False,
                verify_hashes=False,
            )
            self.assertEqual(len(written), 1)
            cfg = json.loads((out_dir / "AID35.json").read_text())
            self.assertEqual(cfg["acoustic_id"], 35)
            self.assertEqual(cfg["output_channels"], 2)
            self.assertEqual(cfg["safety"]["drivers"][0]["amp"]["sense_mode"], "closed_loop")

            # Also verify standalone --all-firmware tarball path with legacy neo-board-data/audio/
            tar_root = root / "neo_src"
            _write_synthetic_aid(tar_root / "neo-board-data" / "audio", "AID44", prot="lsm2", with_spk_variant=True)
            tar_path = root / "all_firmware.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                tf.add(tar_root / "neo-board-data", arcname="neo-board-data")
            out_neo = root / "out_neo"
            written_neo = extract_beatdrop_configs(
                output_dir=out_neo,
                acoustic_id=44,
                all_firmware_tar=tar_path,
                macos_root=root / "nonexistent",
                fetch_apple=False,
                verify_hashes=False,
            )
            self.assertEqual({p.name for p, _ in written_neo}, {"AID44.json", "AID44_spk3.json"})

    def test_tier2_macos_root_and_missing_offline_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            macos = root / "macos"
            _write_synthetic_aid(macos / "System" / "Library" / "Audio" / "Tunings", "AID44", prot="lsm2")
            out = root / "out"
            written = extract_beatdrop_configs(
                output_dir=out,
                acoustic_id=44,
                raw_dir=root / "empty_raw",
                macos_root=macos,
                fetch_apple=False,
                verify_hashes=False,
            )
            self.assertEqual([p.name for p, _ in written], ["AID44.json"])

            with self.assertRaises(FileNotFoundError):
                extract_beatdrop_configs(
                    output_dir=out,
                    acoustic_id=44,
                    raw_dir=root / "empty_raw",
                    macos_root=root / "missing_macos",
                    fetch_apple=False,
                    verify_hashes=False,
                )

    def test_tier3_synthetic_ota_pbzx_yaa_and_hardlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ref_dir = _write_synthetic_aid(root / "ref", "AID35", prot="spp3")
            expected = compile_aid_dir(ref_dir, 35)

            # Build a synthetic Apple OTA ZIP with:
            # - payload.049 storing dspg + propstrip (with dspg hardlinked from AID15!)
            # - payload.048 storing austrip + spp3 plist (with spp3 hardlinked from AID15!)
            # - AssetData/payloadv2/links.txt mapping AID15 -> AID35
            dspg = (ref_dir / "DSP" / "Graphs" / "builtin_speaker_out.dspg").read_bytes()
            prop = (ref_dir / "DSP" / "Strips" / "builtin_speaker_out_general.propstrip").read_bytes()
            austrip = (ref_dir / "DSP" / "Strips" / "builtin_speaker_out_general.austrip").read_bytes()
            spp3 = (ref_dir / "DSP" / "Strips" / "aid35-aufx-spp3-appl.plist").read_bytes()

            p49_stream = (
                _build_yaa_record("System/Applications/Dummy.txt", b"hello")
                + _build_yaa_record("System/Library/Audio/Tunings/AID15/DSP/Graphs/builtin_speaker_out.dspg", dspg)
                + _build_yaa_record("System/Library/Audio/Tunings/AID35/DSP/Strips/builtin_speaker_out_general.propstrip", prop)
                + _build_yaa_record("usr/share/doc/tail.txt", b"tail")
            )
            p48_stream = (
                _build_yaa_record("System/Library/Audio/Tunings/AID15/DSP/Strips/aid15-aufx-spp3-appl.plist", spp3)
                + _build_yaa_record("System/Library/Audio/Tunings/AID35/DSP/Strips/builtin_speaker_out_general.austrip", austrip)
            )
            links_txt = "\n".join([
                "=System/Library/Audio/Tunings/AID15/DSP/Graphs/builtin_speaker_out.dspg",
                "+System/Library/Audio/Tunings/AID35/DSP/Graphs/builtin_speaker_out.dspg",
                "=System/Library/Audio/Tunings/AID15/DSP/Strips/aid15-aufx-spp3-appl.plist",
                "+System/Library/Audio/Tunings/AID35/DSP/Strips/aid35-aufx-spp3-appl.plist",
            ]).encode("utf-8")

            ota_zip = root / "synthetic_ota.zip"
            with zipfile.ZipFile(ota_zip, "w") as zf:
                zf.writestr("AssetData/payloadv2/links.txt", links_txt, compress_type=zipfile.ZIP_DEFLATED)
                zf.writestr("AssetData/payloadv2/payload.048", _build_pbzx([p48_stream]), compress_type=zipfile.ZIP_STORED)
                zf.writestr("AssetData/payloadv2/payload.049", _build_pbzx([p49_stream]), compress_type=zipfile.ZIP_STORED)

            out = root / "ota_out"
            written = extract_beatdrop_configs(
                output_dir=out,
                acoustic_id=35,
                raw_dir=None,
                macos_root=root / "nonexistent",
                fetch_apple=True,
                apple_ota_url=ota_zip.as_uri(),
                verify_hashes=False,
            )
            self.assertEqual(len(written), 1)
            self.assertEqual(
                hashlib.sha256((out / "AID35.json").read_bytes()).hexdigest(),
                hashlib.sha256(expected["AID35.json"]).hexdigest(),
            )

    def test_bitexact_dsp_and_lsm2_masking_extraction(self):
        from gravity_firmware.beatdrop import (
            _extract_cfrk,
            _extract_mstk,
            _extract_tone_bank,
            _extract_virt_bass,
        )

        # VirtBass fractional orders without dry_delay_samples
        vb = _extract_virt_bass({0: 1.0, 2: 115.0, 3: 6.8772, 4: 185.0, 5: 5.0753, 6: 5.0706, 9: 3.0})
        self.assertAlmostEqual(vb["wet_hi_order"], 5.0753, places=4)
        self.assertAlmostEqual(vb["wet_lo_order"], 5.0706, places=4)
        self.assertNotIn("dry_delay_samples", vb)

        # ToneBank per-dynamic-slot enable_ar/attack_ms/release_ms
        tone = _extract_tone_bank(
            {
                14: 2.0, 15: 15.0, 16: -3.0, 17: 250.0, 18: 2.0, 19: 2.0, 20: -20.0, 21: 3.0,
                24: 2.0, 25: 17.0, 26: 4.0, 27: 120.0, 28: 0.7, 29: 2.0, 30: -15.0, 31: 3.0,
                616: 0.0, 617: 0.0, 618: 0.0,
                619: 20.0, 620: 100.0, 621: 1.0,
            },
            n_ch=2,
        )
        self.assertEqual(len(tone["slots"]), 2)
        self.assertFalse(tone["slots"][0]["enable_ar"])
        self.assertEqual(tone["slots"][0]["attack_ms"], 0.0)
        self.assertTrue(tone["slots"][1]["enable_ar"])
        self.assertEqual(tone["slots"][1]["attack_ms"], 20.0)
        self.assertEqual(tone["slots"][1]["release_ms"], 100.0)

        # MbComp overshoot_comp + per-band saturation
        mb = _extract_mstk({69: 1.0, 70: 3.0, 71: 1.0, 72: 1.0, 73: 0.0, 74: 1.0, 75: 1.0, 76: 1.0, 77: 1.0, 78: 3.0}, {})
        self.assertTrue(mb["overshoot_comp"])
        self.assertTrue(mb["saturation_enabled"])
        self.assertEqual([b["saturation_enabled"] for b in mb["bands"]], [True, False, True, True])
        self.assertEqual(mb["bands"][3]["saturation_flavor"], 3)

        # ControlFreak true_peak + limiter_enabled + de-esser
        cf = _extract_cfrk({3: -1.5, 6: 1.0, 14: 0.0, 18: 10000.0, 19: 12.0, 20: 1.0}, channel_mask=12)
        self.assertFalse(cf["limiter_enabled"])
        self.assertAlmostEqual(cf["limiter_threshold_db"], -1.5)
        self.assertTrue(cf["true_peak"])
        self.assertAlmostEqual(cf["de_esser_db"], 12.0)

        # LSM2 band_centers_hz + fast_release_ms
        with tempfile.TemporaryDirectory() as td:
            aid_dir = _write_synthetic_aid(Path(td), "AID99", prot="lsm2")
            outs = compile_aid_dir(aid_dir, 99)
            cfg = json.loads(outs["AID99.json"])
            self.assertEqual(cfg["safety"]["drivers"][0]["mechanical"]["band_centers_hz"], [160.0, 400.0, 600.0, 900.0, 2000.0])
            vm = cfg["safety"]["drivers"][0]["mechanical"]["velocity_masking"]
            self.assertAlmostEqual(vm["mask_attack_fast_s"], 0.015)
            self.assertAlmostEqual(vm["mask_attack_range_db"], 75.0)

    def test_apple_tls_context_and_gdmf_uses_it(self):
        import base64
        import ssl
        from unittest import mock
        from gravity_firmware import beatdrop

        ctx = beatdrop._apple_tls_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

        # Verify Apple Root CA PEM alone loads cleanly as a valid CA bundle.
        isolated = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        isolated.load_verify_locations(cadata=beatdrop._APPLE_ROOT_CA_PEM)
        self.assertGreaterEqual(isolated.cert_store_stats()["x509_ca"], 3)

        # Verify query_apple_ota_url passes an SSLContext to urlopen.
        payload = json.dumps({
            "Assets": [{
                "OSVersion": "26.6.2",
                "__BaseURL": "https://updates.cdn-apple.com/test/",
                "__RelativePath": "ota.zip",
            }]
        }).encode("utf-8")
        fake_jwt = b"hdr." + base64.urlsafe_b64encode(payload).rstrip(b"=") + b".sig"
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value.read.return_value = fake_jwt
        with mock.patch("urllib.request.urlopen", return_value=fake_resp) as m_open:
            url = beatdrop.query_apple_ota_url(timeout=5)
        self.assertEqual(url, "https://updates.cdn-apple.com/test/ota.zip")
        self.assertIsInstance(m_open.call_args.kwargs.get("context"), ssl.SSLContext)

    def test_lsm2_prop_6632_missing_fails_closed_without_host_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            aid_dir = _write_synthetic_aid(root / "isolated", "AID37", prot="lsm2")
            strips = aid_dir / "DSP" / "Strips"
            # Point to the real macOS path for AID37; must NOT leak from host /System/Library!
            propstrip = {
                "Boxes": [{
                    "Name": "Prot",
                    "Properties": [{
                        "Number": 6632,
                        "Path": "/System/Library/Audio/Tunings/AID37/DSP/Strips/aid37-aufx-flow-appl.plist",
                    }],
                }]
            }
            (strips / "builtin_speaker_out_general.propstrip").write_bytes(plistlib.dumps(propstrip))
            with self.assertRaises(FileNotFoundError):
                compile_aid_dir(aid_dir, 37)

            # Once present inside aid_dir, compilation succeeds and includes tweeter_ir.
            ir_bytes = struct.pack("<8f", 0.1, 0.2, 0.3, 0.4, 0.3, 0.2, 0.1, 0.0)
            flow_pl = {"ChannelData": [{"PressureResponse": ir_bytes}, {"PressureResponse": ir_bytes}]}
            (strips / "aid37-aufx-flow-appl.plist").write_bytes(plistlib.dumps(flow_pl))
            compiled = compile_aid_dir(aid_dir, 37)
            cfg = json.loads(compiled["AID37.json"])
            self.assertEqual(len(cfg["safety"]["drivers"][0]["mechanical"]["velocity_masking"]["tweeter_ir"]), 8)

    def test_tier3_ota_extracts_flow_plist_and_late_buckets_past_6(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ref_dir = _write_synthetic_aid(root / "ref", "AID37", prot="lsm2", with_spk_variant=True)
            strips = ref_dir / "DSP" / "Strips"
            propstrip = {
                "Boxes": [{
                    "Name": "Prot",
                    "Properties": [{
                        "Number": 6632,
                        "Path": "/System/Library/Audio/Tunings/AID37/DSP/Strips/aid37-aufx-flow-appl.plist",
                    }],
                }]
            }
            (strips / "builtin_speaker_out_general.propstrip").write_bytes(plistlib.dumps(propstrip))
            ir_bytes = struct.pack("<8f", 0.25, 0.5, 0.25, 0.0, 0.0, 0.0, 0.0, 0.0)
            flow_pl = {"ChannelData": [{"TweeterResponse": ir_bytes}, {"TweeterResponse": ir_bytes}]}
            (strips / "aid37-aufx-flow-appl.plist").write_bytes(plistlib.dumps(flow_pl))
            expected = compile_aid_dir(ref_dir, 37)
            exp_hashes = {
                (37, None): (hashlib.sha256(expected["AID37.json"]).hexdigest(),),
                (37, 3): (hashlib.sha256(expected["AID37_spk3.json"]).hexdigest(),),
            }

            dspg = (ref_dir / "DSP" / "Graphs" / "builtin_speaker_out.dspg").read_bytes()
            prop = (strips / "builtin_speaker_out_general.propstrip").read_bytes()
            austrip = (strips / "builtin_speaker_out_general.austrip").read_bytes()
            austrip3 = (strips / "builtin_speaker_out_general_3.austrip").read_bytes()
            flow = (strips / "aid37-aufx-flow-appl.plist").read_bytes()

            # Place dspg + general.austrip in early buckets (scan #3..4), and put propstrip,
            # flow plist, and _3.austrip in bucket #11 (payload.041, PAST min_buckets_to_scan=10!).
            ota_zip = root / "late_bucket_ota.zip"
            dummy = _build_yaa_record("System/Applications/Dummy.txt", b"x")
            with zipfile.ZipFile(ota_zip, "w") as zf:
                for pnum in (52, 51, 50, 47, 46, 45, 44, 43):
                    zf.writestr(f"AssetData/payloadv2/payload.{pnum:03d}", _build_pbzx([dummy]), compress_type=zipfile.ZIP_STORED)
                zf.writestr(
                    "AssetData/payloadv2/payload.049",
                    _build_pbzx([_build_yaa_record("System/Library/Audio/Tunings/AID37/DSP/Graphs/builtin_speaker_out.dspg", dspg)]),
                    compress_type=zipfile.ZIP_STORED,
                )
                zf.writestr(
                    "AssetData/payloadv2/payload.048",
                    _build_pbzx([_build_yaa_record("System/Library/Audio/Tunings/AID37/DSP/Strips/builtin_speaker_out_general.austrip", austrip)]),
                    compress_type=zipfile.ZIP_STORED,
                )
                zf.writestr(
                    "AssetData/payloadv2/payload.041",
                    _build_pbzx([
                        _build_yaa_record("System/Library/Audio/Tunings/AID37/DSP/Strips/builtin_speaker_out_general.propstrip", prop)
                        + _build_yaa_record("System/Library/Audio/Tunings/AID37/DSP/Strips/aid37-aufx-flow-appl.plist", flow)
                        + _build_yaa_record("System/Library/Audio/Tunings/AID37/DSP/Strips/builtin_speaker_out_general_3.austrip", austrip3)
                    ]),
                    compress_type=zipfile.ZIP_STORED,
                )

            out = root / "out"
            written = extract_beatdrop_configs(
                output_dir=out,
                acoustic_id=37,
                raw_dir=None,
                macos_root=root / "nonexistent",
                fetch_apple=True,
                apple_ota_url=ota_zip.as_uri(),
                verify_hashes=True,
                expected_hashes=exp_hashes,
            )
            self.assertEqual({p.name for p, _ in written}, {"AID37.json", "AID37_spk3.json"})

    def test_hash_mismatch_deletes_stale_config_and_regenerates_with_tier_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Good tunings in Tier 2 (macos_root), stale/bad tunings in Tier 1 (raw_dir)
            good_macos = root / "macos"
            good_dir = _write_synthetic_aid(good_macos / "System" / "Library" / "Audio" / "Tunings", "AID37", prot="lsm2")
            good_bytes = compile_aid_dir(good_dir, 37)["AID37.json"]
            good_hash = hashlib.sha256(good_bytes).hexdigest()
            exp_hashes = {(37, None): (good_hash,)}

            bad_raw = root / "bad_raw"
            bad_dir = _write_synthetic_aid(bad_raw / "audio", "AID37", prot="lsm2")
            # Perturb a parameter so Tier 1 compiles to a mismatched hash
            strip_p = bad_dir / "DSP" / "Strips" / "builtin_speaker_out_general.austrip"
            strip_obj = plistlib.loads(strip_p.read_bytes())
            strip_obj["strips"][0]["effects"][0]["aupreset"] = _make_aupreset({1024 + i: -60.0 + i * 3.0 for i in range(17)})
            strip_p.write_bytes(plistlib.dumps(strip_obj))

            out = root / "state"
            out.mkdir()
            stale = out / "AID37.json"
            stale.write_bytes(b'{"stale":"buggy"}')

            # Case 1: Tier 1 mismatches -> falls through to Tier 2 -> deletes stale and regenerates good!
            written = extract_beatdrop_configs(
                output_dir=out,
                acoustic_id=37,
                raw_dir=bad_raw,
                macos_root=good_macos,
                fetch_apple=False,
                verify_hashes=True,
                expected_hashes=exp_hashes,
            )
            self.assertEqual(len(written), 1)
            self.assertEqual(hashlib.sha256(stale.read_bytes()).hexdigest(), good_hash)

            # Case 2: Put stale config back and provide ONLY mismatched Tier 1 -> stale MUST be deleted!
            stale.write_bytes(b'{"stale":"buggy2"}')
            with self.assertRaises(ValueError):
                extract_beatdrop_configs(
                    output_dir=out,
                    acoustic_id=37,
                    raw_dir=bad_raw,
                    macos_root=root / "nonexistent",
                    fetch_apple=False,
                    verify_hashes=True,
                    expected_hashes=exp_hashes,
                )
            self.assertFalse(stale.exists())

    def test_tier1_tarball_hardlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            aid_dir = _write_synthetic_aid(src / "audio", "AID44", prot="lsm2")
            expected = compile_aid_dir(aid_dir, 44)
            exp_hashes = {(44, None): (hashlib.sha256(expected["AID44.json"]).hexdigest(),)}

            tar_path = root / "all_firmware.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                dspg = aid_dir / "DSP" / "Graphs" / "builtin_speaker_out.dspg"
                austrip = aid_dir / "DSP" / "Strips" / "builtin_speaker_out_general.austrip"
                tf.add(dspg, arcname="audio/AID44/DSP/Graphs/builtin_speaker_out.dspg")
                # Store austrip under another path and hardlink AID44's austrip to it
                tf.add(austrip, arcname="audio/shared/general.austrip")
                lnk = tarfile.TarInfo("audio/AID44/DSP/Strips/builtin_speaker_out_general.austrip")
                lnk.type = tarfile.LNKTYPE
                lnk.linkname = "audio/shared/general.austrip"
                tf.addfile(lnk)

            out = root / "out"
            written = extract_beatdrop_configs(
                output_dir=out,
                acoustic_id=44,
                all_firmware_tar=tar_path,
                macos_root=root / "nonexistent",
                fetch_apple=False,
                verify_hashes=True,
                expected_hashes=exp_hashes,
            )
            self.assertEqual([p.name for p, _ in written], ["AID44.json"])

    def test_tar_path_normalization_and_corrupt_tar_fallback(self):
        from gravity_firmware.beatdrop import _normalize_tar_path, has_valid_configs

        self.assertEqual(_normalize_tar_path("././audio/AID37/a")[0], "audio/AID37/a")
        for bad in ("/audio/AID37/a", "../../audio/AID37/a", "audio/../etc/passwd"):
            with self.assertRaises(ValueError):
                _normalize_tar_path(bad)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            corrupt_tar = root / "corrupt.tar.gz"
            corrupt_tar.write_bytes(b"not a tar archive")
            good_macos = root / "macos"
            good_dir = _write_synthetic_aid(good_macos / "System" / "Library" / "Audio" / "Tunings", "AID37", prot="lsm2")
            good_hash = hashlib.sha256(compile_aid_dir(good_dir, 37)["AID37.json"]).hexdigest()
            exp_hashes = {(37, None): (good_hash,)}
            out = root / "out"
            self.assertFalse(has_valid_configs(out, 37, expected_hashes=exp_hashes))
            written = extract_beatdrop_configs(
                output_dir=out,
                acoustic_id=37,
                all_firmware_tar=corrupt_tar,
                macos_root=good_macos,
                fetch_apple=False,
                verify_hashes=True,
                expected_hashes=exp_hashes,
            )
            self.assertEqual([p.name for p, _ in written], ["AID37.json"])
            self.assertTrue(has_valid_configs(out, 37, expected_hashes=exp_hashes))


if __name__ == "__main__":
    unittest.main()
