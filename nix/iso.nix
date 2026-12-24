# The bootable live USB: starts a shell where you type aimode.
{ lib, modulesPath, pkgs, ... }:

{
  imports = [ "${modulesPath}/installer/cd-dvd/installation-cd-minimal.nix" ./module.nix ];

  programs.aimode = { enable = true; live = true; };

  networking.hostName = "aios";
  image.baseName = lib.mkForce "aios-${lib.trivial.release}-${pkgs.stdenv.hostPlatform.system}";
  isoImage.volumeID = lib.mkForce "AIOS";
}
