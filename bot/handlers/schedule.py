"""Schedule handlers: /start, /today, /tomorrow, /week, /twoweeks and keyboard buttons."""
from __future__ import annotations
import asyncio
import logging
import re
from datetime import date, timedelta
from typing import Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from bot.keyboards.main import GROUPS_PAGE_SIZE, main_kb, start_hub_kb, group_selection_kb
from database.connection import get_session
from repositories import group_repository as gr
from repositories import user_repository as ur
from services import schedule_service as ss
from services import teacher_service
from bot.handlers import teacher as teacher_handler
from models.domain import DaySchedule
from utils.formatter import (
    fmt_days, fmt_day, fmt_date_header,
    fmt_no_lessons, has_visible_lessons, SubjectFilters,
)
from utils.user_utils import is_admin, send_long_message

logger = logging.getLogger(__name__)
# ---------------------------------------------------------------------------
# /start
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    teacher_handler.leave(ctx)
    args = ctx.args or []
    if args and re.fullmatch(r"teacher_[1-9]\d{0,9}", args[0]):
        await teacher_handler.open_link(update, ctx, int(args[0].split('_')[1]))
        return
    tg_id = update.effective_user.id
    name = update.effective_user.first_name or "друг"
    def _load():
        with get_session() as s:
            user, _ = ur.get_or_create(s, tg_id)
            grp = user.group
            return user.group_id, (grp.name if grp else None)

    group_id, group_name = await asyncio.to_thread(_load)

    # Always refresh the bottom keyboard
    await update.message.reply_text(
        "Клавиатура обновлена.", reply_markup=main_kb(admin=is_admin(tg_id) and update.effective_chat.type == "private")
    )
    if not group_id:
        def _groups():
            with get_session() as s:
                return gr.get_active(s)
        groups = await asyncio.to_thread(_groups)
        from telegram import InlineKeyboardMarkup
        raw_kb = group_selection_kb(groups, back_cb="start:hub")
        rows = [row for row in raw_kb.inline_keyboard
                if not any("Назад" in b.text for b in row)]
        await update.message.reply_text(
            f"👋 Привет, <b>{name}</b>!\n\nВыберите вашу учебную группу:\n"
            "Для поиска используйте /group с названием или ID.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return
    await update.message.reply_text(
        f"👋 Привет, <b>{name}</b>!\n\n📚 Группа: <b>{group_name or group_id}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=start_hub_kb(True, group_name),
    )
# ---------------------------------------------------------------------------
# Callback: view from inline hub
# ---------------------------------------------------------------------------

async def cb_view(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    action = query.data.split(":", 1)[1]
    tg_id = update.effective_user.id
    group_id, sg, dm, filters = await _get_user_context(tg_id)
    if not group_id:
        await query.answer("Сначала выберите группу в /start", show_alert=True)
        return
    today = date.today()
    if action == "today":
        days = await asyncio.to_thread(ss.get_today, group_id)
        header = f"📅 Сегодня, {fmt_date_header(today)}"
        from_date = today
    elif action == "tomorrow":
        days = await asyncio.to_thread(ss.get_tomorrow, group_id)
        tomorrow = today + timedelta(days=1)
        header = f"➡️ Завтра, {fmt_date_header(tomorrow)}"
        from_date = tomorrow
    elif action == "week":
        days = await asyncio.to_thread(ss.get_week, group_id)
        header = "🗓 Расписание на неделю"
        from_date = today + timedelta(days=6 - today.weekday())  # next Sunday
    else:
        days = await asyncio.to_thread(ss.get_two_weeks, group_id)
        header = "📖 Расписание на 2 недели"
        from_date = None  # no "next" for 2-week view
    await _send_schedule(
        ctx.bot, query.message.chat_id, days, header,
        sg, dm, filters, group_id, from_date,
        view_type=action,
    )
# ---------------------------------------------------------------------------
# Group catalog navigation
# ---------------------------------------------------------------------------

async def cb_group_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.data == "gp:noop":
        return
    _, page, back_cb = query.data.split(":", 2)
    if not page.isdigit() or back_cb not in ("start:hub", "st:home"):
        return
    def _load():
        with get_session() as s:
            return gr.get_active(s)
    groups = await asyncio.to_thread(_load)
    keyboard = group_selection_kb(groups, back_cb=back_cb, page=int(page))
    await query.edit_message_reply_markup(reply_markup=keyboard)


async def cmd_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    term = " ".join(ctx.args or []).strip().casefold()
    if not term:
        await update.message.reply_text(
            "Укажите название или ID\n"
            "Например: <code>/group ФИб-3301</code>",
            parse_mode="HTML"
        )
        return
    def _find():
        with get_session() as s:
            return [g for g in gr.get_active(s)
                    if term in (g.name or "").casefold() or term in g.external_id]
    groups = await asyncio.to_thread(_find)
    if not groups:
        await update.message.reply_text("Группы не найдены.")
        return
    if len(groups) > GROUPS_PAGE_SIZE:
        await update.message.reply_text(f"Найдено групп: {len(groups)}. Уточните название.")
        return
    await update.message.reply_text(
        "Выберите группу:", reply_markup=group_selection_kb(groups, back_cb="start:hub"),
    )

# ---------------------------------------------------------------------------
# Callback: group selected
# ---------------------------------------------------------------------------

async def cb_group_selected(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":", 2)
    ext_id = parts[1]
    back_cb = parts[2] if len(parts) > 2 else "start:hub"
    tg_id = update.effective_user.id
    def _save():
        with get_session() as s:
            group = gr.get_by_external_id(s, ext_id)
            if group is None or not group.is_active:
                return None, None
            first_user = not gr.has_users(s, group.id)

            ur.set_group(s, tg_id, group.id)

            if first_user:
                group.last_check_at = None
            return group.id, group.name or group.external_id

    group_id, group_name = await asyncio.to_thread(_save)
    if group_id is None:
        await query.edit_message_text("⚠️ Группа не найдена.")
        return
    if back_cb == "start:hub":
        await query.edit_message_text(
            f"✅ Группа <b>{group_name}</b> выбрана!",
            parse_mode=ParseMode.HTML,
            reply_markup=start_hub_kb(True, group_name),
        )
    elif back_cb == "st:home":
        from bot.handlers.settings import _build_settings_msg
        text, kb = await asyncio.to_thread(_build_settings_msg, tg_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
# ---------------------------------------------------------------------------
# Callback: back to /start hub
# ---------------------------------------------------------------------------

async def cb_start_hub(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    tg_id = update.effective_user.id
    def _load():
        with get_session() as s:
            user = ur.get_by_telegram_id(s, tg_id)
            if user and user.group:
                return True, user.group.name or user.group.external_id
            return False, None

    has_group, name = await asyncio.to_thread(_load)
    await query.edit_message_text(
        f"📚 Группа: <b>{name}</b>" if has_group else "Группа не выбрана.",
        parse_mode=ParseMode.HTML,
        reply_markup=start_hub_kb(has_group, name),
    )
# ---------------------------------------------------------------------------
# User context helper
# ---------------------------------------------------------------------------
async def _get_user_context(tg_id: int) -> tuple[
    Optional[int], Optional[str], str, SubjectFilters
]:
    def _q():
        with get_session() as s:
            user = ur.get_by_telegram_id(s, tg_id)
            if not user or not user.group_id:
                return None, None, "hide", {}
            fdict = ur.get_filters_dict(s, tg_id)
            return user.group_id, user.subgroup, user.display_mode or "hide", fdict
    return await asyncio.to_thread(_q)
# ---------------------------------------------------------------------------
# Schedule reply helper (with "no lessons → next" fallback)
# ---------------------------------------------------------------------------
async def _teacher_urls(days, bot):
    try:
        return await asyncio.to_thread(teacher_service.teacher_links, days, bot.username)
    except Exception:
        logger.exception("Could not resolve optional teacher links")
        return {}


async def _send_linked_schedule(bot, chat_id, text):
    # Formatter paragraphs terminate their HTML tags. Split only between them
    # so links or subgroup markup cannot be cut in the middle of a lesson.
    chunk = ""
    for paragraph in text.split("\n\n"):
        candidate = chunk + "\n\n" + paragraph if chunk else paragraph
        if chunk and len(candidate.encode("utf-16-le")) // 2 > 3500:
            await send_long_message(bot, chat_id, chunk)
            chunk = paragraph
        else:
            chunk = candidate
    if chunk:
        await send_long_message(bot, chat_id, chunk)


async def _send_schedule(
    bot, chat_id: int,
    days: list[DaySchedule],
    header: str,
    subgroup: Optional[str],
    display_mode: str,
    filters: SubjectFilters,
    group_id: int,
    from_date: Optional[date],
    view_type: str = "today",
) -> None:
    # Check visibility after filtering
    visible_days = [
        d for d in days
        if has_visible_lessons(d, subgroup, display_mode, filters)
    ]
    if not visible_days:
        # Find next day with visible lessons
        next_day: Optional[DaySchedule] = None
        if view_type != "two_weeks" and from_date is not None:
            next_day = await asyncio.to_thread(
                ss.get_next_lessons_day, group_id, from_date,
                subgroup, display_mode, filters,
            )
        teacher_urls = await _teacher_urls([next_day], bot) if next_day else {}
        text = f"<b>{header}</b>\n\n" + fmt_no_lessons(next_day, subgroup, display_mode, filters, teacher_urls=teacher_urls)
        if teacher_urls:
            await _send_linked_schedule(bot, chat_id, text)
        else:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.HTML)
        return

    teacher_urls = await _teacher_urls(visible_days, bot)
    text = f"<b>{header}</b>\n\n" + fmt_days(visible_days, subgroup, display_mode, filters, teacher_urls=teacher_urls)
    if teacher_urls:
        await _send_linked_schedule(bot, chat_id, text)
    else:
        await send_long_message(bot, chat_id, text)
# ---------------------------------------------------------------------------
# Bottom-keyboard handlers and /commands
# ---------------------------------------------------------------------------

async def _no_group(update: Update) -> None:
    await update.message.reply_text(
        "⚠️ Группа не выбрана. Используйте /start."
    )

async def handle_today(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    group_id, sg, dm, f = await _get_user_context(update.effective_user.id)
    if not group_id:
        await _no_group(update); return
    today = date.today()
    days = await asyncio.to_thread(ss.get_today, group_id)
    await _send_schedule(
        ctx.bot, update.effective_chat.id, days,
        f"📅 Сегодня, {fmt_date_header(today)}",
        sg, dm, f, group_id, today, "today",
    )

async def handle_tomorrow(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    group_id, sg, dm, f = await _get_user_context(update.effective_user.id)
    if not group_id:
        await _no_group(update); return
    tomorrow = date.today() + timedelta(days=1)
    days = await asyncio.to_thread(ss.get_tomorrow, group_id)
    await _send_schedule(
        ctx.bot, update.effective_chat.id, days,
        f"➡️ Завтра, {fmt_date_header(tomorrow)}",
        sg, dm, f, group_id, tomorrow, "tomorrow",
    )

async def handle_week(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    group_id, sg, dm, f = await _get_user_context(update.effective_user.id)
    if not group_id:
        await _no_group(update); return
    today = date.today()
    end_of_week = today + timedelta(days=6 - today.weekday())
    days = await asyncio.to_thread(ss.get_week, group_id)
    await _send_schedule(
        ctx.bot, update.effective_chat.id, days,
        "🗓 Расписание на неделю",
        sg, dm, f, group_id, end_of_week, "week",
    )

async def handle_two_weeks(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    group_id, sg, dm, f = await _get_user_context(update.effective_user.id)
    if not group_id:
        await _no_group(update); return
    days = await asyncio.to_thread(ss.get_two_weeks, group_id)
    await _send_schedule(
        ctx.bot, update.effective_chat.id, days,
        "📖 Расписание на 2 недели",
        sg, dm, f, group_id, None, "two_weeks",
    )

async def handle_next_weeks(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    group_id, sg, dm, f = await _get_user_context(update.effective_user.id)
    if not group_id:
        await _no_group(update); return
    today = date.today()
    end_of_week = today + timedelta(days=6 + 7 - today.weekday())
    days = await asyncio.to_thread(ss.get_next_week, group_id)
    await _send_schedule(
        ctx.bot, update.effective_chat.id, days,
        "🗒 Расписание на следующую неделю",
        sg, dm, f, group_id, end_of_week, "week",
    )
