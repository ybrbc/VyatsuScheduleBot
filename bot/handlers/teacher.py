"""Teacher browsing, fuzzy name lookup and private contact suggestions."""

import asyncio
import logging
from datetime import date
from math import ceil
from textwrap import wrap
from time import monotonic

from sqlalchemy.exc import IntegrityError
from telegram import InlineKeyboardButton as Button
from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

from bot.keyboards import teacher as kb
from bot.keyboards.main import main_kb
from config import SECRETS
from database.connection import get_session
from repositories import teacher_repository as repo
from services import teacher_service as svc
from services import teacher_updater
from services.teacher_contacts import LABELS, normalize_contact
from services.teacher_parser import is_complete_name
from utils.formatter import fmt_date_header
from utils.user_utils import is_admin

logger = logging.getLogger(__name__)
_STATE = "teacher_menu"
_PAGE_SIZE = 8


def _db(fn, *args):
    with get_session() as session:
        return fn(session, *args)


def _state(update, ctx):
    state = ctx.user_data.get(_STATE)
    if state and state["chat_id"] == update.effective_chat.id:
        return state
    return None


def _enter(update, ctx):
    state = _state(update, ctx)
    if state is None:
        state = {"chat_id": update.effective_chat.id}
        ctx.user_data[_STATE] = state
    ctx.user_data.pop("waiting_for", None)
    return state


def leave(ctx):
    ctx.user_data.pop(_STATE, None)


async def open_menu(update, ctx):
    state = _enter(update, ctx)
    state.pop("contact", None)
    await update.effective_message.reply_text(
        "Введите фамилию или ФИО преподавателя.", reply_markup=kb.menu_keyboard()
    )


async def back_to_main(update, ctx):
    leave(ctx)
    await update.effective_message.reply_text(
        "Главное меню",
        reply_markup=main_kb(
            admin=is_admin(update.effective_user.id)
            and update.effective_chat.type == "private"
        ),
    )


async def cmd_teacher(update, ctx):
    await open_menu(update, ctx)
    if ctx.args:
        await _search(update, ctx, " ".join(ctx.args))


def _group_labels(groups):
    by_group = {}
    for value in groups:
        base, _, subgroup = value.partition(",")
        by_group.setdefault(base, [])
        if subgroup:
            by_group[base].append(subgroup.strip().split()[0])
    return "; ".join(
        base + (" (" + ", ".join(dict.fromkeys(subgroups)) + ")" if subgroups else "")
        for base, subgroups in by_group.items()
    )


_TYPES = {
    "Лабораторная работа": "Лаб.",
    "Практическое занятие": "Практ.",
    "Контрольная работа": "Контр.",
    "Консультация": "Конс.",
}


def _pages(profile, day, lessons, coverage):
    good, total = coverage
    header = f"{profile.name}\n{fmt_date_header(day)}"
    complete = is_complete_name(profile.name)
    if not complete:
        header += "\n⚠️ Неполные инициалы в источнике; личность не подтверждена."
    if not total or good != total:
        header += f"\n⚠️ Данные неполные ({good}/{total} источников)."
    if not lessons:
        return [
            header
            + (
                ("\n\nЗанятий нет." if complete else "\n\nЗаписей для этого имени нет.")
                if total and good == total
                else "\n\nРасписание пока недоступно."
            )
        ]
    lines = []
    for lesson in lessons:
        groups = _group_labels(lesson.groups)
        interval = f"{lesson.start_time:%H:%M}–{lesson.end_time:%H:%M}"
        line = f"{interval} · {lesson.room or 'Аудитория не определена'}"
        if groups:
            line += f"\n{groups}"
        lesson_type = _TYPES.get(lesson.lesson_type, lesson.lesson_type or "")
        line += "\n" + " · ".join(x for x in (lesson_type, lesson.title) if x)
        # Unrecognized cell content is retained, not silently discarded.
        if not lesson.room or not lesson.lesson_type or not groups:
            if lesson.raw != lesson.title:
                line += "\nИсточник: " + lesson.raw
        lines.append(line)
    pages = []
    current = header
    for block in lines:
        for part in wrap(
            block, width=2600, replace_whitespace=False, drop_whitespace=False
        ):
            if len(current) + len(part) > 3200:
                pages.append(current)
                current = header
            current += "\n\n" + part
    pages.append(current)
    return pages


