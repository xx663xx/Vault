#!/bin/zsh
ROOT="${0:A:h}"
cd "$ROOT" || exit 1
export PYTHONUTF8=1
PY="$ROOT/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
"$PY" -u -m ymexport menu
result=$?
if [[ "$result" != 0 ]]; then
  printf '\nДля закрытия окна нажми Enter.\n'
  read -r
fi
exit "$result"
