"""Domain types for the independent teacher schedule source."""

from dataclasses import dataclass
from datetime import date, time


@dataclass(frozen=True)
class PublishedTeacherPeriod:
    department_id: str
    department_name: str
    start: date
    end: date
    url: str


@dataclass(frozen=True)
class TeacherLessonData:
    teacher_name: str
    day: date
    start: time
    end: time
    room: str | None
    title: str
    lesson_type: str | None
    groups: tuple[str, ...]
    raw: str


@dataclass(frozen=True)
class ParsedTeacherPeriod:
    teachers: tuple[str, ...]
    lessons: tuple[TeacherLessonData, ...]
    unassigned_lessons: int = 0
