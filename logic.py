"""
Чистая логика без сети: время, слоты, расписание, расчёт долга.
Правила здесь должны совпадать с веб-панелью (index.html) — см. комментарии.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

# ── Тарифы ────────────────────────────────────────────────────────────────────
MONTHLY_RATES = {"2x": 300_000, "3x": 450_000}
SESSION_RATE = 37_500                      # разовое занятие (= 300 000 / 8 = 450 000 / 12)

# ── Статусы занятий ───────────────────────────────────────────────────────────
INACTIVE_STATUSES = ("cancelled", "rescheduled")


def is_active(session: dict) -> bool:
    """Занятие не отменено и не перенесено (проведённые тоже считаются активными)."""
    return (session.get("status") or "scheduled") not in INACTIVE_STATUSES


# ── Время ─────────────────────────────────────────────────────────────────────
_TIME_RE = re.compile(r"^\s*(\d{1,2})[:.](\d{2})(?::\d{2})?\s*$")


def normalize_time(value) -> str | None:
    """'9:00', '09.00', '09:00:00' → '09:00'. Некорректное значение → None."""
    if not value:
        return None
    m = _TIME_RE.match(str(value))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return f"{h:02d}:{mi:02d}"


def time_to_min(value: str) -> int:
    t = normalize_time(value)
    if t is None:
        raise ValueError(f"bad time: {value!r}")
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def min_to_time(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def overlaps(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    return start_a < end_b and end_a > start_b


# ── Расписание преподавателя (данные страницы «Расписание» веб-панели) ─────────
# Ключи совпадают с index.html (KS.*). Значения хранятся в таблице app_settings.
DEFAULT_SETTINGS = {"startHour": 11, "startMin": 0, "lessonDuration": 3,
                    "breakDuration": 1, "slotsCount": 3}
DEFAULT_DOW_TYPES = {"0": "work", "1": "normal", "2": "normal", "3": "work",
                     "4": "normal", "5": "normal", "6": "rest"}


def k_settings() -> str: return "kt_s3_settings"
def k_dow_last() -> str: return "kt_s3_dow_last"
def k_dow(y, m) -> str: return f"kt_s3_dow_{y}_{m}"
def k_dtype(y, m) -> str: return f"kt_s3_dtype_{y}_{m}"
def k_slots(y, m) -> str: return f"kt_s3_slots_{y}_{m}"
def k_ctime(y, m) -> str: return f"kt_s3_ctime_{y}_{m}"


def tutor_slot_settings(store: dict) -> dict:
    s = {**DEFAULT_SETTINGS, **(store.get(k_settings()) or {})}
    for k in ("startHour", "startMin", "slotsCount"):
        s[k] = int(float(s.get(k) or 0))
    for k in ("lessonDuration", "breakDuration"):
        s[k] = float(s.get(k) or 0)
    if s["lessonDuration"] <= 0:
        s["lessonDuration"] = DEFAULT_SETTINGS["lessonDuration"]
    return s


def lesson_duration_min(store: dict) -> int:
    return int(round(tutor_slot_settings(store)["lessonDuration"] * 60))


def gen_slots(settings: dict) -> list[dict]:
    """То же, что genSlots() в index.html: [{'id':'slot0','start':660,'end':840}, …]."""
    slots = []
    cur = settings["startHour"] * 60 + settings["startMin"]
    dur = int(round(settings["lessonDuration"] * 60))
    brk = int(round(settings["breakDuration"] * 60))
    for i in range(settings["slotsCount"]):
        end = cur + dur
        if end > 24 * 60:
            break
        slots.append({"id": f"slot{i}", "start": cur, "end": end})
        cur = end + brk
        if cur >= 24 * 60:
            break
    return slots


def day_type(store: dict, d: date) -> str:
    ds = d.isoformat()
    dtypes = store.get(k_dtype(d.year, d.month)) or {}
    if ds in dtypes:
        return dtypes[ds]
    dows = store.get(k_dow(d.year, d.month)) or store.get(k_dow_last()) or DEFAULT_DOW_TYPES
    return dows.get(str(d.weekday()), "normal")


def tutor_slots_for_date(store: dict, d: date) -> list[dict]:
    """Слоты, которые преподаватель открыл на дату (без учёта уже записанных учеников).
    Рабочий день / выходной / отгул → слотов нет. Слот, отмеченный «Занята», исключается."""
    if day_type(store, d) != "normal":
        return []
    ds = d.isoformat()
    slot_marks = store.get(k_slots(d.year, d.month)) or {}
    custom = store.get(k_ctime(d.year, d.month)) or {}
    result = []
    for slot in gen_slots(tutor_slot_settings(store)):
        key = f"{ds}_{slot['id']}"
        if slot_marks.get(key) == "busy":
            continue
        ct = custom.get(key)
        if ct:
            start = int(ct.get("fH", 0)) * 60 + int(ct.get("fM", 0))
            end = int(ct.get("tH", 0)) * 60 + int(ct.get("tM", 0))
            if end <= start:
                continue
            slot = {**slot, "start": start, "end": end}
        result.append(slot)
    return result


def free_slots_for_date(store: dict, d: date, sessions_on_date: list[dict]) -> list[str]:
    """Свободное время начала занятия ('HH:MM') на дату с учётом занятий всех учеников."""
    dur = lesson_duration_min(store)
    busy = []
    for s in sessions_on_date:
        if not is_active(s):
            continue
        t = normalize_time(s.get("time"))
        if t:
            st = time_to_min(t)
            busy.append((st, st + dur))
    free = []
    for slot in tutor_slots_for_date(store, d):
        start = slot["start"]
        end = max(slot["end"], start + dur)
        if any(overlaps(start, end, bs, be) for bs, be in busy):
            continue
        free.append(min_to_time(start))
    return free


# ── Постоянное расписание ученика ─────────────────────────────────────────────
def schedule_dates(day_times: dict, start: date, end: date) -> list[tuple[date, str]]:
    """day_times = {'0': '11:00', '3': '15:00'} → [(date, 'HH:MM'), …] в диапазоне [start, end]."""
    out = []
    d = start
    while d <= end:
        t = day_times.get(str(d.weekday()))
        if t:
            out.append((d, t))
        d += timedelta(days=1)
    return out


# ── Долг ──────────────────────────────────────────────────────────────────────
def calc_debt(student: dict, sessions: list[dict], monthly_payments: list[dict],
              payments: list[dict]) -> int:
    """Тот же алгоритм, что calcDebt() в index.html.

    • Первые free_count ПРОВЕДЁННЫХ занятий бесплатны (если has_free).
    • Помесячная оплата: каждый месяц, где было платное проведённое занятие и месяц
      не отмечен оплаченным, — долг по месячному тарифу. Записи в «Платежах» для
      помесячных учеников — это история (они же отмечают месяц оплаченным),
      поэтому второй раз из долга не вычитаются.
    • Оплата по занятиям: каждое платное проведённое занятие без галочки ₩ — долг по
      разовому тарифу, минус сумма внесённых платежей.
    """
    sid = student["id"]
    held = sorted((s for s in sessions if s.get("student_id") == sid and s.get("held")),
                  key=lambda s: str(s.get("date")))
    free_count = int(student.get("free_count") or 0) if student.get("has_free") else 0
    billable = held[free_count:]

    if student.get("payment_type") == "monthly":
        rate = MONTHLY_RATES.get(student.get("frequency"), MONTHLY_RATES["2x"])
        paid_months = {(int(p["year"]), int(p["month"])) for p in monthly_payments
                       if p.get("student_id") == sid and p.get("paid")}
        months = {(int(str(s["date"])[:4]), int(str(s["date"])[5:7])) for s in billable}
        return sum(rate for ym in months if ym not in paid_months)

    debt = sum(SESSION_RATE for s in billable if not s.get("paid"))
    paid_amount = sum(int(float(p.get("amount") or 0)) for p in payments if p.get("student_id") == sid)
    return max(0, debt - paid_amount)


def is_lesson_request(app: dict) -> bool:
    """Заявка на конкретное занятие от существующего ученика (а не анкета нового)."""
    if app.get("kind") == "lesson":
        return True
    msg = str(app.get("message") or "")
    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", msg))
