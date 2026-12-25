# What the dock, the top bar and the shortcuts run.
config=/etc/aimode/desktop
terminal() { exec foot -c "$config/foot.ini" "$@"; }

case "${1:-}" in
  ask)
    if hyprctl clients | grep -q "class: aimode$"; then
      exec hyprctl dispatch 'hl.dsp.focus({ window = "class:^aimode$" })'
    fi
    terminal --app-id aimode --title aimode aimode ;;
  terminal) terminal ;;
  files) exec thunar ;;
  apps) exec fuzzel --config "$config/fuzzel.ini" --prompt "Open  " ;;
  network) terminal --title "Internet" nmtui ;;
  power)
    choice=$(printf 'Sign out\nRestart\nShut down\n' | fuzzel --config "$config/fuzzel.ini" --dmenu --lines 3 --width 24 --prompt "") || exit 0
    case "$choice" in
      "Sign out") exec hyprctl dispatch 'hl.dsp.exit()' ;;
      Restart) exec systemctl reboot ;;
      "Shut down") exec systemctl poweroff ;;
    esac ;;
  *) echo "usage: aimode-desktop ask|terminal|files|apps|network|power" >&2; exit 2 ;;
esac
