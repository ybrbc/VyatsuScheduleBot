"""Vyatsu Schedule Bot — entry point."""
from __future__ import annotations
import logging, os, sys
from logging.handlers import RotatingFileHandler
from datetime import time, timedelta, timezone

from telegram import BotCommand, BotCommandScopeChat, Update

from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters,
)

from config import SECRETS
from database.connection import init_db, get_session
from repositories import group_repository as gr
from bot.handlers.admin import cmd_ping, cmd_update, cmd_update_all, cb_catalog_update, cmd_stats
from bot.handlers.schedule import (
    cmd_start, cb_group_selected, cb_group_page, cmd_group, cb_view, cb_start_hub,
    handle_today, handle_tomorrow, handle_week, handle_two_weeks, handle_next_weeks
)
from bot.handlers.settings import cmd_settings, cb_settings, handle_custom_time_input
from bot.handlers.subject_filters import cb_subject_filter
from bot.handlers.daily import send_daily_schedules
from bot.handlers import teacher as teacher_handler
from bot.keyboards import teacher as teacher_kb
from services import teacher_updater
from services import schedule_updater as su
from utils.user_utils import configure as configure_admin_ids
LOG_DIR = os.path.join(os.path.dirname(__file__), "storage", "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(
            os.path.join(LOG_DIR, "bot.log"),
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        ),
    ],
)
for noisy in ("httpx", "httpcore", "camelot", "apscheduler.executors.default"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
STAGGER_INTERVAL = 120   # seconds between per-group checks
TEACHER_REFRESH_INTERVAL = 7200  # seconds between teacher refresh cycles
# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def _init_app() -> None:
    init_db(SECRETS["DATABASE_URL"])
    groups_cfg = SECRETS.get("GROUPS", [])
    if groups_cfg:
        with get_session() as session:
            gr.upsert_from_config(session, groups_cfg)
        logger.info("Groups synced: %s", [g["id"] for g in groups_cfg])
    else:
        logger.warning("No GROUPS in secrets.json")
    configure_admin_ids(SECRETS.get("ADMIN_IDS", []))
# ---------------------------------------------------------------------------
# Periodic jobs
# ---------------------------------------------------------------------------

async def _stagger_job(ctx) -> None:
    """Process the most-overdue group."""
    if not su.is_running():
        await su.run_next_group(bot=ctx.bot)


async def _catalog_job(ctx) -> None:
    """Check every published group once a day after the university refresh."""
    try:
        report = await su.run_catalog_update(bot=ctx.bot, full_history=False, wait=True)
        if report is not None:
            logger.info("Daily catalog update: %s", report.summary())
    except Exception:
        logger.exception("Daily catalog update failed")
        if SECRETS.get("ADMIN_CHAT_ID"):
            await ctx.bot.send_message(
                chat_id=int(SECRETS["ADMIN_CHAT_ID"]),
                text="⚠️ Автообновление каталога групп прервано. Проверьте bot.log.",
            )
    finally:
        await _teacher_job(ctx)


async def _teacher_job(ctx) -> None:
    """Refresh teacher sources independently of group notification work."""
    try:
        report = await teacher_updater.refresh('smart', automatic=True)
        if report is not None:
            logger.info(report.summary())
    except Exception:
        logger.exception('Teacher schedule refresh failed')


async def _text_input(update, ctx) -> None:
    if ctx.user_data.get('waiting_for') == 'daily_time':
        await handle_custom_time_input(update, ctx)
    else:
        await teacher_handler.handle_text(update, ctx)


async def _daily_job(ctx) -> None:
    """Send daily schedule notifications."""
    await send_daily_schedules(bot=ctx.bot)
async def _setup_commands(app: Application) -> None:
    public_commands = [
        BotCommand("start", "Главное меню"),
        BotCommand("today", "Расписание на сегодня"),
        BotCommand("tomorrow", "Расписание на завтра"),
        BotCommand("week", "Расписание на неделю"),
        BotCommand("twoweeks", "Расписание на 2 недели"),
        BotCommand("nextweek", "Следующая неделя"),
        BotCommand("settings", "Настройки"),
        BotCommand("group", "Найти учебную группу"),
        BotCommand("teacher", "Преподаватели"),
    ]
    admin_commands = public_commands + [
        BotCommand("ping", "Статус бота"),
        BotCommand("update", "Принудительно обновить расписание"),
        BotCommand("update_all", "Импорт всех групп и расписания"),
        BotCommand("stats", "Статистика"),
        BotCommand("update_teachers", "Обновить преподавателей"),
        BotCommand("teacher_contacts", "Заявки на контакты"),
    ]

    # Меню для всех пользователей
    await app.bot.set_my_commands(public_commands)

    # Расширенное меню только для администраторов
    for admin_id in SECRETS.get("ADMIN_IDS", []):
        await app.bot.set_my_commands(
            admin_commands,
            scope=BotCommandScopeChat(chat_id=int(admin_id)),
        )
def build_app() -> Application:
    app = (
        Application.builder()
        .token(SECRETS["TELEGRAM_TOKEN"])
        .post_init(_setup_commands)
        .build()
    )
    # Commands
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("start",     cmd_start))
    app.add_handler(CommandHandler("today",     handle_today))
    app.add_handler(CommandHandler("tomorrow",  handle_tomorrow))
    app.add_handler(CommandHandler("week",      handle_week))
    app.add_handler(CommandHandler("twoweeks",  handle_two_weeks))
    app.add_handler(CommandHandler("nextweek",  handle_next_weeks))
    app.add_handler(CommandHandler("settings",  cmd_settings))
    app.add_handler(CommandHandler("ping",      cmd_ping))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CommandHandler("update_all", cmd_update_all))
    app.add_handler(CommandHandler("group", cmd_group))
    app.add_handler(CommandHandler("teacher", teacher_handler.cmd_teacher))
    app.add_handler(CommandHandler("update_teachers", teacher_handler.cmd_update_teachers))
    app.add_handler(CommandHandler("teacher_contacts", teacher_handler.cmd_pending_contacts))
    # ReplyKeyboard text buttons
    app.add_handler(MessageHandler(filters.Regex("^📅 Сегодня$"),  handle_today))
    app.add_handler(MessageHandler(filters.Regex("^➡️ Завтра$"),   handle_tomorrow))
    app.add_handler(MessageHandler(filters.Regex("^🗓 Неделя$"),   handle_week))
    app.add_handler(MessageHandler(filters.Regex("^📖 2 недели$"), handle_two_weeks))
    app.add_handler(MessageHandler(filters.Regex("^🗒 Следующая неделя$"), handle_next_weeks))
    app.add_handler(MessageHandler(filters.Regex("^🔄 Обновить все группы$"), cmd_update_all))
    for label, handler in (
        (teacher_kb.MENU_LABEL, teacher_handler.open_menu),
        (teacher_kb.SEARCH_LABEL, teacher_handler.open_menu),
        (teacher_kb.WINDOW_LABEL, teacher_handler.find_windows),
        (teacher_kb.MY_LABEL, teacher_handler.my_teachers),
        (teacher_kb.BACK_LABEL, teacher_handler.back_to_main),
    ):
        app.add_handler(MessageHandler(filters.Regex(f"^{label}$"), handler))
    # Free-text settings input and teacher search share a single dispatcher.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _text_input))
    # Inline callbacks — order matters: more specific patterns first
    app.add_handler(CallbackQueryHandler(cb_catalog_update, pattern=r"^catalog:"))
    app.add_handler(CallbackQueryHandler(teacher_handler.callback, pattern=r"^tch:"))
    app.add_handler(CallbackQueryHandler(cb_view,           pattern=r"^view:"))
    app.add_handler(CallbackQueryHandler(cb_group_selected, pattern=r"^grp:"))
    app.add_handler(CallbackQueryHandler(cb_group_page, pattern=r"^gp:(?:noop|\d+:(?:start:hub|st:home))$"))
    app.add_handler(CallbackQueryHandler(cb_subject_filter, pattern=r"^sf:"))
    app.add_handler(CallbackQueryHandler(cb_settings,       pattern=r"^st:"))
    app.add_handler(CallbackQueryHandler(cb_start_hub,      pattern=r"^start:hub$"))
    # Jobs
    jq = app.job_queue
    if jq:
        jq.run_repeating(_stagger_job, interval=STAGGER_INTERVAL, first=30)
        jq.run_repeating(_teacher_job, interval=TEACHER_REFRESH_INTERVAL, first=60, job_kwargs={"max_instances": 1})
        jq.run_repeating(_daily_job,   interval=60,               first=60)
        if SECRETS.get("CATALOG_AUTO_UPDATE", True):
            jq.run_daily(_catalog_job, time=time(2, 10, tzinfo=timezone(timedelta(hours=3))))
        logger.info("Jobs: stagger every %ds, daily every 60s", STAGGER_INTERVAL)

    return app

def main() -> None:
    logger.info("=== Vyatsu Schedule Bot starting ===")
    try:
        _init_app()
    except Exception as exc:
        logger.critical("Startup failed: %s", exc)
        sys.exit(1)
    build_app().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
