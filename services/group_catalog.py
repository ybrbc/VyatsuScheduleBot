"""Discover published full-time group schedules on the official university site."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

CATALOG_URL = (
    "https://old.vyatsu.ru/studentu-1/spravochnaya-informatsiya/"
    "raspisanie-zanyatiy-dlya-studentov.html"
)
_PDF_RE = re.compile(
    r"^/reports/schedule/Group/(?P<id>\d{1,20})_"
    r"(?P<semester>[12])_(?P<start>\d{8})_(?P<end>\d{8})\.pdf$",
    re.IGNORECASE,
)
_NAME_RE = re.compile(
    r"(?<![\w-])[^\W\d_][\w.]*(?:[-\u2010-\u2015][^\W\d_][\w.]*)*"
    r"[-\u2010-\u2015]\d{4}[-\u2010-\u2015]\d{2}[-\u2010-\u2015]\d{2}(?![\w-])"
)
_DASHES = str.maketrans({chr(n): "-" for n in range(0x2010, 0x2016)})


@dataclass(frozen=True)
class PublishedPeriod:
    semester: int
    start: date
    end: date
    url: str


@dataclass(frozen=True)
class CatalogGroup:
    external_id: str
    name: str
    periods: tuple[PublishedPeriod, ...]


@dataclass(frozen=True)
class GroupCatalog:
    groups: tuple[CatalogGroup, ...]
    issues: tuple[str, ...]
    academic_year: str


def _pdf_link(href: str) -> tuple[str, PublishedPeriod] | None:
    url = urljoin(CATALOG_URL, href)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in (
        "old.vyatsu.ru", "www.vyatsu.ru", "vyatsu.ru",
    ):
        return None
    match = _PDF_RE.fullmatch(unquote(parts.path))
    if match is None:
        return None
    start = datetime.strptime(match["start"], "%d%m%Y").date()
    end = datetime.strptime(match["end"], "%d%m%Y").date()
    if start > end:
        raise ValueError(f"Invalid period: {url}")
    return match["id"], PublishedPeriod(int(match["semester"]), start, end, url)


def _name_near(anchor, external_id: str) -> str | None:
    # The group name is often in a sibling cell, not in the link itself.
    # Never infer a name from a container shared by different groups.
    for node in (anchor, *anchor.parents):
        names = {name.translate(_DASHES) for name in _NAME_RE.findall(
            node.get_text(" ", strip=True)
        )}
        if len(names) > 1:
            break
        if len(names) == 1:
            ids = set()
            for link in node.find_all("a", href=True):
                try:
                    parsed = _pdf_link(link["href"])
                except ValueError:
                    continue
                if parsed:
                    ids.add(parsed[0])
                if len(ids) > 1:
                    break
            if not ids or ids == {external_id}:
                return next(iter(names))
            break
        # A course table or a larger section cannot safely name a link.
        if node.name in ("table", "body", "html", "[document]"):
            break
    return None


def _ordered_names(soup) -> tuple[dict[str, set[str]], list[str]]:
    """Recover labels placed in a preceding sibling rather than a table cell."""
    names: dict[str, set[str]] = defaultdict(set)
    empty_labels: list[str] = []
    current: str | None = None
    ids: set[str] = set()

    def finish() -> None:
        if current and len(ids) == 1:
            names[next(iter(ids))].add(current)
        elif current and not ids:
            empty_labels.append(current)

    for node in soup.descendants:
        if isinstance(node, NavigableString):
            if node.parent.name in ("script", "style") or node.find_parent("a"):
                continue
            for label in _NAME_RE.findall(str(node)):
                finish()
                current = label.translate(_DASHES)
                ids.clear()
        elif isinstance(node, Tag) and node.name == "a" and node.has_attr("href"):
            try:
                parsed = _pdf_link(node["href"])
            except ValueError:
                continue
            if parsed and current:
                ids.add(parsed[0])
    finish()
    return names, empty_labels


def _academic_year(day: date) -> str:
    year = day.year if day.month >= 9 else day.year - 1
    return f"{year}-{year + 1}"


def parse_catalog(html: str) -> GroupCatalog:
    soup = BeautifulSoup(html, "html.parser")
    periods: dict[str, dict[tuple[date, date], PublishedPeriod]] = defaultdict(dict)
    names: dict[str, set[str]] = defaultdict(set)
    issues: list[str] = []
    conflicting_ids: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        try:
            parsed = _pdf_link(anchor["href"])
        except ValueError as exc:
            issues.append(str(exc))
            continue
        if parsed is None:
            continue
        external_id, period = parsed
        key = (period.start, period.end)
        old = periods[external_id].get(key)
        if old is not None and old.semester != period.semester:
            conflicting_ids.add(external_id)
        periods[external_id][key] = period
        name = _name_near(anchor, external_id)
        if name:
            names[external_id].add(name)

    ordered_names, empty_labels = _ordered_names(soup)
    for external_id, labels in ordered_names.items():
        if not names[external_id]:
            names[external_id].update(labels)
    known_names = {name for labels in names.values() for name in labels}
    for label in sorted(set(empty_labels) - known_names):
        issues.append(f"{label}: no published PDF link / external ID")

    groups = []
    for external_id, items in periods.items():
        if external_id in conflicting_ids or len(names[external_id]) != 1:
            issues.append(
                f"ID {external_id}: ambiguous or missing group name/semester; "
                f"{len(items)} periods; names={sorted(names[external_id])}"
            )
            continue
        groups.append(CatalogGroup(
            external_id, next(iter(names[external_id])),
            tuple(sorted(items.values(), key=lambda p: p.start)),
        ))
    if not groups:
        raise ValueError("No named groups with published PDFs found on the catalog page")
    # A new academic year must not overwrite an older snapshot.
    years = {_academic_year(p.start) for g in groups for p in g.periods}
    if len(years) != 1:
        raise ValueError(f"Catalog contains several academic years: {sorted(years)}")
    return GroupCatalog(
        tuple(sorted(groups, key=lambda g: (g.name.casefold(), g.external_id))),
        tuple(issues), next(iter(years)),
    )


def fetch_catalog() -> GroupCatalog:
    with requests.get(CATALOG_URL, timeout=(10, 60)) as response:
        response.raise_for_status()
        if response.encoding is None or response.encoding.lower() == "iso-8859-1":
            response.encoding = response.apparent_encoding
        return parse_catalog(response.text)


def save_snapshot(catalog: GroupCatalog, directory: str | Path) -> Path:
    """Keep the last complete snapshot of each academic year for ID matching."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{catalog.academic_year}.json" if not catalog.issues else "partial.json"
    path = directory / filename
    tmp = path.with_suffix(".json.tmp")
    data = {
        "academic_year": catalog.academic_year,
        "collected_at": datetime.now().astimezone().isoformat(),
        "source": CATALOG_URL,
        "issues": list(catalog.issues),
        "groups": [
            {
                "id": group.external_id, "name": group.name,
                "periods": [
                    {"semester": p.semester, "start": p.start.isoformat(),
                     "end": p.end.isoformat(), "url": p.url}
                    for p in group.periods
                ],
            }
            for group in catalog.groups
        ],
    }
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


if __name__ == "__main__":
    result = fetch_catalog()
    print(f"Academic year: {result.academic_year}")
    print(f"Groups: {len(result.groups)}")
    print(f"Published PDFs: {sum(len(g.periods) for g in result.groups)}")
    print(f"Catalog issues: {len(result.issues)}")
    for issue in result.issues:
        print(issue)
