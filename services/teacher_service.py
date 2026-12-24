"""Teacher lookups and schedule presentation data."""

from datetime import datetime, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from sqlalchemy import select

from database.connection import get_session
from database.models import TeacherProfile
from repositories import teacher_repository as repo
from services.teacher_parser import is_complete_name, name_key


def today():
    return datetime.now(ZoneInfo("Europe/Moscow")).date()


def search_teachers(term, limit=15):
    query = name_key(term)
    if len(query) < 3:
        return [], 0
    with get_session() as session:
        profiles = repo.profiles(session)
    ranked = []
    for profile in profiles:
        full = name_key(profile.name)
        surname = name_key(profile.name.split()[0])
        if query == full or query == surname:
            score = 2.0
        elif full.startswith(query):
            score = 1.5
        elif query in full:
            score = 1.2
        else:
            score = max(
                SequenceMatcher(None, query, surname).ratio(),
                SequenceMatcher(None, query, full).ratio(),
            )
            if score < 0.72:
                continue
        ranked.append((score, profile))
    ranked.sort(key=lambda pair: (-pair[0], pair[1].name.casefold()))
    # Exact name/surname trumps fuzzy candidates, but preserve homonyms.
    if ranked and ranked[0][0] == 2.0:
        ranked = [pair for pair in ranked if pair[0] == 2.0]
    return [p for _, p in ranked[:limit]], len(ranked)


def day_schedule(teacher_id, day):
    with get_session() as session:
        profile = repo.get_profile(session, teacher_id)
        lessons = repo.get_lessons(session, teacher_id, day, day)
        coverage = repo.coverage(session, day, day)[day]
    return profile, lessons, coverage


def earliest_day():
    day = today()
    return day - timedelta(days=day.weekday())


def latest_day():
    return today() + timedelta(days=13)


def windows_for_day(lessons):
    """Only gaps between actual lessons; ignore overlapping/adjacent classes."""
    times = sorted({(x.start_time, x.end_time) for x in lessons})
    if not times:
        return []
    _, end = times[0]
    result = []
    for start, next_end in times[1:]:
        if start > end:
            result.append((end, start))
        end = max(end, next_end)
    return result


def next_windows(teacher_id, minimum=30, limit=10):
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    start = now.date()
    end = start + timedelta(days=13)
    with get_session() as session:
        profile = repo.get_profile(session, teacher_id)
        if profile and not is_complete_name(profile.name):
            return profile, [], True
        lessons = repo.get_lessons(session, teacher_id, start, end)
        coverage = repo.coverage(session, start, end)
    result = []
    incomplete = False
    for n in range(14):
        day = start + timedelta(days=n)
        if day != start and day.weekday() >= 5:
            continue
        good, total = coverage[day]
        if not total or good != total:
            incomplete = True
            continue
        for a, b in windows_for_day([x for x in lessons if x.day == day]):
            if day == start:
                a = max(a, now.time().replace(second=0, microsecond=0))
            minutes = (
                datetime.combine(day, b) - datetime.combine(day, a)
            ).total_seconds() / 60
            if minutes >= minimum:
                result.append((day, a, b))
    return profile, result[:limit], incomplete


def teacher_links(days, username):
    names = {lesson.teacher for day in days for lesson in day.lessons if lesson.teacher}
    if not names or not username:
        return {}
    with get_session() as session:
        keys = {name_key(name) for name in names}
        profiles = dict(
            session.execute(
                select(TeacherProfile.name_key, TeacherProfile.id).where(
                    TeacherProfile.name_key.in_(keys)
                )
            ).all()
        )
    return {
        name: f"https://t.me/{username}?start=teacher_{profiles[name_key(name)]}"
        for name in names
        if name_key(name) in profiles
    }
