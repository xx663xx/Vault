#!/bin/zsh
UID_NUM="$(id -u)"
removed=0
for label in "com.ymvault.monitor" "ru.local.yandex-music-monitor"; do
  plist="$HOME/Library/LaunchAgents/$label.plist"
  if [[ -f "$plist" ]]; then
    launchctl bootout "gui/$UID_NUM" "$plist" 2>/dev/null || true
    rm -f "$plist"
    echo "Удалено задание macOS: $label"
    removed=1
  fi
done
if [[ "$removed" == 0 ]]; then
  echo "Активных заданий LaunchAgent не найдено."
fi
printf '\nДля закрытия окна нажми Enter.\n'
read -r
exit 0
