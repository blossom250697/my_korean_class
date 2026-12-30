"""
Korean Tutor Bot — запись на занятия, расписание и оплаты.

Ученик:  пробная заявка → преподаватель утверждает расписание → занятия создаются
         автоматически; запись на разовые занятия, перенос, баланс, напоминания.
Преподаватель: заявки, ученики, расписание, должники, рассылка напоминаний.
Свободные окна берутся из страницы «Расписание» веб-панели (таблица app_settings).
"""
import asyncio
import logging
import re
import uuid
import calendar as cal
from datetime import date, datetime, timedelta
from html import escape as h

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, User,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, InputMediaPhoto,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config import (
    BOT_TOKEN, TUTOR_ID, TEXTS,
    WELCOME_TEXT, FORMAT_TEXT, PRICING_TEXT,
    PAYMENT_TERMS_TEXT, TRIAL_INFO_TEXT, CONTACT_TEXT,
    MIN_BOOKING_DAYS_AHEAD, PAYMENT_DETAILS, ZOOM_LEAD_MINUTES, HOMEWORK_REMIND_HOUR,
)
import db
import logic
from db import today_seoul, RpcMissing, SEOUL

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан. Добавьте переменные окружения (см. .env.example).")
if not TUTOR_ID:
    log.warning("TUTOR_CHAT_ID не задан — уведомления преподавателю отправляться не будут.")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

SCHEDULE_HORIZON_DAYS = 35      # на сколько дней вперёд создаются занятия по расписанию
FREE_LESSONS_COUNT = 8

# ── Даты и форматирование ─────────────────────────────────────────────────────

DAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
DAYS_EN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS_RU = ["января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря"]
MONTHS_EN = ["January", "February", "March", "April", "May", "June",
             "July", "August", "September", "October", "November", "December"]


def L(lang: str, ru: str, en: str) -> str:
    return ru if lang == "ru" else en


def fmt_date(d: date, lang: str = "ru") -> str:
    return f"{d.day} {MONTHS_RU[d.month - 1]}" if lang == "ru" else f"{MONTHS_EN[d.month - 1]} {d.day}"


def date_label(d: date, lang: str = "ru") -> str:
    days = DAYS_RU if lang == "ru" else DAYS_EN
    return f"{days[d.weekday()]}, {fmt_date(d, lang)}"


def to_date(value) -> date:
    return date.fromisoformat(str(value)[:10])


def fmt_krw(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " ₩"


def windows_word(n: int) -> str:
    m10, m100 = n % 10, n % 100
    if m10 == 1 and m100 != 11:
        return "окно"
    if 2 <= m10 <= 4 and not 12 <= m100 <= 14:
        return "окна"
    return "окон"


def min_booking_date() -> date:
    return today_seoul() + timedelta(days=MIN_BOOKING_DAYS_AHEAD)


def max_booking_date() -> date:
    t = today_seoul()
    y, m = (t.year + 1, 1) if t.month == 12 else (t.year, t.month + 1)
    return date(y, m, min(t.day, cal.monthrange(y, m)[1]))


def get_reminder_title(day_diff: int, lang: str) -> str | None:
    def plural(n):
        m10, m100 = n % 10, n % 100
        if m10 == 1 and m100 != 11:
            return "день"
        if 2 <= m10 <= 4 and not 12 <= m100 <= 14:
            return "дня"
        return "дней"
    if day_diff < 0:
        return None
    if lang == "ru":
        return {0: "Сегодня у вас занятие", 1: "Завтра у вас занятие",
                2: "Через два дня у вас занятие"}.get(day_diff, f"У вас занятие через {day_diff} {plural(day_diff)}")
    return {0: "You have a lesson today", 1: "You have a lesson tomorrow",
            2: "You have a lesson in two days"}.get(day_diff, f"You have a lesson in {day_diff} days")


USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


def user_link(user_id: int, name: str, username: str | None = None) -> str:
    """HTML-ссылка на пользователя (работает и без username)."""
    base = f'<a href="tg://user?id={user_id}">{h(name or str(user_id))}</a>'
    return f"{base} (@{h(username)})" if username else base


def get_lang(user: User) -> str:
    lc = user.language_code or "ru"
    return "ru" if lc.startswith("ru") else "en"


def user_lang(user: User, student: dict | None = None) -> str:
    if student and student.get("telegram_lang") in ("ru", "en"):
        return student["telegram_lang"]
    return get_lang(user)


def t(lang: str, key: str, **kwargs) -> str:
    text = TEXTS.get(lang, TEXTS["ru"]).get(key, TEXTS["ru"].get(key, key))
    return text.format(**kwargs) if kwargs else text


def is_tutor(user_id: int) -> bool:
    return bool(TUTOR_ID) and user_id == TUTOR_ID


async def notify_tutor(text: str, **kwargs) -> None:
    if not TUTOR_ID:
        return
    try:
        await bot.send_message(TUTOR_ID, text, parse_mode="HTML", **kwargs)
    except Exception as e:
        log.error("Не удалось отправить сообщение преподавателю: %s", e)


async def safe_send(chat_id: int, text: str, **kwargs) -> bool:
    try:
        await bot.send_message(chat_id, text, **kwargs)
        return True
    except Exception as e:
        log.warning("Не удалось отправить сообщение %s: %s", chat_id, e)
        return False


async def show(target: Message | CallbackQuery, text: str, **kwargs) -> None:
    """Для callback — редактирует сообщение с кнопкой, для сообщения — отвечает."""
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, **kwargs)
        except Exception:
            await target.message.answer(text, **kwargs)
    else:
        await target.answer(text, **kwargs)

# ── FSM ───────────────────────────────────────────────────────────────────────


class ApplyForm(StatesGroup):
    lang = State()
    name = State()
    level = State()
    frequency = State()
    wishes = State()
    username = State()
    message = State()


class BookLesson(StatesGroup):
    date_select = State()
    time_select = State()
    more_or_done = State()


class RescheduleLesson(StatesGroup):
    session_select = State()
    date_select = State()
    time_select = State()
    confirm = State()


class ContactTeacher(StatesGroup):
    waiting_message = State()


class ScheduleSetup(StatesGroup):
    frequency = State()
    days = State()
    day_times = State()
    has_free = State()
    payment_type = State()
    confirm = State()


class GroupForm(StatesGroup):
    select = State()
    source = State()


class ZoomForm(StatesGroup):
    link = State()


class HomeworkForm(StatesGroup):
    target = State()
    text = State()
    due = State()


class HomeworkSubmit(StatesGroup):
    choose = State()
    files = State()


class HomeworkCheck(StatesGroup):
    comment = State()


class RemindForm(StatesGroup):
    type_select = State()
    student_select = State()

# ── Клавиатуры ────────────────────────────────────────────────────────────────


BTN = {
    "next_lesson": {"📅 Моё следующее занятие", "📅 My next lesson"},
    "book": {"🗓 Записаться на занятие", "🗓 Book a lesson"},
    "balance": {"💰 Мой баланс", "💰 My balance", "💳 Оплата", "💳 Payment"},
    "reschedule": {"🔄 Перенести занятие", "🔄 Reschedule lesson"},
    "cancel_app": {"🚫 Отозвать заявку", "🚫 Cancel application"},
}


def tutor_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="📋 Заявки"), KeyboardButton(text="👥 Ученики")],
        [KeyboardButton(text="📅 Расписание"), KeyboardButton(text="💸 Должники")],
        [KeyboardButton(text="👥 Пары и группы"), KeyboardButton(text="💻 Zoom")],
        [KeyboardButton(text="📝 Домашние задания"), KeyboardButton(text="📣 Рассылка")],
        [KeyboardButton(text="❓ Помощь")],
    ], resize_keyboard=True, is_persistent=True)


def student_kb(lang: str, has_upcoming: bool = False) -> ReplyKeyboardMarkup:
    if lang == "ru":
        rows = [
            [KeyboardButton(text="📅 Моё следующее занятие"), KeyboardButton(text="🗓 Записаться на занятие")],
            [KeyboardButton(text="💰 Мой баланс"), KeyboardButton(text="💳 Стоимость и оплата")],
            [KeyboardButton(text="📚 Формат занятий"), KeyboardButton(text="💬 Связаться с преподавателем")],
        ]
        rows.insert(1, [KeyboardButton(text="📝 Домашнее задание")])
        if has_upcoming:
            rows.insert(1, [KeyboardButton(text="🔄 Перенести занятие")])
    else:
        rows = [
            [KeyboardButton(text="📅 My next lesson"), KeyboardButton(text="🗓 Book a lesson")],
            [KeyboardButton(text="💰 My balance"), KeyboardButton(text="💳 Pricing & payment")],
            [KeyboardButton(text="📚 Lesson format"), KeyboardButton(text="💬 Contact teacher")],
        ]
        rows.insert(1, [KeyboardButton(text="📝 Homework")])
        if has_upcoming:
            rows.insert(1, [KeyboardButton(text="🔄 Reschedule lesson")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def new_user_kb(lang: str, has_pending: bool = False) -> ReplyKeyboardMarkup:
    if lang == "ru":
        rows = [
            [KeyboardButton(text="🌱 Записаться на пробное занятие")],
            [KeyboardButton(text="📚 Формат занятий"), KeyboardButton(text="💳 Стоимость занятий")],
            [KeyboardButton(text="📌 Условия оплаты"), KeyboardButton(text="💬 Связаться с преподавателем")],
        ]
        if has_pending:
            rows.append([KeyboardButton(text="🚫 Отозвать заявку")])
    else:
        rows = [
            [KeyboardButton(text="🌱 Apply for a trial lesson")],
            [KeyboardButton(text="📚 Lesson format"), KeyboardButton(text="💳 Pricing")],
            [KeyboardButton(text="📌 Payment terms"), KeyboardButton(text="💬 Contact teacher")],
        ]
        if has_pending:
            rows.append([KeyboardButton(text="🚫 Cancel application")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def menu_for(user: User) -> tuple[str, ReplyKeyboardMarkup]:
    """Язык и правильная клавиатура для пользователя."""
    if is_tutor(user.id):
        return "ru", tutor_kb()
    student = db.get_student_by_telegram(user.id)
    lang = user_lang(user, student)
    if student:
        upcoming = db.get_upcoming_sessions_for_student(student["id"])
        return lang, student_kb(lang, has_upcoming=bool(upcoming))
    pending = db.get_pending_application(user.id)
    return lang, new_user_kb(lang, has_pending=bool(pending))


def days_kb(selected: list) -> InlineKeyboardMarkup:
    buttons, row = [], []
    for i, day in enumerate(DAYS_RU):
        row.append(InlineKeyboardButton(text=f"{'✅ ' if i in selected else ''}{day}", callback_data=f"tday_{i}"))
        if len(row) == 4:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="✓ Готово", callback_data="tdays_done")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def cancel_btn(lang: str, data: str) -> list:
    return [InlineKeyboardButton(text=L(lang, "❌ Отмена", "❌ Cancel"), callback_data=data)]

# ── Свободные окна ────────────────────────────────────────────────────────────


def _availability(start: date, end: date, exclude_session_id: str | None = None,
                  extra_busy: list | None = None) -> list[tuple[date, list[str]]]:
    """[(дата, ['11:00', …]), …] — только даты, где есть свободное время.
    Окна = слоты преподавателя из веб-панели минус занятия всех учеников."""
    if start > end:
        return []
    store = db.get_tutor_store()
    excl = {exclude_session_id} if isinstance(exclude_session_id, str) else set(exclude_session_id or ())
    sessions = [s for s in db.get_sessions_between(start, end) if s.get("id") not in excl]
    for ds, tm in extra_busy or []:
        sessions.append({"date": ds, "time": tm, "status": "scheduled"})
    by_date: dict[str, list] = {}
    for s in sessions:
        by_date.setdefault(str(s["date"])[:10], []).append(s)
    result = []
    d = start
    while d <= end:
        slots = logic.free_slots_for_date(store, d, by_date.get(d.isoformat(), []))
        if slots:
            result.append((d, slots))
        d += timedelta(days=1)
    return result


def available_dates(exclude_session_id=None, extra_busy=None):
    return _availability(min_booking_date(), max_booking_date(), exclude_session_id, extra_busy)


def free_slots_on(d: date, exclude_session_id=None, extra_busy=None) -> list[str]:
    if d < min_booking_date() or d > max_booking_date():
        return []
    r = _availability(d, d, exclude_session_id, extra_busy)
    return r[0][1] if r else []


def dates_keyboard(available, prefix: str, lang: str, cancel_data: str) -> InlineKeyboardMarkup:
    buttons, row = [], []
    for d, slots in available:
        n = len(slots)
        label = f"{date_label(d, lang)} · {n} {windows_word(n) if lang == 'ru' else ('slot' if n == 1 else 'slots')}"
        row.append(InlineKeyboardButton(text=label, callback_data=f"{prefix}{d.isoformat()}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append(cancel_btn(lang, cancel_data))
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def times_keyboard(slots, prefix: str, lang: str, back_data: str, cancel_data: str) -> InlineKeyboardMarkup:
    buttons, row = [], []
    for slot in slots:
        row.append(InlineKeyboardButton(text=f"⏰ {slot}", callback_data=f"{prefix}{slot}"))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text=L(lang, "🔙 Другая дата", "🔙 Other date"), callback_data=back_data)])
    buttons.append(cancel_btn(lang, cancel_data))
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# ── Группы: общее занятие ─────────────────────────────────────────────────────


def lesson_sessions(session: dict) -> list:
    """Общее занятие группы: записи всех участников группы в ту же дату и время
    (включая эту). Для ученика без группы — [session]."""
    student = db.get_student(session["student_id"])
    if not student or not student.get("group_id"):
        return [session]
    members = {m["id"] for m in db.group_members(student)}
    tm = logic.normalize_time(session.get("time"))
    same = [s for s in db.get_sessions_for_date(to_date(session["date"]))
            if s["student_id"] in members and not s.get("held") and logic.normalize_time(s.get("time")) == tm]
    return same or [session]


def apply_schedule(targets: list, day_times: dict, duration: int, replace_old: bool,
                   group_ids: set | None = None) -> tuple[int, list, int]:
    """Ставит одинаковое постоянное расписание всем ученикам из targets (ученик или группа).
    Возвращает (создано, конфликты, удалено старых)."""
    today = today_seoul()
    ignore = {t["id"] for t in targets} | set(group_ids or ())
    created, conflicts, removed = 0, [], 0
    for st in targets:
        if replace_old:
            removed += db.delete_future_schedule_sessions(st["id"], db.get_student_schedule(st["id"]))
        db.replace_student_schedule(st["id"], day_times)
        c, k = db.fill_schedule_sessions(st["id"], day_times, today, today + timedelta(days=SCHEDULE_HORIZON_DAYS),
                                         duration, ignore_ids=ignore)
        created += c
        conflicts += k
    return created, conflicts, removed

# ── /start и меню ─────────────────────────────────────────────────────────────


@dp.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    if is_tutor(msg.from_user.id):
        await msg.answer("👩‍🏫 Панель преподавателя", reply_markup=tutor_kb())
        return
    lang, kb = menu_for(msg.from_user)
    await msg.answer(WELCOME_TEXT[lang], reply_markup=kb)


def info_kb(lang: str, buttons: list) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=b[0], callback_data=b[1])] for b in buttons]
    rows.append([InlineKeyboardButton(text=L(lang, "⬅️ Главное меню", "⬅️ Main menu"), callback_data="go_main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "go_main_menu")
async def cb_main_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    lang, kb = menu_for(cb.from_user)
    await cb.message.answer(WELCOME_TEXT[lang], reply_markup=kb)
    await cb.answer()

# ── Информационные разделы ────────────────────────────────────────────────────


def _format_kb(lang):
    return info_kb(lang, [
        [L(lang, "💳 Посмотреть стоимость", "💳 View pricing"), "show_pricing"],
        [L(lang, "🌱 Записаться на пробное занятие", "🌱 Apply for trial"), "show_trial"],
    ])


def _pricing_kb(lang):
    return info_kb(lang, [
        [L(lang, "📌 Условия оплаты", "📌 Payment terms"), "show_payment_terms"],
        [L(lang, "📚 Формат занятий", "📚 Lesson format"), "show_format_cb"],
        [L(lang, "🌱 Записаться на пробное занятие", "🌱 Apply for trial"), "show_trial"],
    ])


def _terms_kb(lang):
    return _format_kb(lang)


def _trial_kb(lang):
    return info_kb(lang, [
        [L(lang, "📝 Оставить заявку", "📝 Apply now"), "start_apply"],
        [L(lang, "💳 Стоимость занятий", "💳 Pricing"), "show_pricing"],
    ])


@dp.message(F.text.in_({"📚 Формат занятий", "📚 Lesson format"}))
async def show_format(msg: Message):
    lang = "ru" if "Формат" in msg.text else "en"
    await msg.answer(FORMAT_TEXT[lang], parse_mode="HTML", reply_markup=_format_kb(lang))


@dp.message(F.text.in_({"💳 Стоимость занятий", "💳 Стоимость и оплата", "💳 Pricing", "💳 Pricing & payment"}))
async def show_pricing(msg: Message):
    lang = "ru" if "Стоимость" in msg.text else "en"
    await msg.answer(PRICING_TEXT[lang], parse_mode="HTML", reply_markup=_pricing_kb(lang))


@dp.message(F.text.in_({"📌 Условия оплаты", "📌 Payment terms"}))
async def show_payment_terms(msg: Message):
    lang = "ru" if "Условия" in msg.text else "en"
    await msg.answer(PAYMENT_TERMS_TEXT[lang], parse_mode="HTML", reply_markup=_terms_kb(lang))


@dp.message(F.text.in_({"🌱 Записаться на пробное занятие", "🌱 Apply for a trial lesson"}))
async def show_trial(msg: Message):
    lang = "ru" if "пробное" in msg.text.lower() else "en"
    await msg.answer(TRIAL_INFO_TEXT[lang], parse_mode="HTML", reply_markup=_trial_kb(lang))


def _cb_lang(cb: CallbackQuery) -> str:
    return user_lang(cb.from_user, db.get_student_by_telegram(cb.from_user.id))


@dp.callback_query(F.data == "show_pricing")
async def cb_pricing(cb: CallbackQuery):
    lang = _cb_lang(cb)
    await show(cb, PRICING_TEXT[lang], parse_mode="HTML", reply_markup=_pricing_kb(lang))
    await cb.answer()


@dp.callback_query(F.data == "show_payment_terms")
async def cb_payment_terms(cb: CallbackQuery):
    lang = _cb_lang(cb)
    await show(cb, PAYMENT_TERMS_TEXT[lang], parse_mode="HTML", reply_markup=_terms_kb(lang))
    await cb.answer()


@dp.callback_query(F.data == "show_trial")
async def cb_trial(cb: CallbackQuery):
    lang = _cb_lang(cb)
    await show(cb, TRIAL_INFO_TEXT[lang], parse_mode="HTML", reply_markup=_trial_kb(lang))
    await cb.answer()


@dp.callback_query(F.data == "show_format_cb")
async def cb_format(cb: CallbackQuery):
    lang = _cb_lang(cb)
    await show(cb, FORMAT_TEXT[lang], parse_mode="HTML", reply_markup=_format_kb(lang))
    await cb.answer()

# ── Связь с преподавателем ────────────────────────────────────────────────────


@dp.message(F.text.in_({"💬 Связаться с преподавателем", "💬 Contact teacher"}))
async def show_contact(msg: Message):
    lang = "ru" if "Связаться" in msg.text else "en"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=L(lang, "✍️ Написать сообщение", "✍️ Write a message"), callback_data=f"write_to_teacher_{lang}")],
        [InlineKeyboardButton(text=L(lang, "⬅️ Главное меню", "⬅️ Main menu"), callback_data="go_main_menu")],
    ])
    await msg.answer(CONTACT_TEXT[lang], parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("write_to_teacher"))
