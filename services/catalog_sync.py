"""Bulk catalog refresh, using the existing schedule update pipeline."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from database.connection import get_session
from repositories import group_repository as gr
from repositories import schedule_repository as sr
from services.group_catalog import CatalogGroup, GroupCatalog, fetch_catalog, save_snapshot

logger = logging.getLogger(__name__)
REPORT_DIR = Path(__file__).resolve().parent.parent / "storage" / "group_catalog"
LAST_REPORT = REPORT_DIR / "last_report.json"
REQUEST_PAUSE = 0.5


@dataclass
class GroupResult:
    external_id: str
    name: str
    active: bool
    total: int
    saved: int = 0
    unchanged: int = 0
    cached: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def processed(self) -> int:
        return self.saved + self.unchanged + self.cached + len(self.errors)

    @property
    def status(self) -> str:
        if self.processed < self.total:
            return "Не завершена"
        if not self.errors:
            return "Успешно"
        if self.saved + self.unchanged + self.cached:
            return "Частично"
        return "Ошибка"


@dataclass
class CatalogReport:
    academic_year: str
    added: int
    renamed: int
    issues: list[str]
    groups: list[GroupResult]
    full_history: bool
    started_at: datetime
    finished: bool = False

    def summary(self, current: str = "") -> str:
        total = sum(g.total for g in self.groups)
        processed = sum(g.processed for g in self.groups)
        complete = sum(g.processed == g.total for g in self.groups)
        successful = sum(g.status == "Успешно" for g in self.groups)
        partial = sum(g.status == "Частично" for g in self.groups)
        failed = sum(g.status == "Ошибка" for g in self.groups)
        percent = processed * 100 // total if total else 0
        bar = "█" * (percent // 10) + "░" * (10 - percent // 10)
        elapsed = int((datetime.now() - self.started_at).total_seconds())
        title = "🔄 Импорт расписания" if not self.finished else (
            "⚠️ Импорт завершён с замечаниями"
            if self.issues or any(g.errors for g in self.groups)
            else "✅ Импорт завершён"
        )
        lines = [
            title,
            f"Учебный год: {self.academic_year}",
            f"{bar} {percent}% ({processed}/{total} PDF)",
            f"Групп обработано: {complete}/{len(self.groups)}",
            f"Добавлено групп: {self.added}; уточнено названий: {self.renamed}",
            f"Успешно: {successful} | Частично: {partial} | Ошибка: {failed}",
            f"Сохранено PDF: {sum(g.saved for g in self.groups)}",
            f"Без изменений: {sum(g.unchanged for g in self.groups)}",
            f"История уже в БД: {sum(g.cached for g in self.groups)}",
            f"Ошибок PDF: {sum(len(g.errors) for g in self.groups)}",
            f"Замечаний каталога: {len(self.issues)}",
            f"Начало: {self.started_at:%d.%m.%Y %H:%M}; прошло: {elapsed} с",
        ]
        if current:
            lines.append(f"Текущая группа: {current}")
        return "\n".join(lines)

    def csv_bytes(self) -> bytes:
        return _csv_bytes(self.rows())

    def rows(self) -> list[list]:
        rows = [
            [g.name, g.external_id, g.status, "Да" if g.active else "Нет",
             g.total, g.saved, g.unchanged, g.cached, len(g.errors),
             "\n".join(g.errors)]
            for g in sorted(self.groups, key=lambda g: (g.name.casefold(), g.external_id))
        ]
        rows.extend(["", "", "Ошибка каталога", "", "", "", "", "", "", issue]
                    for issue in self.issues)
        return rows


def _csv_bytes(rows: list[list]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Группа", "ID ВятГУ", "Статус", "Активна", "Всего PDF",
                     "Сохранено", "Без изменений", "История в БД", "Ошибок", "Подробности"])
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def save_report(report: CatalogReport) -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LAST_REPORT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({
        "summary": (report.summary() if report.finished else
                    "⚠️ Импорт не завершён.\n" + report.summary()), "rows": report.rows(),
        "full_history": report.full_history,
        "finished": report.finished,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LAST_REPORT)


def last_report() -> Optional[tuple[str, bytes]]:
    if not LAST_REPORT.exists():
        return None
    data = json.loads(LAST_REPORT.read_text(encoding="utf-8"))
    return data["summary"], _csv_bytes(data["rows"])


def _prepare(catalog: GroupCatalog):
    with get_session() as session:
        return gr.upsert_from_catalog(session, {g.external_id: g.name for g in catalog.groups})


def _known_history(group_id: int, published: CatalogGroup, today: date) -> set[tuple[date, date]]:
    with get_session() as session:
        return {
            (p.start, p.end) for p in published.periods
            if p.end < today
            and sr.get_hash(session, group_id, p.start, p.end)
            and sr.get_period(session, group_id, p.start, p.end) is not None
        }


def _mark_checked(group_id: int) -> None:
    with get_session() as session:
        gr.update_last_check(session, group_id)


async def run(bot, update_period, *, full_history: bool, progress=None) -> CatalogReport:
    """The caller holds the updater lock for the entire operation.

    On a full run, recheck every published PDF. On daily runs, recheck current
    and future PDFs and fill missing history without downloading saved archives.
    """
    started_at = datetime.now()
    catalog = await asyncio.to_thread(fetch_catalog)
    await asyncio.to_thread(save_snapshot, catalog, REPORT_DIR)
    groups, added, renamed = await asyncio.to_thread(_prepare, catalog)
    sources = {g.external_id: g for g in catalog.groups}
    report = CatalogReport(
        catalog.academic_year, added, renamed, list(catalog.issues),
        [GroupResult(g.external_id, sources[g.external_id].name, g.is_active,
                     len(sources[g.external_id].periods)) for g in groups],
        full_history, started_at,
    )
    today = date.today()
    try:
        for group, result in zip(groups, report.groups):
            published = sources[group.external_id]
            history = set() if full_history else await asyncio.to_thread(
                _known_history, group.id, published, today,
            )
            # Current and upcoming periods first; older files after them.
            periods = sorted(published.periods, key=lambda p: (p.end < today, -p.start.toordinal()))
            for period in periods:
                if progress:
                    await progress(report, result.name)
                if (period.start, period.end) in history:
                    result.cached += 1
                    continue
                try:
                    changes = await update_period(
                        bot, group, period.start, period.end, published=period,
                    )
                    if changes is None:
                        result.unchanged += 1
                    else:
                        result.saved += 1
                except Exception as exc:
                    logger.exception("Catalog update failed: %s %s", group.external_id, period.url)
                    result.errors.append(f"{period.start:%d.%m.%Y}–{period.end:%d.%m.%Y}: {exc}")
                await asyncio.sleep(REQUEST_PAUSE)
            if any(p.end >= today for p in periods):
                await asyncio.to_thread(_mark_checked, group.id)
        report.finished = True
    finally:
        # Also retain an incomplete report if a run is cancelled or interrupted.
        await asyncio.to_thread(save_report, report)
    return report
