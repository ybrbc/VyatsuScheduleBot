"""Persistence for official teacher schedules; no writes to group schedules."""

import gzip
from datetime import date, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, defer

from database.models import (
    Lesson,
    ScheduleDay,
    SchedulePeriod,
    Subject,
    Teacher,
    TeacherContact,
    TeacherLesson,
    TeacherProfile,
    TeacherSourcePeriod,
    User,
)
from services.teacher_parser import is_complete_name, name_key, profile_key
from utils.date_utils import get_semester


def sync_catalog(session: Session, published):
    existing = {
        (p.department_id, p.start_date, p.end_date): p
        for p in session.scalars(
            select(TeacherSourcePeriod).options(defer(TeacherSourcePeriod.raw_html))
        )
    }
    # Never erase imported history on disappearance from the published catalog.
    for p in existing.values():
        p.published = False
    for item in published:
        key = (item.department_id, item.start, item.end)
        row = existing.get(key)
        if row is None:
            row = TeacherSourcePeriod(
                department_id=item.department_id,
                start_date=item.start,
                end_date=item.end,
            )
            session.add(row)
        row.department_name = item.department_name
        row.url = item.url
        row.published = True
    session.flush()


def selected_periods(session, mode: str, today: date, automatic=False):
    rows = list(
        session.scalars(
            select(TeacherSourcePeriod)
            .options(defer(TeacherSourcePeriod.raw_html))
            .where(TeacherSourcePeriod.published)
        )
    )
    horizon = today + timedelta(days=27)
    if mode == "catalog":
        return []
    if mode == "current":
        rows = [p for p in rows if p.end_date >= today]
    elif mode == "latest":
        rows = [p for p in rows if p.end_date >= today and p.start_date <= horizon]
    elif mode == "smart":
        rows = [
            p
            for p in rows
            if p.start_date <= horizon
            and (p.imported_at is None or p.error or p.end_date >= today)
        ]
    elif mode != "all":
        raise ValueError(f"Unknown teacher update mode: {mode}")
    if automatic:
        due = datetime.now() - timedelta(hours=2)
        rows = [p for p in rows if p.checked_at is None or p.checked_at <= due]

    # Current day first, nearest future next, history then distant future.
    # Within each dated period try unchecked sources first, so repeated errors
    # cannot permanently starve other departments.
    def order(p):
        if p.start_date <= today <= p.end_date:
            priority = 0
        elif today < p.start_date <= horizon:
            priority = 1
        elif p.end_date < today:
            priority = 2
        else:
            priority = 3
        return (
            priority,
            abs((p.start_date - today).days),
            p.checked_at or datetime.min,
            p.department_id,
        )

    return sorted(rows, key=order)


def save_period(session, period_id, parsed, content, checksum, now):
    source = session.get(TeacherSourcePeriod, period_id)
    keys = {profile_key(name, source.department_id) for name in parsed.teachers}
    profiles = {
        p.name_key: p
        for p in session.scalars(
            select(TeacherProfile).where(TeacherProfile.name_key.in_(keys))
        )
    }
    for name in parsed.teachers:
        key = profile_key(name, source.department_id)
        if key not in profiles:
            profile = TeacherProfile(name=name, name_key=key)
            session.add(profile)
            profiles[key] = profile
    session.flush()
    session.execute(
        delete(TeacherLesson).where(TeacherLesson.source_period_id == period_id)
    )
    session.add_all(
        TeacherLesson(
            source_period_id=period_id,
            teacher_id=profiles[
                profile_key(item.teacher_name, source.department_id)
            ].id,
            day=item.day,
            start_time=item.start,
            end_time=item.end,
            room=item.room,
            title=item.title,
            lesson_type=item.lesson_type,
            groups=list(item.groups),
            raw=item.raw,
        )
        for item in parsed.lessons
    )
    source.raw_html = gzip.compress(content)
    source.checksum = checksum
    source.imported_at = source.checked_at = now
    source.error = None


def set_checked(session, period_id, now, error=None):
    source = session.get(TeacherSourcePeriod, period_id)
    source.checked_at = now
    source.error = error


def profiles(session):
    return list(session.scalars(select(TeacherProfile).order_by(TeacherProfile.name)))


def get_profile(session, teacher_id):
    return session.get(TeacherProfile, teacher_id)