async def cb_write_teacher(cb: CallbackQuery, state: FSMContext):
    lang = cb.data.rsplit("_", 1)[-1] if cb.data.count("_") >= 3 else _cb_lang(cb)
    await show(cb, L(lang, "✍️ Напишите ваш вопрос одним сообщением:", "✍️ Write your question in one message:"))
    await state.update_data(lang=lang)
    await state.set_state(ContactTeacher.waiting_message)
    await cb.answer()


@dp.message(ContactTeacher.waiting_message)
async def receive_contact_message(msg: Message, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    user = msg.from_user
    await notify_tutor(f"💬 <b>Сообщение от ученика</b>\n\n👤 {user_link(user.id, user.full_name, user.username)}\n\n"
                       f"📝 {h(msg.text or msg.caption or '(не текст — см. пересланное ниже)')}")
    if not msg.text and TUTOR_ID:
        try:
            await msg.forward(TUTOR_ID)
        except Exception:
            pass
    await state.clear()
    _, kb = menu_for(user)
    await msg.answer(L(lang, "Сообщение отправлено 🌿\n\nПреподаватель ответит вам при первой возможности.",
                       "Message sent 🌿\n\nThe teacher will reply at the earliest opportunity."), reply_markup=kb)

# ── Заявка нового ученика (пробное занятие) ───────────────────────────────────


async def start_apply_flow(target: Message | CallbackQuery, state: FSMContext, lang: str):
    student = db.get_student_by_telegram(target.from_user.id)
    if student:
        # Существующий ученик → запись на занятие
        await start_book_lesson(target, state, student, user_lang(target.from_user, student))
        return
    if db.get_pending_application(target.from_user.id):
        await show(target, L(lang, "⏳ Ваша заявка уже на рассмотрении. Преподаватель скоро свяжется с вами.",
                             "⏳ Your application is already being reviewed. The teacher will contact you soon."))
        if isinstance(target, CallbackQuery):
            await target.answer()
        return
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang_ru"),
        InlineKeyboardButton(text="🇺🇸 English", callback_data="lang_en"),
    ]])
    await show(target, "Выберите язык / Choose language:", reply_markup=kb)
    if isinstance(target, CallbackQuery):
        await target.answer()
    await state.set_state(ApplyForm.lang)


@dp.message(Command("apply"))
@dp.message(F.text.in_({"📝 Записаться на занятия", "📝 Apply for lessons"}))
async def cmd_apply(msg: Message, state: FSMContext):
    await start_apply_flow(msg, state, get_lang(msg.from_user))


@dp.callback_query(F.data == "start_apply")
async def cb_start_apply(cb: CallbackQuery, state: FSMContext):
    await start_apply_flow(cb, state, get_lang(cb.from_user))


@dp.callback_query(ApplyForm.lang, F.data.startswith("lang_"))
async def apply_lang(cb: CallbackQuery, state: FSMContext):
    lang = cb.data.split("_")[1]
    await state.update_data(lang=lang)
    await cb.message.edit_text(t(lang, "ask_name"))
    await state.set_state(ApplyForm.name)
    await cb.answer()


async def _need_text(msg: Message, lang: str) -> bool:
    if msg.text and msg.text.strip():
        return True
    await msg.answer(L(lang, "Пожалуйста, ответьте текстом.", "Please reply with text."))
    return False


@dp.message(ApplyForm.name)
async def apply_name(msg: Message, state: FSMContext):
    lang = (await state.get_data()).get("lang", "ru")
    if not await _need_text(msg, lang):
        return
    await state.update_data(name=msg.text.strip()[:100])
    await msg.answer(t(lang, "ask_level"))
    await state.set_state(ApplyForm.level)


@dp.message(ApplyForm.level)
async def apply_level(msg: Message, state: FSMContext):
    lang = (await state.get_data()).get("lang", "ru")
    if not await _need_text(msg, lang):
        return
    await state.update_data(level=msg.text.strip()[:100])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t(lang, "freq_2x"), callback_data="freq_2x"),
        InlineKeyboardButton(text=t(lang, "freq_3x"), callback_data="freq_3x"),
    ]])
    await msg.answer(t(lang, "ask_frequency"), reply_markup=kb)
    await state.set_state(ApplyForm.frequency)


@dp.callback_query(ApplyForm.frequency, F.data.startswith("freq_"))
async def apply_freq(cb: CallbackQuery, state: FSMContext):
    lang = (await state.get_data()).get("lang", "ru")
    await state.update_data(frequency=cb.data.split("_")[1])
    await cb.message.edit_text(t(lang, "ask_time"))
    await state.set_state(ApplyForm.wishes)
    await cb.answer()


@dp.message(ApplyForm.wishes)
async def apply_wishes(msg: Message, state: FSMContext):
    lang = (await state.get_data()).get("lang", "ru")
    if not await _need_text(msg, lang):
        return
    await state.update_data(wishes=msg.text.strip()[:500])
    if msg.from_user.username:
        # username уже известен из Telegram — не спрашиваем
        await state.update_data(username=msg.from_user.username)
        await msg.answer(t(lang, "ask_message"))
        await state.set_state(ApplyForm.message)
        return
    await msg.answer(L(lang,
                       "Укажите ваш Telegram username (например @username), чтобы преподаватель мог написать вам.\n"
                       "Если username нет — напишите «нет».",
                       "Please share your Telegram username (e.g. @username) so the teacher can contact you.\n"
                       "If you don't have one, write «no»."))
    await state.set_state(ApplyForm.username)


@dp.message(ApplyForm.username)
async def apply_username(msg: Message, state: FSMContext):
    lang = (await state.get_data()).get("lang", "ru")
    if not await _need_text(msg, lang):
        return
    raw = msg.text.strip().lstrip("@")
    username = raw if USERNAME_RE.match(raw) else None
    await state.update_data(username=username)
    await msg.answer(t(lang, "ask_message"))
    await state.set_state(ApplyForm.message)


@dp.message(ApplyForm.message)
async def apply_done(msg: Message, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    if not await _need_text(msg, lang):
        return
    text = msg.text.strip()
    extra = None if text.lower() in ("нет", "no", "-", "—") else text[:1000]
    tg_username = data.get("username")
    try:
        app = db.create_application({
            "telegram_id": msg.from_user.id,
            "name": data.get("name", msg.from_user.full_name),
            "level": data.get("level"),
            "frequency": data.get("frequency"),
            "preferred_time": data.get("wishes"),
            "message": extra,
            "lang": lang,
            "status": "new",
            "kind": "trial",
            "username": tg_username,
        })
    except Exception as e:
        log.error("create_application failed: %s", e)
        await msg.answer(L(lang, "😔 Не удалось отправить заявку. Попробуйте позже или напишите преподавателю.",
                           "😔 Could not send the application. Please try again later or contact the teacher."))
        await state.clear()
        return
    await state.clear()
    await msg.answer(t(lang, "applied"), reply_markup=new_user_kb(lang, has_pending=True))

    freq_label = {"2x": "2 раза/нед", "3x": "3 раза/нед"}.get(data.get("frequency", ""), "—")
    notif = (
        f"📬 <b>Новая заявка на пробное занятие!</b>\n\n"
        f"👤 {h(data.get('name', ''))}\n"
        f"📊 Уровень: {h(data.get('level') or '—')}\n"
        f"📅 Частота: {freq_label}\n"
        f"⏰ Удобное время: {h(data.get('wishes') or '—')}\n"
        f"💬 {h(extra or '—')}\n"
        f"🌐 {'🇷🇺' if lang == 'ru' else '🇺🇸'}\n"
        f"✉️ {user_link(msg.from_user.id, msg.from_user.full_name, tg_username)}"
    )
    buttons = [
        [InlineKeyboardButton(text="✅ Утвердить и составить расписание", callback_data=f"pickapp_{app['id']}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rejapp_{app['id']}")],
    ]
    if tg_username:
        buttons.append([InlineKeyboardButton(text=f"✉️ Написать @{tg_username}", url=f"https://t.me/{tg_username}")])
    await notify_tutor(notif, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

# ── Запись на занятие (существующий ученик) ───────────────────────────────────


async def start_book_lesson(target: Message | CallbackQuery, state: FSMContext, student: dict, lang: str,
                            keep_selection: bool = False):
    data = await state.get_data() if keep_selection else {}
    selected = data.get("selected_slots", [])
    available = available_dates(extra_busy=[(s["date"], s["time"]) for s in selected])
    if not available:
        text = L(lang, "К сожалению, в ближайший месяц свободных окон нет.\n\nОтправить запрос преподавателю?",
                 "Unfortunately, there are no available slots in the next month.\n\nSend a request to the teacher?")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=L(lang, "📩 Отправить запрос", "📩 Send request"), callback_data="book_no_slots_request"),
            InlineKeyboardButton(text=L(lang, "❌ Отмена", "❌ Cancel"), callback_data="book_cancel"),
        ]])
        if selected:
            kb.inline_keyboard.insert(0, [InlineKeyboardButton(
                text=L(lang, f"✅ Отправить выбранное ({len(selected)})", f"✅ Send selected ({len(selected)})"),
                callback_data="book_confirm")])
            await state.set_state(BookLesson.more_or_done)
        await show(target, text, reply_markup=kb)
        if isinstance(target, CallbackQuery):
            await target.answer()
        return

    if not keep_selection:
        await state.clear()
    await state.update_data(student_id=student["id"], student_name=student["name"], lang=lang,
                            selected_slots=selected)
    text = L(lang,
             f"📅 <b>Выберите дату занятия</b>\n\nЗапись доступна минимум за {MIN_BOOKING_DAYS_AHEAD} дня и не более чем на месяц вперёд.",
             f"📅 <b>Choose a lesson date</b>\n\nBooking is available at least {MIN_BOOKING_DAYS_AHEAD} days in advance, up to 1 month ahead.")
    await show(target, text, parse_mode="HTML", reply_markup=dates_keyboard(available, "bookdate_", lang, "book_cancel"))
    if isinstance(target, CallbackQuery):
        await target.answer()
    await state.set_state(BookLesson.date_select)


@dp.message(F.text.in_(BTN["book"]))
async def cmd_book_lesson(msg: Message, state: FSMContext):
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    if not student:
        await msg.answer(L(lang, "Вы ещё не зарегистрированы. Оставьте заявку на пробное занятие 🌱",
                           "You are not registered yet. Please apply for a trial lesson 🌱"),
                         reply_markup=new_user_kb(lang))
        return
    await start_book_lesson(msg, state, student, lang)


@dp.callback_query(BookLesson.date_select, F.data.startswith("bookdate_"))
async def book_date_selected(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    selected_date = date.fromisoformat(cb.data.replace("bookdate_", ""))
    selected = data.get("selected_slots", [])
    slots = free_slots_on(selected_date, extra_busy=[(s["date"], s["time"]) for s in selected])
    if not slots:
        await cb.answer(L(lang, "На эту дату свободного времени уже нет. Выберите другую дату.",
                          "No free time left on this date. Please choose another."), show_alert=True)
        return
    await state.update_data(selected_date=selected_date.isoformat())
    await cb.message.edit_text(
        L(lang, f"📅 <b>{date_label(selected_date, lang)}</b>\n\nВыберите удобное время:",
          f"📅 <b>{date_label(selected_date, lang)}</b>\n\nChoose a time:"),
        parse_mode="HTML", reply_markup=times_keyboard(slots, "booktime_", lang, "book_back_to_dates", "book_cancel"))
    await state.set_state(BookLesson.time_select)
    await cb.answer()


@dp.callback_query(BookLesson.time_select, F.data == "book_back_to_dates")
@dp.callback_query(BookLesson.more_or_done, F.data == "book_add_more")
async def book_back_to_dates(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    student = db.get_student_by_telegram(cb.from_user.id)
    if not student:
        await state.clear()
        await cb.answer()
        return
    await start_book_lesson(cb, state, student, data.get("lang", "ru"), keep_selection=True)


@dp.callback_query(BookLesson.time_select, F.data.startswith("booktime_"))
async def book_time_selected(cb: CallbackQuery, state: FSMContext):
    time_str = cb.data.replace("booktime_", "")
    data = await state.get_data()
    lang = data.get("lang", "ru")
    selected_date = date.fromisoformat(data["selected_date"])
    selected = data.get("selected_slots", [])
    if time_str not in free_slots_on(selected_date, extra_busy=[(s["date"], s["time"]) for s in selected]):
        await cb.answer(L(lang, "Это время уже занято. Выберите другое.", "This time is no longer available."),
                        show_alert=True)
        return

    selected.append({"date": selected_date.isoformat(), "time": time_str})
    await state.update_data(selected_slots=selected)
    lines = "\n".join(f"  • {date_label(date.fromisoformat(s['date']), lang)} {s['time']}" for s in selected)
    added = f"{date_label(selected_date, lang)} {time_str}"
    text = L(lang,
             f"✅ Добавлено: <b>{added}</b>\n\n📋 <b>Выбранные занятия ({len(selected)}):</b>\n{lines}\n\n"
             f"Добавить ещё занятие или отправить запрос?",
             f"✅ Added: <b>{added}</b>\n\n📋 <b>Selected lessons ({len(selected)}):</b>\n{lines}\n\n"
             f"Add another lesson or send the request?")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=L(lang, "➕ Добавить ещё занятие", "➕ Add another lesson"), callback_data="book_add_more")],
        [InlineKeyboardButton(text=L(lang, f"✅ Отправить запрос ({len(selected)})", f"✅ Send request ({len(selected)})"),
                              callback_data="book_confirm")],
        cancel_btn(lang, "book_cancel"),
    ])
    await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await state.set_state(BookLesson.more_or_done)
    await cb.answer()


