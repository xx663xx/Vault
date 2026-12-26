#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
export PYTHONUTF8=1

echo "=== Установка Vault (macOS / Linux) ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "Ошибка: не найден python3. Установи Python 3.11+ и повтори."
  exit 1
fi

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || {
  echo "Ошибка: требуется Python 3.11 или новее (найден $(python3 --version))."
  exit 1
}

if [[ ! -d "$ROOT/.venv" ]]; then
  echo "Создаю виртуальное окружение .venv..."
  python3 -m venv "$ROOT/.venv"
fi

PY="$ROOT/.venv/bin/python"
echo "Устанавливаю зависимости..."
"$PY" -m pip install --upgrade pip >/dev/null
"$PY" -m pip install -r "$ROOT/requirements.txt"

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo ""
  echo "Внимание: не найден ffmpeg."
  if [[ "$(uname -s)" == "Darwin" ]]; then
    echo "Установи его командой: brew install ffmpeg"
  else
    echo "Установи его через пакетный менеджер (например: sudo apt install ffmpeg)."
  fi
fi

echo ""
"$PY" -u -m ymexport doctor || true

if [[ ! -f "$ROOT/.local/yandex-token.json" ]]; then
  echo ""
  read -r -p "Войти в Яндекс Музыку прямо сейчас? [Д/н]: " ans
  case "${ans:-y}" in
    ""|[ДдYy]*)
      "$PY" -u -m ymexport login
      ;;
  esac
fi

echo ""
echo "Установка завершена! Для работы открой Vault.command или запусти:"
echo "  .venv/bin/python -m ymexport"
