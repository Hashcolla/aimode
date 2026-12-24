{
  description = "AI OS: a Linux system you control by asking";

  inputs.nixpkgs.url = "https://channels.nixos.org/nixos-26.11/nixexprs.tar.xz";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = nixpkgs.lib.genAttrs systems;
      live = system: nixpkgs.lib.nixosSystem {
        modules = [ ./nix/iso.nix { nixpkgs.hostPlatform = system; } ];
      };
    in
    {
      nixosModules.default = ./nix/module.nix;
      nixosConfigurations = nixpkgs.lib.mapAttrs' (system: nixpkgs.lib.nameValuePair "live-${system}") (forAll live);
      packages = forAll (system: rec {
        aimode = nixpkgs.legacyPackages.${system}.callPackage ./nix/package.nix { };
        iso = self.nixosConfigurations."live-${system}".config.system.build.isoImage;
        default = iso;
      });
    };
}