@dp.callback_query(BookLesson.more_or_done, F.data == "book_confirm")
async def book_confirmed(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    student_id, student_name = data["student_id"], data["student_name"]
    selected = data.get("selected_slots", [])

    # Финальная проверка: каждое время ещё свободно (и не пересекается с другими выбранными)
    valid, invalid = [], []
    for slot in selected:
        free = free_slots_on(date.fromisoformat(slot["date"]), extra_busy=[(s["date"], s["time"]) for s in valid])
        (valid if slot["time"] in free else invalid).append(slot)

    if not valid:
        await state.clear()
        await cb.message.edit_text(L(lang, "😔 Все выбранные окна уже заняты. Попробуйте выбрать другое время.",
                                     "😔 All selected slots are already taken. Please choose another time."))
        await cb.answer()
        return

    lines, buttons = [], []
    for slot in valid:
        d = date.fromisoformat(slot["date"])
        try:
            app = db.create_application({
                "telegram_id": cb.from_user.id, "name": student_name, "kind": "lesson",
                "student_id": student_id, "session_date": slot["date"], "session_time": slot["time"],
                "preferred_time": f"{slot['date']} {slot['time']}", "lang": lang, "status": "new",
                "username": cb.from_user.username,
            })
        except Exception as e:
            log.error("lesson request create failed: %s", e)
            invalid.append(slot)
            continue
        req = app["id"].replace("-", "")
        lines.append(f"  📅 {date_label(d, lang)} ⏰ {slot['time']}")
        buttons.append([
            InlineKeyboardButton(text=f"✅ {date_label(d)} {slot['time']}", callback_data=f"apl_{req}"),
            InlineKeyboardButton(text="❌", callback_data=f"rjl_{req}"),
        ])
    await state.clear()

    warn = L(lang, "\n\n⚠️ Часть выбранного времени уже занята и не была отправлена.",
             "\n\n⚠️ Some of the selected times were already taken and were not sent.") if invalid else ""
    await cb.message.edit_text(L(lang,
                                 f"✅ Запрос отправлен!\n\n📋 Занятия ({len(lines)}):\n" + "\n".join(lines) + warn +
                                 "\n\nОжидайте подтверждения от преподавателя.",
                                 f"✅ Request sent!\n\n📋 Lessons ({len(lines)}):\n" + "\n".join(lines) + warn +
                                 "\n\nPlease wait for the teacher's confirmation."))
    if lines:
        tutor_lines = "\n".join(f"  📅 {date_label(date.fromisoformat(s['date']))} ⏰ {s['time']}" for s in valid
                                if s not in invalid)
        await notify_tutor(f"📬 <b>Запрос на занятия ({len(lines)})</b>\n\n"
                           f"👤 {user_link(cb.from_user.id, student_name, cb.from_user.username)}\n{tutor_lines}",
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await cb.answer()


@dp.callback_query(F.data == "book_cancel")
async def book_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    lang = _cb_lang(cb)
    await cb.message.edit_text(L(lang, "Отменено.", "Cancelled."))
    await cb.answer()


@dp.callback_query(F.data == "book_no_slots_request")
async def book_no_slots_request(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    student = db.get_student_by_telegram(cb.from_user.id)
    lang = user_lang(cb.from_user, student)
    name = student["name"] if student else cb.from_user.full_name
    await notify_tutor(f"📩 <b>Ученик хочет записаться, но свободных окон нет</b>\n\n"
                       f"👤 {user_link(cb.from_user.id, name, cb.from_user.username)}\n\n"
                       f"Откройте окна в веб-панели (Расписание) или напишите ученику.")
    await cb.message.edit_text(L(lang, "📩 Запрос отправлен преподавателю. Он свяжется с вами, чтобы подобрать время.",
                                 "📩 Request sent. The teacher will contact you to find a time."))
    await cb.answer()

# ── Подтверждение / отклонение запроса на занятие преподавателем ─────────────


async def mark_request_done(cb: CallbackQuery, req_id: str, line: str) -> None:
    """Убирает из сообщения только строку с кнопками этого запроса (остальные остаются)."""
    old = cb.message.reply_markup.inline_keyboard if cb.message.reply_markup else []
    rows = [row for row in old if not any(req_id in (b.callback_data or "") for b in row)]
    text = (cb.message.html_text or "") + "\n" + line
    try:
        await cb.message.edit_text(text, parse_mode="HTML",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
    except Exception as e:
        log.warning("edit tutor message failed: %s", e)


def _lesson_request_fields(app: dict) -> tuple[str | None, str | None, str | None]:
    """(student_id, 'YYYY-MM-DD', 'HH:MM') — поддерживает и старый формат заявок."""
    student_id = app.get("student_id") or (app.get("message") if logic.is_lesson_request(app) else None)
    parts = (app.get("preferred_time") or "").split()
    ld = app.get("session_date") or (parts[0] if parts else None)
    lt = logic.normalize_time(app.get("session_time") or (parts[1] if len(parts) > 1 else app.get("frequency")))
    return student_id, ld, lt


def _fallback_confirm(app: dict, student_id: str, ld: str, lt: str, session_id: str, duration: int) -> dict:
    """Если RPC-функции нет в базе (schema.sql не запущен) — та же проверка в Python."""
    st = logic.time_to_min(lt)
    for s in db.get_sessions_for_date(date.fromisoformat(ld)):
        other = logic.normalize_time(s.get("time"))
        if other and logic.overlaps(st, st + duration, logic.time_to_min(other), logic.time_to_min(other) + duration):
            return {"ok": False, "reason": "time_conflict"}
    db.add_session({"id": session_id, "student_id": student_id, "date": ld, "time": lt})
    db.update_application(app["id"], "approved")
    return {"ok": True}


@dp.callback_query(F.data.startswith("apl_"))
async def approve_lesson_request(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    req_id = cb.data.replace("apl_", "")
    app = db.get_application(req_id)
    if not app:
        await cb.answer("Заявка не найдена", show_alert=True)
        return
    if app.get("status") != "new":
        await mark_request_done(cb, req_id, f"ℹ️ {h(app['name'])}: запрос уже обработан ({app.get('status')}).")
        await cb.answer()
        return

    student_id, ld, lt = _lesson_request_fields(app)
    try:
        lesson_date = date.fromisoformat(ld)
    except Exception:
        lesson_date = None
    if not (student_id and lesson_date and lt):
        await cb.answer("В заявке нет корректной даты/времени", show_alert=True)
        return

    duration = logic.lesson_duration_min(db.get_tutor_store())
    session_id = str(uuid.uuid4())
    try:
        try:
            result = db.confirm_lesson_atomic(app["id"], student_id, ld, lt, session_id, duration)
        except RpcMissing:
            log.warning("RPC confirm_lesson не найдена — запустите schema.sql. Использую запасной вариант.")
            result = _fallback_confirm(app, student_id, ld, lt, session_id, duration)
    except Exception as e:
        log.error("approve_lesson error: %s", e)
        await cb.answer(f"Ошибка при создании занятия: {e}"[:190], show_alert=True)
        return

    if not result.get("ok"):
        reason = result.get("reason", "unknown")
        if reason == "already_processed":
            await mark_request_done(cb, req_id, f"ℹ️ {h(app['name'])}: запрос уже обработан.")
            await cb.answer()
        elif reason == "time_conflict":
            await cb.answer(f"{lt} {fmt_date(lesson_date)} уже занято другим занятием!", show_alert=True)
        else:
            await cb.answer(f"Не удалось подтвердить: {reason}"[:190], show_alert=True)
        return

    await mark_request_done(cb, req_id, f"✅ Подтверждено: {h(app['name'])} — {date_label(lesson_date)} {lt}")
    lang = app.get("lang", "ru")
    await safe_send(app["telegram_id"], t(lang, "lesson_confirmed", date=date_label(lesson_date, lang), time=lt))
    await cb.answer("Подтверждено ✅")


@dp.callback_query(F.data.startswith("rjl_"))
async def reject_lesson_request(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    req_id = cb.data.replace("rjl_", "")
    app = db.get_application(req_id)
    if not app:
        await cb.answer("Заявка не найдена", show_alert=True)
        return
    if app.get("status") != "new":
        await mark_request_done(cb, req_id, f"ℹ️ {h(app['name'])}: запрос уже обработан ({app.get('status')}).")
        await cb.answer()
        return
    db.update_application(app["id"], "rejected")
    _, ld, lt = _lesson_request_fields(app)
    await mark_request_done(cb, req_id, f"❌ Отклонено: {h(app['name'])} — {h(ld or '')} {h(lt or '')}")
    lang = app.get("lang", "ru")
    when = f" ({date_label(date.fromisoformat(ld), lang)} {lt})" if ld and lt else ""
    await safe_send(app["telegram_id"], L(lang,
        f"😔 К сожалению, преподаватель не может провести занятие в это время{when}.\n\nПопробуйте выбрать другое время.",
        f"😔 Unfortunately, the teacher is not available at the requested time{when}.\n\nPlease try a different time."))
    await cb.answer()

# ── Занятия и баланс ученика ──────────────────────────────────────────────────


@dp.message(F.text.in_(BTN["next_lesson"]))
@dp.message(Command("schedule"))
async def cmd_schedule(msg: Message):
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    if not student:
        await msg.answer(L(lang, "Вы ещё не зарегистрированы. Оставьте заявку на пробное занятие 🌱",
                           "You are not registered yet. Please apply for a trial lesson 🌱"))
        return
    days = DAYS_RU if lang == "ru" else DAYS_EN
    lines = []
    sched = db.get_student_schedule(student["id"])
    if sched:
        lines.append(L(lang, "📅 <b>Ваше расписание:</b>", "📅 <b>Your schedule:</b>"))
        lines += [f"  {days[int(r['dow'])]} — {h(str(r['time']))}" for r in sched]
        lines.append("")
    upcoming = db.get_upcoming_sessions_for_student(student["id"])
    if upcoming:
        lines.append(L(lang, "<b>Ближайшие занятия:</b>", "<b>Upcoming lessons:</b>"))
        for s in upcoming[:5]:
            tm = f" {L(lang, 'в', 'at')} {s['time']}" if s.get("time") else ""
            lines.append(f"• {date_label(to_date(s['date']), lang)}{tm}")
    else:
        lines.append(L(lang, "📅 Ближайших занятий нет.", "📅 No upcoming lessons."))
    await msg.answer("\n".join(lines), parse_mode="HTML",
                     reply_markup=student_kb(lang, has_upcoming=bool(upcoming)))


@dp.message(F.text.in_(BTN["balance"]))
@dp.message(Command("payment"))
async def cmd_payment(msg: Message):
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    if not student:
        await msg.answer(L(lang, "Вы ещё не зарегистрированы.", "You are not registered yet."))
        return
    debt = db.get_student_debt(student)
    if debt == 0:
        await msg.answer(L(lang, "✅ Оплата в порядке, задолженности нет!", "✅ All paid, no outstanding balance!"))
        return
    await msg.answer(L(lang,
                       f"💳 Задолженность: <b>{fmt_krw(debt)}</b>\n\nПожалуйста, оплатите при возможности.\n\n🏦 {PAYMENT_DETAILS}",
                       f"💳 Outstanding balance: <b>{fmt_krw(debt)}</b>\n\nPlease pay when you can.\n\n🏦 {PAYMENT_DETAILS}"),
                     parse_mode="HTML")

# ── Привязка существующего ученика (с подтверждением преподавателя) ──────────


@dp.message(Command("link"))
async def cmd_link(msg: Message):
    lang = get_lang(msg.from_user)
    student = db.get_student_by_telegram(msg.from_user.id)
    if student:
        await msg.answer(L(lang, f"Вы уже привязаны как {student['name']} ✅",
                           f"You are already linked as {student['name']} ✅"))
        return
    parts = (msg.text or "").strip().split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer(L(lang, "Напишите команду с вашим именем, как его записал преподаватель:\n<code>/link Екатерина</code>",
                           "Send the command with your name as the teacher wrote it:\n<code>/link Kate</code>"),
                         parse_mode="HTML")
        return
    search = parts[1].strip().lower()
    found = [s for s in db.get_all_students() if search in s["name"].lower() and not s.get("telegram_id")]
    if not found:
        await msg.answer(L(lang, f"Ученик «{h(parts[1])}» не найден (или уже привязан).\n\nПроверьте написание или оставьте заявку: /apply",
                           f"Student «{h(parts[1])}» not found (or already linked).\n\nCheck the spelling or apply: /apply"),
                         parse_mode="HTML")
        return
    if len(found) > 1:
        names = "\n".join(f"• {h(s['name'])}" for s in found)
        await msg.answer(L(lang, f"Найдено несколько:\n{names}\n\nУточните полное имя.",
                           f"Several matches:\n{names}\n\nPlease use your full name."), parse_mode="HTML")
        return
    student = found[0]
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Привязать", callback_data=f"lnkok_{student['id']}_{msg.from_user.id}"),
        InlineKeyboardButton(text="❌ Нет", callback_data=f"lnkno_{msg.from_user.id}"),
    ]])
    await notify_tutor(f"🔗 <b>Запрос на привязку аккаунта</b>\n\n"
                       f"Пользователь {user_link(msg.from_user.id, msg.from_user.full_name, msg.from_user.username)}\n"
                       f"хочет привязаться как ученик <b>{h(student['name'])}</b>.", reply_markup=kb)
    await msg.answer(L(lang, "📩 Запрос отправлен преподавателю. После подтверждения вы получите сообщение.",
                       "📩 Request sent to the teacher. You will get a message once it is confirmed."))


@dp.callback_query(F.data.startswith("lnkok_"))
async def link_approve(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    _, student_id, tg_id = cb.data.split("_", 2)
    student = db.get_student(student_id)
    if not student:
        await cb.answer("Ученик не найден", show_alert=True)
        return
    if student.get("telegram_id"):
        await cb.message.edit_text(f"ℹ️ {h(student['name'])} уже привязан(а) к Telegram.", parse_mode="HTML")
        await cb.answer()
        return
    try:
        db.update_student(student_id, {"telegram_id": int(tg_id)})
    except Exception as e:
        await cb.answer(f"Ошибка: {e}"[:190], show_alert=True)
        return
    await cb.message.edit_text(f"✅ {h(student['name'])} привязан(а) к Telegram.", parse_mode="HTML")
    lang = student.get("telegram_lang") or "ru"
    upcoming = db.get_upcoming_sessions_for_student(student_id)
    await safe_send(int(tg_id), L(lang, f"✅ Готово! Вы привязаны как {student['name']}.",
                                  f"✅ Done! You are linked as {student['name']}."),
                    reply_markup=student_kb(lang, has_upcoming=bool(upcoming)))
    await cb.answer()


@dp.callback_query(F.data.startswith("lnkno_"))
async def link_reject(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    tg_id = int(cb.data.split("_", 1)[1])
    await cb.message.edit_text("❌ Привязка отклонена.")
    await safe_send(tg_id, "😔 Преподаватель не подтвердил привязку. / The teacher did not confirm the link.")
    await cb.answer()

# ── Отзыв заявки учеником ─────────────────────────────────────────────────────


@dp.message(F.text.in_(BTN["cancel_app"]))
async def cancel_own_application(msg: Message):
    lang = get_lang(msg.from_user)
    if db.get_student_by_telegram(msg.from_user.id):
        await msg.answer(L(lang, "Вы уже наш ученик 🙂", "You are already our student 🙂"))
        return
    pending = db.get_pending_application(msg.from_user.id)
    if not pending:
        await msg.answer(L(lang, "У вас нет активных заявок.", "No active applications."), reply_markup=new_user_kb(lang))
        return
    lang = pending.get("lang") or lang
    db.update_application(pending["id"], "cancelled")
    await msg.answer(L(lang, "🚫 Заявка отозвана.\n\nВы можете подать новую заявку в любое время.",
                       "🚫 Application cancelled.\n\nYou can apply again at any time."), reply_markup=new_user_kb(lang))
    await notify_tutor(f"🚫 <b>Ученик отозвал заявку</b>\n\n👤 {h(pending['name'])}")

# ── Панель преподавателя: расписание ──────────────────────────────────────────


@dp.message(Command("schedule_set"))
@dp.message(F.text == "📅 Расписание")
async def cmd_schedule_menu(msg: Message, state: FSMContext):
    if not is_tutor(msg.from_user.id):
        return
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗓 Занятия на эту неделю", callback_data="smenu_week_0")],
        [InlineKeyboardButton(text="🗓 Занятия на следующую неделю", callback_data="smenu_week_1")],
        [InlineKeyboardButton(text="📋 Постоянное расписание учеников", callback_data="smenu_list")],
        [InlineKeyboardButton(text="✏️ Изменить расписание ученика", callback_data="smenu_edit")],
        [InlineKeyboardButton(text="➕ Утвердить расписание новому ученику", callback_data="smenu_new")],
    ])
    await msg.answer("📅 <b>Расписание</b>", parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("smenu_week_"))
async def smenu_week(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    today = today_seoul()
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=int(cb.data.rsplit("_", 1)[1]))
    sunday = monday + timedelta(days=6)
    names = {s["id"]: s["name"] for s in db.get_all_students()}
    sessions = db.get_sessions_between(monday, sunday)
    if not sessions:
        await cb.message.edit_text(f"📅 {monday.strftime('%d.%m')}–{sunday.strftime('%d.%m')}: занятий не запланировано.")
        return await cb.answer()
    lines = [f"📅 <b>Занятия {monday.strftime('%d.%m')}–{sunday.strftime('%d.%m')}</b>\n"]
    for i in range(7):
        day = monday + timedelta(days=i)
        day_s = sorted((s for s in sessions if str(s["date"])[:10] == day.isoformat()), key=lambda x: x.get("time") or "")
        if not day_s:
            continue
        lines.append(f"{'🔵 ' if day == today else ''}<b>{date_label(day)}</b>")
        for s in day_s:
            lines.append(f"  👤 {h(names.get(s['student_id'], '?'))} {s.get('time') or ''}{' ✓' if s.get('held') else ''}")
        lines.append("")
    await cb.message.edit_text("\n".join(lines), parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "smenu_list")
async def smenu_list(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    students = db.get_all_students()
    if not students:
        return await cb.answer("Учеников нет", show_alert=True)
    schedules: dict[str, list] = {}
    for r in db.get_all_schedules():
        schedules.setdefault(r["student_id"], []).append(r)
    lines = ["👥 <b>Постоянное расписание:</b>\n"]
    for s in students:
        sched = sorted(schedules.get(s["id"], []), key=lambda r: int(r["dow"]))
        sched_str = ", ".join(f"{DAYS_RU[int(r['dow'])]} {r['time']}" for r in sched) if sched else "— не задано"
        lines.append(f"👤 <b>{h(s['name'])}</b>\n   📅 {h(sched_str)}\n")
    await cb.message.edit_text("\n".join(lines), parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "smenu_edit")
async def smenu_edit(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    students = db.get_all_students()
    if not students:
        return await cb.answer("Учеников нет", show_alert=True)
    buttons = [[InlineKeyboardButton(text=f"👤 {s['name']}", callback_data=f"sedit_{s['id']}")] for s in students]
    buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data="sedit_cancel")])
    await cb.message.edit_text("✏️ <b>Выбери ученика:</b>", parse_mode="HTML",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await cb.answer()


@dp.callback_query(F.data == "smenu_new")
async def smenu_new(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    apps = [a for a in db.get_new_applications() if not logic.is_lesson_request(a)]
    if not apps:
        await cb.message.edit_text("📭 Нет новых заявок от новых учеников.")
        return await cb.answer()
    freq = {"2x": "2×/нед", "3x": "3×/нед"}
    buttons = [[InlineKeyboardButton(text=f"✅ {a['name']} ({freq.get(a.get('frequency') or '', '?')})",
                                     callback_data=f"pickapp_{a['id']}")] for a in apps]
    await cb.message.edit_text("📋 <b>Новые ученики:</b>", parse_mode="HTML",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await cb.answer()


@dp.callback_query(F.data == "sedit_cancel")
async def sedit_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("Отменено.")
    await cb.answer()


@dp.callback_query(F.data.startswith("sedit_"))
async def sedit_student(cb: CallbackQuery, state: FSMContext):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    student = db.get_student(cb.data.replace("sedit_", ""))
    if not student:
        return await cb.answer("Ученик не найден", show_alert=True)
    sched = db.get_student_schedule(student["id"])
    current = "\n".join(f"  {DAYS_RU[int(r['dow'])]} — {r['time']}" for r in sched) if sched else "  — не задано"
    await state.clear()
    await state.update_data(edit_student_id=student["id"], app={"name": student["name"]}, app_id=None,
                            selected_days=[int(r["dow"]) for r in sched], frequency=student.get("frequency", "2x"))
    await cb.message.edit_text(
        f"✏️ <b>{h(student['name'])}</b>\n\nТекущее расписание:\n{h(current)}\n\nВыбери <b>дни недели</b>:",
        parse_mode="HTML", reply_markup=days_kb([int(r["dow"]) for r in sched]))
    await state.set_state(ScheduleSetup.days)
    await cb.answer()

# ── Утверждение нового ученика: частота → дни → время → бесплатные → оплата ──


@dp.callback_query(F.data.startswith("pickapp_"))
async def pick_application(cb: CallbackQuery, state: FSMContext):
    if not is_tutor(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    app = db.get_application(cb.data.replace("pickapp_", ""))
    if not app:
        return await cb.answer("Заявка не найдена", show_alert=True)
    if app.get("status") != "new":
        return await cb.answer(f"Заявка уже обработана ({app.get('status')})", show_alert=True)
    await state.clear()
    await state.update_data(app_id=app["id"], app=app, selected_days=[], edit_student_id=None)
    freq = {"2x": "2 раза/нед", "3x": "3 раза/нед"}.get(app.get("frequency") or "", "—")
    await cb.message.answer(
        f"👤 <b>{h(app['name'])}</b>\n📊 {h(app.get('level') or '—')} · {freq}\n⏰ {h(app.get('preferred_time') or '—')}\n\n"
        f"<b>Частота занятий:</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="2 раза в неделю", callback_data="tfreq_2x"),
            InlineKeyboardButton(text="3 раза в неделю", callback_data="tfreq_3x"),
        ]]))
    await state.set_state(ScheduleSetup.frequency)
    await cb.answer()


@dp.callback_query(ScheduleSetup.frequency, F.data.startswith("tfreq_"))
async def confirm_freq(cb: CallbackQuery, state: FSMContext):
    await state.update_data(frequency=cb.data.replace("tfreq_", ""), selected_days=[])
    await cb.message.edit_text("📆 <b>Выбери дни недели:</b>", parse_mode="HTML", reply_markup=days_kb([]))
    await state.set_state(ScheduleSetup.days)
    await cb.answer()


@dp.callback_query(ScheduleSetup.days, F.data.startswith("tday_"))
async def toggle_day(cb: CallbackQuery, state: FSMContext):
    idx = int(cb.data.replace("tday_", ""))
    selected = (await state.get_data()).get("selected_days", [])
    selected.remove(idx) if idx in selected else selected.append(idx)
    await state.update_data(selected_days=selected)
    await cb.message.edit_reply_markup(reply_markup=days_kb(selected))
    await cb.answer()


@dp.callback_query(ScheduleSetup.days, F.data == "tdays_done")
async def days_done(cb: CallbackQuery, state: FSMContext):
    selected = sorted((await state.get_data()).get("selected_days", []))
    if not selected:
        return await cb.answer("Выбери хотя бы один день!", show_alert=True)
    await state.update_data(selected_days=selected, day_times={}, time_day_idx=0)
    await cb.message.edit_text(f"⏰ <b>Время для {DAYS_RU[selected[0]]}?</b>\n\nНапример: <code>11:00</code>",
                               parse_mode="HTML")
    await state.set_state(ScheduleSetup.day_times)
    await cb.answer()


def _sched_lines(day_times: dict) -> str:
    return "\n".join(f"  {DAYS_RU[int(d)]} — {tm}" for d, tm in sorted(day_times.items(), key=lambda x: int(x[0])))


async def _show_sched_confirm(target: Message | CallbackQuery, state: FSMContext):
    data = await state.get_data()
    day_times = data.get("day_times", {})
    today = today_seoul()
    planned = logic.schedule_dates(day_times, today, today + timedelta(days=SCHEDULE_HORIZON_DAYS))
    if data.get("edit_student_id"):
        extra = "Будущие непроведённые занятия по старому расписанию будут заменены новыми.\n"
    else:
        extra = (f"📅 {({'2x': '2 раза/нед', '3x': '3 раза/нед'}).get(data.get('frequency'), '')}\n"
                 f"🎁 Бесплатных: {f'{FREE_LESSONS_COUNT} занятий' if data.get('has_free') else 'нет'}\n"
                 f"💳 Оплата: {'помесячно' if data.get('payment_type') == 'monthly' else 'по занятиям'}\n")
    await show(target,
               f"📋 <b>Подтверди расписание:</b>\n\n👤 {h(data['app']['name'])}\n{extra}"
               f"📆 Дни и время:\n{_sched_lines(day_times)}\n"
               f"📆 Будет создано занятий на {SCHEDULE_HORIZON_DAYS} дней вперёд: <b>до {len(planned)}</b>\n"
               f"(дальше бот продлевает расписание автоматически)\n\nВсё верно?",
               parse_mode="HTML",
               reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                   InlineKeyboardButton(text="✅ Подтвердить", callback_data="sched_confirm"),
                   InlineKeyboardButton(text="✏️ Изменить", callback_data="sched_restart"),
               ], [InlineKeyboardButton(text="❌ Отмена", callback_data="sedit_cancel")]]))
    await state.set_state(ScheduleSetup.confirm)