async def _show_day(update, ctx, teacher_id, day, page=0, edit=False):
    was_in_menu = _state(update, ctx) is not None
    state = _enter(update, ctx)
    state.pop("contact", None)
    if edit and not was_in_menu:
        await update.effective_message.reply_text(
            "Преподаватели", reply_markup=kb.menu_keyboard()
        )
    profile, lessons, coverage = await asyncio.to_thread(
        svc.day_schedule, teacher_id, day
    )
    if profile is None:
        await update.effective_message.reply_text("Преподаватель не найден.")
        return
    state["teacher_id"] = teacher_id
    pages = _pages(profile, day, lessons, coverage)
    page = max(0, min(page, len(pages) - 1))
    markup = kb.day_keyboard(
        teacher_id,
        day,
        svc.earliest_day(),
        svc.latest_day(),
        page,
        len(pages),
        contacts=is_complete_name(profile.name),
    )
    if edit:
        # Avoid Telegram's MESSAGE_NOT_MODIFIED on repeated Today presses.
        if (
            update.callback_query.message.text != pages[page]
            or update.callback_query.message.reply_markup != markup
        ):
            await update.callback_query.edit_message_text(
                pages[page], reply_markup=markup
            )
    else:
        await update.effective_message.reply_text(pages[page], reply_markup=markup)


async def open_link(update, ctx, teacher_id):
    _enter(update, ctx)
    await update.effective_message.reply_text(
        "Преподаватели", reply_markup=kb.menu_keyboard()
    )
    await _show_day(update, ctx, teacher_id, svc.today())


async def _search(update, ctx, term):
    if len(term.strip()) < 3 or len(term) > 150:
        await update.effective_message.reply_text("Введите не менее трёх букв фамилии.")
        return
    results, total = await asyncio.to_thread(svc.search_teachers, term)
    if not results:
        await update.effective_message.reply_text(
            "Преподаватель не найден. Проверьте фамилию; если бот только запущен, дождитесь первичной загрузки."
        )
    elif total == 1:
        await _show_day(update, ctx, results[0].id, svc.today())
    else:
        text = f"Найдено: {total}. Выберите преподавателя:"
        if total > len(results):
            text += (
                "\nПоказаны ближайшие совпадения. Уточните фамилию, если нужного нет."
            )
        await update.effective_message.reply_text(
            text, reply_markup=kb.choices(results)
        )


async def handle_text(update, ctx):
    """Return False so the existing settings input handler can handle other text."""
    state = _state(update, ctx)
    if not state:
        return False
    if "contact" in state:
        await _submit_contact(update, ctx, state)
    else:
        await _search(update, ctx, update.effective_message.text.strip())
    return True


async def my_teachers(update, ctx):
    state = _enter(update, ctx)
    state.pop("contact", None)
    result = await asyncio.to_thread(
        _db, repo.my_teachers, update.effective_user.id, svc.today()
    )
    if result is None:
        await update.effective_message.reply_text(
            "Сначала выберите учебную группу через /start."
        )
        return
    found, missing = result
    if not found and not missing:
        await update.effective_message.reply_text(
            "В расписании вашей группы за этот семестр пока нет преподавателей."
        )
        return
    # Chunk the buttons to keep large group lists within Telegram's limits.
    for offset in range(0, len(found), 30):
        await update.effective_message.reply_text(
            "Ваши преподаватели в этом семестре:",
            reply_markup=kb.choices(found[offset : offset + 30]),
        )
    for offset in range(0, len(missing), 20):
        await update.effective_message.reply_text(
            "Ещё не сопоставлены с расписанием преподавателей:\n"
            + "\n".join(missing[offset : offset + 20])
        )


async def find_windows(update, ctx):
    state = _enter(update, ctx)
    state.pop("contact", None)
    teacher_id = state.get("teacher_id")
    if not teacher_id:
        await update.effective_message.reply_text(
            "Сначала найдите преподавателя по фамилии."
        )
        return
    profile, windows, incomplete = await asyncio.to_thread(svc.next_windows, teacher_id)
    if not profile:
        await update.effective_message.reply_text("Преподаватель не найден.")
        return
    if not is_complete_name(profile.name):
        await update.effective_message.reply_text(
            "Поиск окон недоступен: в источнике неполные инициалы."
        )
        return
    text = (
        f"{profile.name}\nБлижайшие окна от 30 минут между занятиями (будни, 14 дней):"
    )
    if windows:
        text += "\n\n" + "\n".join(
            f"{day:%d.%m} · {start:%H:%M}–{end:%H:%M}" for day, start, end in windows
        )
    else:
        text += "\n\nПодходящих окон не найдено."
    if incomplete:
        text += "\n⚠️ Дни с неполным расписанием не учитываются."
    text += "\n\nОкно в расписании не гарантирует, что преподаватель свободен."
    await update.effective_message.reply_text(text)


