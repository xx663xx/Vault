#!/bin/zsh
ROOT="${0:A:h:h:h}"
cd "$ROOT" || exit 1
export PYTHONUTF8=1
PY="$ROOT/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
"$PY" -u -m ymexport doctor --check-auth
result=$?
printf '\nДля закрытия окна нажми Enter.\n'
read -r
exit "$result"
