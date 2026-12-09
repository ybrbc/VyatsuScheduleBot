"""Group repository."""
from __future__ import annotations
import logging
from datetime import datetime
from typing import Optional
from sqlalchemy import func
from database.models import Group, User
from sqlalchemy.orm import Session

from database.models import Group

logger = logging.getLogger(__name__)
# Daytime (6-21): check every 120 min. Night: every 60 min.
DAY_INTERVAL_SEC = 7200
NIGHT_INTERVAL_SEC = 3600


def _target_interval(now: Optional[datetime] = None) -> int:
    h = (now or datetime.now()).hour
    return DAY_INTERVAL_SEC if 6 <= h < 21 else NIGHT_INTERVAL_SEC


def get_all(session: Session) -> list[Group]:
    return session.query(Group).all()


def get_active(session: Session) -> list[Group]:
    return session.query(Group).filter(Group.is_active.is_(True)).all()

def get_by_external_id(session: Session, external_id: str) -> Optional[Group]:
    return session.query(Group).filter(Group.external_id == external_id).first()


def get_by_id(session: Session, group_id: int) -> Optional[Group]:
    return session.query(Group).filter(Group.id == group_id).first()

def get_next_due(session: Session) -> Optional[Group]:
    """Return the active group most overdue for a schedule check, or None."""
    now = datetime.now()
    interval = _target_interval(now)
    groups = get_update_groups(session)
    if not groups:
        return None

    best: Optional[Group] = None
    best_priority = (-1, 0.0)
    for g in groups:
        if g.last_check_at is None:
            overdue = float("inf")
        else:
            elapsed = (now - g.last_check_at).total_seconds()
            overdue = elapsed - interval

        priority = (1, overdue)
        if overdue >= 0 and priority > best_priority:
            best_priority = priority
            best = g

    return best

def update_last_check(session: Session, group_id: int) -> None:
    g = session.query(Group).filter(Group.id == group_id).first()
    if g:
        g.last_check_at = datetime.now()
        session.flush()


def upsert_from_config(session: Session, groups_config: list[dict]) -> list[Group]:
    result: list[Group] = []
    for cfg in groups_config:
        ext_id = str(cfg["id"])
        name = cfg.get("name", ext_id)
        active = bool(cfg.get("active", True))
        grp = get_by_external_id(session, ext_id)
        if grp is None:
            grp = Group(external_id=ext_id, name=name, is_active=active)
            session.add(grp)
            logger.info("Created group %s (%s)", ext_id, name)
        else:
            # A numeric seed from secrets.json must not erase the official name.
            if name != ext_id or not grp.name:
                grp.name = name
            grp.is_active = active
        result.append(grp)

    session.flush()
    return result



def upsert_from_catalog(
    session: Session, names: dict[str, str],
) -> tuple[list[Group], int, int]:
    """Insert discovered IDs and refresh names without touching users or flags."""
    existing = {g.external_id: g for g in get_all(session)}
    result = []
    added = renamed = 0
    for external_id, name in names.items():
        group = existing.get(external_id)
        if group is None:
            group = Group(external_id=external_id, name=name, is_active=True)
            session.add(group)
            added += 1
        elif group.name != name:
            group.name = name
            renamed += 1
        result.append(group)
    session.flush()
    subscribed = {row[0] for row in session.query(Group.id).filter(Group.users.any()).all()}
    result.sort(key=lambda g: (g.id not in subscribed, (g.name or g.external_id).casefold(), g.id))
    return result, added, renamed

def get_update_groups(
    session: Session,
    only_with_users: bool = True,
) -> list[Group]:
    query = session.query(Group).filter(
        Group.is_active.is_(True)
    )

    if only_with_users:
        query = query.filter(Group.users.any())

    return query.all()


def has_users(session: Session, group_id: int) -> bool:
    return session.query(User.id).filter(
        User.group_id == group_id
    ).first() is not None


def get_group_statistics(session: Session):
    return (
        session.query(
            Group.external_id,
            Group.name,
            Group.is_active,
            func.count(User.id).label("users_count"),
        )
        .outerjoin(User, User.group_id == Group.id)
        .group_by(
            Group.id,
            Group.external_id,
            Group.name,
            Group.is_active,
        )
        .order_by(func.count(User.id).desc(), Group.name)
        .all()
    )