@dp.message(ScheduleSetup.day_times)
async def confirm_day_time(msg: Message, state: FSMContext):
    data = await state.get_data()
    selected = data["selected_days"]
    idx = data.get("time_day_idx", 0)
    tm = logic.normalize_time(msg.text)
    if not tm:
        await msg.answer("⚠️ Не понял время. Напиши в формате <code>ЧЧ:ММ</code>, например <code>11:00</code>.\n"
                         "(Отменить настройку — /start)",
                         parse_mode="HTML")
        return
    day_times = data.get("day_times", {})
    day_times[str(selected[idx])] = tm
    await state.update_data(day_times=day_times)
    if idx + 1 < len(selected):
        await state.update_data(time_day_idx=idx + 1)
        await msg.answer(f"⏰ <b>Время для {DAYS_RU[selected[idx + 1]]}?</b>\n\nНапример: <code>15:00</code>",
                         parse_mode="HTML")
        return
    if data.get("edit_student_id"):
        await _show_sched_confirm(msg, state)
        return
    await msg.answer("🎁 <b>Бесплатные занятия?</b>", parse_mode="HTML",
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                         InlineKeyboardButton(text=f"✅ Да, {FREE_LESSONS_COUNT} занятий", callback_data="free_yes"),
                         InlineKeyboardButton(text="❌ Нет", callback_data="free_no"),
                     ]]))
    await state.set_state(ScheduleSetup.has_free)


@dp.callback_query(ScheduleSetup.has_free, F.data.startswith("free_"))
async def confirm_free(cb: CallbackQuery, state: FSMContext):
    await state.update_data(has_free=cb.data == "free_yes")
    await cb.message.edit_text("💳 <b>Как ученик платит?</b>", parse_mode="HTML",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                   InlineKeyboardButton(text="📅 Помесячно", callback_data="paytype_monthly"),
                                   InlineKeyboardButton(text="🎟 По занятиям", callback_data="paytype_perSession"),
                               ]]))
    await state.set_state(ScheduleSetup.payment_type)
    await cb.answer()


@dp.callback_query(ScheduleSetup.payment_type, F.data.startswith("paytype_"))
async def confirm_paytype(cb: CallbackQuery, state: FSMContext):
    await state.update_data(payment_type=cb.data.replace("paytype_", ""))
    await _show_sched_confirm(cb, state)
    await cb.answer()


@dp.callback_query(ScheduleSetup.confirm, F.data == "sched_restart")
async def sched_restart(cb: CallbackQuery, state: FSMContext):
    await state.update_data(selected_days=[])
    await cb.message.edit_text("📆 <b>Выбери дни недели заново:</b>", parse_mode="HTML", reply_markup=days_kb([]))
    await state.set_state(ScheduleSetup.days)
    await cb.answer()


@dp.callback_query(ScheduleSetup.confirm, F.data == "sched_confirm")
async def sched_confirm(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    app = data["app"]
    edit_student_id = data.get("edit_student_id")
    day_times = data.get("day_times", {})
    today = today_seoul()
    duration = logic.lesson_duration_min(db.get_tutor_store())
    await cb.message.edit_text("⏳ Сохраняю расписание…")

    try:
        if edit_student_id:
            student = db.get_student(edit_student_id)
            if not student:
                await cb.message.edit_text("❌ Ученик не найден.")
                return await cb.answer()
            targets = db.group_members(student)          # у пары/группы расписание общее
        else:
            fields = {
                "name": app["name"], "level": app.get("level") or "", "frequency": data["frequency"],
                "has_free": data["has_free"], "free_count": FREE_LESSONS_COUNT if data["has_free"] else 0,
                "payment_type": data.get("payment_type", "perSession"),
                "telegram_id": app.get("telegram_id"), "telegram_lang": app.get("lang", "ru"),
                "username": app.get("username"),
            }
            notes = "\n".join(x for x in [app.get("preferred_time") and f"Удобное время: {app['preferred_time']}",
                                          app.get("message")] if x)
            student = db.get_student_by_telegram(app["telegram_id"]) if app.get("telegram_id") else None
            if student:   # уже есть в базе (например, повторная заявка) — обновляем, а не дублируем
                db.update_student(student["id"], fields)
                student = {**student, **fields}
            else:
                student = db.create_student({**fields, "start_date": today.isoformat(), "notes": notes})
            targets = [student]
        created, conflicts, removed = apply_schedule(targets, day_times, duration, replace_old=bool(edit_student_id))
        if not edit_student_id and data.get("app_id"):
            db.update_application(data["app_id"], "approved")
    except Exception as e:
        log.exception("sched_confirm failed")
        await cb.message.edit_text(f"❌ Ошибка при сохранении: {h(str(e))[:300]}\n\nПроверьте, что schema.sql запущен в Supabase.",
                                   parse_mode="HTML")
        return await cb.answer()

    names = {s["id"]: s["name"] for s in db.get_all_students()} if conflicts else {}
    conflict_text = ""
    if conflicts:
        conflict_text = "\n\n⚠️ <b>Не созданы (время занято):</b>\n" + "\n".join(
            f"  {date_label(d)} {tm} — занято: {h(names.get(other, '?'))}" for d, tm, other in conflicts)
    head = "✅ <b>Расписание обновлено!</b>" if edit_student_id else f"✅ <b>Готово!</b> {h(app['name'])} добавлен(а) в ученики"
    removed_text = f"\n🗑 Удалено старых занятий: {removed}" if removed else ""
    who = ", ".join(h(x["name"]) for x in targets)
    await cb.message.edit_text(f"{head}\n\n👤 {who}\n📆\n{_sched_lines(day_times)}\n"
                               f"📅 Создано занятий: {created}{removed_text}{conflict_text}", parse_mode="HTML")

    for st in targets:
        if not st.get("telegram_id"):
            continue
        lang = st.get("telegram_lang") or "ru"
        days = DAYS_RU if lang == "ru" else DAYS_EN
        sched = "\n".join(f"  {days[int(d)]} — {tm}" for d, tm in sorted(day_times.items(), key=lambda x: int(x[0])))
        text = (t(lang, "approved") if not edit_student_id
                else L(lang, "📅 Ваше расписание обновлено!", "📅 Your schedule has been updated!"))
        upcoming = db.get_upcoming_sessions_for_student(st["id"])
        await safe_send(st["telegram_id"], f"{text}\n\n{sched}",
                        reply_markup=student_kb(lang, has_upcoming=bool(upcoming)))
    await cb.answer()

# ── Перенос занятия учеником ──────────────────────────────────────────────────


@dp.message(F.text.in_(BTN["reschedule"]))
@dp.message(Command("reschedule"))
async def cmd_reschedule(msg: Message, state: FSMContext):
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    if not student:
        await msg.answer(L(lang, "Вы ещё не зарегистрированы.", "You are not registered yet."))
        return
    upcoming = db.get_upcoming_sessions_for_student(student["id"])
    if not upcoming:
        await msg.answer(L(lang, "📅 Нет предстоящих занятий для переноса.", "📅 No upcoming lessons to reschedule."))
        return
    buttons = [[InlineKeyboardButton(text=f"📅 {date_label(to_date(s['date']), lang)} {s.get('time') or ''}",
                                     callback_data=f"rsch_{s['id']}")] for s in upcoming[:6]]
    buttons.append(cancel_btn(lang, "rsch_cancel"))
    await state.clear()
    await state.update_data(student_id=student["id"], student_name=student["name"], lang=lang)
    await msg.answer(L(lang, "🔄 <b>Какое занятие перенести?</b>", "🔄 <b>Which lesson to reschedule?</b>"),
                     parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await state.set_state(RescheduleLesson.session_select)


@dp.callback_query(F.data == "rsch_cancel")
async def rsch_cancel(cb: CallbackQuery, state: FSMContext):
    lang = (await state.get_data()).get("lang") or _cb_lang(cb)
    await state.clear()
    await cb.message.edit_text(L(lang, "Отменено.", "Cancelled."))
    await cb.answer()


async def _rsch_show_dates(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    available = available_dates(exclude_session_id=data["old_ids"])
    if not available:
        await state.clear()
        await cb.message.edit_text(L(lang, "😔 Нет доступных дат для переноса. Напишите преподавателю.",
                                     "😔 No available dates. Please contact the teacher."))
        return await cb.answer()
    await cb.message.edit_text(
        L(lang, f"🔄 Перенос занятия: <b>{data['old_info']}</b>\n\n📅 Выберите новую дату:",
          f"🔄 Reschedule: <b>{data['old_info']}</b>\n\n📅 Choose a new date:"),
        parse_mode="HTML", reply_markup=dates_keyboard(available, "rschdate_", lang, "rsch_cancel"))
    await state.set_state(RescheduleLesson.date_select)
    await cb.answer()


@dp.callback_query(RescheduleLesson.session_select, F.data.startswith("rsch_"))
async def rsch_session_selected(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    old = db.get_session(cb.data.replace("rsch_", ""))
    if not old or old.get("student_id") != data.get("student_id") or not logic.is_active(old) or old.get("held"):
        return await cb.answer(L(lang, "Занятие не найдено", "Lesson not found"), show_alert=True)
    old_info = f"{date_label(to_date(old['date']), lang)} {old.get('time') or ''}".strip()
    group = lesson_sessions(old)       # у пары переносится общее занятие целиком
    await state.update_data(old_session_id=old["id"], old_info=old_info,
                            old_ids=[x["id"] for x in group],
                            old_pairs=[[x["student_id"], x["id"]] for x in group])
    await _rsch_show_dates(cb, state)


@dp.callback_query(RescheduleLesson.time_select, F.data == "rsch_back_dates")
async def rsch_back_dates(cb: CallbackQuery, state: FSMContext):
    await _rsch_show_dates(cb, state)


@dp.callback_query(RescheduleLesson.date_select, F.data.startswith("rschdate_"))
async def rsch_date_selected(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    new_date = date.fromisoformat(cb.data.replace("rschdate_", ""))
    slots = free_slots_on(new_date, exclude_session_id=data["old_ids"])
    if not slots:
        return await cb.answer(L(lang, "На эту дату окон уже нет.", "No free slots on this date."), show_alert=True)
    await state.update_data(new_date=new_date.isoformat())
    await cb.message.edit_text(
        L(lang, f"📅 <b>{date_label(new_date, lang)}</b>\n\nВыберите новое время:",
          f"📅 <b>{date_label(new_date, lang)}</b>\n\nChoose a new time:"),
        parse_mode="HTML", reply_markup=times_keyboard(slots, "rschtime_", lang, "rsch_back_dates", "rsch_cancel"))
    await state.set_state(RescheduleLesson.time_select)
    await cb.answer()


@dp.callback_query(RescheduleLesson.time_select, F.data.startswith("rschtime_"))
async def rsch_time_selected(cb: CallbackQuery, state: FSMContext):
    new_time = cb.data.replace("rschtime_", "")
    data = await state.get_data()
    lang = data.get("lang", "ru")
    new_date = date.fromisoformat(data["new_date"])
    if new_time not in free_slots_on(new_date, exclude_session_id=data["old_ids"]):
        return await cb.answer(L(lang, "Это время уже занято.", "This slot is taken."), show_alert=True)
    await state.update_data(new_time=new_time)
    new_info = f"{date_label(new_date, lang)} {new_time}"
    await cb.message.edit_text(
        L(lang, f"🔄 <b>Подтвердите перенос:</b>\n\n❌ Было: {data['old_info']}\n✅ Станет: {new_info}",
          f"🔄 <b>Confirm reschedule:</b>\n\n❌ Was: {data['old_info']}\n✅ New: {new_info}"),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=L(lang, "✅ Подтвердить", "✅ Confirm"), callback_data="rsch_confirm")],
            cancel_btn(lang, "rsch_cancel"),
        ]))
    await state.set_state(RescheduleLesson.confirm)
    await cb.answer()


@dp.callback_query(RescheduleLesson.confirm, F.data == "rsch_confirm")
async def rsch_confirmed(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = data.get("lang", "ru")
    old_id, student_id = data["old_session_id"], data["student_id"]
    new_date_str, new_time = data["new_date"], data["new_time"]
    nd = date.fromisoformat(new_date_str)
    if new_time not in free_slots_on(nd, exclude_session_id=data.get("old_ids") or [old_id]):
        await state.clear()
        await cb.message.edit_text(L(lang, "😔 Это время уже заняли. Попробуйте ещё раз.",
                                     "😔 This time was just taken. Please try again."))
        return await cb.answer()

    duration = logic.lesson_duration_min(db.get_tutor_store())
    pairs = data.get("old_pairs") or [[student_id, old_id]]
    pairs.sort(key=lambda p: p[1] != old_id)          # сначала своё занятие
    moved_mates = []

    def move(sid, sess_id):
        new_id = str(uuid.uuid4())
        try:
            return db.reschedule_lesson_atomic(sess_id, new_id, sid, new_date_str, new_time,
                                               "Перенос по запросу ученика", duration)
        except RpcMissing:
            db.cancel_lesson_atomic(sess_id, "Перенос по запросу ученика")
            db.add_session({"id": new_id, "student_id": sid, "date": new_date_str, "time": new_time,
                            "rescheduled_from": sess_id})
            return {"ok": True}

    try:
        result = move(student_id, old_id)
        if result.get("ok"):
            for sid, sess_id in pairs:
                if sess_id != old_id and move(sid, sess_id).get("ok"):
                    moved_mates.append(sid)
    except Exception as e:
        log.error("reschedule failed: %s", e)
        result = {"ok": False, "reason": str(e)}
    await state.clear()

    if not result.get("ok"):
        msg = (L(lang, "😔 Это время уже занято другим учеником.", "😔 This time is taken by another student.")
               if result.get("reason") == "time_conflict"
               else L(lang, "😔 Не удалось перенести занятие. Напишите преподавателю.",
                      "😔 Could not reschedule. Please contact the teacher."))
        await cb.message.edit_text(msg)
        return await cb.answer()

    new_info = f"{date_label(nd, lang)} {new_time}"
    await cb.message.edit_text(L(lang, f"✅ Занятие перенесено!\n\n❌ Было: {data['old_info']}\n✅ Теперь: {new_info}",
                                 f"✅ Lesson rescheduled!\n\n❌ Was: {data['old_info']}\n✅ Now: {new_info}"))
    mates = [db.get_student(sid) for sid in moved_mates]
    mates_text = ("\n👥 Перенесено и для: " + ", ".join(h(m["name"]) for m in mates if m)) if mates else ""
    await notify_tutor(f"🔄 <b>Ученик перенёс занятие</b>\n\n👤 {user_link(cb.from_user.id, data['student_name'], cb.from_user.username)}\n"
                       f"❌ Было: {h(data['old_info'])}\n✅ Стало: {date_label(nd)} {new_time}{mates_text}")
    for m in mates:
        if m and m.get("telegram_id"):
            ml = m.get("telegram_lang") or "ru"
            await safe_send(m["telegram_id"], L(ml,
                f"🔄 {data['student_name']} перенёс(ла) ваше общее занятие.\n\n✅ Новое время: {date_label(nd, ml)} {new_time}",
                f"🔄 {data['student_name']} rescheduled your shared lesson.\n\n✅ New time: {date_label(nd, ml)} {new_time}"))
    await cb.answer()

# ── Команды преподавателя ─────────────────────────────────────────────────────


@dp.message(F.text == "📋 Заявки")
@dp.message(Command("applications"))
async def cmd_applications(msg: Message, state: FSMContext):
    if not is_tutor(msg.from_user.id):
        return
    await state.clear()
    apps = db.get_new_applications()
    if not apps:
        await msg.answer("📭 Нет новых заявок.")
        return
    text = f"📋 <b>Новые заявки ({len(apps)}):</b>\n\n"
    buttons = []
    for app in apps:
        text += f"👤 <b>{h(app['name'])}</b>\n"
        if logic.is_lesson_request(app):
            _, ld, lt = _lesson_request_fields(app)
            try:
                when = f"{date_label(date.fromisoformat(ld))} {lt}"
            except Exception:
                when = f"{ld} {lt}"
            text += f"📅 Запрос занятия: {h(when)}\n\n"
            req = app["id"].replace("-", "")
            buttons.append([InlineKeyboardButton(text=f"✅ {app['name']} — {when}", callback_data=f"apl_{req}"),
                            InlineKeyboardButton(text="❌", callback_data=f"rjl_{req}")])
        else:
            freq = {"2x": "2×/нед", "3x": "3×/нед"}.get(app.get("frequency") or "", "")
            text += f"🌱 Пробное · {h(app.get('level') or '—')} · {freq}\n⏰ {h(app.get('preferred_time') or '—')}\n\n"
            buttons.append([InlineKeyboardButton(text=f"✅ {app['name']} — составить расписание", callback_data=f"pickapp_{app['id']}"),
                            InlineKeyboardButton(text="❌", callback_data=f"rejapp_{app['id']}")])
    await msg.answer(text[:4000], parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("rejapp_") | F.data.startswith("reject_"))
async def reject_application(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    app_id = cb.data.split("_")[1]                # поддерживает и старый формат reject_<id>_<tg>_<lang>
    app = db.get_application(app_id)
    if not app:
        return await cb.answer("Заявка не найдена", show_alert=True)
    if app.get("status") != "new":
        return await cb.answer(f"Заявка уже обработана ({app.get('status')})", show_alert=True)
    db.update_application(app["id"], "rejected")
    await mark_request_done(cb, app["id"], f"❌ Заявка {h(app['name'])} отклонена.")
    await safe_send(app["telegram_id"], t(app.get("lang") or "ru", "rejected"))
    await cb.answer()


@dp.message(F.text == "👥 Ученики")
@dp.message(Command("students"))
async def cmd_students(msg: Message):
    if not is_tutor(msg.from_user.id):
        return
    students = db.get_all_students()
    if not students:
        await msg.answer("Учеников нет.")
        return
    debts = {s["id"]: s["debt"] for s in db.get_students_with_debt()}
    groups = {g["id"]: g["name"] for g in db.get_groups()}
    lines = [f"👥 <b>Ученики ({len(students)}):</b>"]
    for status, label in db.STATUSES.items():
        part = [s for s in students if db.student_status(s) == status]
        if not part:
            continue
        lines.append(f"\n<b>{label} ({len(part)})</b>")
        for s in part:
            freq = {"2x": "2×/нед", "3x": "3×/нед"}.get(s.get("frequency"), "")
            tg = " ✅" if s.get("telegram_id") else " (не в боте)"
            debt = f" · долг {fmt_krw(debts[s['id']])}" if s["id"] in debts else ""
            grp = f" · 👥 {h(groups[s['group_id']])}" if s.get("group_id") in groups else ""
            lines.append(f"• {h(s['name'])} — {freq}{tg}{grp}{debt}")
    lines.append("\nУченик без ✅ может привязать Telegram командой /link Имя")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Изменить статус ученика",
                                                                     callback_data="st_pick")]])
    await msg.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "st_pick")
