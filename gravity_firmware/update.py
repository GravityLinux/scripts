# SPDX-License-Identifier: MIT
import json
import logging
import pathlib
import subprocess
import tempfile

from .als import collect_saved_als
from .beatdrop import detect_acoustic_id, extract_beatdrop_configs, has_valid_configs
from .core import FWPackage
from .profiles import available_profiles, collect

log = logging.getLogger("gravity_firmware.update")


def update_firmware(source, dest, machine=None, open_firmware=None,
                    beatdrop_out=None, acoustic_id=None, macos_root=None,
                    fetch_apple=False, apple_ota_url=None):
    raw_fw = source.joinpath("all_firmware.tar.gz")
    if not raw_fw.exists():
        raise FileNotFoundError(f"Could not find {raw_fw}")

    with tempfile.TemporaryDirectory() as tmpdir:
        raw = pathlib.Path(tmpdir)
        subprocess.run(["tar", "xf", str(raw_fw.resolve())], cwd=raw, check=True)
        metadata_path = raw / "board-profile.json"
        if metadata_path.exists():
            metadata = json.loads(metadata_path.read_text())
            if metadata.get("version") != 1:
                raise ValueError("Unsupported raw firmware metadata version")
            archived_machine = metadata.get("boardProfileID")
            if machine is not None and machine != archived_machine:
                raise ValueError("Requested machine does not match firmware archive")
            machine = archived_machine
        # Historical archives have no board-profile.json and were j773g-only.
        if machine is None:
            machine = "j773g"
        if machine not in available_profiles():
            raise ValueError(f"Unknown firmware machine profile: {machine}")
        dest.mkdir(parents=True, exist_ok=True)
        with FWPackage(dest) as package:
            collect(
                machine,
                raw,
                source,
                package,
                open_firmware,
                macos_root=macos_root,
                fetch_apple=fetch_apple,
                apple_ota_url=apple_ota_url,
            )
            als_files = collect_saved_als(raw)
            if als_files:
                package.add_files(als_files)
        if beatdrop_out is not None:
            resolved_aid = acoustic_id if acoustic_id is not None else detect_acoustic_id()
            if resolved_aid is not None and has_valid_configs(beatdrop_out, resolved_aid):
                log.info("Verified beatdropd speaker configs for AID%s already present in %s", resolved_aid, beatdrop_out)
            else:
                try:
                    extract_beatdrop_configs(
                        output_dir=beatdrop_out,
                        acoustic_id=acoustic_id,
                        raw_dir=raw,
                        macos_root=macos_root,
                        fetch_apple=fetch_apple,
                        apple_ota_url=apple_ota_url,
                    )
                except Exception as exc:
                    log.warning(
                        "Beatdrop speaker config extraction failed (non-fatal to vendorfw): %s",
                        exc,
                    )


def main():
    import argparse
    import logging
    logging.basicConfig()
    parser = argparse.ArgumentParser(description='Update vendor firmware tarball')
    parser.add_argument('source', metavar='SOURCE', type=pathlib.Path,
                        help='path containing raw firmware')
    parser.add_argument('dest', metavar='DEST', type=pathlib.Path,
                        help='output path for vendor firmware')
    parser.add_argument('--machine', choices=available_profiles(), required=True,
                        help='machine product number')
    parser.add_argument('--open-firmware', type=pathlib.Path,
                        help='root containing open firmware to add')
    parser.add_argument('--beatdrop-out', type=pathlib.Path,
                        help='output directory for compiled beatdropd speaker JSON configs')
    parser.add_argument('--acoustic-id', type=int,
                        help='override acoustic-id when compiling beatdropd speaker configs')
    parser.add_argument('--macos-root', type=pathlib.Path,
                        help='local macOS System root for beatdropd tuning fallback')
    parser.add_argument('--fetch-apple', action='store_true',
                        help='fetch missing beatdropd tunings via HTTP Range from Apple OTA CDN')
    parser.add_argument('--apple-ota-url',
                        help='explicit Apple OTA ZIP URL for beatdropd tuning fallback')
    args = parser.parse_args()
    update_firmware(args.source, args.dest, machine=args.machine,
                    open_firmware=args.open_firmware,
                    beatdrop_out=args.beatdrop_out,
                    acoustic_id=args.acoustic_id,
                    macos_root=args.macos_root,
                    fetch_apple=args.fetch_apple,
                    apple_ota_url=args.apple_ota_url)


if __name__ == "__main__":
    main()