def get_lessons(session, teacher_id, start, end):
    rows = session.scalars(
        select(TeacherLesson)
        .where(
            TeacherLesson.teacher_id == teacher_id,
            TeacherLesson.day.between(start, end),
        )
        .order_by(
            TeacherLesson.day,
            TeacherLesson.start_time,
            TeacherLesson.end_time,
            TeacherLesson.id,
        )
    )
    # Departments may publish identical lessons for a shared teacher.
    result = {}
    for row in rows:
        key = (
            row.day,
            row.start_time,
            row.end_time,
            row.room,
            row.title,
            row.lesson_type,
            tuple(sorted(row.groups)),
            row.raw if not (row.room and row.lesson_type and row.groups) else None,
        )
        result.setdefault(key, row)
    return list(result.values())


def coverage(session, start, end):
    rows = list(
        session.execute(
            select(
                TeacherSourcePeriod.start_date,
                TeacherSourcePeriod.end_date,
                TeacherSourcePeriod.published,
                TeacherSourcePeriod.imported_at,
                TeacherSourcePeriod.error,
            ).where(
                TeacherSourcePeriod.start_date <= end,
                TeacherSourcePeriod.end_date >= start,
            )
        )
    )
    result = {}
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        active = [p for p in rows if p.start_date <= day <= p.end_date]
        # An absent source or a failed refresh is not proof of availability.
        result[day] = (
            sum(
                p.published and p.imported_at is not None and not p.error
                for p in active
            ),
            len(active),
        )
    return result


def my_teachers(session, telegram_id, today):
    user = session.scalar(select(User).where(User.telegram_id == telegram_id))
    if not user or not user.group_id:
        return None
    # Semester follows the existing bot's fall/spring boundaries. Use dates as
    # well, so previously archived groups do not leak into this semester.
    semester = get_semester(today)
    year = today.year if today.month >= 8 else today.year - 1
    start, end = (
        (date(year, 8, 1), date(year + 1, 1, 31))
        if semester == 1
        else (date(year + 1, 2, 1), date(year + 1, 7, 31))
    )
    names = session.scalars(
        select(Teacher.full_name)
        .join(Subject, Subject.teacher_id == Teacher.id)
        .join(Lesson, Lesson.subject_id == Subject.id)
        .join(ScheduleDay, ScheduleDay.id == Lesson.day_id)
        .join(SchedulePeriod, SchedulePeriod.id == ScheduleDay.period_id)
        .where(
            SchedulePeriod.group_id == user.group_id,
            ScheduleDay.date.between(start, end),
        )
        .distinct()
    )
    by_key = {p.name_key: p for p in profiles(session)}
    names = list(names)
    found = {
        by_key[name_key(name)].id: by_key[name_key(name)]
        for name in names
        if name_key(name) in by_key
    }
    missing = sorted(
        {name for name in names if name_key(name) not in by_key}, key=str.casefold
    )
    return sorted(found.values(), key=lambda p: p.name.casefold()), missing


def approved_contacts(session, teacher_id):
    return list(
        session.scalars(
            select(TeacherContact)
            .where(
                TeacherContact.teacher_id == teacher_id,
                TeacherContact.status == "approved",
            )
            .order_by(TeacherContact.kind, TeacherContact.id)
        )
    )


def propose_contact(session, teacher_id, kind, value, user_id, user_name):
    profile = get_profile(session, teacher_id)
    if not profile:
        return None
    if not is_complete_name(profile.name):
        raise ValueError("Контакты недоступны: в источнике неполные инициалы.")
    row = session.scalar(
        select(TeacherContact).where(
            TeacherContact.teacher_id == teacher_id,
            TeacherContact.kind == kind,
            TeacherContact.value == value,
        )
    )
    if row:
        return None
    # Limit abuse of the administrative notification channel.
    recent = session.scalar(
        select(func.count())
        .select_from(TeacherContact)
        .where(
            TeacherContact.proposed_by == user_id,
            TeacherContact.created_at >= datetime.now() - timedelta(days=1),
        )
    )
    if recent >= 5:
        raise ValueError("Можно отправить не более пяти заявок за 24 часа.")
    row = TeacherContact(
        teacher_id=teacher_id,
        kind=kind,
        value=value,
        status="pending",
        proposed_by=user_id,
        proposer_name=user_name,
    )
    session.add(row)
    session.flush()
    return row


def moderate_contact(session, contact_id, expected, status, admin_id):
    row = session.scalar(
        select(TeacherContact).where(TeacherContact.id == contact_id).with_for_update()
    )
    if not row or row.status != expected:
        return None
    row.status = status
    row.moderated_by = admin_id
    row.moderated_at = datetime.now()
    return row


def pending_contacts(session):
    return list(
        session.execute(
            select(TeacherContact, TeacherProfile.name)
            .join(TeacherProfile, TeacherProfile.id == TeacherContact.teacher_id)
            .where(TeacherContact.status == "pending")
            .order_by(TeacherContact.id)
        )
    )
