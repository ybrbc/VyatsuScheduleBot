"""Admin status and schedule update handlers."""
from __future__ import annotations
import asyncio
import logging
from time import monotonic

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from telegram.error import TelegramError
import csv
import io

from database.connection import get_session
from database.models import User
from repositories import group_repository as gr
from services import catalog_sync, schedule_updater as su
from utils.user_utils import is_admin
from bot.handlers.teacher import run_update_message

logger = logging.getLogger(__name__)

async def cmd_ping(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Нет доступа.")
        return

    last = su.last_update_time()
    last_str = last.strftime("%d.%m.%Y %H:%M:%S") if last else "никогда"
    running = su.is_running()
    await update.message.reply_text(
        f"🏓 <b>Pong!</b>\n\n"
        f"Статус: {'🔄 Выполняется' if running else '✅ Готов'}\n"
        f"Последняя проверка: <b>{last_str}</b>",
        parse_mode=ParseMode.HTML,
    )

async def _open_update_menu(update, ctx, mode):
    if not update.effective_user or not is_admin(
        update.effective_user.id
    ):
        await update.effective_message.reply_text(
            "⛔ Нет доступа."
        )
        return

    if su.is_running():
        await update.effective_message.reply_text(
            "⏳ Обновление уже выполняется."
        )
        return

    text, keyboard = _catalog_menu(mode, True)

    msg = await update.effective_message.reply_text(
        text,
        reply_markup=keyboard,
    )

    ctx.user_data["catalog_menu"] = {
        "chat_id": msg.chat_id,
        "message_id": msg.message_id,
        "mode": mode,
        "only_with_users": True,
    }


async def cmd_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _open_update_menu(update, ctx, None)


async def cmd_update_all(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _open_update_menu(update, ctx, "latest")

def _catalog_menu(
    mode: str | None,
    only_with_users: bool,
):
    scope = (
        "С пользователями"
        if only_with_users
        else "Все доступные"
    )

    rows = [
        [InlineKeyboardButton(
            ("✅ " if only_with_users else "▫️ ")
            + "Только с пользователями",
            callback_data="catalog:scope:used",
        )],
        [InlineKeyboardButton(
            ("▫️ " if only_with_users else "✅ ")
            + "Все доступные группы",
            callback_data="catalog:scope:all",
        )],
    ]

    if mode is not None:
        rows.extend([
            [InlineKeyboardButton(
                ("✅ " if key == mode else "▫️ ") + label,
                callback_data=f"catalog:mode:{key}",
            )]
            for key, label
            in catalog_sync.PERIOD_MODE_LABELS.items()
        ])

    rows.append([
        InlineKeyboardButton(
            "▶️ Запустить",
            callback_data="catalog:start",
        ),
        InlineKeyboardButton(
            "✖️ Отмена",
            callback_data="catalog:cancel",
        ),
    ])

    text = (
        "⚙️ Настройка обновления\n\n"
        f"Группы: {scope}\n"
    )

    if mode is not None:
        text += (
            f"Периоды: "
            f"{catalog_sync.PERIOD_MODE_LABELS[mode]}\n"
            "\nКаталог групп обновляется полностью."
        )
    else:
        text += "Периоды: стандартная проверка\n"

    text += (
        "\n\nСтарое расписание не удаляется."
        "\nПреподаватели также обновляются независимо от фильтра групп."
        "\nВыберите параметры и нажмите «Запустить»."
    )

    return text, InlineKeyboardMarkup(rows)


async def cb_catalog_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not update.effective_user or not is_admin(update.effective_user.id):
        await query.answer("⛔ Нет доступа.", show_alert=True)
        return
    menu = ctx.user_data.get("catalog_menu")
    if (not menu or not query.message or menu["chat_id"] != query.message.chat_id
            or menu["message_id"] != query.message.message_id):
        await query.answer("Меню устарело. Откройте /update_all.", show_alert=True)
        return

    action = query.data.removeprefix("catalog:")

    if action.startswith("scope:"):
        value = action.removeprefix("scope:")

        if value not in ("used", "all"):
            await query.answer(
                "Неизвестный режим.",
                show_alert=True,
            )
            return

        await query.answer()

        only_with_users = value == "used"

        if only_with_users != menu["only_with_users"]:
            menu["only_with_users"] = only_with_users

            text, keyboard = _catalog_menu(
                menu["mode"],
                only_with_users,
            )

            await query.edit_message_text(
                text,
                reply_markup=keyboard,
            )
        return

    if action.startswith("mode:"):
        mode = action.removeprefix("mode:")

        if (
                menu["mode"] is None
                or mode not in catalog_sync.PERIOD_MODE_LABELS
        ):
            await query.answer(
                "Неизвестный режим.",
                show_alert=True,
            )
            return

        await query.answer()

        if mode != menu["mode"]:
            menu["mode"] = mode

            text, keyboard = _catalog_menu(
                mode,
                menu["only_with_users"],
            )

            await query.edit_message_text(
                text,
                reply_markup=keyboard,
            )
        return

    if action == "cancel":
        ctx.user_data.pop("catalog_menu", None)
        await query.answer()
        await query.edit_message_text(
            "Обновление отменено.",
            reply_markup=None,
        )
        return

    if action != "start":
        await query.answer()
        return

    if su.is_running():
        await query.answer(
            "Обновление уже выполняется.",
            show_alert=True,
        )
        return

    mode = menu["mode"]
    only_with_users = menu["only_with_users"]

    ctx.user_data.pop("catalog_menu", None)

    await query.answer()
    await query.edit_message_text(
        "🔄 Запуск обновления…",
        reply_markup=None,
    )

    if mode is None:
        task = _run_manual_update(
            query.message,
            ctx.bot,
            only_with_users,
        )
    else:
        task = _run_catalog_import(
            query.message,
            ctx.bot,
            mode,
            only_with_users,
        )

    ctx.application.create_task(task, update=update)
    teacher_msg = await query.message.reply_text("🔄 Обновление преподавателей…")
    ctx.application.create_task(run_update_message(teacher_msg, mode or "smart"), update=update)


async def _run_catalog_import(
    msg, bot, mode: str, only_with_users: bool
) -> None:
    last_edit = 0.0

    async def progress(report, group_name):
        nonlocal last_edit
        now = monotonic()
        if now - last_edit < 5:
            return
        last_edit = now
        try:
            await msg.edit_text(report.summary(group_name))
        except TelegramError as exc:
            logger.warning("Cannot edit import progress: %s", exc)

    try:
        report = await su.run_catalog_update(
            bot=bot,
            period_mode=mode,
            progress=progress,
            only_with_users=only_with_users,
        )
    except Exception:
        logger.exception("Full catalog update failed")
        await msg.edit_text("⚠️ Импорт прерван. Подробности в storage/logs/bot.log.")
        return
    if report is None:
        await msg.edit_text("⏳ Обновление уже выполняется.")
        return
    try:
        await msg.edit_text(report.summary())
    except TelegramError:
        await msg.reply_text(report.summary())
    await msg.reply_document(
        document=InputFile(report.csv_bytes(), filename=f"groups_{report.academic_year}.csv"),
    )

async def _run_manual_update(
    msg, bot, only_with_users: bool
) -> None:
    last_edit = float("-inf")

    async def progress(stats, group_name):
        nonlocal last_edit

        now = monotonic()

        if now - last_edit < 5:
            return

        last_edit = now

        try:
            await msg.edit_text(
                stats.progress_summary(group_name)
            )
        except TelegramError as exc:
            logger.warning(
                "Cannot edit update progress: %s", exc
            )

    try:
        stats = await su.run_update(
            bot=bot,
            progress=progress,
            only_with_users=only_with_users,
        )
    except Exception:
        logger.exception("Full schedule update failed")
        await msg.edit_text("⚠️ Обновление прервано.")
        return

    text = stats.progress_summary(finished=True)

    try:
        await msg.edit_text(text)
    except TelegramError:
        await msg.reply_text(text)

async def cmd_stats(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
) -> None:
    if (
        not update.effective_user
        or not is_admin(update.effective_user.id)
        or update.effective_chat.type != "private"
    ):
        await update.effective_message.reply_text(
            "⛔ Нет доступа."
        )
        return

    def _load():
        with get_session() as session:
            rows = gr.get_group_statistics(session)

            without_group = session.query(User).filter(
                User.group_id.is_(None)
            ).count()

            return rows, without_group

    rows, without_group = await asyncio.to_thread(_load)

    selected = sum(row[3] for row in rows)
    total_users = selected + without_group
    used_groups = sum(row[3] > 0 for row in rows)
    enabled_groups = sum(row[2] for row in rows)

    lines = [
        "📊 Статистика бота",
        "",
        f"Всего пользователей: {total_users}",
        f"Выбрали группу: {selected}",
        f"Без группы: {without_group}",
        "",
        f"Всего групп: {len(rows)}",
        f"Доступных групп: {enabled_groups}",
        f"Групп с пользователями: {used_groups}",
        f"Без пользователей: {len(rows) - used_groups}",
        "",
        "🏆 Популярность групп:",
    ]

    for external_id, name, active, count in [
        row for row in rows if row[3] > 0
    ][:20]:
        lines.append(
            f"{name or external_id} — {count} чел."
        )

    await update.effective_message.reply_text(
        "\n".join(lines)
    )

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";")

    writer.writerow([
        "Группа",
        "ID ВятГУ",
        "Доступна",
        "Пользователей",
    ])

    for external_id, name, active, count in rows:
        writer.writerow([
            name or external_id,
            external_id,
            "Да" if active else "Нет",
            count,
        ])

    await update.effective_message.reply_document(
        document=InputFile(
            buffer.getvalue().encode("utf-8-sig"),
            filename="groups_statistics.csv",
        ),
    )