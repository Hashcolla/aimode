# The AI OS desktop: Hyprland with a top bar, a dock, an app launcher and aimode open at startup.
{ config, lib, pkgs, ... }:

let
  cfg = config.programs.aimode.desktop;
  others = config.services.displayManager;
  tools = pkgs.writeShellApplication {
    name = "aimode-desktop";
    runtimeInputs = with pkgs; [ foot fuzzel gnugrep thunar ];
    checkPhase = "";
    text = builtins.readFile ./desktop/aimode-desktop.sh;
  };
  launcher = pkgs.makeDesktopItem {
    name = "aimode";
    desktopName = "Ask aimode";
    comment = "Control this computer by asking";
    exec = "aimode-desktop ask";
    icon = "utilities-terminal";
    categories = [ "System" ];
  };
  # Hyprland uses the names of the graphical keyboard layouts, which differ from the console's for a few.
  layout = { uk = "gb"; }.${config.console.keyMap} or (if builtins.match "[a-z]{2}" (toString config.console.keyMap) != null
    then config.console.keyMap else "us");
  files = pkgs.runCommand "aimode-desktop-files" { nativeBuildInputs = [ pkgs.librsvg ]; } ''
    cp -r ${./desktop} $out
    chmod -R u+w $out
    substituteInPlace $out/hyprland.lua --replace-fail "@keyboard@" "${layout}"
    rsvg-convert $out/wallpaper.svg -o $out/wallpaper.png
    rm $out/wallpaper.svg $out/aimode-desktop.sh
  '';
in
{
  options.programs.aimode.desktop.enable = lib.mkEnableOption "the AI OS desktop, built on Hyprland";

  config = lib.mkIf (config.programs.aimode.enable && cfg.enable) {
    programs.hyprland.enable = true;
    # Hyprland starts our bar itself. This would add a second, unstyled one.
    programs.waybar.enable = lib.mkForce false;
    environment.systemPackages = [ tools launcher ] ++ (with pkgs; [
      foot fuzzel thunar waybar mako swaybg libnotify wl-clipboard papirus-icon-theme adwaita-icon-theme gnome-themes-extra
    ]);
    fonts.packages = with pkgs; [ inter nerd-fonts.jetbrains-mono ];

    # Dark windows for ordinary apps, with the same font and icons.
    programs.dconf = {
      enable = true;
      profiles.user.databases = [ {
        settings."org/gnome/desktop/interface" = {
          color-scheme = "prefer-dark";
          gtk-theme = "Adwaita-dark";
          icon-theme = "Papirus-Dark";
          font-name = "Inter 11";
        };
      } ];
    };
    environment.etc = lib.genAttrs [ "xdg/gtk-3.0/settings.ini" "xdg/gtk-4.0/settings.ini" ] (_: {
      text = "[Settings]\ngtk-application-prefer-dark-theme=1\ngtk-icon-theme-name=Papirus-Dark\ngtk-font-name=Inter 11\n";
    }) // {
      "aimode/desktop".source = files;
      # So that a terminal looks the same however it is opened.
      "xdg/foot/foot.ini".source = "${files}/foot.ini";
    };

    # For volume control now, and voice later.
    services.pipewire = { enable = lib.mkDefault true; alsa.enable = lib.mkDefault true; pulse.enable = lib.mkDefault true; };
    services.gvfs.enable = lib.mkDefault true;

    # A plain sign-in screen that starts the desktop, unless the system already has another one.
    services.greetd = lib.mkIf (!(others.gdm.enable || others.sddm.enable || others.ly.enable)) {
      enable = lib.mkDefault true;
      useTextGreeter = lib.mkDefault true;  # Keeps startup messages from being drawn over it
      # Forced, so that leftovers of an earlier hand-made setup don't open another desktop.
      settings.default_session.user = lib.mkForce "greeter";
      settings.default_session.command = lib.mkForce (lib.concatStringsSep " " [
        (lib.getExe pkgs.tuigreet) "--time" "--remember" "--asterisks"
        "--theme" "'border=cyan;prompt=cyan;button=cyan;action=gray'"
        "--greeting" "'Welcome to AI OS'"
        "--cmd" "'start-hyprland -- --config /etc/aimode/desktop/hyprland.lua'"
      ]);
    };
    # Where the sign-in screen remembers the last user name.
    systemd.tmpfiles.rules = [ "d /var/cache/tuigreet 0755 greeter greeter -" ];
  };
}
