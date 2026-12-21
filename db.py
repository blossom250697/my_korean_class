"""
Доступ к Supabase через REST (PostgREST) на чистом httpx.
"""
from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta
import zoneinfo

import httpx

from config import SUPABASE_URL, SUPABASE_KEY
import logic
from logic import is_active

log = logging.getLogger(__name__)
SEOUL = zoneinfo.ZoneInfo("Asia/Seoul")


def today_seoul() -> date:
    return datetime.now(SEOUL).date()


class RpcMissing(Exception):
    """RPC-функция не создана в базе (не запущен schema.sql)."""


class SupabaseClient:
    def __init__(self, url: str, key: str):
        self.url = (url or "").rstrip("/")
        self.headers = {
            "apikey": key or "",
            "Authorization": f"Bearer {key or ''}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        }
        self._client = httpx.Client(timeout=20)

    def _check(self, r: httpx.Response) -> None:
        if r.is_error:
            log.error("Supabase %s %s → %s %s", r.request.method, r.request.url.path, r.status_code, r.text[:500])
            r.raise_for_status()

    def get(self, table: str, params: dict | None = None) -> list:
        r = self._client.get(f"{self.url}/rest/v1/{table}", headers=self.headers, params=params or {})
        self._check(r)
        return r.json()

    def post(self, table: str, data, prefer: str = "return=representation"):
        r = self._client.post(f"{self.url}/rest/v1/{table}", headers={**self.headers, "Prefer": prefer}, json=data)
        self._check(r)
        if r.status_code == 204 or not r.content:
            return None
        result = r.json()
        return result[0] if isinstance(result, list) and len(result) == 1 else result

    def patch(self, table: str, data: dict, params: dict) -> list:
        r = self._client.patch(f"{self.url}/rest/v1/{table}", headers=self.headers, params=params, json=data)
        self._check(r)
        return r.json() if r.content else []

    def delete(self, table: str, params: dict) -> None:
        r = self._client.delete(f"{self.url}/rest/v1/{table}", headers=self.headers, params=params)
        self._check(r)

    def rpc(self, fn: str, params: dict) -> dict:
        r = self._client.post(f"{self.url}/rest/v1/rpc/{fn}", headers=self.headers, json=params)
        if r.status_code == 404 or (r.is_error and "PGRST202" in r.text):
            raise RpcMissing(fn)
        self._check(r)
        return r.json()


sb = SupabaseClient(SUPABASE_URL, SUPABASE_KEY)


def eq(v) -> str:
    return f"eq.{v}"


# ── Ученики ───────────────────────────────────────────────────────────────────

def get_student_by_telegram(telegram_id: int) -> dict | None:
    r = sb.get("students", {"telegram_id": eq(telegram_id), "select": "*"})
    return r[0] if r else None


def get_student(student_id: str) -> dict | None:
    r = sb.get("students", {"id": eq(student_id), "select": "*"})
    return r[0] if r else None


def get_all_students() -> list:
    return sb.get("students", {"select": "*", "order": "name"})


def create_student(data: dict) -> dict:
    data = {"id": str(uuid.uuid4()), **data}
    return sb.post("students", data)


def update_student(student_id: str, data: dict) -> None:
    sb.patch("students", data, {"id": eq(student_id)})


# ── Заявки ────────────────────────────────────────────────────────────────────

def _uuid_from(app_id: str) -> str:
    clean = app_id.replace("-", "")
    if len(clean) == 32:
        return f"{clean[0:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:32]}"
    return app_id


def create_application(data: dict) -> dict:
    data = {"id": str(uuid.uuid4()), **data}
    return sb.post("applications", data)


def get_application(app_id: str) -> dict | None:
    """Ищет заявку по UUID (с дефисами или без — в callback_data дефисы убраны)."""
    r = sb.get("applications", {"id": eq(_uuid_from(app_id)), "select": "*"})
    return r[0] if r else None


def get_new_applications() -> list:
    return sb.get("applications", {"status": "eq.new", "select": "*", "order": "created_at"})


def update_application(app_id: str, status: str) -> None:
    sb.patch("applications", {"status": status}, {"id": eq(_uuid_from(app_id))})


def get_pending_application(telegram_id: int) -> dict | None:
    """Активная анкета НОВОГО ученика (не запрос на занятие)."""
    r = sb.get("applications", {"telegram_id": eq(telegram_id), "status": "eq.new",
                                "select": "*", "order": "created_at.desc"})
    return next((a for a in r if not logic.is_lesson_request(a)), None)


# ── Занятия ───────────────────────────────────────────────────────────────────

def get_session(session_id: str) -> dict | None:
    r = sb.get("sessions", {"id": eq(session_id), "select": "*"})
    return r[0] if r else None


def get_sessions_between(start: date, end: date, active_only: bool = True) -> list:
    rows = sb.get("sessions", {"and": f"(date.gte.{start.isoformat()},date.lte.{end.isoformat()})",
                               "select": "*", "order": "date,time"})
    return [s for s in rows if is_active(s)] if active_only else rows


def get_sessions_for_date(d: date) -> list:
    return get_sessions_between(d, d)


def get_sessions_for_student(student_id: str) -> list:
    return sb.get("sessions", {"student_id": eq(student_id), "select": "*", "order": "date,time"})


def get_upcoming_sessions_for_student(student_id: str) -> list:
    """Предстоящие активные непроведённые занятия, по порядку."""
    today = today_seoul().isoformat()
    rows = sb.get("sessions", {"student_id": eq(student_id), "date": f"gte.{today}",
                               "select": "*", "order": "date,time"})
    return [s for s in rows if is_active(s) and not s.get("held")]


def add_session(session: dict) -> None:
    """Создаёт занятие. Ошибку НЕ глотает — вызывающий код должен её обработать."""
    sb.post("sessions", {"id": str(uuid.uuid4()), "held": False, "paid": False,
                         "status": "scheduled", **session}, prefer="return=minimal")


def get_sessions_for_reminders() -> list:
    """Активные непроведённые занятия сегодня и завтра (по Сеулу) вместе с учениками."""
    today = today_seoul()
    rows = sb.get("sessions", {"and": f"(date.gte.{today.isoformat()},date.lte.{(today + timedelta(days=1)).isoformat()})",
                               "held": "eq.false", "select": "*,students(*)", "order": "date,time"})
    return [s for s in rows if is_active(s)]


# ── RPC атомарные операции ────────────────────────────────────────────────────

def confirm_lesson_atomic(app_id: str, student_id: str, lesson_date: str,
                          lesson_time: str, session_id: str, duration: int) -> dict:
    """Атомарное подтверждение (проверка пересечений + защита от двойного нажатия).
    Если функции нет в базе — RpcMissing."""
    return sb.rpc("confirm_lesson", {
        "p_app_id": app_id, "p_student_id": student_id, "p_date": lesson_date,
        "p_time": lesson_time, "p_session_id": session_id, "p_duration": duration,
    })


def reschedule_lesson_atomic(old_session_id: str, new_session_id: str, student_id: str,
                             new_date: str, new_time: str, reason: str, duration: int) -> dict:
    return sb.rpc("reschedule_lesson", {
        "p_old_session_id": old_session_id, "p_new_session_id": new_session_id,
        "p_student_id": student_id, "p_new_date": new_date, "p_new_time": new_time,
        "p_reason": reason or "", "p_duration": duration,
    })


def cancel_lesson_atomic(session_id: str, reason: str = "") -> dict:
    try:
        return sb.rpc("cancel_lesson", {"p_session_id": session_id, "p_reason": reason or ""})
    except RpcMissing:
        rows = sb.patch("sessions", {"status": "cancelled", "cancelled_at": datetime.utcnow().isoformat(),
                                     "reschedule_reason": reason},
                        {"id": eq(session_id), "status": "eq.scheduled"})
        return {"ok": bool(rows), "reason": "" if rows else "not_found_or_not_scheduled"}


# ── Настройки преподавателя (страница «Расписание» веб-панели) ────────────────

def get_tutor_store() -> dict:
    """Все ключи kt_s3_* из app_settings → {key: value}. Если таблицы нет — {}."""
    try:
        rows = sb.get("app_settings", {"key": "like.kt_s3_*", "select": "key,value"})
        return {r["key"]: r["value"] for r in rows}
    except Exception as e:
        log.warning("app_settings недоступна (%s) — используются настройки по умолчанию", e)
        return {}


# ── Оплата / долги ────────────────────────────────────────────────────────────

def _safe_get(table: str, params: dict) -> list:
    try:
        return sb.get(table, params)
    except Exception as e:
        log.warning("%s fetch failed: %s", table, e)
        return []


def get_student_debt(student: dict) -> int:
    sid = student["id"]
    sessions = get_sessions_for_student(sid)
    monthly = _safe_get("monthly_payments", {"student_id": eq(sid), "select": "*"})
    payments = _safe_get("payments", {"student_id": eq(sid), "select": "*"})
    return logic.calc_debt(student, sessions, monthly, payments)


def get_students_with_debt() -> list:
    """Все должники за 4 запроса (а не по 3 запроса на каждого ученика)."""
    students = get_all_students()
    sessions = sb.get("sessions", {"held": "eq.true", "select": "*"})
    monthly = _safe_get("monthly_payments", {"select": "*"})
    payments = _safe_get("payments", {"select": "*"})
    result = []
    for s in students:
        debt = logic.calc_debt(s, sessions, monthly, payments)
        if debt > 0:
            result.append({**s, "debt": debt})
    return result


# ── Постоянное расписание ученика ─────────────────────────────────────────────

def get_student_schedule(student_id: str) -> list:
    try:
        return sb.get("student_schedule", {"student_id": eq(student_id), "select": "*", "order": "dow"})
    except Exception:
        return []


def get_all_schedules() -> list:
    return _safe_get("student_schedule", {"select": "*"})


def replace_student_schedule(student_id: str, day_times: dict) -> None:
    """Полностью заменяет расписание: day_times = {'0': '11:00', '2': '15:00'}.
    (Раньше удалённые дни недели оставались в базе.)"""
    sb.delete("student_schedule", {"student_id": eq(student_id)})
    rows = [{"id": str(uuid.uuid4()), "student_id": student_id, "dow": int(d), "time": t}
            for d, t in day_times.items()]
    if rows:
        sb.post("student_schedule", rows, prefer="return=minimal")


def delete_future_schedule_sessions(student_id: str, old_schedule: list) -> int:
    """Удаляет будущие НЕпроведённые занятия, созданные по старому расписанию
    (совпадают день недели и время). Разовые записи ученика не трогаются."""
    pattern = {(int(r["dow"]), logic.normalize_time(r["time"])) for r in old_schedule}
    if not pattern:
        return 0
    today = today_seoul().isoformat()
    rows = sb.get("sessions", {"student_id": eq(student_id), "date": f"gte.{today}",
                               "held": "eq.false", "status": "eq.scheduled", "select": "*"})
    n = 0
    for s in rows:
        d = date.fromisoformat(str(s["date"])[:10])
        if (d.weekday(), logic.normalize_time(s.get("time"))) in pattern:
            sb.delete("sessions", {"id": eq(s["id"])})
            n += 1
    return n


def fill_schedule_sessions(student_id: str, day_times: dict, start: date, end: date,
                           duration: int, ignore_ids: set | None = None) -> tuple[int, list]:
    """Создаёт занятия по расписанию на [start, end].
    • Пропускает даты, где у ученика уже есть ЛЮБОЕ занятие (в т.ч. отменённое —
      чтобы отменённые занятия не воскресали).
    • Пропускает время, занятое другим учеником (возвращает список конфликтов).
    • ignore_ids — ученики той же группы: их занятие в это время — общее, не конфликт.
    Возвращает (создано, конфликты[(date, time, id_другого_ученика)])."""
    planned = logic.schedule_dates(day_times, start, end)
    if not planned:
        return 0, []
    all_rows = get_sessions_between(start, end, active_only=False)
    own_dates = {str(s["date"])[:10] for s in all_rows if s.get("student_id") == student_id}
    skip = {student_id} | set(ignore_ids or ())
    active_others = [s for s in all_rows if is_active(s) and s.get("student_id") not in skip]
    created, conflicts = 0, []
    for d, t in planned:
        ds = d.isoformat()
        if ds in own_dates:
            continue
        st = logic.time_to_min(t)
        clash = next((o for o in active_others if str(o["date"])[:10] == ds and logic.normalize_time(o.get("time"))
                      and logic.overlaps(st, st + duration, logic.time_to_min(o["time"]),
                                         logic.time_to_min(o["time"]) + duration)), None)
        if clash:
            conflicts.append((d, t, clash.get("student_id")))
            continue
        try:
            add_session({"student_id": student_id, "date": ds, "time": t})
            created += 1
        except Exception as e:
            log.error("Не удалось создать занятие %s %s: %s", ds, t, e)
    return created, conflicts


# ── Группы (ученики, которые занимаются вместе) ──────────────────────────────

def get_groups() -> list:
    return _safe_get("student_groups", {"select": "*", "order": "name"})


def get_group(group_id: str) -> dict | None:
    r = _safe_get("student_groups", {"id": eq(group_id), "select": "*"})
    return r[0] if r else None


def group_members(student: dict, all_students: list | None = None) -> list:
    """Все ученики группы этого ученика (включая его самого). Без группы — [student]."""
    gid = student.get("group_id")
    if not gid:
        return [student]
    pool = all_students if all_students is not None else sb.get("students", {"group_id": eq(gid), "select": "*"})
    members = [s for s in pool if s.get("group_id") == gid]
    return members or [student]


def create_group(name: str, member_ids: list) -> dict:
    group = sb.post("student_groups", {"id": str(uuid.uuid4()), "name": name})
    for sid in member_ids:
        update_student(sid, {"group_id": group["id"]})
    return group


def dissolve_group(group_id: str) -> None:
    sb.patch("students", {"group_id": None}, {"group_id": eq(group_id)})
    sb.delete("student_groups", {"id": eq(group_id)})


def update_group(group_id: str, data: dict) -> None:
    sb.patch("student_groups", data, {"id": eq(group_id)})


# ── Zoom ──────────────────────────────────────────────────────────────────────
ZOOM_DEFAULT_KEY = "bot_zoom_link"


def get_setting(key: str, default=None):
    r = _safe_get("app_settings", {"key": eq(key), "select": "value"})
    return r[0]["value"] if r else default


def set_setting(key: str, value) -> None:
    sb.post("app_settings", {"key": key, "value": value, "updated_at": datetime.utcnow().isoformat()},
            prefer="resolution=merge-duplicates,return=minimal")


def zoom_link_for(student: dict, groups_by_id: dict, default: str | None) -> str | None:
    """Ссылка для ученика: ссылка группы → личная ссылка → общая ссылка."""
    group = groups_by_id.get(student.get("group_id")) if student.get("group_id") else None
    return (group or {}).get("zoom_link") or student.get("zoom_link") or default or None


def get_sessions_for_zoom() -> list:
    """Сегодняшние активные непроведённые занятия, по которым ссылка ещё не отправлена."""
    today = today_seoul().isoformat()
    rows = sb.get("sessions", {"date": eq(today), "held": "eq.false", "zoom_sent_at": "is.null",
                               "select": "*,students(*)"})
    return [s for s in rows if is_active(s)]


def mark_zoom_sent(session_id: str) -> None:
    sb.patch("sessions", {"zoom_sent_at": datetime.utcnow().isoformat()}, {"id": eq(session_id)})


# ── Статус ученика ────────────────────────────────────────────────────────────
STATUSES = {"active": "🟢 Активен", "waiting": "🟡 Ожидает", "paused": "⏸ Приостановлен"}


def student_status(student: dict | None) -> str:
    st = (student or {}).get("status") or "active"
    return st if st in STATUSES else "active"


def delete_future_sessions(student_id: str) -> int:
    """Удаляет будущие (с сегодняшнего дня) непроведённые запланированные занятия ученика."""
    rows = sb.get("sessions", {"student_id": eq(student_id), "date": f"gte.{today_seoul().isoformat()}",
                               "held": "eq.false", "status": "eq.scheduled", "select": "id"})
    for r in rows:
        sb.delete("sessions", {"id": eq(r["id"])})
    return len(rows)


def set_student_status(student_id: str, status: str, horizon_days: int = 35) -> tuple[int, int, list]:
    """Меняет статус. waiting/paused — будущие занятия убираются (расписание сохраняется);
    active — занятия по расписанию сразу создаются заново. Возвращает (удалено, создано, конфликты)."""
    if status not in STATUSES:
        raise ValueError(status)
    student = get_student(student_id)
    if not student:
        raise ValueError("student not found")
    update_student(student_id, {"status": status, "status_changed_at": datetime.utcnow().isoformat()})
    if status != "active":
        return delete_future_sessions(student_id), 0, []
    day_times = {}
    for r in get_student_schedule(student_id):
        tm = logic.normalize_time(r.get("time"))
        if tm:
            day_times[str(int(r["dow"]))] = tm
    if not day_times:
        return 0, 0, []
    today = today_seoul()
    mates = {m["id"] for m in group_members(student)}
    created, conflicts = fill_schedule_sessions(student_id, day_times, today, today + timedelta(days=horizon_days),
                                                logic.lesson_duration_min(get_tutor_store()), ignore_ids=mates)
    return 0, created, conflicts


# ── Домашние задания ──────────────────────────────────────────────────────────
HW_STATUSES = {"assigned": "📝 Задано", "submitted": "📬 На проверке",
               "accepted": "✅ Принято", "returned": "↩️ На доработке"}
HW_OPEN = ("assigned", "returned")          # ещё нужно сдать


def _now_iso() -> str:
    return datetime.utcnow().isoformat()


def create_homework(student_ids: list, description: str, due_date: date | None,
                    notice: str | None = None) -> list:
    """Одно задание сразу одному или нескольким ученикам (группе). notice='assigned' —
    уведомление отправит фоновая задача бота (так задаёт ДЗ веб-панель)."""
    batch = str(uuid.uuid4())
    rows = []
    for sid in student_ids:
        row = sb.post("homework", {
            "id": str(uuid.uuid4()), "student_id": sid, "batch_id": batch,
            "description": description.strip(), "status": "assigned",
            "due_date": due_date.isoformat() if due_date else None, "pending_notice": notice,
        })
        rows.append(row)
    return rows


def get_homework(hw_id: str) -> dict | None:
    r = _safe_get("homework", {"id": eq(hw_id), "select": "*,students(*)"})
    return r[0] if r else None


def get_student_homework(student_id: str, statuses: tuple | None = None, limit: int = 20) -> list:
    params = {"student_id": eq(student_id), "select": "*", "order": "assigned_at.desc", "limit": str(limit)}
    if statuses:
        params["status"] = f"in.({','.join(statuses)})"
    return _safe_get("homework", params)


def get_homework_by_status(statuses: tuple) -> list:
    return _safe_get("homework", {"status": f"in.({','.join(statuses)})", "select": "*,students(*)",
                                  "order": "due_date.asc.nullslast,assigned_at"})


def add_homework_file(hw_id: str, kind: str, file_id: str | None = None, text: str | None = None) -> None:
    sb.post("homework_files", {"id": str(uuid.uuid4()), "homework_id": hw_id, "kind": kind,
                               "file_id": file_id, "text": text}, prefer="return=minimal")


def homework_files(hw_id: str, since: str | None = None) -> list:
    params = {"homework_id": eq(hw_id), "select": "*", "order": "created_at"}
    if since:
        params["created_at"] = f"gt.{since}"
    return _safe_get("homework_files", params)


def new_homework_files(hw: dict) -> list:
    """Файлы текущей попытки: после возврата на доработку старые фото не пересылаются заново."""
    return homework_files(hw["id"], hw.get("checked_at") if hw.get("status") in ("returned", "submitted") else None)


def update_homework(hw_id: str, data: dict) -> None:
    sb.patch("homework", data, {"id": eq(hw_id)})


def submit_homework(hw_id: str) -> None:
    update_homework(hw_id, {"status": "submitted", "submitted_at": _now_iso()})


def check_homework(hw_id: str, status: str, comment: str | None = None) -> None:
    if status not in ("accepted", "returned"):
        raise ValueError(status)
    update_homework(hw_id, {"status": status, "checked_at": _now_iso(), "tutor_comment": comment or None})


def mark_homework_reminded(hw: dict) -> None:
    update_homework(hw["id"], {"remind_count": int(hw.get("remind_count") or 0) + 1,
                               "last_reminded_at": _now_iso()})


def get_homework_notices() -> list:
    """Задания, по которым веб-панель попросила бота что-то отправить."""
    return _safe_get("homework", {"or": "(pending_notice.not.is.null,resend_to_tutor.is.true)",
                                  "select": "*,students(*)", "order": "created_at"})
