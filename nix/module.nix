# Makes a NixOS system "ours": the aimode command, and the settings it relies on.
# The live USB uses this file, and the installer copies it to /etc/nixos/aimode.
{ config, lib, pkgs, ... }:

let
  cfg = config.programs.aimode;
  package = pkgs.callPackage ./package.nix { };
in
{
  imports = [ ./desktop.nix ];

  options.programs.aimode = {
    enable = lib.mkEnableOption "aimode, which controls this computer by asking";
    live = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Whether this is the live USB, where installing is possible.";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ package pkgs.git ];

    # Tells aimode that changes are real here, and where its own files are.
    environment.etc."aimode/system.json".text = builtins.toJSON {
      inherit (cfg) live;
      source = "${package.source}";
      release = lib.trivial.release;
    };

    system.nixos.distroName = "AI OS";
    services.getty.greetingLine = lib.mkForce "Welcome to AI OS, a computer you control by asking.";
    services.getty.helpLine = lib.mkForce (
      if cfg.live then "Type aimode and press Enter to start.\n" else "Sign in, then type aimode.\n"
    );

    networking.networkmanager.enable = true;
    nix.settings.experimental-features = [ "nix-command" "flakes" ];
    # Lets ordinary downloaded programs start, such as tools that npm fetches.
    programs.nix-ld.enable = true;
  };
}
