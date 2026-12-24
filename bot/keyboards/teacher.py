"""Teacher section keyboard and callback layouts."""

from datetime import timedelta

from telegram import InlineKeyboardButton as Button
from telegram import (
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
)

from services.teacher_contacts import LABELS
from services.teacher_parser import is_complete_name

MENU_LABEL = "👨‍🏫 Преподаватели"
SEARCH_LABEL = "🔎 Найти преподавателя"
WINDOW_LABEL = "🕒 Найти окно"
MY_LABEL = "📚 Мои преподаватели"
BACK_LABEL = "← В главное меню"


def menu_keyboard():
    return ReplyKeyboardMarkup(
        [[SEARCH_LABEL], [WINDOW_LABEL, MY_LABEL], [BACK_LABEL]], resize_keyboard=True
    )


def _choice_label(profile):
    if is_complete_name(profile.name):
        return profile.name
    if profile.name_key.startswith("partial:"):
        department = profile.name_key.split(":")[1]
        return f"{profile.name} (неполное ФИО, каф. {department})"
    return f"{profile.name} (неполное ФИО)"


def choices(profiles):
    return InlineKeyboardMarkup(
        [[Button(_choice_label(p), callback_data=f"tch:pick:{p.id}")] for p in profiles]
    )


def day_keyboard(teacher_id, day, first, last, page, pages, *, contacts=True):
    def nav(target, p=0):
        return f"tch:day:{teacher_id}:{target.isoformat()}:{p}"

    rows = []
    arrows = []
    if day > first:
        arrows.append(Button("← День", callback_data=nav(day - timedelta(days=1))))
    arrows.append(Button("Сегодня", callback_data=f"tch:pick:{teacher_id}"))
    if day < last:
        arrows.append(Button("День →", callback_data=nav(day + timedelta(days=1))))
    rows.append(arrows)
    if pages > 1:
        pagination = []
        if page:
            pagination.append(Button("←", callback_data=nav(day, page - 1)))
        pagination.append(Button(f"{page + 1}/{pages}", callback_data="tch:noop"))
        if page + 1 < pages:
            pagination.append(Button("→", callback_data=nav(day, page + 1)))
        rows.append(pagination)
    if contacts:
        rows.append([Button("Контакты", callback_data=f"tch:contacts:{teacher_id}:0")])
    return InlineKeyboardMarkup(rows)


def contact_keyboard(teacher_id, contacts, admin, page, pages):
    rows = []
    if admin:
        rows.extend(
            [
                Button(
                    f"Удалить {LABELS[c.kind]} #{c.id}",
                    callback_data=f"tch:remove:{c.id}",
                )
            ]
            for c in contacts
        )
    nav = []
    if page:
        nav.append(Button("←", callback_data=f"tch:contacts:{teacher_id}:{page - 1}"))
    if page + 1 < pages:
        nav.append(Button("→", callback_data=f"tch:contacts:{teacher_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend(
        [
            [Button("Предложить контакт", callback_data=f"tch:propose:{teacher_id}")],
            [Button("← К расписанию", callback_data=f"tch:pick:{teacher_id}")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def contact_types(teacher_id):
    return InlineKeyboardMarkup(
        [
            [Button(label, callback_data=f"tch:type:{teacher_id}:{kind}")]
            for kind, label in LABELS.items()
        ]
        + [[Button("Отмена", callback_data=f"tch:contacts:{teacher_id}:0")]]
    )
