"""Refresh teacher HTML schedules independently, with bounded requests and atomic writes."""

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from database.connection import get_session
from repositories import teacher_repository as repo
from services.teacher_catalog import CATALOG_URL, parse_catalog
from services.teacher_parser import parse_period

logger = logging.getLogger(__name__)
_lock = asyncio.Lock()
_REQUEST_PAUSE = 0.5
_MAX_BYTES = 16 * 1024 * 1024


@dataclass
class RefreshReport:
    total: int = 0
    saved: int = 0
    unchanged: int = 0
    errors: int = 0
    network_errors: int = 0
    stopped: bool = False

    def summary(self):
        checked = self.saved + self.unchanged + self.errors
        return (
            f"Преподаватели: {checked}/{self.total} файлов; "
            f"сохранено {self.saved}, без изменений {self.unchanged}, "
            f"ошибок {self.errors} (сеть: {self.network_errors}), "
            f"не проверено {self.total - checked}."
            + ("\nПриостановлено: 5 сетевых ошибок подряд." if self.stopped else "")
        )


def _download(http, url):
    with http.get(
        url, timeout=(10, 30), stream=True, allow_redirects=False
    ) as response:
        response.raise_for_status()
        if (
            response.status_code != 200
            or urlsplit(response.url).netloc != "old.vyatsu.ru"
        ):
            raise ValueError("Unexpected teacher source response")
        content = bytearray()
        for chunk in response.iter_content(64 * 1024):
            content.extend(chunk)
            if len(content) > _MAX_BYTES:
                raise ValueError("Teacher source response too large")
        return bytes(content)


def _prepare(http, mode, automatic):
    catalog = parse_catalog(_download(http, CATALOG_URL))
    with get_session() as session:
        repo.sync_catalog(session, catalog)
        return repo.selected_periods(
            session, mode, datetime.now(ZoneInfo("Europe/Moscow")).date(), automatic
        )


def _source_error(row, exc, *, network=False):
    logger.warning("Teacher source failed: %s: %s", row.url, exc)
    with get_session() as session:
        repo.set_checked(session, row.id, datetime.now(), str(exc)[:1000])
    return "network_error" if network else "errors"


def _refresh_one(http, row, force):
    try:
        content = _download(http, row.url)
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code
        return _source_error(row, exc, network=status == 429 or status >= 500)
    except (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    ) as exc:
        return _source_error(row, exc, network=True)
    except (requests.exceptions.RequestException, ValueError) as exc:
        return _source_error(row, exc)

    checksum = hashlib.sha256(content).hexdigest()
    if not force and row.imported_at and checksum == row.checksum:
        with get_session() as session:
            repo.set_checked(session, row.id, datetime.now())
        return "unchanged"
    try:
        parsed = parse_period(content, row.start_date, row.end_date)
    except ValueError as exc:
        return _source_error(row, exc)

    # Database failures are infrastructure errors, not bad source documents.
    with get_session() as session:
        repo.save_period(session, row.id, parsed, content, checksum, datetime.now())
    if parsed.unassigned_lessons:
        logger.warning(
            "Teacher source %s: %d unassigned lesson cells retained in raw HTML",
            row.url,
            parsed.unassigned_lessons,
        )
    return "saved"


def is_running():
    return _lock.locked()


async def refresh(mode="smart", progress=None, *, automatic=False):
    if _lock.locked():
        return None
    async with _lock:
        report = RefreshReport()
        with requests.Session() as http:
            rows = await asyncio.to_thread(_prepare, http, mode, automatic)
            report.total = len(rows)
            failures = 0
            for row in rows:
                result = await asyncio.to_thread(_refresh_one, http, row, mode == "all")
                if result == "network_error":
                    report.errors += 1
                    report.network_errors += 1
                    failures += 1
                else:
                    setattr(report, result, getattr(report, result) + 1)
                    failures = 0
                report.stopped = failures >= 5
                if progress:
                    await progress(report)
                elif (report.saved + report.unchanged + report.errors) % 50 == 0:
                    logger.info(report.summary())
                if report.stopped:
                    logger.warning(
                        "Teacher update stopped after five consecutive network failures"
                    )
                    break
                await asyncio.sleep(_REQUEST_PAUSE)
        logger.info(report.summary())
        return report
