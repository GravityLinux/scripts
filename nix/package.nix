{
  lib,
  buildPythonApplication,
  setuptools,
  unittestCheckHook,
}:
buildPythonApplication {
  pname = "gravity-firmware";
  version = "0.1";
  pyproject = true;

  src = lib.fileset.toSource {
    root = ../.;
    # The tests also exercise the Makefile and the shell scripts.
    fileset = lib.fileset.difference ../. (
      lib.fileset.unions [
        ../flake.nix
        ../flake.lock
        ./.
      ]
    );
  };

  build-system = [ setuptools ];

  # Sourced by other tools, from the path the Makefile uses.
  postInstall = ''
    install -Dm644 functions.sh -t "$out/share/gravity-scripts"
  '';

  nativeCheckInputs = [ unittestCheckHook ];
  # As `make check`.
  preCheck = "sh tests/test-fwupdate.sh";
  unittestFlags = [
    "-s"
    "tests"
  ];

  meta = {
    description = "Gravity Linux's firmware and speaker tuning extractors for Apple Silicon Macs";
    homepage = "https://github.com/GravityLinux/scripts";
    # gravity_firmware/beatdrop.py and its launcher are GPL-2.0-or-later.
    license = with lib.licenses; [
      mit
      gpl2Plus
    ];
    platforms = lib.platforms.linux;
    mainProgram = "gravity-fwextract";
  };
}
