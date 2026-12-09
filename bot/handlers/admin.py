"""Admin status and schedule update handlers."""
from __future__ import annotations
import asyncio
import logging
from time import monotonic

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes
from telegram.error import TelegramError

from services import catalog_sync, schedule_updater as su
from utils.user_utils import is_admin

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


async def cmd_update(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.effective_user or not is_admin(
        update.effective_user.id
    ):
        await update.message.reply_text("⛔ Нет доступа.")
        return

    if su.is_running():
        await update.message.reply_text(
            "⏳ Обновление уже выполняется."
        )
        return

    msg = await update.message.reply_text(
        "🔄 Запуск полного обновления…"
    )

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
            bot=ctx.bot,
            progress=progress,
        )
    except Exception:
        logger.exception("Full schedule update failed")
        await msg.edit_text(
            "⚠️ Обновление прервано. "
            "Подробности в storage/logs/bot.log."
        )
        return

    try:
        await msg.edit_text(
            stats.progress_summary(finished=True)
        )
    except TelegramError:
        await msg.reply_text(
            stats.progress_summary(finished=True)
        )


def _catalog_menu(mode: str):
    rows = [
        [InlineKeyboardButton(("✅ " if key == mode else "▫️ ") + label,
                              callback_data=f"catalog:mode:{key}")]
        for key, label in catalog_sync.PERIOD_MODE_LABELS.items()
    ]
    rows.append([InlineKeyboardButton("▶️ Запустить", callback_data="catalog:start"),
                 InlineKeyboardButton("✖️ Отмена", callback_data="catalog:cancel")])
    text = (
        "⚙️ Настройка полного обновления\n\n"
        "Группы: все обнаруженные на сайте ВятГУ.\n"
        f"Периоды: {catalog_sync.PERIOD_MODE_LABELS[mode]}.\n\n"
        "Последний — период с самой поздней датой начала для каждой группы, "
        "включая будущие. Старые расписания не удаляются.\n"
        "Выберите режим и нажмите «Запустить»."
    )
    return text, InlineKeyboardMarkup(rows)


async def cmd_update_all(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return
    if su.is_running():
        await update.effective_message.reply_text("⏳ Обновление уже выполняется.")
        return

    mode = "latest"
    text, keyboard = _catalog_menu(mode)
    msg = await update.effective_message.reply_text(text, reply_markup=keyboard)
    ctx.user_data["catalog_menu"] = {
        "chat_id": msg.chat_id, "message_id": msg.message_id, "mode": mode,
    }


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
    if action.startswith("mode:"):
        mode = action.removeprefix("mode:")
        if mode not in catalog_sync.PERIOD_MODE_LABELS:
            await query.answer("Неизвестный режим.", show_alert=True)
            return
        await query.answer()
        if mode != menu["mode"]:
            menu["mode"] = mode
            text, keyboard = _catalog_menu(mode)
            await query.edit_message_text(text, reply_markup=keyboard)
        return
    if action == "cancel":
        ctx.user_data.pop("catalog_menu", None)
        await query.answer()
        await query.edit_message_text("Обновление отменено.", reply_markup=None)
        return
    if action != "start":
        await query.answer()
        return
    if su.is_running():
        await query.answer("Обновление уже выполняется.", show_alert=True)
        return

    mode = menu["mode"]
    ctx.user_data.pop("catalog_menu", None)
    await query.answer()
    await query.edit_message_text(
        f"🔄 Получение каталога групп ВятГУ…\nРежим: {catalog_sync.PERIOD_MODE_LABELS[mode]}",
        reply_markup=None,
    )
    ctx.application.create_task(_run_catalog_import(query.message, ctx.bot, mode), update=update)


async def _run_catalog_import(msg, bot, mode: str) -> None:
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
            bot=bot, period_mode=mode, progress=progress,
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

