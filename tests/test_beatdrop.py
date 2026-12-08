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
            )
            self.assertEqual([p.name for p, _ in written], ["AID44.json"])

            with self.assertRaises(FileNotFoundError):
                extract_beatdrop_configs(
                    output_dir=out,
                    acoustic_id=44,
                    raw_dir=root / "empty_raw",
                    macos_root=root / "missing_macos",
                    fetch_apple=False,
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


if __name__ == "__main__":
    unittest.main()