async def status_pick(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    icons = {k: v.split()[0] for k, v in db.STATUSES.items()}
    rows = [[InlineKeyboardButton(text=f"{icons[db.student_status(s)]} {s['name']}", callback_data=f"st_s_{s['id']}")]
            for s in db.get_all_students()]
    await cb.message.answer("Чей статус изменить?", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("st_s_"))
async def status_student(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    st = db.get_student(cb.data[5:])
    if not st:
        return await cb.answer("Ученик не найден", show_alert=True)
    cur = db.student_status(st)
    rows = [[InlineKeyboardButton(text=label, callback_data=f"st_v_{key}_{st['id']}")]
            for key, label in db.STATUSES.items() if key != cur]
    await cb.message.edit_text(
        f"👤 <b>{h(st['name'])}</b>\nСейчас: {db.STATUSES[cur]}\n\n"
        "«Ожидает» и «Приостановлен»: будущие занятия убираются, новые по расписанию не создаются, "
        "напоминания и Zoom не приходят. Расписание сохраняется — при возврате в «Активен» "
        "занятия создадутся снова.", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("st_v_"))
async def status_set(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    status, sid = cb.data[5:].split("_", 1)
    try:
        removed, created, conflicts = db.set_student_status(sid, status, SCHEDULE_HORIZON_DAYS)
    except Exception as e:
        log.exception("set status failed")
        await cb.message.edit_text(f"❌ Не удалось изменить статус: {h(str(e))}\n"
                                   "Проверьте, что обновлённый schema.sql выполнен в Supabase.", parse_mode="HTML")
        return await cb.answer()
    st = db.get_student(sid)
    text = f"✅ {h(st['name'])}: {db.STATUSES[status]}"
    if removed:
        text += f"\n🗑 Убрано будущих занятий: {removed}"
    if created:
        text += f"\n📅 Создано занятий по расписанию: {created}"
    if conflicts:
        text += "\n⚠️ Не создано (время занято):\n" + "\n".join(f"  {date_label(d)} {tm}" for d, tm, _ in conflicts[:10])
    await cb.message.edit_text(text, parse_mode="HTML")
    await cb.answer()


@dp.message(F.text == "💸 Должники")
@dp.message(Command("debtors"))
async def cmd_debtors(msg: Message):
    if not is_tutor(msg.from_user.id):
        return
    debtors = db.get_students_with_debt()
    if not debtors:
        await msg.answer("🎉 Долгов нет!")
        return
    lines = ["💸 <b>Должники:</b>\n"] + [f"• {h(s['name'])} — {fmt_krw(s['debt'])}" for s in debtors]
    lines.append(f"\n<b>Итого: {fmt_krw(sum(s['debt'] for s in debtors))}</b>")
    await msg.answer("\n".join(lines), parse_mode="HTML")


# ── Пары и группы (ученики, которые занимаются вместе) ────────────────────────


def _sched_short(day_times: dict) -> str:
    if not day_times:
        return "нет расписания"
    return ", ".join(f"{DAYS_RU[int(d)][:2]} {tm}" for d, tm in sorted(day_times.items(), key=lambda x: int(x[0])))


def _day_times(student_id: str) -> dict:
    out = {}
    for r in db.get_student_schedule(student_id):
        tm = logic.normalize_time(r.get("time"))
        if tm:
            out[str(int(r["dow"]))] = tm
    return out


async def _groups_overview(target: Message, edit: bool = False):
    groups = db.get_groups()
    students = db.get_all_students()
    lines = ["👥 <b>Пары и группы</b>\n",
             "Ученики группы занимаются вместе: одно занятие на всех, общее расписание, "
             "одна ссылка на Zoom. Оплату бот по-прежнему считает каждому отдельно.\n"]
    rows = []
    for g in groups:
        members = [s for s in students if s.get("group_id") == g["id"]]
        sched = _sched_short(_day_times(members[0]["id"])) if members else "—"
        zoom = " · 💻 своя ссылка" if g.get("zoom_link") else ""
        lines.append(f"• <b>{h(g['name'])}</b>: {', '.join(h(m['name']) for m in members) or '—'}\n   📆 {sched}{zoom}")
        rows.append([InlineKeyboardButton(text=f"❌ Разъединить: {g['name']}"[:60], callback_data=f"grp_del_{g['id']}")])
    if not groups:
        lines.append("Групп пока нет.")
    rows.append([InlineKeyboardButton(text="➕ Объединить учеников", callback_data="grp_new")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    text = "\n".join(lines)
    if edit:
        await target.edit_text(text, parse_mode="HTML", reply_markup=kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.message(F.text == "👥 Пары и группы")
@dp.message(Command("groups"))
async def cmd_groups(msg: Message, state: FSMContext):
    if not is_tutor(msg.from_user.id):
        return
    await state.clear()
    await _groups_overview(msg)


def _group_select_kb(students: list, selected: list) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=("✅ " if s["id"] in selected else "▫️ ") + s["name"],
                                  callback_data=f"grp_t_{s['id']}")] for s in students]
    rows.append([InlineKeyboardButton(text=f"Готово ({len(selected)})", callback_data="grp_done"),
                 InlineKeyboardButton(text="✖️ Отмена", callback_data="grp_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "grp_new")
async def group_new(cb: CallbackQuery, state: FSMContext):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    free = [s for s in db.get_all_students() if not s.get("group_id")]
    if len(free) < 2:
        await cb.answer("Нужно минимум 2 ученика без группы", show_alert=True)
        return
    await state.set_state(GroupForm.select)
    await state.update_data(grp_sel=[], grp_pool=[s["id"] for s in free])
    await cb.message.edit_text("Отметьте учеников, которые занимаются вместе, и нажмите «Готово»:",
                               reply_markup=_group_select_kb(free, []))
    await cb.answer()


@dp.callback_query(F.data.startswith("grp_t_"), GroupForm.select)
async def group_toggle(cb: CallbackQuery, state: FSMContext):
    sid = cb.data.replace("grp_t_", "")
    data = await state.get_data()
    sel = data.get("grp_sel", [])
    sel = [x for x in sel if x != sid] if sid in sel else sel + [sid]
    await state.update_data(grp_sel=sel)
    pool = [s for s in db.get_all_students() if s["id"] in data.get("grp_pool", [])]
    await cb.message.edit_reply_markup(reply_markup=_group_select_kb(pool, sel))
    await cb.answer()


@dp.callback_query(F.data == "grp_cancel")
async def group_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await _groups_overview(cb.message, edit=True)
    await cb.answer("Отменено")


@dp.callback_query(F.data == "grp_done", GroupForm.select)
async def group_done(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    sel = data.get("grp_sel", [])
    if len(sel) < 2:
        return await cb.answer("Отметьте минимум двух учеников", show_alert=True)
    members = [db.get_student(x) for x in sel]
    scheds = {m["id"]: _day_times(m["id"]) for m in members}
    distinct = {tuple(sorted(v.items())) for v in scheds.values() if v}
    if len(distinct) <= 1:
        src = next((sid for sid, v in scheds.items() if v), "none")
        return await _create_group(cb, state, sel, src)
    await state.set_state(GroupForm.source)
    rows = [[InlineKeyboardButton(text=f"{m['name']}: {_sched_short(scheds[m['id']])}"[:64],
                                  callback_data=f"grp_src_{m['id']}")] for m in members]
    rows.append([InlineKeyboardButton(text="Не менять расписания", callback_data="grp_src_none")])
    await cb.message.edit_text("У учеников разное расписание. Какое сделать общим для группы?",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("grp_src_"), GroupForm.source)
async def group_source(cb: CallbackQuery, state: FSMContext):
    sel = (await state.get_data()).get("grp_sel", [])
    await _create_group(cb, state, sel, cb.data.replace("grp_src_", ""))


async def _create_group(cb: CallbackQuery, state: FSMContext, member_ids: list, source_id: str):
    await state.clear()
    members = [db.get_student(x) for x in member_ids]
    name = " + ".join(m["name"] for m in members)[:100]
    try:
        db.create_group(name, member_ids)
        created, conflicts = 0, []
        result = ""
        if source_id != "none":
            day_times = _day_times(source_id)
            others = [m for m in members if m["id"] != source_id]
            duration = logic.lesson_duration_min(db.get_tutor_store())
            created, conflicts, removed = apply_schedule(others, day_times, duration, replace_old=True,
                                                         group_ids=set(member_ids))
            result = (f"\n📆 Общее расписание: {_sched_short(day_times)}"
                      f"\n📅 Добавлено занятий: {created}" + (f", убрано старых: {removed}" if removed else ""))
            if conflicts:
                result += "\n⚠️ Не создано (время занято другим учеником):\n" + "\n".join(
                    f"  {date_label(d)} {tm}" for d, tm, _ in conflicts[:10])
    except Exception as e:
        log.exception("create group failed")
        await cb.message.edit_text(f"❌ Не удалось объединить: {h(str(e))}\n\n"
                                   "Проверьте, что обновлённый schema.sql выполнен в Supabase.", parse_mode="HTML")
        return await cb.answer()
    await cb.message.edit_text(f"✅ Группа создана: <b>{h(name)}</b>{result}\n\n"
                               "Теперь их занятия в одно время не считаются конфликтом, перенос и отмена "
                               "применяются ко всей группе, а ссылка на Zoom приходит всем.", parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("grp_del_"))
async def group_delete(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    gid = cb.data.replace("grp_del_", "")
    db.dissolve_group(gid)
    await _groups_overview(cb.message, edit=True)
    await cb.answer("Группа разъединена. Занятия и расписания учеников остались как были.", show_alert=True)


# ── Zoom ──────────────────────────────────────────────────────────────────────


@dp.message(F.text == "💻 Zoom")
@dp.message(Command("zoom"))
async def cmd_zoom(msg: Message, state: FSMContext):
    if not is_tutor(msg.from_user.id):
        return
    await state.clear()
    default = db.get_setting(db.ZOOM_DEFAULT_KEY)
    groups = db.get_groups()
    personal = [s for s in db.get_all_students() if s.get("zoom_link")]
    lines = ["💻 <b>Ссылки на Zoom</b>\n",
             f"Бот сам отправляет ссылку ученикам за {ZOOM_LEAD_MINUTES} мин до начала занятия "
             "(и добавляет её в напоминание накануне).\n",
             f"🌐 Общая ссылка: {h(default) if default else '— не задана'}"]
    for g in groups:
        lines.append(f"👥 {h(g['name'])}: {h(g['zoom_link']) if g.get('zoom_link') else 'общая'}")
    for s in personal:
        lines.append(f"👤 {h(s['name'])}: {h(s['zoom_link'])}")
    lines.append("\nКакая ссылка у ученика: своя группы → личная → общая.")
    rows = [[InlineKeyboardButton(text="🌐 Задать общую ссылку", callback_data="zm_t_d")]]
    rows += [[InlineKeyboardButton(text=f"👥 {g['name']}"[:60], callback_data=f"zm_t_g_{g['id']}")] for g in groups]
    rows.append([InlineKeyboardButton(text="👤 Личная ссылка ученика…", callback_data="zm_pick")])
    rows.append([InlineKeyboardButton(text="📨 Отправить ссылку сейчас (сегодняшние занятия)", callback_data="zm_now")])
    await msg.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True,
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data == "zm_pick")
async def zoom_pick(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    rows = [[InlineKeyboardButton(text=s["name"], callback_data=f"zm_t_s_{s['id']}")]
            for s in db.get_all_students() if not s.get("group_id")]
    if not rows:
        return await cb.answer("Все ученики в группах — задайте ссылку группе", show_alert=True)
    await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("zm_t_"))
async def zoom_target(cb: CallbackQuery, state: FSMContext):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    target = cb.data.replace("zm_t_", "")
    if target == "d":
        what = "общую ссылку (для всех, у кого нет своей)"
    elif target.startswith("g_"):
        g = db.get_group(target[2:])
        what = f"ссылку для группы «{h(g['name']) if g else '?'}»"
    else:
        st = db.get_student(target[2:])
        what = f"личную ссылку для {h(st['name']) if st else '?'}"
    await state.set_state(ZoomForm.link)
    await state.update_data(zoom_target=target)
    await cb.message.answer(f"Отправьте {what}.\nНапример: https://us05web.zoom.us/j/1234567890?pwd=…\n\n"
                            "Чтобы удалить ссылку — отправьте «-». Отмена — /cancel", parse_mode="HTML")
    await cb.answer()


@dp.message(ZoomForm.link)
async def zoom_save(msg: Message, state: FSMContext):
    text = (msg.text or "").strip()
    if text.startswith("/"):
        await state.clear()
        return await msg.answer("Отменено.", reply_markup=tutor_kb())
    if text == "-":
        link = None
    elif re.match(r"^https?://\S+$", text):
        link = text
    else:
        return await msg.answer("Это не похоже на ссылку. Отправьте ссылку, начинающуюся с https://, или «-».")
    target = (await state.get_data()).get("zoom_target", "d")
    try:
        if target == "d":
            db.set_setting(db.ZOOM_DEFAULT_KEY, link)
        elif target.startswith("g_"):
            db.update_group(target[2:], {"zoom_link": link})
        else:
            db.update_student(target[2:], {"zoom_link": link})
    except Exception as e:
        log.exception("zoom save failed")
        await state.clear()
        return await msg.answer(f"❌ Не удалось сохранить: {e}\nПроверьте, что обновлённый schema.sql выполнен в Supabase.")
    await state.clear()
    await msg.answer("✅ Ссылка сохранена." if link else "✅ Ссылка удалена.", reply_markup=tutor_kb())


_zoom_warned: set = set()      # (session_id, причина) — о чём уже предупредили преподавателя


async def _zoom_warn_once(key: tuple, text: str) -> None:
    if key in _zoom_warned:
        return
    _zoom_warned.add(key)
    await notify_tutor(text)


async def send_zoom_links(now: datetime | None = None, force: bool = False) -> dict:
    """Каждые 5 минут: ученикам, у кого занятие начнётся в ближайшие ZOOM_LEAD_MINUTES минут,
    отправляется ссылка на Zoom (один раз на занятие). force=True — кнопка «Отправить сейчас»:
    ссылка уходит на все сегодняшние ещё не начавшиеся (или начавшиеся < 60 мин назад) занятия.
    Преподаватель получает отчёт: кому ушло и кому не удалось и почему."""
    res = {"sent": [], "failed": [], "no_tg": [], "no_link": []}
    try:
        now = now or datetime.now(SEOUL)
        sessions = db.get_sessions_for_zoom()
        if not sessions:
            return res
        default = db.get_setting(db.ZOOM_DEFAULT_KEY)
        groups_by_id = {g["id"]: g for g in db.get_groups()}
        for s in sessions:
            tm = logic.normalize_time(s.get("time"))
            student = s.get("students")
            if not tm or not student or db.student_status(student) != "active":
                continue
            start = datetime.combine(to_date(s["date"]), datetime.strptime(tm, "%H:%M").time(), tzinfo=SEOUL)
            minutes = (start - now).total_seconds() / 60
            if force:
                if minutes < -60:
                    continue
            elif not (-15 <= minutes <= ZOOM_LEAD_MINUTES):
                continue
            name = h(student["name"])
            link = db.zoom_link_for(student, groups_by_id, default)
            if not link:
                res["no_link"].append(f"{name} ({tm})")
                if not force:
                    await _zoom_warn_once((s["id"], "link"),
                        f"⚠️ <b>Ссылка на Zoom не отправлена</b> — {name} (занятие в {tm}): "
                        "ссылка не задана. Задайте её: 💻 Zoom")
                continue
            if not student.get("telegram_id"):
                res["no_tg"].append(f"{name} ({tm})")
                if not force:
                    await _zoom_warn_once((s["id"], "tg"),
                        f"⚠️ <b>Ссылка на Zoom не отправлена</b> — {name} (занятие в {tm}): "
                        "ученик не подключён к боту (нет Telegram). Отправьте ссылку сами:\n"
                        f"{h(link)}")
                continue
            lang = student.get("telegram_lang") or "ru"
            ok = await safe_send(student["telegram_id"], L(lang,
                f"💻 Занятие начнётся в {tm}.\n\nСсылка на Zoom:\n{link}\n\nДо встречи! 🌿",
                f"💻 Your lesson starts at {tm}.\n\nZoom link:\n{link}\n\nSee you! 🌿"))
            if not ok:
                res["failed"].append(f"{name} ({tm})")
                if not force:      # повторим через 5 минут, а преподавателя предупредим сразу
                    await _zoom_warn_once((s["id"], "send"),
                        f"⚠️ <b>Ссылка на Zoom не дошла</b> — {name} (занятие в {tm}): Telegram не принял "
                        "сообщение (ученик заблокировал бота или удалил чат). Бот попробует ещё раз, "
                        f"но лучше отправьте ссылку сами:\n{h(link)}")
                continue
            db.mark_zoom_sent(s["id"])
            res["sent"].append(f"{name} ({tm})")
    except Exception as e:
        log.exception("send_zoom_links failed")
        res["error"] = str(e)
        await _zoom_warn_once(("job", now.strftime("%Y-%m-%d %H") if now else ""),
                              f"⚠️ Ошибка при отправке ссылок на Zoom: {h(str(e))[:300]}")
    if res["sent"]:
        log.info("Zoom: отправлено ссылок: %s", len(res["sent"]))
        if not force:
            await notify_tutor("💻 Ссылка на Zoom отправлена: " + ", ".join(res["sent"]))
    return res


@dp.callback_query(F.data == "zm_now")
async def zoom_send_now(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    await cb.answer("Отправляю…")
    r = await send_zoom_links(force=True)
    parts = []
    if r["sent"]:
        parts.append("✅ Отправлено: " + ", ".join(r["sent"]))
    if r["failed"]:
        parts.append("❌ Telegram не принял (бот заблокирован?): " + ", ".join(r["failed"]))
    if r["no_tg"]:
        parts.append("📵 Не подключены к боту: " + ", ".join(r["no_tg"]))
    if r["no_link"]:
        parts.append("🔗 Не задана ссылка: " + ", ".join(r["no_link"]))
    if r.get("error"):
        parts.append("⚠️ Ошибка: " + h(r["error"])[:300])
    if not parts:
        parts.append("Сегодня нет занятий, по которым ссылка ещё не отправлена.\n"
                     "(Уже отправленные отмечены 💻 в расписании веб-панели.)")
    await cb.message.answer("💻 <b>Отправка ссылки на Zoom</b>\n\n" + "\n".join(parts), parse_mode="HTML")


@dp.message(F.text == "📣 Рассылка")
@dp.message(Command("remind"))
async def cmd_remind(msg: Message, state: FSMContext):
    if not is_tutor(msg.from_user.id):
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📚 Напомнить ученику об уроке", callback_data="remind_lesson")],
        [InlineKeyboardButton(text="💳 Напомнить ученику об оплате", callback_data="remind_payment")],
        [InlineKeyboardButton(text="📚 Всем, у кого урок сегодня/завтра", callback_data="remind_lesson_all")],
        [InlineKeyboardButton(text="💳 Всем должникам", callback_data="remind_payment_all")],
    ])
    await msg.answer("📣 <b>Что напомнить?</b>", parse_mode="HTML", reply_markup=kb)
    await state.set_state(RemindForm.type_select)


@dp.callback_query(RemindForm.type_select, F.data.startswith("remind_"))
async def remind_type(cb: CallbackQuery, state: FSMContext):
    rtype = cb.data
    if rtype in ("remind_lesson_all", "remind_payment_all"):
        await state.clear()
        await cb.message.edit_text("⏳ Отправляю…")
        n = await (send_lesson_reminders() if rtype == "remind_lesson_all" else send_payment_reminders())
        await cb.message.edit_text(f"✅ Отправлено напоминаний: {n}")
        return await cb.answer()
    with_tg = [s for s in db.get_all_students() if s.get("telegram_id")]
    if not with_tg:
        await state.clear()
        await cb.message.edit_text("Нет учеников с привязанным Telegram.")
        return await cb.answer()
    debts = {s["id"]: s["debt"] for s in db.get_students_with_debt()} if rtype == "remind_payment" else {}
    buttons = []
    for s in with_tg:
        label = f"👤 {s['name']}"
        if rtype == "remind_payment":
            label += f" — {fmt_krw(debts[s['id']])}" if s["id"] in debts else " ✅"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"rpick_{s['id']}")])
    buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data="remind_cancel")])
    await state.update_data(rtype=rtype)
    await cb.message.edit_text("<b>📚 Кому напомнить об уроке?</b>" if rtype == "remind_lesson"
                               else "<b>💳 Кому напомнить об оплате?</b>",
                               parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await state.set_state(RemindForm.student_select)
    await cb.answer()


@dp.callback_query(RemindForm.student_select, F.data == "remind_cancel")
async def remind_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("Отменено.")
    await cb.answer()


@dp.callback_query(RemindForm.student_select, F.data.startswith("rpick_"))
async def remind_send(cb: CallbackQuery, state: FSMContext):
    rtype = (await state.get_data()).get("rtype")
    await state.clear()
    student = db.get_student(cb.data.replace("rpick_", ""))
    if not student or not student.get("telegram_id"):
        return await cb.answer("У ученика нет Telegram", show_alert=True)
    lang = student.get("telegram_lang") or "ru"
    if rtype == "remind_lesson":
        upcoming = db.get_upcoming_sessions_for_student(student["id"])
        if not upcoming:
            await cb.message.edit_text(f"😔 У {h(student['name'])} нет предстоящих занятий.", parse_mode="HTML")
            return await cb.answer()
        s = upcoming[0]
        d = to_date(s["date"])
        title = get_reminder_title((d - today_seoul()).days, lang)
        ok = await safe_send(student["telegram_id"], t(lang, "reminder_lesson", title=title,
                                                       date=date_label(d, lang), time=s.get("time") or ""))
        await cb.message.edit_text(f"{'✅ Напоминание отправлено' if ok else '❌ Не удалось отправить'}\n\n"
                                   f"👤 {student['name']}\n📅 {date_label(d)} {s.get('time') or ''}")
    else:
        debt = db.get_student_debt(student)
        if debt == 0:
            await cb.message.edit_text(f"✅ У {student['name']} нет долгов.")
            return await cb.answer()
        ok = await safe_send(student["telegram_id"], t(lang, "reminder_payment", amount=fmt_krw(debt)))
        await cb.message.edit_text(f"{'✅ Напоминание об оплате отправлено' if ok else '❌ Не удалось отправить'}\n\n"
                                   f"👤 {student['name']}\n💳 {fmt_krw(debt)}")
    await cb.answer()


@dp.message(F.text == "❓ Помощь")
@dp.message(Command("help"))
async def cmd_help(msg: Message):
    if is_tutor(msg.from_user.id):
        await msg.answer(
            "👩‍🏫 <b>Команды преподавателя:</b>\n\n"
            "📋 Заявки — новые ученики и запросы на занятия\n"
            "📅 Расписание (/schedule_set) — занятия недели, постоянное расписание\n"
            "💸 Должники (/debtors), 👥 Ученики (/students)\n"
            "📣 Рассылка (/remind) — напоминания об уроках и оплате\n"
            "📝 Домашние задания (/homework) — задать ДЗ, проверить сданное, напомнить. "
            f"Бот сам напоминает в {HOMEWORK_REMIND_HOUR}:00 накануне и в день срока\n"
            "👥 Пары и группы (/groups) — ученики, которые занимаются вместе\n"
            f"💻 Zoom (/zoom) — ссылки; бот сам отправит её за {ZOOM_LEAD_MINUTES} мин до урока\n"
            "/cancel_session — отменить занятие ученика\n"
            "/cancel_app — отменить заявку\n\n"
            "Свободные окна для записи берутся со страницы «Расписание» веб-панели: "
            "рабочие/выходные дни и слоты, отмеченные «Занята», ученикам не предлагаются.",
            parse_mode="HTML", reply_markup=tutor_kb())
        return
    lang, kb = menu_for(msg.from_user)
    await msg.answer(WELCOME_TEXT[lang], reply_markup=kb)


@dp.message(Command("testremind"))
async def cmd_testremind(msg: Message):
    if is_tutor(msg.from_user.id):
        await msg.answer(f"✅ Напоминаний об уроках отправлено: {await send_lesson_reminders()}")


@dp.message(Command("testpayment"))
async def cmd_testpayment(msg: Message):
    if is_tutor(msg.from_user.id):
        await msg.answer(f"✅ Напоминаний об оплате отправлено: {await send_payment_reminders()}")


@dp.message(Command("cancel_app"))
async def cmd_cancel_app(msg: Message):
    if not is_tutor(msg.from_user.id):
        return
    apps = db.get_new_applications()
    if not apps:
        await msg.answer("📭 Нет активных заявок.")
        return
    buttons = [[InlineKeyboardButton(text=f"🚫 {a['name']}", callback_data=f"cancelapp_{a['id']}")] for a in apps]
    buttons.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="cancelapp_close")])
    await msg.answer("📋 <b>Отменить заявку:</b>", parse_mode="HTML",
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("cancelapp_"))
async def do_cancel_app(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    if cb.data == "cancelapp_close":
        await cb.message.edit_text("Закрыто.")
        return await cb.answer()
    app = db.get_application(cb.data.split("_")[1])
    if not app:
        return await cb.answer("Заявка не найдена", show_alert=True)
    db.update_application(app["id"], "cancelled")
    lang = app.get("lang") or "ru"
    await safe_send(app["telegram_id"], L(lang, "😔 К сожалению, ваша заявка была отменена.",
                                          "😔 Unfortunately, your application was cancelled."))
    await mark_request_done(cb, app["id"], f"🚫 Заявка {h(app['name'])} отменена.")
    await cb.answer()

# ── Отмена занятия преподавателем ─────────────────────────────────────────────


@dp.message(Command("cancel_session"))
async def cmd_cancel_session(msg: Message):
    if not is_tutor(msg.from_user.id):
        return
    students = db.get_all_students()
    buttons = [[InlineKeyboardButton(text=f"👤 {s['name']}", callback_data=f"csess_{s['id']}")] for s in students]
    buttons.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="csess_close")])
    await msg.answer("🚫 <b>Отменить занятие — выбери ученика:</b>", parse_mode="HTML",
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("csess_"))
async def cancel_session_student(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    if cb.data == "csess_close":
        await cb.message.edit_text("Закрыто.")
        return await cb.answer()
    student = db.get_student(cb.data.replace("csess_", ""))
    upcoming = db.get_upcoming_sessions_for_student(student["id"]) if student else []
    if not upcoming:
        return await cb.answer("Нет предстоящих занятий", show_alert=True)
    buttons = [[InlineKeyboardButton(text=f"📅 {date_label(to_date(s['date']))} {s.get('time') or ''}",
                                     callback_data=f"dosess_{s['id']}")] for s in upcoming[:8]]
    buttons.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="csess_close")])
    await cb.message.edit_text(f"🚫 Отменить занятие — {student['name']}:",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await cb.answer()


@dp.callback_query(F.data.startswith("dosess_"))
async def do_cancel_session(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    session_id = cb.data.replace("dosess_", "")
    s = db.get_session(session_id)
    if not s:
        return await cb.answer("Занятие не найдено", show_alert=True)
    result = db.cancel_lesson_atomic(session_id, reason="cancelled_by_tutor")
    if not result.get("ok"):
        await cb.message.edit_text(f"❌ Не удалось отменить: {result.get('reason', '')}")
        return await cb.answer()
    group = [x for x in lesson_sessions(s) if x["id"] != session_id]   # общее занятие пары — отменяем у всех
    for x in group:
        db.cancel_lesson_atomic(x["id"], reason="cancelled_by_tutor")
    notified, names = 0, []
    for x in [s] + group:
        student = db.get_student(x["student_id"])
        if not student:
            continue
        names.append(student["name"])
        if student.get("telegram_id"):
            lang = student.get("telegram_lang") or "ru"
            when = f"{date_label(to_date(x['date']), lang)} {x.get('time') or ''}".strip()
            if await safe_send(student["telegram_id"], L(lang,
                    f"😔 Занятие {when} отменено преподавателем.\nС вами свяжутся для согласования нового времени.",
                    f"😔 Your lesson on {when} was cancelled by the teacher.\nYou will be contacted to arrange a new time.")):
                notified += 1
    await cb.message.edit_text(f"✅ Занятие отменено: {', '.join(names)}.\nУведомлено в Telegram: {notified} из {len(names)}.")
    await cb.answer()

# ── Домашние задания ──────────────────────────────────────────────────────────
# Преподаватель задаёт ДЗ (в боте или веб-панели) → ученик получает описание →
# сдаёт фото/файлы/текст через бота → преподавателю приходит уведомление с фото →
# «Принять» или «На доработку» → ученику приходит результат.

HW_STUDENT_BTN = {"📝 Домашнее задание", "📝 Homework"}
_hw_albums: set = set()          # альбомы, на которые уже ответили (чтобы не отвечать на каждое фото)


def _album_first(msg: Message) -> bool:
    """True для одиночного сообщения или первого фото альбома."""
    gid = msg.media_group_id
    if not gid:
        return True
    if gid in _hw_albums:
        return False
    if len(_hw_albums) > 500:
        _hw_albums.clear()
    _hw_albums.add(gid)
    return True


def hw_due_line(hw: dict, lang: str) -> str:
    if not hw.get("due_date"):
        return L(lang, "📆 Срок: не указан", "📆 Due: no deadline")
    d = to_date(hw["due_date"])
    diff = (d - today_seoul()).days
    extra = {0: L(lang, " (сегодня)", " (today)"), 1: L(lang, " (завтра)", " (tomorrow)")}.get(diff, "")
    if diff < 0 and hw.get("status") in db.HW_OPEN:
        extra = L(lang, " ⚠️ срок прошёл", " ⚠️ overdue")
    return L(lang, "📆 Сдать до: ", "📆 Due: ") + date_label(d, lang) + extra


def hw_short(hw: dict, n: int = 28) -> str:
    text = " ".join((hw.get("description") or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def hw_submit_kb(hw_id: str, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=L(lang, "📤 Сдать ДЗ", "📤 Submit homework"), callback_data=f"hw_sub_{hw_id}")]])


def hw_notice_text(hw: dict, kind: str, lang: str) -> str:
    desc = h(hw.get("description") or "")
    due = hw_due_line(hw, lang)
    comment = hw.get("tutor_comment")
    c_line = (L(lang, "\n\n💬 Комментарий преподавателя: ", "\n\n💬 Teacher's comment: ") + h(comment)) if comment else ""
    how = L(lang, "Когда сделаете — сфотографируйте и пришлите сюда, в бот 👇",
            "When it's done, take photos and send them here 👇")
    if kind == "assigned":
        return L(lang, "📝 <b>Новое домашнее задание</b>", "📝 <b>New homework</b>") + f"\n\n{desc}\n\n{due}\n\n{how}"
    if kind == "remind":
        return L(lang, "🔔 <b>Напоминание: домашнее задание ещё не сдано</b>",
                 "🔔 <b>Reminder: homework not submitted yet</b>") + f"\n\n{desc}\n\n{due}\n\n{how}"
    if kind == "accepted":
        return L(lang, "✅ <b>Домашнее задание проверено и принято!</b> Молодец 🌿",
                 "✅ <b>Homework checked and accepted!</b> Well done 🌿") + f"\n\n{desc}{c_line}"
    if kind == "returned":
        return L(lang, "↩️ <b>Домашнее задание нужно доработать</b>", "↩️ <b>Homework needs some fixes</b>") + \
            f"\n\n{desc}{c_line}\n\n" + L(lang, "Исправьте и пришлите снова 👇", "Please fix it and send again 👇")
    raise ValueError(kind)


async def send_hw_notice(hw: dict, kind: str, student: dict | None = None) -> bool:
    """Отправляет ученику сообщение о ДЗ. Возвращает True, если доставлено."""
    student = student or hw.get("students") or db.get_student(hw["student_id"])
    if not student or not student.get("telegram_id"):
        return False
    lang = student.get("telegram_lang") or "ru"
    kb = hw_submit_kb(hw["id"], lang) if kind in ("assigned", "remind", "returned") else None
    ok = await safe_send(student["telegram_id"], hw_notice_text(hw, kind, lang), parse_mode="HTML", reply_markup=kb)
    if ok and kind == "remind":
        db.mark_homework_reminded(hw)
    return ok


def hw_review_kb(hw_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принять", callback_data=f"hw_ok_{hw_id}"),
         InlineKeyboardButton(text="↩️ На доработку", callback_data=f"hw_ret_{hw_id}")],
        [InlineKeyboardButton(text="💬 Принять с комментарием", callback_data=f"hw_okc_{hw_id}")],
    ])


