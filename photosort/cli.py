"""Консольный интерфейс Smart Media Sorter."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, batch, core


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="smart-media-sorter",
        description="Безопасная сортировка фото и видео с предварительным планом.")
    p.add_argument("sources", nargs="+", type=Path, help="одна или несколько исходных папок")
    p.add_argument("-d", "--destination", required=True, type=Path, help="папка назначения")
    p.add_argument("--apply", action="store_true", help="применить план (без ключа — только просмотр)")
    p.add_argument("--move", action="store_true", help="перемещать вместо безопасного копирования")
    p.add_argument("--yes", action="store_true", help="не запрашивать подтверждение --apply")
    p.add_argument("--report", type=Path, help="сохранить сводный текстовый отчёт")
    p.add_argument("--layout", choices=core.LAYOUTS, default=core.LAYOUT_YEAR_MONTH,
                   help="структура папок результата")
    p.add_argument("--duplicates", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--screenshots", action=argparse.BooleanOptionalAction, default=True,
                   help="выделять скриншоты")
    p.add_argument("--similar", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--documents", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--receipts", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--meters", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--blurry", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--dark", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--overexposed", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--blank", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--visual", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--ocr", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--photos", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--raw", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--videos", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--include-screenshots", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--problems", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--date-from")
    p.add_argument("--date-to")
    p.add_argument("--min-size", type=float, default=0.0, metavar="MB")
    p.add_argument("--max-size", type=float, default=0.0, metavar="MB")
    p.add_argument("--camera", default="")
    p.add_argument("--name", default="", help="включать путь с подстрокой")
    p.add_argument("--exclude", default="", help="исключать путь с подстрокой")
    p.add_argument("--address", default="", help="адрес объекта для показаний")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _options(a) -> core.Options:
    return core.Options(
        detect_duplicates=a.duplicates, separate_screenshots=a.screenshots,
        include_videos=a.videos, report_problems=a.problems,
        mode=core.MODE_MOVE if a.move else core.MODE_COPY,
        include_photos=a.photos, include_raw=a.raw,
        include_screenshots=a.include_screenshots, date_from=a.date_from,
        date_to=a.date_to, min_size_mb=a.min_size, max_size_mb=a.max_size,
        camera_filter=a.camera, name_filter=a.name, exclude_filter=a.exclude,
        visual_analysis=a.visual, use_ocr=a.ocr, find_similar=a.similar,
        separate_documents=a.documents, separate_receipts=a.receipts,
        separate_meters=a.meters, separate_blurry=a.blurry, separate_dark=a.dark,
        separate_overexposed=a.overexposed, separate_blank=a.blank,
        folder_layout=a.layout, meter_address=a.address,
    )


def _progress(stage, done, total, current):
    percent = f" {done * 100 // total:3d}%" if total else ""
    print(f"\r{stage}{percent}: {current[:70]:70}", end="", file=sys.stderr, flush=True)


def main(argv=None) -> int:
    # Русские сообщения должны корректно выглядеть и в старом Windows cmd,
    # и при перенаправлении вывода в файл/CI.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass
    args = _parser().parse_args(argv)
    opts = _options(args)
    if args.apply and not args.yes:
        answer = input("Применить планы? Файлы не перезаписываются [y/N]: ").strip().lower()
        if answer not in ("y", "yes", "д", "да"):
            print("Отменено.")
            return 2
    result = batch.run_batch(args.sources, args.destination, opts,
                             apply=args.apply, progress=_progress)
    print(file=sys.stderr)
    reports = []
    for item in result.items:
        if item.error:
            print(f"ОШИБКА {item.source}: {item.error}", file=sys.stderr)
            continue
        report = core.build_report(item.plan, item.result) if item.plan else ""
        reports.append(report)
        counts = item.plan.counts() if item.plan else {}
        action = "применён" if item.result else "построен"
        print(f"{item.source} -> {item.destination}: план {action}, файлов {sum(counts.values())}")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text("\n\n".join(reports), encoding="utf-8")
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
