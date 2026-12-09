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

PERIOD_MODE_LABELS = {
    "latest": "Последний опубликованный период",
    "current": "Текущий и будущие периоды",
    "all": "Все опубликованные периоды",
    "smart": "Актуальные + недостающая история",
    "catalog": "Только каталог групп (без PDF)",
}


def _select_periods(published: CatalogGroup, mode: str, today: date):
    periods = sorted(published.periods, key=lambda p: (p.end < today, -p.start.toordinal()))
    if mode == "catalog":
        return []
    if mode == "latest":
        return [max(periods, key=lambda p: (p.start, p.end))] if periods else []
    if mode == "current":
        return [p for p in periods if p.end >= today]
    return periods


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
    catalog_only: bool = False

    @property
    def processed(self) -> int:
        return self.saved + self.unchanged + self.cached + len(self.errors)

    @property
    def status(self) -> str:
        if not self.total and not self.catalog_only:
            return "Нет выбранных периодов"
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
    period_mode: str = "all"
    only_with_users: bool = True
    excluded_groups: int = 0

    def summary(self, current: str = "") -> str:
        total = sum(g.total for g in self.groups)
        processed = sum(g.processed for g in self.groups)
        complete = sum(g.processed == g.total for g in self.groups)
        successful = sum(g.status == "Успешно" for g in self.groups)
        partial = sum(g.status == "Частично" for g in self.groups)
        failed = sum(g.status == "Ошибка" for g in self.groups)
        no_periods = sum(g.status == "Нет выбранных периодов" for g in self.groups)
        percent = processed * 100 // total if total else 100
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
            f"Режим: {PERIOD_MODE_LABELS[self.period_mode]}",
            f"{bar} {percent}% ({processed}/{total} PDF)",
            f"Групп обработано: {complete}/{len(self.groups)}",
            f"Добавлено групп: {self.added}; уточнено названий: {self.renamed}",
            f"Успешно: {successful} | Частично: {partial} | Ошибка: {failed}",
            f"Без выбранных периодов: {no_periods}",
            f"Сохранено PDF: {sum(g.saved for g in self.groups)}",
            f"Без изменений: {sum(g.unchanged for g in self.groups)}",
            f"История уже в БД: {sum(g.cached for g in self.groups)}",
            f"Ошибок PDF: {sum(len(g.errors) for g in self.groups)}",
            f"Замечаний каталога: {len(self.issues)}",
            f"Начало: {self.started_at:%d.%m.%Y %H:%M}; прошло: {elapsed} с",
            f"Группы: "
            f"{'Все' if self.period_mode == 'catalog' or not self.only_with_users else 'С пользователями'}",
            f"Исключено из обновления: {self.excluded_groups}",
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
        "period_mode": report.period_mode,
        "finished": report.finished,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LAST_REPORT)


def last_report() -> Optional[tuple[str, bytes]]:
    if not LAST_REPORT.exists():
        return None
    data = json.loads(LAST_REPORT.read_text(encoding="utf-8"))
    return data["summary"], _csv_bytes(data["rows"])


def _prepare(
    catalog: GroupCatalog,
    only_with_users: bool,
    catalog_only: bool,
):
    with get_session() as session:
        groups, added, renamed = gr.upsert_from_catalog(
            session,
            {g.external_id: g.name for g in catalog.groups},
        )

        if catalog_only:
            return groups, added, renamed

        allowed_ids = {
            g.id for g in gr.get_update_groups(
                session,
                only_with_users=only_with_users,
            )
        }

        return [
            g for g in groups if g.id in allowed_ids
        ], added, renamed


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


async def run(
    bot, update_period, *,
    full_history: bool,
    progress=None,
    period_mode: Optional[str] = None,
    only_with_users: bool = True,
) -> CatalogReport:
    """The caller holds the updater lock for the entire operation.

    On a full run, recheck every published PDF. On daily runs, recheck current
    and future PDFs and fill missing history without downloading saved archives.
    """
    mode = period_mode if period_mode is not None else ("all" if full_history else "smart")
    if mode not in PERIOD_MODE_LABELS:
        raise ValueError(f"Unknown period mode: {mode}")
    started_at = datetime.now()
    catalog = await asyncio.to_thread(fetch_catalog)
    await asyncio.to_thread(save_snapshot, catalog, REPORT_DIR)
    groups, added, renamed = await asyncio.to_thread(
        _prepare,
        catalog,
        only_with_users,
        mode == "catalog",
    )
    sources = {g.external_id: g for g in catalog.groups}
    today = date.today()
    selected = {g.external_id: _select_periods(g, mode, today) for g in catalog.groups}
    report = CatalogReport(
        catalog.academic_year, added, renamed, list(catalog.issues),
        [GroupResult(g.external_id, sources[g.external_id].name, g.is_active,
                     len(selected[g.external_id]), catalog_only=mode == "catalog") for g in groups],
        mode == "all", started_at, period_mode=mode,
        only_with_users=only_with_users,
        excluded_groups=len(catalog.groups) - len(groups),
    )
    try:
        for group, result in zip(groups, report.groups):
            published = sources[group.external_id]
            history = set() if mode != "smart" else await asyncio.to_thread(
                _known_history, group.id, published, today,
            )
            periods = selected[group.external_id]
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
            if mode in ("all", "smart", "current") and any(p.end >= today for p in periods):
                await asyncio.to_thread(_mark_checked, group.id)
        report.finished = True
    finally:
        # Also retain an incomplete report if a run is cancelled or interrupted.
        await asyncio.to_thread(save_report, report)
    return report