async def send_hw_to_tutor(hw: dict, files: list | None = None, title: str = "📬 ДЗ сдано") -> None:
    """Пересылает преподавателю присланные фото/файлы и карточку с кнопками проверки."""
    if not TUTOR_ID:
        return
    student = hw.get("students") or db.get_student(hw["student_id"]) or {}
    files = db.new_homework_files(hw) if files is None else files
    photos = [f["file_id"] for f in files if f["kind"] == "photo" and f.get("file_id")]
    docs = [f["file_id"] for f in files if f["kind"] == "document" and f.get("file_id")]
    answers = [f["text"] for f in files if f["kind"] == "text" and f.get("text")]
    try:
        for i in range(0, len(photos), 10):
            chunk = photos[i:i + 10]
            if len(chunk) == 1:
                await bot.send_photo(TUTOR_ID, chunk[0])
            else:
                await bot.send_media_group(TUTOR_ID, [InputMediaPhoto(media=fid) for fid in chunk])
        for fid in docs:
            await bot.send_document(TUTOR_ID, fid)
    except Exception as e:
        log.error("Не удалось переслать файлы ДЗ: %s", e)
    late = ""
    if hw.get("due_date") and to_date(hw["due_date"]) < today_seoul():
        late = " (позже срока)"
    text = (f"{title}: <b>{h(student.get('name', '?'))}</b>\n\n📝 {h(hw.get('description') or '')}\n"
            f"{hw_due_line({**hw, 'status': 'submitted'}, 'ru')}{late}\n"
            f"📎 Фото: {len(photos)}, файлов: {len(docs)}")
    if answers:
        text += "\n\n✍️ <b>Ответ текстом:</b>\n" + "\n".join(h(a) for a in answers)
    await notify_tutor(text[:4000], reply_markup=hw_review_kb(hw["id"]) if hw.get("status") == "submitted" else None)


