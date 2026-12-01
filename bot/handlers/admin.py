"""Admin status and schedule update handlers."""
from __future__ import annotations
import asyncio
import logging
from time import monotonic

from telegram import InputFile, Update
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


async def cmd_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Нет доступа.")
        return
    if su.is_running():
        await update.message.reply_text("⏳ Обновление уже выполняется.")
        return

    msg = await update.message.reply_text("🔄 Запуск полного обновления…")
    stats = await su.run_update(bot=ctx.bot)
    await msg.edit_text(stats.summary(), parse_mode=ParseMode.HTML)



async def cmd_update_all(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return
    if su.is_running():
        await update.effective_message.reply_text("⏳ Обновление уже выполняется.")
        return

    msg = await update.effective_message.reply_text("🔄 Получение каталога групп ВятГУ…")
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
            bot=ctx.bot, full_history=True, progress=progress,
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


async def cmd_groups_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return
    report = await asyncio.to_thread(catalog_sync.last_report)
    if report is None:
        await update.effective_message.reply_text("Отчётов пока нет. Используйте /update_all.")
        return
    summary, content = report
    if su.is_running():
        summary = "⏳ Сейчас выполняется обновление. Последний сохранённый отчёт:\n\n" + summary
    await update.effective_message.reply_text(summary)
    await update.effective_message.reply_document(
        document=InputFile(content, filename="groups_last.csv"),
    )
