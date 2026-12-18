{
  description = "Gravity Linux's firmware tools for Apple Silicon Macs";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      inherit (nixpkgs) lib;
      systems = [
        "aarch64-linux"
        "x86_64-linux"
      ];
      forAllSystems = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
      packageFor = pkgs: pkgs.python3Packages.callPackage ./nix/package.nix { };
    in
    {
      packages = forAllSystems (
        pkgs:
        let
          gravity-firmware = packageFor pkgs;
        in
        {
          inherit gravity-firmware;
          default = gravity-firmware;
        }
      );

      overlays.default = final: _prev: { gravity-firmware = packageFor final; };

      checks = forAllSystems (pkgs: {
        inherit (self.packages.${pkgs.stdenv.hostPlatform.system}) gravity-firmware;
      });

      formatter = forAllSystems (pkgs: pkgs.nixfmt);
    };
}
