"""Parse the university's teacher HTML matrix, including merged cells.

An invalid/truncated grid must fail instead of replacing good data with an
empty schedule. A structurally complete grid with no teachers is valid.
"""

import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, timedelta

from bs4 import BeautifulSoup

from models.teacher import ParsedTeacherPeriod, TeacherLessonData
from services.normalizer import LESSON_TYPES, parse_time

_NAME = re.compile(r"^[^\W\d_]+(?:[-’'][^\W\d_]+)*\s+[А-ЯЁ]\.?\s*[А-ЯЁ]\.?$", re.I)
# Missing initials and stray quotes occur in the published source.
_PARTIAL_NAME = re.compile(
    r"^[^\W\d_]+(?:[-’'][^\W\d_]+)*\s+[А-ЯЁ.\"«»'’\s]{1,8}$", re.I
)
_GROUP = re.compile(
    r"(?<![\w-])[^\W\d_][\w.]*(?:-[^\W\d_][\w.]*)*-\d{4}-\d{2}-\d{2}(?:,\s*\d+\s+подгруппа)?",
    re.I,
)
_DATE = re.compile(r"\b\d{2}\.\d{2}\.\d{2,4}\b")
_ROOM = re.compile(r"^\S*\d+-\d+[^\s]*$")
_TYPES = sorted(
    set(LESSON_TYPES)
    | {
        "Зачет",
        "Зачет с оценкой",
        "Зачёт с оценкой",
        "Дифференцированный зачет",
        "Дифференцированный зачёт",
    },
    key=len,
    reverse=True,
)
_TYPE = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, _TYPES)) + r")(?!\w)", re.I)


def name_key(name: str) -> str:
    return re.sub(r"[^\w-]", "", name.casefold().replace("ё", "е"))


def is_complete_name(name: str) -> bool:
    return _NAME.fullmatch(name) is not None


def profile_key(name: str, department_id: str) -> str:
    """Incomplete identities never share a key with a complete name."""
    if is_complete_name(name):
        return name_key(name)
    label = " ".join(name.casefold().split())
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()
    return f"partial:{department_id}:{digest}"


def clean_text(cell) -> str:
    return " ".join(cell.get_text(" ", strip=True).split())


def _grid(rows: Iterable) -> Iterable[list[str]]:
    pending: dict[int, tuple[int, str]] = {}
    for row in rows:
        values = {i: value for i, (_, value) in pending.items()}
        pending = {i: (n - 1, value) for i, (n, value) in pending.items() if n > 1}
        col = 0
        for cell in row.find_all(["td", "th"], recursive=False):
            while col in values:
                col += 1
            width, height = int(cell.get("colspan", 1)), int(cell.get("rowspan", 1))
            if not 1 <= width <= 500 or not 1 <= height <= 200:
                raise ValueError("Unexpected span in teacher grid")
            value = clean_text(cell)
            for i in range(col, col + width):
                if i in values:
                    raise ValueError("Overlapping cells in teacher grid")
                values[i] = value
                if height > 1:
                    pending[i] = (height - 1, value)
            col += width
        if values:
            yield [values.get(i, "") for i in range(max(values) + 1)]
    if pending:
        raise ValueError("Truncated row span in teacher grid")


def _lesson(name, day, start, end, raw):
    groups = tuple(dict.fromkeys(m.group() for m in _GROUP.finditer(raw)))
    first_group = _GROUP.search(raw)
    body = raw[: first_group.start()].strip() if first_group else raw
    room = None
    first, _, rest = body.partition(" ")
    if _ROOM.fullmatch(first):
        room, body = first, rest
    # The source puts the lesson type immediately before the group list.
    types = list(_TYPE.finditer(body))
    lesson_type = None
    if types and not body[types[-1].end() :].strip():
        match = types[-1]
        lesson_type = match.group().replace("Зачет", "Зачёт")
        body = body[: match.start()].strip()
    return TeacherLessonData(
        name, day, start, end, room, body or raw, lesson_type, groups, raw
    )


def parse_period(html: bytes | str, start: date, end: date) -> ParsedTeacherPeriod:
    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for table in soup.find_all("table"):
        rows = list(
            _grid(r for r in table.find_all("tr") if r.find_parent("table") is table)
        )
        for i, row in enumerate(rows):
            if row[:2] == ["День", "Интервал"]:
                candidates.append((row, rows[i + 1 :]))
    if not candidates:
        raise ValueError("Teacher schedule: header not found")
    teachers = {}
    lessons = []
    unassigned = 0
    for header, rows in candidates:
        names = {}
        partial_counts = Counter(
            profile_key(value, "")
            for value in header[2:]
            if value and not is_complete_name(value)
        )
        for i, value in enumerate(header[2:], 2):
            if value:
                if not is_complete_name(value):
                    if (
                        not _PARTIAL_NAME.fullmatch(value)
                        or len(re.findall(r"[А-ЯЁ]", value.split(None, 1)[1], re.I)) > 2
                    ):
                        raise ValueError(
                            f"Teacher schedule: unexpected column {value!r}"
                        )
                    # Identical incomplete names in one grid are ambiguous.
                    if partial_counts[profile_key(value, "")] > 1:
                        continue
                names[i] = value
                teachers.setdefault(profile_key(value, ""), value)
        seen_days = set()
        seen_slots = set()
        for row in rows:
            if not any(row):  # empty layout/footer
                continue
            if len(row) != len(header):
                raise ValueError("Teacher schedule: column count changed")
            date_match = _DATE.search(row[0])
            ts, te = parse_time(row[1])
            if not date_match or ts is None or te is None or ts >= te:
                raise ValueError(f"Teacher schedule: invalid day/interval {row[:2]!r}")
            value = date_match.group()
            day = datetime.strptime(
                value, "%d.%m.%Y" if len(value) == 10 else "%d.%m.%y"
            ).date()
            if not start <= day <= end:
                raise ValueError(f"Teacher schedule: day outside period {day}")
            if (day, ts, te) in seen_slots:
                raise ValueError("Teacher schedule: duplicate slot")
            seen_slots.add((day, ts, te))
            seen_days.add(day)
            for i, raw in enumerate(row[2:], 2):
                if raw:
                    if i not in names:
                        unassigned += 1
                        continue
                    lessons.append(_lesson(names[i], day, ts, te, raw))
        expected = {
            start + timedelta(days=i)
            for i in range((end - start).days + 1)
            if (start + timedelta(days=i)).weekday() != 6
        }
        if not expected.issubset(seen_days):
            raise ValueError("Teacher schedule: missing calendar days")
        # A missing row on an otherwise present day is not an empty slot.
        slot_counts = {d: sum(s[0] == d for s in seen_slots) for d in seen_days}
        if not slot_counts or min(slot_counts.values()) != max(slot_counts.values()):
            raise ValueError("Teacher schedule: incomplete day grid")
    return ParsedTeacherPeriod(tuple(teachers.values()), tuple(lessons), unassigned)