def next_lesson_date(student_id: str) -> date | None:
    today = today_seoul()
    for s in db.get_upcoming_sessions_for_student(student_id):
        d = to_date(s["date"])
        if d > today:
            return d
    return None


def parse_user_date(text: str) -> date | None:
    """«25.12», «25.12.2026», «2026-12-25» → дата (не в прошлом)."""
    text = (text or "").strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text)
        m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", text)
        if not m:
            return None
        day, month, year = int(m[1]), int(m[2]), m[3]
        today = today_seoul()
        if year:
            y = int(year) + (2000 if len(year) == 2 else 0)
            return date(y, month, day)
        d = date(today.year, month, day)
        return d if d >= today else date(today.year + 1, month, day)
    except ValueError:
        return None


# ── ДЗ: преподаватель ──

@dp.message(F.text == "📝 Домашние задания")
@dp.message(Command("homework"))
async def cmd_homework(msg: Message, state: FSMContext):
    if not is_tutor(msg.from_user.id):
        return await cmd_my_homework(msg, state)
    await state.clear()
    await show_hw_menu(msg)


async def show_hw_menu(target: Message | CallbackQuery) -> None:
    submitted = db.get_homework_by_status(("submitted",))
    open_ = db.get_homework_by_status(db.HW_OPEN)
    today = today_seoul()
    overdue = sum(1 for x in open_ if x.get("due_date") and to_date(x["due_date"]) < today)
    text = (f"📝 <b>Домашние задания</b>\n\n📬 На проверке: <b>{len(submitted)}</b>\n"
            f"⏳ Не сдано: <b>{len(open_)}</b>" + (f" (просрочено: {overdue})" if overdue else "") +
            f"\n\nБот сам напоминает ученикам в {HOMEWORK_REMIND_HOUR}:00 накануне срока и в день срока.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Задать ДЗ", callback_data="hw_new")],
        [InlineKeyboardButton(text=f"📬 На проверке ({len(submitted)})", callback_data="hw_l_sub")],
        [InlineKeyboardButton(text=f"⏳ Не сдано ({len(open_)})", callback_data="hw_l_open")],
        [InlineKeyboardButton(text="🔔 Напомнить всем, кто не сдал", callback_data="hw_rall")],
    ])
    await show(target, text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "hw_menu")
async def hw_menu_cb(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_hw_menu(cb)
    await cb.answer()


@dp.callback_query(F.data == "hw_new")
async def hw_new(cb: CallbackQuery, state: FSMContext):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    students = [s for s in db.get_all_students() if db.student_status(s) == "active"]
    groups = db.get_groups()
    rows = []
    in_group = set()
    for g in groups:
        members = [s for s in students if s.get("group_id") == g["id"]]
        if members:
            in_group |= {m["id"] for m in members}
            rows.append([InlineKeyboardButton(text=f"👥 {g['name']}", callback_data=f"hw_tg_{g['id']}")])
    for s in students:
        mark = " (в группе)" if s["id"] in in_group else ""
        rows.append([InlineKeyboardButton(text=f"👤 {s['name']}{mark}", callback_data=f"hw_ts_{s['id']}")])
    if not rows:
        await show(cb, "Нет активных учеников.")
        return await cb.answer()
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="hw_menu")])
    await state.set_state(HomeworkForm.target)
    await show(cb, "📝 <b>Кому задать ДЗ?</b>\nДля пары/группы — задание получат все участники.",
               parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(HomeworkForm.target, F.data.startswith("hw_tg_") | F.data.startswith("hw_ts_"))
async def hw_target(cb: CallbackQuery, state: FSMContext):
    key = cb.data[6:]
    if cb.data.startswith("hw_tg_"):
        group = db.get_group(key)
        members = [s for s in db.get_all_students()
                   if s.get("group_id") == key and db.student_status(s) == "active"]
        label = f"👥 {group['name'] if group else 'группа'}"
    else:
        st = db.get_student(key)
        members = [st] if st else []
        label = f"👤 {st['name']}" if st else "?"
    if not members:
        await cb.answer("Ученик не найден", show_alert=True)
        return
    await state.update_data(hw_ids=[m["id"] for m in members], hw_label=label)
    await state.set_state(HomeworkForm.text)
    await show(cb, f"{h(label)}\n\n✍️ <b>Напишите задание</b> одним сообщением.\n"
                   "Например: <i>Easy Korean 2B — стр. 58, 65–67</i>", parse_mode="HTML",
               reply_markup=InlineKeyboardMarkup(inline_keyboard=[cancel_btn("ru", "hw_menu")]))
    await cb.answer()


@dp.message(HomeworkForm.text)
async def hw_text(msg: Message, state: FSMContext):
    text = (msg.text or msg.caption or "").strip()
    if not text:
        return await msg.answer("Пришлите текст задания.")
    data = await state.get_data()
    await state.update_data(hw_text=text)
    await state.set_state(HomeworkForm.due)
    today = today_seoul()
    rows = []
    nxt = next_lesson_date(data["hw_ids"][0])
    if nxt:
        rows.append([InlineKeyboardButton(text=f"📅 К следующему занятию ({date_label(nxt)})",
                                          callback_data=f"hw_due_{nxt.isoformat()}")])
    rows.append([InlineKeyboardButton(text="Через 3 дня", callback_data=f"hw_due_{(today + timedelta(days=3)).isoformat()}"),
                 InlineKeyboardButton(text="Через неделю", callback_data=f"hw_due_{(today + timedelta(days=7)).isoformat()}")])
    rows.append([InlineKeyboardButton(text="Без срока", callback_data="hw_due_none")])
    rows.append(cancel_btn("ru", "hw_menu"))
    await msg.answer("📆 <b>Срок сдачи?</b>\nМожно выбрать кнопкой или написать дату, например <i>25.12</i>.",
                     parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.message(HomeworkForm.due)
async def hw_due_typed(msg: Message, state: FSMContext):
    d = parse_user_date(msg.text or "")
    if not d or d < today_seoul():
        return await msg.answer("Не понял дату. Напишите, например, 25.12 — или выберите кнопку выше.")
    await _hw_create(msg, state, d)


@dp.callback_query(HomeworkForm.due, F.data.startswith("hw_due_"))
async def hw_due_cb(cb: CallbackQuery, state: FSMContext):
    raw = cb.data[7:]
    await _hw_create(cb, state, None if raw == "none" else date.fromisoformat(raw))
    await cb.answer()


async def _hw_create(target: Message | CallbackQuery, state: FSMContext, due: date | None) -> None:
    data = await state.get_data()
    await state.clear()
    rows = db.create_homework(data["hw_ids"], data["hw_text"], due)
    students = {s["id"]: s for s in db.get_all_students()}
    delivered, no_tg = 0, []
    for hw in rows:
        st = students.get(hw["student_id"])
        if await send_hw_notice(hw, "assigned", st):
            delivered += 1
        else:
            no_tg.append(st["name"] if st else "?")
    text = (f"✅ <b>ДЗ задано</b> — {h(data['hw_label'])}\n\n📝 {h(data['hw_text'])}\n"
            f"{hw_due_line(rows[0], 'ru')}\n\nУведомлено в Telegram: {delivered} из {len(rows)}")
    if no_tg:
        text += "\n⚠️ Без Telegram (не получат): " + h(", ".join(no_tg))
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ К домашним заданиям", callback_data="hw_menu")]])
    await show(target, text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "hw_l_sub")
async def hw_list_submitted(cb: CallbackQuery):
    items = db.get_homework_by_status(("submitted",))
    if not items:
        await show(cb, "📬 Нет заданий на проверке.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="hw_menu")]]))
        return await cb.answer()
    rows = [[InlineKeyboardButton(text=f"👁 {x['students']['name']} — {hw_short(x)}", callback_data=f"hw_show_{x['id']}")]
            for x in items[:40] if x.get("students")]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="hw_menu")])
    await show(cb, "📬 <b>На проверке</b> — нажмите, чтобы посмотреть фото и проверить:", parse_mode="HTML",
               reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("hw_show_"))
async def hw_show(cb: CallbackQuery):
    hw = db.get_homework(cb.data[8:])
    if not hw:
        return await cb.answer("Задание не найдено", show_alert=True)
    await send_hw_to_tutor(hw, title="📬 ДЗ" if hw["status"] == "submitted" else db.HW_STATUSES[hw["status"]])
    await cb.answer()


