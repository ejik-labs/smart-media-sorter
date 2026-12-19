"""Пакетная обработка нескольких независимых исходных папок."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional

from . import core


@dataclass
class BatchItemResult:
    source: Path
    destination: Path
    plan: Optional[core.Plan] = None
    result: Optional[core.ApplyResult] = None
    error: str = ""


@dataclass
class BatchResult:
    items: list[BatchItemResult] = field(default_factory=list)

    @property
    def errors(self) -> list[BatchItemResult]:
        return [item for item in self.items if item.error]


def destination_for(source, destination_root) -> Path:
    """Каждый источник получает собственную подпапку в общем назначении."""
    source = Path(source)
    return Path(destination_root) / f"{source.name} (отсортировано)"


def run_batch(sources, destination_root, options: core.Options,
              apply: bool = False,
              progress: Optional[Callable[[str, int, int, str], None]] = None,
              cancel=None) -> BatchResult:
    """Строит планы (и при apply применяет) для нескольких папок независимо."""
    source_paths = [Path(p) for p in sources]
    output = BatchResult()
    for index, source in enumerate(source_paths, 1):
        if cancel is not None and cancel.is_set():
            break
        dest = destination_for(source, destination_root)
        item = BatchItemResult(source, dest)
        output.items.append(item)
        try:
            per_source = replace(options)
            if not per_source.meter_address:
                per_source.meter_address = source.name

            def report(stage, done, total, current):
                if progress:
                    progress(f"Папка {index}/{len(source_paths)} · {stage}",
                             done, total, current)

            item.plan = core.scan_and_plan(source, dest, per_source, report, cancel)
            if item.plan is not None and apply:
                item.result = core.apply_plan(item.plan, report, cancel)
        except Exception as exc:  # пакет продолжает следующие папки
            item.error = f"{type(exc).__name__}: {exc}"
    return output
