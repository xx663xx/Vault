#!/bin/zsh
ROOT="${0:A:h:h:h}"
cd "$ROOT" || exit 1
export PYTHONUTF8=1
PY="$ROOT/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
"$PY" -u -m ymexport update
result=$?
if [[ "$result" == 0 && -f "$ROOT/reports/catalog.html" ]]; then
  open "$ROOT/reports/catalog.html"
fi
printf '\nДля закрытия окна нажми Enter.\n'
read -r
exit "$result"
