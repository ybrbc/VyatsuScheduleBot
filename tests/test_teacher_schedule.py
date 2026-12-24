"""Regression tests for the independent teacher source."""

import asyncio
import gzip
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database.models import Base, TeacherProfile
from models.domain import DaySchedule, LessonData
from models.teacher import PublishedTeacherPeriod
from repositories import teacher_repository as repo
from services import teacher_updater
from services.teacher_catalog import parse_catalog
from services.teacher_contacts import normalize_contact
from services.teacher_parser import is_complete_name, parse_period, profile_key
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
    anonymous = parse_period(fixture_html("", "12-101 Алгебра"), DAY, DAY)
    assert anonymous.unassigned_lessons == 1
    assert not anonymous.lessons
    with pytest.raises(ValueError):
        parse_period(fixture_html("Неизвестный заголовок"), DAY, DAY)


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


@pytest.mark.parametrize(
    "name",
    [
        "Донога Л..",
        "Саллум И..",
        "Базарбаева В..",
        "Федяева ..",
        "Дудина Л..",
        "Лундовских И..",
        "Старкова Е..",
        'Черных М.".',
        "Шалагинова .Н.",
    ],
)
def test_partial_initials(name):
    parsed = parse_period(fixture_html(name), DAY, DAY)
    assert parsed.teachers == (name,)
    assert parsed.lessons[0].teacher_name == name
    assert not is_complete_name(name)
    assert profile_key(name, "123") != profile_key(name, "456")


def test_anonymous_column_does_not_hide_named_lessons():
    html = fixture_html().replace(
        "ФИб-3301-01-00</td><td></td>",
        "ФИб-3301-01-00</td><td>12-222 Практика</td>",
    )
    parsed = parse_period(html, DAY, DAY)
    assert len(parsed.lessons) == 1
    assert parsed.unassigned_lessons == 1


def test_duplicate_partial_columns_are_not_assigned():
    html = fixture_html("Донога Л..").replace(
        "Донога Л..</td><td></td>", "Донога Л..</td><td>Донога Л..</td>"
    )
    parsed = parse_period(html, DAY, DAY)
    assert not parsed.teachers and not parsed.lessons
    assert parsed.unassigned_lessons == 1


def test_partial_profiles_remain_separate(database):
    catalog = [
        PublishedTeacherPeriod(str(i), "Кафедра", DAY, DAY, URL) for i in (1, 2, 3)
    ]
    repo.sync_catalog(database, catalog)
    for row in repo.selected_periods(database, "smart", DAY):
        html = fixture_html(
            "Донога Л.." if row.department_id != "3" else "Донога Л.В."
        ).encode()
        repo.save_period(
            database,
            row.id,
            parse_period(html, DAY, DAY),
            html,
            "a" * 64,
            datetime.now(),
        )
    database.commit()
    profiles = repo.profiles(database)
    assert len(profiles) == 3
    for p in profiles:
        assert len(repo.get_lessons(database, p.id, DAY, DAY)) == 1
        if not is_complete_name(p.name):
            with pytest.raises(ValueError):
                repo.propose_contact(
                    database, p.id, "tg", "https://t.me/example_user", 1, "test"
                )

    @contextmanager
    def get_session():
        yield database

    with patch("services.teacher_service.get_session", get_session):
        results, total = search_teachers("Донога")
        assert total == 3
        assert {p.id for p in results} == {p.id for p in profiles}


def test_smart_horizon(database):
    offsets = [-28, -14, 0, 14, 27, 28, 42]
    repo.sync_catalog(
        database,
        [
            PublishedTeacherPeriod(
                "123", "Кафедра", DAY + timedelta(days=n), DAY + timedelta(days=n), URL
            )
            for n in offsets
        ],
    )
    old = next(
        p
        for p in repo.selected_periods(database, "all", DAY)
        if p.start_date == DAY - timedelta(days=28)
    )
    old.imported_at = datetime.now()
    database.flush()
    assert [p.start_date for p in repo.selected_periods(database, "smart", DAY)] == [
        DAY + timedelta(days=n) for n in [0, 14, 27, -14]
    ]
    assert len(repo.selected_periods(database, "all", DAY)) == len(offsets)


@pytest.mark.parametrize(
    ("results", "checked", "network_errors", "stopped"),
    [
        (["errors"] * 6 + ["saved"], 7, 0, False),
        (["network_error"] * 5 + ["saved"], 5, 5, True),
        (
            ["network_error"] * 4 + ["errors"] + ["network_error"] * 4 + ["saved"],
            10,
            8,
            False,
        ),
    ],
)
def test_refresh_stop_only_on_consecutive_network_errors(
    monkeypatch, results, checked, network_errors, stopped
):
    monkeypatch.setattr(
        teacher_updater, "_prepare", lambda *args: list(range(len(results)))
    )
    monkeypatch.setattr(
        teacher_updater, "_refresh_one", lambda http, row, force: results[row]
    )
    monkeypatch.setattr(teacher_updater, "_REQUEST_PAUSE", 0)
    report = asyncio.run(teacher_updater.refresh())
    assert report.saved + report.unchanged + report.errors == checked
    assert report.network_errors == network_errors
    assert report.stopped is stopped


@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, "errors"), (429, "network_error"), (503, "network_error")],
)
def test_http_error_classification(monkeypatch, status, expected):
    response = requests.Response()
    response.status_code = status

    def download(*_):
        response.raise_for_status()

    monkeypatch.setattr(teacher_updater, "_download", download)
    monkeypatch.setattr(
        teacher_updater,
        "_source_error",
        lambda row, exc, network=False: "network_error" if network else "errors",
    )
    assert (
        teacher_updater._refresh_one(None, SimpleNamespace(url=URL), False) == expected
    )