@dp.callback_query(F.data == "hw_l_open")
async def hw_list_open(cb: CallbackQuery):
    items = [x for x in db.get_homework_by_status(db.HW_OPEN) if x.get("students")]
    if not items:
        await show(cb, "🎉 Все задания сданы.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="hw_menu")]]))
        return await cb.answer()
    lines = ["⏳ <b>Не сдано:</b>\n"]
    rows = []
    for x in items[:40]:
        st = x["students"]
        rem = f", напоминаний: {x['remind_count']}" if x.get("remind_count") else ""
        ret = " ↩️ на доработке" if x["status"] == "returned" else ""
        tg = "" if st.get("telegram_id") else " (нет Telegram)"
        lines.append(f"• <b>{h(st['name'])}</b>{tg}{ret} — {h(hw_short(x, 60))}\n  {hw_due_line(x, 'ru')}{rem}")
        if st.get("telegram_id"):
            rows.append([InlineKeyboardButton(text=f"🔔 Напомнить: {st['name']} — {hw_short(x, 20)}",
                                              callback_data=f"hw_rem_{x['id']}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="hw_menu")])
    await show(cb, "\n".join(lines)[:4000], parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("hw_rem_"))
async def hw_remind_one(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    hw = db.get_homework(cb.data[7:])
    if not hw or hw["status"] not in db.HW_OPEN:
        return await cb.answer("Задание уже сдано или удалено", show_alert=True)
    ok = await send_hw_notice(hw, "remind")
    await cb.answer("🔔 Напоминание отправлено" if ok else "Не удалось отправить (нет Telegram или бот заблокирован)",
                    show_alert=not ok)


@dp.callback_query(F.data == "hw_rall")
async def hw_remind_all(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    sent = 0
    for x in db.get_homework_by_status(db.HW_OPEN):
        if x.get("students") and db.student_status(x["students"]) == "active" and await send_hw_notice(x, "remind"):
            sent += 1
    await cb.answer(f"🔔 Отправлено напоминаний: {sent}", show_alert=True)


async def _hw_apply_check(hw: dict, status: str, comment: str | None) -> bool:
    db.check_homework(hw["id"], status, comment)
    hw = {**hw, "status": status, "tutor_comment": comment}
    return await send_hw_notice(hw, status)


@dp.callback_query(F.data.startswith("hw_ok_"))
async def hw_accept(cb: CallbackQuery):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    hw = db.get_homework(cb.data[6:])
    if not hw:
        return await cb.answer("Задание не найдено", show_alert=True)
    if hw["status"] == "accepted":
        return await cb.answer("Уже принято")
    ok = await _hw_apply_check(hw, "accepted", None)
    await _hw_mark_card(cb, "✅ Принято" + ("" if ok else " (ученик не уведомлён — нет Telegram)"))
    await cb.answer("✅ Принято")


@dp.callback_query(F.data.startswith("hw_okc_") | F.data.startswith("hw_ret_"))
async def hw_ask_comment(cb: CallbackQuery, state: FSMContext):
    if not is_tutor(cb.from_user.id):
        return await cb.answer()
    action = "accepted" if cb.data.startswith("hw_okc_") else "returned"
    hw_id = cb.data[7:]
    await state.set_state(HomeworkCheck.comment)
    await state.update_data(hw_id=hw_id, hw_action=action, hw_card=cb.message.message_id)
    prompt = ("💬 Напишите комментарий — он придёт ученику вместе с «Принято»."
              if action == "accepted" else
              "↩️ Что нужно исправить? Напишите комментарий — он придёт ученику.\n(Или «-» без комментария.)")
    await cb.message.answer(prompt, reply_markup=InlineKeyboardMarkup(inline_keyboard=[cancel_btn("ru", "hw_chk_cancel")]))
    await cb.answer()


@dp.callback_query(F.data == "hw_chk_cancel")
async def hw_check_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, "Отменено. Проверить можно позже: 📝 Домашние задания → 📬 На проверке.")
    await cb.answer()


@dp.message(HomeworkCheck.comment)
async def hw_comment(msg: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    hw = db.get_homework(data["hw_id"])
    if not hw:
        return await msg.answer("Задание не найдено (возможно, удалено).")
    comment = (msg.text or "").strip()
    comment = None if comment in ("", "-") else comment
    ok = await _hw_apply_check(hw, data["hw_action"], comment)
    word = "✅ Принято" if data["hw_action"] == "accepted" else "↩️ Возвращено на доработку"
    await msg.answer(f"{word}: {h(hw['students']['name'])} — {h(hw_short(hw, 60))}" +
                     ("" if ok else "\n⚠️ Ученик не уведомлён (нет Telegram)."), parse_mode="HTML")
    try:
        await bot.edit_message_reply_markup(chat_id=msg.chat.id, message_id=data["hw_card"], reply_markup=None)
    except Exception:
        pass


async def _hw_mark_card(cb: CallbackQuery, line: str) -> None:
    try:
        await cb.message.edit_text(f"{cb.message.html_text}\n\n<b>{line}</b>", parse_mode="HTML")
    except Exception:
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

# ── ДЗ: ученик ──


@dp.message(F.text.in_(HW_STUDENT_BTN))
async def cmd_my_homework(msg: Message, state: FSMContext):
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    if not student:
        _, kb = menu_for(msg.from_user)
        return await msg.answer(L(lang, "Домашние задания появятся, когда вы станете учеником 🌿",
                                  "Homework will appear once you become a student 🌿"), reply_markup=kb)
    items = db.get_student_homework(student["id"], ("assigned", "returned", "submitted"))
    if not items:
        return await msg.answer(L(lang, "🎉 Сейчас домашних заданий нет.", "🎉 No homework right now."))
    lines = [L(lang, "📝 <b>Ваши домашние задания</b>\n", "📝 <b>Your homework</b>\n")]
    rows = []
    for x in items:
        status = {"assigned": L(lang, "нужно сдать", "to do"), "returned": L(lang, "↩️ нужно доработать", "↩️ needs fixes"),
                  "submitted": L(lang, "⏳ на проверке", "⏳ being checked")}[x["status"]]
        lines.append(f"• {h(x['description'])}\n  {hw_due_line(x, lang)} — <i>{status}</i>")
        if x["status"] in db.HW_OPEN:
            rows.append([InlineKeyboardButton(text=L(lang, "📤 Сдать: ", "📤 Submit: ") + hw_short(x),
                                              callback_data=f"hw_sub_{x['id']}")])
    await msg.answer("\n".join(lines)[:4000], parse_mode="HTML",
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)


def _hw_collect_kb(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=L(lang, "✅ Сдать на проверку", "✅ Submit for review"), callback_data="hw_done")],
        [InlineKeyboardButton(text=L(lang, "❌ Отмена", "❌ Cancel"), callback_data="hw_sub_cancel")],
    ])


def _own_open_hw(user_id: int, hw_id: str) -> tuple[dict | None, dict | None]:
    student = db.get_student_by_telegram(user_id)
    hw = db.get_homework(hw_id)
    if not student or not hw or hw["student_id"] != student["id"] or hw["status"] not in db.HW_OPEN:
        return student, None
    return student, hw


@dp.callback_query(F.data.startswith("hw_sub_") & (F.data != "hw_sub_cancel"))
async def hw_submit_start(cb: CallbackQuery, state: FSMContext):
    student, hw = _own_open_hw(cb.from_user.id, cb.data[7:])
    lang = user_lang(cb.from_user, student)
    if not hw:
        return await cb.answer(L(lang, "Это задание уже сдано или снято.", "This homework is already submitted or removed."),
                               show_alert=True)
    await state.set_state(HomeworkSubmit.files)
    await state.update_data(hw_id=hw["id"])
    already = len(db.new_homework_files(hw))
    extra = L(lang, f"\n\nУже прикреплено: {already}.", f"\n\nAlready attached: {already}.") if already else ""
    await cb.message.answer(
        L(lang, f"📸 <b>Сдаём ДЗ:</b> {h(hw['description'])}\n\nПришлите фото выполненного задания "
                "(можно несколько сразу), файл или ответ текстом.\nКогда всё отправите — нажмите «✅ Сдать на проверку».",
          f"📸 <b>Submitting:</b> {h(hw['description'])}\n\nSend photos of your work (several at once is fine), "
          "a file or a text answer.\nWhen done, tap «✅ Submit for review».") + extra,
        parse_mode="HTML", reply_markup=_hw_collect_kb(lang))
    await cb.answer()


def _file_of(msg: Message) -> tuple[str, str | None, str | None] | None:
    if msg.photo:
        return "photo", msg.photo[-1].file_id, msg.caption
    if msg.document:
        return "document", msg.document.file_id, msg.caption
    if msg.text:
        return "text", None, msg.text
    return None


async def _hw_attach(msg: Message, hw_id: str) -> int:
    f = _file_of(msg)
    if not f:
        return 0
    kind, file_id, text = f
    db.add_homework_file(hw_id, kind, file_id, text if kind == "text" else None)
    if kind != "text" and text:                      # подпись к фото тоже сохраняем как ответ
        db.add_homework_file(hw_id, "text", None, text)
    return 1


@dp.message(HomeworkSubmit.files)
async def hw_receive_file(msg: Message, state: FSMContext):
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    data = await state.get_data()
    if not await _hw_attach(msg, data["hw_id"]):
        return await msg.answer(L(lang, "Пришлите фото, файл или текст.", "Please send a photo, a file or text."))
    if _album_first(msg):
        await msg.answer(L(lang, "📎 Получено! Можно прислать ещё или нажать «✅ Сдать на проверку».",
                           "📎 Got it! Send more or tap «✅ Submit for review»."), reply_markup=_hw_collect_kb(lang))


@dp.message(StateFilter(None), F.photo | F.document)
async def hw_photo_without_state(msg: Message, state: FSMContext):
    """Ученик просто прислал фото — прикрепляем к открытому ДЗ (или спрашиваем, к какому)."""
    if is_tutor(msg.from_user.id):
        return
    student = db.get_student_by_telegram(msg.from_user.id)
    lang = user_lang(msg.from_user, student)
    if not student:
        _, kb = menu_for(msg.from_user)
        return await msg.answer(L(lang, "Выберите действие в меню 👇", "Choose an action from the menu 👇"), reply_markup=kb)
    items = db.get_student_homework(student["id"], db.HW_OPEN)
    if not items:
        if _album_first(msg):
            await msg.answer(L(lang, "Сейчас нет домашних заданий, которые нужно сдать. "
                                     "Если хотите что-то отправить преподавателю — «💬 Связаться с преподавателем».",
                               "You have no homework to submit right now. To send something to your teacher, "
                               "use «💬 Contact teacher»."))
        return
    if len(items) == 1:
        hw = items[0]
        await state.set_state(HomeworkSubmit.files)
        await state.update_data(hw_id=hw["id"])
        await _hw_attach(msg, hw["id"])
        if _album_first(msg):
            await msg.answer(L(lang, f"📎 Прикрепил к ДЗ: <b>{h(hw['description'])}</b>\n\n"
                                     "Можно прислать ещё или нажать «✅ Сдать на проверку».",
                               f"📎 Attached to homework: <b>{h(hw['description'])}</b>\n\n"
                               "Send more or tap «✅ Submit for review»."),
                             parse_mode="HTML", reply_markup=_hw_collect_kb(lang))
        return
    f = _file_of(msg)
    data = await state.get_data()
    await state.set_state(HomeworkSubmit.choose)
    await state.update_data(hw_pending=(data.get("hw_pending") or []) + [list(f)])
    if _album_first(msg):
        rows = [[InlineKeyboardButton(text=f"📝 {hw_short(x, 40)}", callback_data=f"hw_pick_{x['id']}")] for x in items]
        rows.append([InlineKeyboardButton(text=L(lang, "❌ Отмена", "❌ Cancel"), callback_data="hw_sub_cancel")])
        await msg.answer(L(lang, "К какому домашнему заданию это фото?", "Which homework is this for?"),
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.message(HomeworkSubmit.choose, F.photo | F.document)
async def hw_more_while_choosing(msg: Message, state: FSMContext):
    data = await state.get_data()
    await state.update_data(hw_pending=(data.get("hw_pending") or []) + [list(_file_of(msg))])


@dp.callback_query(F.data.startswith("hw_pick_"))
async def hw_pick(cb: CallbackQuery, state: FSMContext):
    student, hw = _own_open_hw(cb.from_user.id, cb.data[8:])
    lang = user_lang(cb.from_user, student)
    if not hw:
        return await cb.answer(L(lang, "Это задание уже сдано.", "Already submitted."), show_alert=True)
    data = await state.get_data()
    for kind, file_id, text in data.get("hw_pending") or []:
        db.add_homework_file(hw["id"], kind, file_id, text if kind == "text" else None)
        if kind != "text" and text:
            db.add_homework_file(hw["id"], "text", None, text)
    await state.set_state(HomeworkSubmit.files)
    await state.set_data({"hw_id": hw["id"]})
    await show(cb, L(lang, f"📎 Прикрепил к ДЗ: <b>{h(hw['description'])}</b>\n\nМожно прислать ещё или нажать «✅ Сдать на проверку».",
                     f"📎 Attached to: <b>{h(hw['description'])}</b>\n\nSend more or tap «✅ Submit for review»."),
               parse_mode="HTML", reply_markup=_hw_collect_kb(lang))
    await cb.answer()


@dp.callback_query(F.data == "hw_done")
async def hw_done(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    student, hw = _own_open_hw(cb.from_user.id, data.get("hw_id") or "")
    lang = user_lang(cb.from_user, student)
    if not hw:
        await state.clear()
        return await cb.answer(L(lang, "Задание уже сдано или снято.", "Already submitted or removed."), show_alert=True)
    files = db.new_homework_files(hw)
    if not files:
        return await cb.answer(L(lang, "Сначала пришлите фото или файл с заданием 📸", "Send a photo or file first 📸"),
                               show_alert=True)
    db.submit_homework(hw["id"])
    await state.clear()
    _, kb = menu_for(cb.from_user)
    await show(cb, L(lang, "✅ <b>Домашнее задание отправлено на проверку</b> ⏳\n\nЯ напишу, когда преподаватель проверит.",
                     "✅ <b>Homework sent for review</b> ⏳\n\nI'll let you know when your teacher checks it."),
               parse_mode="HTML")
    await send_hw_to_tutor({**hw, "status": "submitted", "students": student}, files)
    await cb.answer()


@dp.callback_query(F.data == "hw_sub_cancel")
async def hw_sub_cancel(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    student, hw = _own_open_hw(cb.from_user.id, data.get("hw_id") or "")
    lang = user_lang(cb.from_user, student)
    if hw:
        for f in db.new_homework_files(hw):           # неотправленные файлы убираем
            db.sb.delete("homework_files", {"id": db.eq(f["id"])})
    await show(cb, L(lang, "Отменено. Сдать можно позже: «📝 Домашнее задание».",
                     "Cancelled. You can submit later: «📝 Homework»."))
    await cb.answer()

# ── ДЗ: фоновые задачи ──


async def process_homework_notices() -> int:
    """Каждую минуту: выполняет просьбы веб-панели (уведомить ученика о новом ДЗ,
    напомнить, сообщить результат проверки, переслать фото преподавателю)."""
    done = 0
    try:
        for hw in db.get_homework_notices():
            if hw.get("resend_to_tutor"):
                db.update_homework(hw["id"], {"resend_to_tutor": False})
                await send_hw_to_tutor(hw, db.homework_files(hw["id"]),
                                       title="📎 " + db.HW_STATUSES.get(hw["status"], "ДЗ"))
                done += 1
            kind = hw.get("pending_notice")
            if kind:
                db.update_homework(hw["id"], {"pending_notice": None})   # сначала снимаем, чтобы не отправить дважды
                if kind in ("assigned", "remind", "accepted", "returned"):
                    if kind == "remind" and hw["status"] not in db.HW_OPEN:
                        continue
                    if await send_hw_notice(hw, kind):
                        done += 1
    except Exception:
        log.exception("process_homework_notices failed")
    return done


async def send_homework_reminders() -> int:
    """Ежедневно: напоминает о несданном ДЗ накануне срока и в день срока;
    преподавателю — список заданий, срок которых прошёл вчера."""
    sent = 0
    try:
        today = today_seoul()
        items = db.get_homework_by_status(db.HW_OPEN)
        for hw in items:
            st = hw.get("students")
            if not st or not hw.get("due_date") or db.student_status(st) != "active":
                continue
            diff = (to_date(hw["due_date"]) - today).days
            last = hw.get("last_reminded_at")
            if last and datetime.fromisoformat(str(last).replace("Z", "+00:00")).astimezone(SEOUL).date() == today:
                continue
            if diff in (0, 1) and await send_hw_notice(hw, "remind"):
                sent += 1
        overdue = [hw for hw in items if hw.get("students") and hw.get("due_date")
                   and to_date(hw["due_date"]) == today - timedelta(days=1)]
        if overdue:
            await notify_tutor("⏳ <b>Не сдано в срок (вчера):</b>\n" + "\n".join(
                f"• {h(x['students']['name'])} — {h(hw_short(x, 60))}" for x in overdue),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="⏳ Открыть список", callback_data="hw_l_open")]]))
    except Exception:
        log.exception("send_homework_reminders failed")
    return sent

# ── Автоматические задачи ─────────────────────────────────────────────────────


async def send_lesson_reminders() -> int:
    log.info("Напоминания о занятиях…")
    sent = 0
    default_zoom = db.get_setting(db.ZOOM_DEFAULT_KEY)
    groups_by_id = {g["id"]: g for g in db.get_groups()}
    for s in db.get_sessions_for_reminders():
        student = s.get("students")
        if not student or not student.get("telegram_id") or db.student_status(student) != "active":
            continue
        lang = student.get("telegram_lang") or "ru"
        d = to_date(s["date"])
        title = get_reminder_title((d - today_seoul()).days, lang)
        if not title:
            continue
        text = t(lang, "reminder_lesson", title=title, date=date_label(d, lang), time=s.get("time") or "")
        link = db.zoom_link_for(student, groups_by_id, default_zoom)
        if link:
            text += f"\n\n💻 Zoom: {link}"
        if await safe_send(student["telegram_id"], text):
            sent += 1
    return sent


async def send_payment_reminders() -> int:
    log.info("Напоминания об оплате…")
    sent = 0
    for s in db.get_students_with_debt():
        if s.get("telegram_id") and await safe_send(
                s["telegram_id"], t(s.get("telegram_lang") or "ru", "reminder_payment", amount=fmt_krw(s["debt"]))):
            sent += 1
    return sent


async def extend_schedules() -> None:
    """Каждый день продлевает постоянное расписание учеников на SCHEDULE_HORIZON_DAYS вперёд.
    (Раньше занятия создавались только на текущий месяц, и расписание «заканчивалось».)"""
    try:
        by_student: dict[str, dict] = {}
        for r in db.get_all_schedules():
            tm = logic.normalize_time(r.get("time"))
            if tm:
                by_student.setdefault(r["student_id"], {})[str(int(r["dow"]))] = tm
        if not by_student:
            return
        duration = logic.lesson_duration_min(db.get_tutor_store())
        today = today_seoul()
        students = db.get_all_students()
        names = {s["id"]: s["name"] for s in students if db.student_status(s) == "active"}
        group_of = {s["id"]: s.get("group_id") for s in students}
        total, problems = 0, []
        for sid, day_times in by_student.items():
            if sid not in names:
                continue
            mates = {x for x, g in group_of.items() if g and g == group_of.get(sid)}
            created, conflicts = db.fill_schedule_sessions(sid, day_times, today,
                                                           today + timedelta(days=SCHEDULE_HORIZON_DAYS), duration,
                                                           ignore_ids=mates)
            total += created
            problems += [f"  {h(names[sid])}: {date_label(d)} {tm} (занято: {h(names.get(o, '?'))})"
                         for d, tm, o in conflicts]
        log.info("extend_schedules: создано %s занятий, конфликтов %s", total, len(problems))
        if problems:
            await notify_tutor("⚠️ <b>Не удалось создать занятия по расписанию — время занято:</b>\n" + "\n".join(problems[:30]))
    except Exception:
        log.exception("extend_schedules failed")

# ── Любое другое сообщение → меню ─────────────────────────────────────────────


@dp.message()
async def handle_any_message(msg: Message, state: FSMContext):
    if is_tutor(msg.from_user.id) or await state.get_state() is not None:
        return
    lang, kb = menu_for(msg.from_user)
    if db.get_pending_application(msg.from_user.id) and not db.get_student_by_telegram(msg.from_user.id):
        await msg.answer(L(lang, "⏳ Ваша заявка на рассмотрении. Если хотите что-то уточнить — «💬 Связаться с преподавателем».",
                           "⏳ Your application is being reviewed. To ask something, use «💬 Contact teacher»."), reply_markup=kb)
    else:
        await msg.answer(L(lang, "Выберите действие в меню 👇", "Choose an action from the menu 👇"), reply_markup=kb)

# ── Запуск ────────────────────────────────────────────────────────────────────


async def main():
    scheduler = AsyncIOScheduler(timezone="Asia/Seoul")
    scheduler.add_job(send_lesson_reminders, "cron", hour=10, minute=0)
    scheduler.add_job(send_payment_reminders, "cron", day_of_week="mon", hour=10, minute=0)
    scheduler.add_job(extend_schedules, "cron", hour=3, minute=0)
    scheduler.add_job(send_zoom_links, "cron", minute="*/5")
    scheduler.add_job(process_homework_notices, "interval", minutes=1)
    scheduler.add_job(send_homework_reminders, "cron", hour=HOMEWORK_REMIND_HOUR, minute=0)
    scheduler.start()
    await extend_schedules()
    log.info("Бот запущен!")
    if TUTOR_ID:
        await safe_send(TUTOR_ID, "🤖 Бот запущен!", reply_markup=tutor_kb())
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