async def _show_contacts(update, ctx, teacher_id, page=0):
    state = _enter(update, ctx)
    state.pop("contact", None)
    state["teacher_id"] = teacher_id
    profile = await asyncio.to_thread(_db, repo.get_profile, teacher_id)
    if not profile:
        await update.effective_message.reply_text("Преподаватель не найден.")
        return
    if not is_complete_name(profile.name):
        await update.effective_message.reply_text(
            "Контакты недоступны: в источнике неполные инициалы."
        )
        return
    rows = await asyncio.to_thread(_db, repo.approved_contacts, teacher_id)
    pages = max(1, ceil(len(rows) / _PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    contacts = rows[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]
    text = (
        f"{profile.name}\nКонтакты — для справки. Достоверность не гарантируется.\n\n"
    )
    text += (
        "\n".join(f"{LABELS[c.kind]}: {c.value}" for c in contacts)
        or "Контактов пока нет."
    )
    markup = kb.contact_keyboard(
        teacher_id, contacts, is_admin(update.effective_user.id), page, pages
    )
    if (
        update.callback_query.message.text != text
        or update.callback_query.message.reply_markup != markup
    ):
        await update.callback_query.edit_message_text(
            text, reply_markup=markup, disable_web_page_preview=True
        )


def _moderation_keyboard(contact_id):
    return InlineKeyboardMarkup(
        [
            [
                Button("Одобрить", callback_data=f"tch:approve:{contact_id}"),
                Button("Отклонить", callback_data=f"tch:reject:{contact_id}"),
            ]
        ]
    )


def _proposal_text(contact, teacher_name):
    return (
        f"Заявка на контакт #{contact.id}\nПреподаватель: {teacher_name}\n"
        f"{LABELS[contact.kind]}: {contact.value}\n"
        f"Предложил: {contact.proposer_name} (ID {contact.proposed_by})\n"
        "Пользователь подтвердил, что контакт публичен или разрешён к публикации."
    )


async def _submit_contact(update, ctx, state):
    teacher_id, kind = state["contact"]
    try:
        value = normalize_contact(kind, update.effective_message.text)
    except ValueError as exc:
        await update.effective_message.reply_text(
            str(exc) + ". Попробуйте ещё раз или нажмите «Найти преподавателя»."
        )
        return
    user = update.effective_user
    try:
        contact = await asyncio.to_thread(
            _db, repo.propose_contact, teacher_id, kind, value, user.id, user.full_name
        )
    except ValueError as exc:
        state.pop("contact", None)
        await update.effective_message.reply_text(str(exc))
        return
    except IntegrityError:
        contact = None
    state.pop("contact", None)
    if contact is None:
        await update.effective_message.reply_text(
            "Такой контакт уже предлагался или преподаватель не найден."
        )
        return
    profile = await asyncio.to_thread(_db, repo.get_profile, teacher_id)
    admin_ids = SECRETS.get("ADMIN_IDS", [])
    targets = [SECRETS["ADMIN_CHAT_ID"]] if SECRETS.get("ADMIN_CHAT_ID") else admin_ids
    for target in targets:
        try:
            await ctx.bot.send_message(
                int(target),
                _proposal_text(contact, profile.name),
                reply_markup=_moderation_keyboard(contact.id),
                disable_web_page_preview=True,
            )
        except (TelegramError, ValueError):
            logger.exception("Could not send teacher contact proposal %s", contact.id)
    await update.effective_message.reply_text(
        "Контакт отправлен на модерацию. Он появится только после одобрения."
    )


async def cmd_pending_contacts(update, ctx):
    if (
        not is_admin(update.effective_user.id)
        or update.effective_chat.type != "private"
    ):
        await update.effective_message.reply_text("Нет доступа.")
        return
    rows = await asyncio.to_thread(_db, repo.pending_contacts)
    if not rows:
        await update.effective_message.reply_text("Нет заявок на модерацию.")
    else:
        for contact, name in rows[:20]:
            await update.effective_message.reply_text(
                _proposal_text(contact, name),
                reply_markup=_moderation_keyboard(contact.id),
                disable_web_page_preview=True,
            )
        if len(rows) > 20:
            await update.effective_message.reply_text(
                f"Осталось ещё {len(rows) - 20}. Повторите команду после обработки."
            )


async def callback(update, ctx):
    query = update.callback_query
    parts = query.data.split(":")
    action = parts[1]
    if action == "noop":
        await query.answer()
        return
    if action in ("approve", "reject", "remove"):
        if not is_admin(update.effective_user.id):
            await query.answer("Нет доступа.", show_alert=True)
            return
        if len(parts) != 3 or not parts[2].isdigit():
            await query.answer("Неверная заявка.", show_alert=True)
            return
        expected, status = {
            "approve": ("pending", "approved"),
            "reject": ("pending", "rejected"),
            "remove": ("approved", "removed"),
        }[action]
        row = await asyncio.to_thread(
            _db,
            repo.moderate_contact,
            int(parts[2]),
            expected,
            status,
            update.effective_user.id,
        )
        await query.answer(
            "Готово." if row else "Заявка уже обработана.", show_alert=not bool(row)
        )
        if row:
            if action == "remove":
                await _show_contacts(update, ctx, row.teacher_id)
            else:
                await query.edit_message_text(
                    query.message.text
                    + "\n\n"
                    + ("✅ Одобрено" if status == "approved" else "❌ Отклонено"),
                    disable_web_page_preview=True,
                )
        return
    try:
        teacher_id = int(parts[2])
        if teacher_id <= 0:
            raise ValueError
        if action == "day":
            day = date.fromisoformat(parts[3])
            page = int(parts[4])
            if not svc.earliest_day() <= day <= svc.latest_day():
                await query.answer("Период уже неактуален.", show_alert=True)
                return
        elif action == "contacts":
            page = int(parts[3])
        elif action == "type" and parts[3] not in LABELS:
            raise ValueError
        elif action not in ("pick", "propose", "type"):
            raise ValueError
    except (ValueError, IndexError):
        await query.answer("Неверное действие.", show_alert=True)
        return
    await query.answer()
    if action == "pick":
        await _show_day(update, ctx, teacher_id, svc.today(), edit=True)
    elif action == "day":
        await _show_day(update, ctx, teacher_id, day, page, edit=True)
    elif action == "contacts":
        await _show_contacts(update, ctx, teacher_id, page)
    elif action in ("propose", "type"):
        if update.effective_chat.type != "private":
            await query.message.reply_text(
                "Предложить контакт можно только в личном чате с ботом."
            )
            return
        state = _enter(update, ctx)
        state.pop("contact", None)
        if action == "propose":
            await query.edit_message_text(
                "Предлагайте только общедоступный контакт преподавателя или контакт, "
                "на публикацию которого получено согласие. Выберите тип:",
                reply_markup=kb.contact_types(teacher_id),
            )
        else:
            kind = parts[3]
            state["contact"] = (teacher_id, kind)
            await query.message.reply_text(
                f"Введите {LABELS[kind]}. Отправляя контакт, вы подтверждаете "
                "разрешение на его публикацию. Для отмены нажмите «Найти преподавателя»."
            )


async def run_update_message(msg, mode="smart"):
    last = -float("inf")

    async def progress(report):
        nonlocal last
        now = monotonic()
        if now - last >= 5:
            last = now
            try:
                await msg.edit_text(report.summary())
            except TelegramError:
                logger.debug("Cannot edit teacher import progress")

    try:
        report = await teacher_updater.refresh(mode, progress=progress)
        text = (
            report.summary() if report else "Обновление преподавателей уже выполняется."
        )
    except Exception:
        logger.exception("Teacher import failed")
        text = "Ошибка обновления преподавателей. Подробности в bot.log."
    try:
        if msg.text != text:
            await msg.edit_text(text)
    except TelegramError:
        await msg.reply_text(text)


async def cmd_update_teachers(update, ctx):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Нет доступа.")
        return
    mode = ctx.args[0] if ctx.args else "smart"
    if mode not in ("smart", "all", "current", "latest", "catalog"):
        await update.effective_message.reply_text(
            "/update_teachers [smart|all|current|latest|catalog]"
        )
        return
    msg = await update.effective_message.reply_text("Обновление преподавателей…")
    ctx.application.create_task(run_update_message(msg, mode), update=update)
