"""Read-only local progress display, independent of the matching process."""
import argparse
import json
import sys
import time
from pathlib import Path


def show(folder, total, follow_up=None):
    files = list((folder / "items").glob("*.json"))
    count = len(files)
    percent = min(100, count * 100 / total)
    filled = int(percent / 2.5)
    complete = False
    summary_file = folder / "matches.json"
    if summary_file.exists() and (folder / "report.html").exists():
        summary = json.loads(summary_file.read_text(encoding="utf-8"))["summary"]
        complete = summary.get("tracks") == total and summary.get("is_sample") is False
    lines = ["Подбор музыки и перепроверка YouTube Music", "",
             f"Сохранено результатов: {count} из {total} ({percent:.1f}%)",
             "[" + "█" * filled + "░" * (40 - filled) + "]"]
    if files:
        age = max(0, int(time.time() - max(p.stat().st_mtime for p in files)))
        lines.append(f"Последний сохраненный результат: {age} сек. назад")
    if complete:
        lines += ["", "Первичный поиск завершен: " + str((folder / "report.html").resolve())]
        if not follow_up:
            lines += ['Перед переносом остаются нерешенные совпадения.']
    else:
        lines += ["", "Счетчик обновляется каждые 3 секунды.",
                  "Он показывает сохраненные результаты, включая спорные и ненайденные."]
    if follow_up and (follow_up / "run.json").exists():
        run = json.loads((follow_up / "run.json").read_text(encoding="utf-8"))
        done = len(list((follow_up / "items").glob("*.json")))
        finished = (follow_up / "summary.json").exists() and json.loads((follow_up / "summary.json").read_text(encoding="utf-8")).get("status") == "complete"
        phase = 'Проверка текущих YouTube ID' if run.get('phase') == 'public_video_metadata_verification' or 'player-check' in follow_up.name else 'Дополнительный поиск'
        lines += ["", f"{phase}: {done} из {run['total']} ({100 * done / run['total']:.1f}%)",
                  'Этот этап завершен.' if finished else 'Программа работает. Проверять записи вручную сейчас не требуется.']
        complete = complete and finished
        grouped = Path(run['review_report']) if run.get('review_report') else follow_up.parent / "group-review-20261024" / "review.html"
        if complete and grouped.exists():
            lines += ["Групповой отчет: " + str(grouped.resolve())]
    lines += ["", "Закрытие этого окна не останавливает отдельный процесс поиска."]
    return "\n".join(lines), complete


def main():
    parser = argparse.ArgumentParser(description="Просмотр локального прогресса без сети и авторизации")
    parser.add_argument("path", type=Path)
    parser.add_argument("--total", type=int, required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--follow-up", type=Path)
    args = parser.parse_args()
    if args.total < 1 or not (args.path / "items").is_dir():
        parser.error("Нужны папка начатого подбора и положительное число треков.")
    try:
        while True:
            message, complete = show(args.path, args.total, args.follow_up)
            if sys.stdout.isatty() and not args.once:
                print("\033[2J\033[H", end="")
            print(message, flush=True)
            if args.once or complete:
                return
            time.sleep(3)
    except KeyboardInterrupt:
        print("\nПросмотр закрыт.")


if __name__ == "__main__":
    main()
