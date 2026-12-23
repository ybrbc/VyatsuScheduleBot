"""Regression tests for the independent teacher source."""

from contextlib import contextmanager
from datetime import date, datetime, time
from types import SimpleNamespace
from unittest.mock import patch
import gzip

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database.models import Base, TeacherProfile
from models.domain import DaySchedule, LessonData
from models.teacher import PublishedTeacherPeriod
from repositories import teacher_repository as repo
from services.teacher_catalog import parse_catalog
from services.teacher_contacts import normalize_contact
from services.teacher_parser import parse_period
from services.teacher_service import search_teachers, windows_for_day
from utils.formatter import fmt_day

DAY = date(2026, 12, 21)
URL = "https://old.vyatsu.ru/reports/schedule/prepod/123_1_21122026_03012027.html"


def fixture_html(name="Бабенко М.В.", lesson="12-101 Алгебра Лекция ФИб-3301-01-00"):
    return f"""<table>
    <tr><td>День</td><td>Интервал</td><td>{name}</td><td></td></tr>
    <tr><td rowspan="2">понедельник 21.12.26</td><td>08:20-09:50</td>
    <td>{lesson}</td><td></td></tr>
    <tr><td>10:00-11:30</td><td></td><td></td></tr>
    </table>"""


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def test_catalog_discovers_id_and_ignores_xls():
    html = """<div class="kafPeriod">Кафедра</div><div class="listPeriod">
    <a href="/reports/schedule/prepod/123_1_21122026_03012027.html">период</a>
    <a href="/reports/schedule/prepod/123_1_21122026_03012027.xls"></a></div>"""
    (item,) = parse_catalog(html)
    assert item.department_id == "123"
    assert item.start == DAY
    assert item.end == date(2027, 1, 3)


def test_lesson_fields_and_rowspan():
    parsed = parse_period(fixture_html(), DAY, DAY)
    (lesson,) = parsed.lessons
    assert parsed.teachers == ("Бабенко М.В.",)
    assert (lesson.room, lesson.title, lesson.lesson_type) == (
        "12-101",
        "Алгебра",
        "Лекция",
    )
    assert lesson.groups == ("ФИб-3301-01-00",)
    assert lesson.start == time(8, 20)


def test_empty_is_not_failure():
    assert not parse_period(fixture_html("", ""), DAY, DAY).lessons
    with pytest.raises(ValueError):
        parse_period("<html>503</html>", DAY, DAY)
    with pytest.raises(ValueError):
        parse_period(fixture_html().replace('rowspan="2"', 'rowspan="3"'), DAY, DAY)
    with pytest.raises(ValueError):
        parse_period(fixture_html(), DAY, date(2026, 12, 22))
    with pytest.raises(ValueError):
        parse_period(fixture_html("", "12-101 Алгебра"), DAY, DAY)


def test_snapshot_replace_and_error(database):
    repo.sync_catalog(
        database, [PublishedTeacherPeriod("123", "Кафедра", DAY, DAY, URL)]
    )
    (source,) = repo.selected_periods(database, "smart", DAY)
    content = fixture_html().encode()
    parsed = parse_period(content, DAY, DAY)
    repo.save_period(database, source.id, parsed, content, "a" * 64, datetime.now())
    database.commit()
    (profile,) = repo.profiles(database)
    (lesson,) = repo.get_lessons(database, profile.id, DAY, DAY)
    assert lesson.title == "Алгебра"
    assert gzip.decompress(source.raw_html) == content
    repo.set_checked(database, source.id, datetime.now(), "HTTP 503")
    database.commit()
    assert len(repo.get_lessons(database, profile.id, DAY, DAY)) == 1
    assert repo.coverage(database, DAY, DAY)[DAY] == (0, 1)
    empty = fixture_html("", "").encode()
    repo.save_period(
        database,
        source.id,
        parse_period(empty, DAY, DAY),
        empty,
        "b" * 64,
        datetime.now(),
    )
    database.commit()
    assert not repo.get_lessons(database, profile.id, DAY, DAY)
    assert repo.coverage(database, DAY, DAY)[DAY] == (1, 1)
    assert repo.get_profile(database, profile.id) is not None


def test_search_and_group_name_links(database):
    database.add_all(
        [
            TeacherProfile(name="Бабенко М.В.", name_key="бабенкомв"),
            TeacherProfile(name="Бублик А.А.", name_key="бубликаа"),
        ]
    )
    database.commit()

    @contextmanager
    def get_session():
        yield database

    with patch("services.teacher_service.get_session", get_session):
        for text in ["бабенко", "бабенка", "бабенк", "Бабенко М.В."]:
            results, _ = search_teachers(text)
            assert results[0].name == "Бабенко М.В."
    lesson = LessonData(raw="", teacher="Бабенко М.В.")
    day = DaySchedule(DAY, [lesson])
    assert "<a href=" not in fmt_day(day)
    assert '<a href="https://t.me/testbot?start=teacher_1">' in fmt_day(
        day, teacher_urls={"Бабенко М.В.": "https://t.me/testbot?start=teacher_1"}
    )


def test_windows_merge_overlaps():
    lessons = [
        SimpleNamespace(start_time=a, end_time=b)
        for a, b in [
            (time(8, 20), time(9, 50)),
            (time(9, 30), time(10, 0)),
            (time(11, 45), time(13, 15)),
            (time(13, 15), time(14, 0)),
        ]
    ]
    assert windows_for_day(lessons) == [(time(10, 0), time(11, 45))]


def test_contact_moderation(database):
    profile = TeacherProfile(name="Бабенко М.В.", name_key="бабенкомв")
    database.add(profile)
    database.flush()
    value = normalize_contact("tg", "@Example_user")
    assert value == "https://t.me/example_user"
    row = repo.propose_contact(database, profile.id, "tg", value, 100, "Пользователь")
    database.commit()
    assert not repo.approved_contacts(database, profile.id)
    assert (
        repo.propose_contact(database, profile.id, "tg", value, 100, "Пользователь")
        is None
    )
    assert repo.moderate_contact(database, row.id, "pending", "approved", 200)
    database.commit()
    assert len(repo.approved_contacts(database, profile.id)) == 1
    assert repo.moderate_contact(database, row.id, "pending", "rejected", 201) is None
    assert repo.moderate_contact(database, row.id, "approved", "removed", 200)
    database.commit()
    assert not repo.approved_contacts(database, profile.id)
    for value in [
        "https://evil.example/x",
        "https://t.me/+invite",
        "https://t.me/name?foo=bar",
    ]:
        with pytest.raises(ValueError):
            normalize_contact("tg", value)
