"""
Сквозной тест бота: настоящие хендлеры aiogram + настоящая база (PostgREST поверх
Postgres со схемой schema.sql). Telegram подменён фейковой сессией.

Запуск (нужен PostgREST, НЕ боевая база — тест очищает таблицы):
    TEST_POSTGREST_URL=http://localhost:3001 TEST_POSTGREST_JWT=<jwt> pytest tests/test_bot_flow.py
"""
import asyncio
import itertools
import os
from datetime import datetime, timedelta, date

import httpx
import pytest

PGRST = os.getenv("TEST_POSTGREST_URL")
pytestmark = pytest.mark.skipif(not PGRST, reason="TEST_POSTGREST_URL не задан")

TUTOR, ANYA, BORIS, KATE, NELLY, ALEX = 1, 1001, 1002, 1003, 1004, 1005

if PGRST:
    os.environ.update(BOT_TOKEN="123456:TEST", TUTOR_CHAT_ID=str(TUTOR),
                      SUPABASE_URL="http://supabase.test", SUPABASE_KEY=os.environ["TEST_POSTGREST_JWT"])
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import AnswerCallbackQuery
    from aiogram.types import Update, Message, Chat, User, CallbackQuery, InlineKeyboardMarkup
    import db
    import main

    class StripPrefix(httpx.HTTPTransport):
        """Supabase отдаёт PostgREST по /rest/v1, локальный PostgREST — по корню."""
        def handle_request(self, request):
            request.url = httpx.URL(PGRST + request.url.path.replace("/rest/v1", "", 1),
                                    params=request.url.params)
            return super().handle_request(request)

    db.sb._client = httpx.Client(transport=StripPrefix())

    class FakeSession(BaseSession):
        def __init__(self):
            super().__init__()
            self.sent, self.ids = [], itertools.count(500)

        async def make_request(self, bot, method, timeout=None):
            self.sent.append(method)
            if isinstance(method, AnswerCallbackQuery) or not hasattr(method, "text"):
                return True
            return Message(message_id=next(self.ids), date=datetime.now(),
                           chat=Chat(id=getattr(method, "chat_id", 0) or 0, type="private"),
                           text=method.text, reply_markup=inline(method))

        async def close(self): pass
        async def stream_content(self, *a, **k): raise NotImplementedError

    main.bot.session = FakeSession()

ids = itertools.count(1)
USERS = {TUTOR: ("Учитель", "teacher"), ANYA: ("Аня", "anya_k"), BORIS: ("Борис", None), KATE: ("Катя", "kate_l"),
         NELLY: ("Нелли", "nelly"), ALEX: ("Александр", None)}


def user(uid):
    name, un = USERS[uid]
    return User(id=uid, is_bot=False, first_name=name, username=un, language_code="ru")


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def sent():
    return main.bot.session.sent


def send_photo(uid, file_id, album=None, caption=None):
    from aiogram.types import PhotoSize
    n = len(sent())
    upd = Update(update_id=next(ids), message=Message(
        message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"), from_user=user(uid),
        photo=[PhotoSize(file_id=file_id, file_unique_id=file_id, width=800, height=600)],
        media_group_id=album, caption=caption))
    run(main.dp.feed_update(main.bot, upd))
    return sent()[n:]


def alerts(methods):
    return " | ".join(m.text or "" for m in methods if isinstance(m, AnswerCallbackQuery))


def send_text(uid, text):
    n = len(sent())
    upd = Update(update_id=next(ids), message=Message(message_id=next(ids), date=datetime.now(),
                 chat=Chat(id=uid, type="private"), from_user=user(uid), text=text))
    run(main.dp.feed_update(main.bot, upd))
    return sent()[n:]


def click(uid, data, message=None):
    """Нажатие inline-кнопки. message — сообщение, к которому прикреплена кнопка."""
    n = len(sent())
    msg = message or Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"), text="…")
    upd = Update(update_id=next(ids), callback_query=CallbackQuery(
        id=str(next(ids)), from_user=user(uid), chat_instance="x", data=data, message=msg))
    run(main.dp.feed_update(main.bot, upd))
    return sent()[n:]


def inline(method):
    kb = getattr(method, "reply_markup", None)
    return kb if isinstance(kb, InlineKeyboardMarkup) else None


def as_message(method):
    """Отправленное ботом сообщение → объект Message (для последующего клика по его кнопкам)."""
    return Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=method.chat_id, type="private"),
                   text=method.text, reply_markup=inline(method))


def last(methods):
    return [m for m in methods if hasattr(m, "text") and not isinstance(m, AnswerCallbackQuery)][-1]


def texts(methods):
    return "\n---\n".join(getattr(m, "text", "") or "" for m in methods)


def buttons(method):
    kb = getattr(method, "reply_markup", None)
    return [b.callback_data for row in getattr(kb, "inline_keyboard", []) for b in row if b.callback_data]


def to(methods, chat_id):
    return [m for m in methods if getattr(m, "chat_id", None) == chat_id]


@pytest.fixture(scope="module", autouse=True)
def clean_db():
    for table in ["homework_files", "homework", "reminders_log", "payments", "monthly_payments", "student_schedule", "sessions",
                  "applications", "app_settings", "students", "student_groups"]:
        db.sb.delete(table, {"id" if table != "app_settings" else "key": "not.is.null"})
    asyncio.set_event_loop(asyncio.new_event_loop())


def test_full_flow():
    today = db.today_seoul()

    # ── 1. Новый пользователь подаёт заявку на пробное ──────────────────────
    out = send_text(ANYA, "/start")
    assert "Добро пожаловать" in texts(out)
    click(ANYA, "start_apply")
    click(ANYA, "lang_ru")
    send_text(ANYA, "Анна Ким")
    send_text(ANYA, "TOPIK 1")
    click(ANYA, "freq_2x")
    out = send_text(ANYA, "вечером в будни")          # username есть → вопрос пропускается
    assert "пожелания" in texts(out)
    out = send_text(ANYA, "нет")
    assert "Заявка отправлена" in texts(to(out, ANYA))
    tutor_msg = to(out, TUTOR)[0]
    assert "Новая заявка на пробное" in tutor_msg.text and "Анна Ким" in tutor_msg.text
    pick = next(b for b in buttons(tutor_msg) if b.startswith("pickapp_"))

    # повторная заявка не создаётся
    out = click(ANYA, "start_apply")
    assert "уже на рассмотрении" in texts(out)

    # ── 2. Преподаватель утверждает расписание: Вт 11:00, Пт 15:00, помесячно ─
    click(TUTOR, pick)
    click(TUTOR, "tfreq_2x")
    click(TUTOR, "tday_1")
    click(TUTOR, "tday_4")
    click(TUTOR, "tdays_done")
    out = send_text(TUTOR, "в 11")                      # некорректно → переспрашивает
    assert "Не понял время" in texts(out)
    send_text(TUTOR, "11:00")
    send_text(TUTOR, "15.00")
    click(TUTOR, "free_no")
    out = click(TUTOR, "paytype_monthly")
    assert "помесячно" in texts(out)
    out = click(TUTOR, "sched_confirm")
    assert "добавлен(а) в ученики" in texts(out)
    anya = db.get_student_by_telegram(ANYA)
    assert anya and anya["payment_type"] == "monthly"
    anya_sessions = db.get_upcoming_sessions_for_student(anya["id"])
    assert len(anya_sessions) >= 8
    assert {(date.fromisoformat(s["date"]).weekday(), s["time"]) for s in anya_sessions} == {(1, "11:00"), (4, "15:00")}
    assert "одобрена" in texts(to(out, ANYA))

    # ── 3. Второй ученик с тем же временем во вторник → конфликт, не дубль ───
    app_b = db.create_application({"telegram_id": BORIS, "name": "Борис", "frequency": "2x", "kind": "trial",
                                   "status": "new", "lang": "ru"})
    click(TUTOR, f"pickapp_{app_b['id']}")
    click(TUTOR, "tfreq_2x")
    click(TUTOR, "tday_1")
    click(TUTOR, "tdays_done")
    send_text(TUTOR, "12:00")                           # пересекается с 11:00–14:00 Ани
    click(TUTOR, "free_yes")
    click(TUTOR, "paytype_perSession")
    out = click(TUTOR, "sched_confirm")
    assert "Не созданы (время занято)" in texts(out) and "Аня" not in texts(out) or "Анна Ким" in texts(out)
    boris = db.get_student_by_telegram(BORIS)
    assert db.get_upcoming_sessions_for_student(boris["id"]) == []

    # ── 4. Аня записывается на разовые занятия (2 в одном запросе) ──────────
    out = send_text(ANYA, "🗓 Записаться на занятие")
    date_btns = [b for b in buttons(last(out)) if b.startswith("bookdate_")]
    assert date_btns, "должны быть свободные даты"
    # первая подходящая среда или суббота (без постоянных занятий)
    wanted = next(b for b in date_btns if date.fromisoformat(b[9:]).weekday() in (2, 5))
    wanted_date = date.fromisoformat(wanted[9:])
    assert all(date.fromisoformat(b[9:]).weekday() not in (0, 3, 6) for b in date_btns), "Пн/Чт/Вс — дни работы/отдыха"
    out = click(ANYA, wanted)
    assert buttons(last(out))[:3] == ["booktime_11:00", "booktime_15:00", "booktime_19:00"]
    click(ANYA, "booktime_11:00")
    click(ANYA, "book_add_more")
    out = click(ANYA, wanted)
    assert "booktime_11:00" not in buttons(last(out)), "уже выбранное время не предлагается второй раз"
    click(ANYA, "booktime_15:00")
    out = click(ANYA, "book_confirm")
    assert "Запрос отправлен" in texts(to(out, ANYA)) or "Запрос отправлен" in texts(out)
    req_msg = to(out, TUTOR)[0]
    approve = [b for b in buttons(req_msg) if b.startswith("apl_")]
    assert len(approve) == 2

    # ── 5. Преподаватель подтверждает первое — второе остаётся в сообщении ───
    out = click(TUTOR, approve[0], as_message(req_msg))
    edit = next(m for m in out if hasattr(m, "text") and "Подтверждено" in (m.text or ""))
    assert len([b for b in buttons(edit) if b.startswith("apl_")]) == 1
    assert "Занятие подтверждено" in texts(to(out, ANYA))
    out = click(TUTOR, approve[0], as_message(req_msg))       # повторное нажатие
    assert "уже обработан" in texts(out)
    assert any(s["date"] == wanted_date.isoformat() and s["time"] == "11:00"
               for s in db.get_upcoming_sessions_for_student(anya["id"]))

    # ── 6. Устаревший запрос Бориса на то же время → конфликт, занятие не создаётся
    stale = db.create_application({"telegram_id": BORIS, "name": "Борис", "kind": "lesson", "status": "new",
                                   "student_id": boris["id"], "session_date": wanted_date.isoformat(),
                                   "session_time": "12:00", "lang": "ru"})
    out = click(TUTOR, "apl_" + stale["id"].replace("-", ""))
    alert = next(m for m in out if isinstance(m, AnswerCallbackQuery))
    assert "уже занято" in (alert.text or "")
    assert db.get_application(stale["id"])["status"] == "new"

    # ── 7. Аня переносит ближайшее занятие ──────────────────────────────────
    upcoming = db.get_upcoming_sessions_for_student(anya["id"])
    first = next(s for s in upcoming if date.fromisoformat(s["date"]) >= main.min_booking_date()
                 and date.fromisoformat(s["date"]).weekday() in (1, 4))
    out = send_text(ANYA, "🔄 Перенести занятие")
    click(ANYA, f"rsch_{first['id']}")
    out = click(ANYA, f"rschdate_{wanted_date.isoformat()}")  # та же среда/суббота
    times = [b for b in buttons(last(out)) if b.startswith("rschtime_")]
    assert "rschtime_11:00" not in times and "rschtime_19:00" in times
    click(ANYA, "rschtime_19:00")
    out = click(ANYA, "rsch_confirm")
    assert "Занятие перенесено" in texts(out) and "перенёс занятие" in texts(to(out, TUTOR))
    assert db.get_session(first["id"])["status"] == "rescheduled"

    # ── 8. Преподаватель отменяет занятие — ученица получает уведомление ─────
    target = db.get_upcoming_sessions_for_student(anya["id"])[0]
    click(TUTOR, f"csess_{anya['id']}")
    out = click(TUTOR, f"dosess_{target['id']}")
    assert "Уведомлено в Telegram: 1 из 1" in texts(out) and "отменено преподавателем" in texts(to(out, ANYA))
    assert db.get_session(target["id"])["status"] == "cancelled"

    # Продление расписания не воскрешает отменённые/перенесённые даты
    before = len(db.get_sessions_for_student(anya["id"]))
    run(main.extend_schedules())
    assert len(db.get_sessions_for_student(anya["id"])) == before

    # ── 9. Долг и баланс ────────────────────────────────────────────────────
    past = (today - timedelta(days=3)).isoformat()
    db.add_session({"student_id": anya["id"], "date": past, "time": "11:00", "held": True})
    out = send_text(ANYA, "💰 Мой баланс")
    assert "300 000 ₩" in texts(out)
    db.sb.post("monthly_payments", {"student_id": anya["id"], "year": int(past[:4]), "month": int(past[5:7]), "paid": True})
    db.sb.post("payments", {"student_id": anya["id"], "amount": 300000, "period": past[:7]})
    out = send_text(ANYA, "💰 Мой баланс")
    assert "задолженности нет" in texts(out)
    out = send_text(TUTOR, "💸 Должники")
    assert "Долгов нет" in texts(out)

    # ── 10. Привязка существующего ученика только с подтверждением ───────────
    kate = db.create_student({"name": "Катерина Ли", "frequency": "2x", "payment_type": "perSession"})
    out = send_text(KATE, "/link Катерина")
    assert "Запрос отправлен" in texts(to(out, KATE))
    assert db.get_student(kate["id"]).get("telegram_id") is None
    ok_btn = next(b for b in buttons(to(out, TUTOR)[0]) if b.startswith("lnkok_"))
    out = click(KATE, ok_btn)                                  # не преподаватель — отказ
    assert db.get_student(kate["id"]).get("telegram_id") is None
    click(TUTOR, ok_btn)
    assert db.get_student(kate["id"])["telegram_id"] == KATE

    # ── 11. Изменение расписания заменяет будущие занятия по старому шаблону ──
    click(TUTOR, f"sedit_{anya['id']}")
    click(TUTOR, "tday_1")       # снять вторник
    click(TUTOR, "tday_4")       # снять пятницу
    click(TUTOR, "tday_2")       # поставить среду
    click(TUTOR, "tdays_done")
    out = send_text(TUTOR, "19:00")
    out = click(TUTOR, "sched_confirm")
    assert "Расписание обновлено" in texts(out)
    pattern = {(date.fromisoformat(s["date"]).weekday(), s["time"])
               for s in db.get_upcoming_sessions_for_student(anya["id"])}
    assert (1, "11:00") not in pattern and (4, "15:00") not in pattern and (2, "19:00") in pattern
    assert [int(r["dow"]) for r in db.get_student_schedule(anya["id"])] == [2]

    # ── 12. Напоминания: сегодня/завтра, отменённые не напоминаются ─────────
    tomorrow = (today + timedelta(days=1)).isoformat()
    db.add_session({"student_id": kate["id"], "date": tomorrow, "time": "15:00"})
    db.add_session({"student_id": kate["id"], "date": tomorrow, "time": "19:00", "status": "cancelled"})
    n = len(sent())
    count = run(main.send_lesson_reminders())
    kate_msgs = to(sent()[n:], KATE)
    assert len(kate_msgs) == 1 and "Завтра у вас занятие" in kate_msgs[0].text and "15:00" in kate_msgs[0].text
    assert count >= 1


def test_groups_and_zoom():
    today = db.today_seoul()
    horizon = today + timedelta(days=main.SCHEDULE_HORIZON_DAYS)
    nelly = db.create_student({"name": "Тен Нелли", "frequency": "2x", "payment_type": "monthly",
                               "telegram_id": NELLY, "telegram_lang": "ru"})
    alex = db.create_student({"name": "Кривенцев Александр", "frequency": "2x", "payment_type": "monthly",
                              "telegram_id": ALEX, "telegram_lang": "ru"})
    mon = {"0": "19:00"}
    db.replace_student_schedule(nelly["id"], mon)
    assert db.fill_schedule_sessions(nelly["id"], mon, today, horizon, 180)[0] >= 4
    # без группы Александр в то же время — конфликт
    created, conflicts = db.fill_schedule_sessions(alex["id"], mon, today, horizon, 180)
    assert created == 0 and conflicts

    # ── Объединяем через бота ──
    out = send_text(TUTOR, "👥 Пары и группы")
    assert "grp_new" in buttons(last(out))
    click(TUTOR, "grp_new")
    click(TUTOR, f"grp_t_{nelly['id']}")
    click(TUTOR, f"grp_t_{alex['id']}")
    out = click(TUTOR, "grp_done")                      # у Александра расписания нет → берётся Неллино
    assert "Группа создана" in texts(out)
    nelly, alex = db.get_student(nelly["id"]), db.get_student(alex["id"])
    assert nelly["group_id"] and nelly["group_id"] == alex["group_id"]
    n_dates = {s["date"] for s in db.get_upcoming_sessions_for_student(nelly["id"])}
    a_dates = {s["date"] for s in db.get_upcoming_sessions_for_student(alex["id"])}
    assert n_dates == a_dates and len(a_dates) >= 4
    # ночное продление больше не жалуется на конфликт
    n = len(sent())
    run(main.extend_schedules())
    assert "время занято" not in texts(to(sent()[n:], TUTOR))
    # RPC: общее время группы не считается конфликтом, для чужого ученика — считается
    d0 = sorted(a_dates)[0]
    own = next(s for s in db.get_upcoming_sessions_for_student(alex["id"]) if s["date"] == d0)
    assert db.sb.rpc("lesson_time_conflict", {"p_date": d0, "p_time": "19:00", "p_duration": 180,
                                              "p_exclude_id": own["id"], "p_student_id": alex["id"]}) is False
    kate = db.get_student_by_telegram(KATE)
    assert db.sb.rpc("lesson_time_conflict", {"p_date": d0, "p_time": "19:00", "p_duration": 180,
                                              "p_student_id": kate["id"]}) is True

    # ── Отмена преподавателем — у обоих ──
    target = db.get_upcoming_sessions_for_student(nelly["id"])[0]
    out = click(TUTOR, f"dosess_{target['id']}")
    assert "Уведомлено в Telegram: 2 из 2" in texts(out)
    assert to(out, NELLY) and to(out, ALEX)
    assert target["date"] not in {s["date"] for s in db.get_upcoming_sessions_for_student(alex["id"])}

    # ── Перенос учеником — переносится общее занятие ──
    upcoming = [s for s in db.get_upcoming_sessions_for_student(nelly["id"])
                if date.fromisoformat(s["date"]) >= main.min_booking_date()]
    first = upcoming[0]
    send_text(NELLY, "🔄 Перенести занятие")
    out = click(NELLY, f"rsch_{first['id']}")
    dates = [b for b in buttons(last(out)) if b.startswith("rschdate_")]
    out = click(NELLY, dates[0])
    tm = [b for b in buttons(last(out)) if b.startswith("rschtime_")][0]
    click(NELLY, tm)
    out = click(NELLY, "rsch_confirm")
    assert "Занятие перенесено" in texts(to(out, NELLY)) or "Занятие перенесено" in texts(out)
    assert "перенёс(ла) ваше общее занятие" in texts(to(out, ALEX))
    assert "Перенесено и для" in texts(to(out, TUTOR))
    new_d, new_t = dates[0][9:], tm[9:]
    for st in (nelly, alex):
        ss = db.get_upcoming_sessions_for_student(st["id"])
        assert any(s["date"] == new_d and s["time"] == new_t for s in ss)
        assert first["date"] not in {s["date"] for s in ss}

    # ── Zoom ──
    send_text(TUTOR, "💻 Zoom")
    click(TUTOR, "zm_t_d")
    out = send_text(TUTOR, "не ссылка")
    assert "не похоже на ссылку" in texts(out)
    send_text(TUTOR, "https://zoom.us/j/111")
    assert db.get_setting(db.ZOOM_DEFAULT_KEY) == "https://zoom.us/j/111"
    click(TUTOR, f"zm_t_g_{nelly['group_id']}")
    send_text(TUTOR, "https://zoom.us/j/222")

    now = datetime.now(db.SEOUL).replace(second=0, microsecond=0)
    start = now + timedelta(minutes=20)
    if start.date() != now.date():
        return                                          # около полуночи окно не проверить
    for st in (nelly, alex):
        db.add_session({"student_id": st["id"], "date": now.date().isoformat(), "time": start.strftime("%H:%M")})
    db.add_session({"student_id": kate["id"], "date": now.date().isoformat(),
                    "time": (now + timedelta(minutes=90)).strftime("%H:%M")})    # ещё рано
    n = len(sent())
    count = run(main.send_zoom_links(now))
    new = sent()[n:]
    assert count >= 2
    assert "zoom.us/j/222" in texts(to(new, NELLY)) and "zoom.us/j/222" in texts(to(new, ALEX))
    assert not to(new, KATE)
    n = len(sent())
    assert run(main.send_zoom_links(now)) == 0          # второй раз не шлёт
    # через час подходит занятие Кати — общая ссылка
    assert run(main.send_zoom_links(now + timedelta(minutes=70))) == 1
    assert "zoom.us/j/111" in texts(to(sent()[n:], KATE))

    # ── Разъединение ──
    click(TUTOR, f"grp_del_{nelly['group_id']}")
    assert db.get_student(alex["id"]).get("group_id") is None and db.get_groups() == []


def test_student_status():
    today = db.today_seoul()
    st = db.create_student({"name": "Статус Тест", "frequency": "2x", "payment_type": "monthly",
                            "telegram_id": 1006, "telegram_lang": "ru"})
    assert db.student_status(st) == "active"
    sched = {"5": "11:00"}                                   # суббота
    db.replace_student_schedule(st["id"], sched)
    db.fill_schedule_sessions(st["id"], sched, today, today + timedelta(days=main.SCHEDULE_HORIZON_DAYS), 180)
    n0 = len(db.get_upcoming_sessions_for_student(st["id"]))
    assert n0 >= 4

    # список учеников показывает статусы и кнопку
    out = send_text(TUTOR, "👥 Ученики")
    assert "🟢 Активен" in texts(out) and "st_pick" in buttons(last(out))
    click(TUTOR, "st_pick")
    out = click(TUTOR, f"st_s_{st['id']}")
    assert f"st_v_paused_{st['id']}" in buttons(last(out))
    out = click(TUTOR, f"st_v_paused_{st['id']}")
    assert "Приостановлен" in texts(out) and f"Убрано будущих занятий: {n0}" in texts(out)
    assert db.get_upcoming_sessions_for_student(st["id"]) == []
    assert db.get_student(st["id"])["status"] == "paused"
    # ночное продление не создаёт занятия приостановленному
    run(main.extend_schedules())
    assert db.get_upcoming_sessions_for_student(st["id"]) == []
    # расписание сохранено, при возврате занятия создаются сразу
    assert db.get_student_schedule(st["id"])
    out = click(TUTOR, f"st_v_active_{st['id']}")
    assert "Создано занятий по расписанию" in texts(out)
    assert len(db.get_upcoming_sessions_for_student(st["id"])) == n0
    with pytest.raises(Exception):
        db.update_student(st["id"], {"status": "unknown"})     # CHECK в базе


def test_homework():
    from aiogram.methods import SendMediaGroup, SendPhoto
    today = db.today_seoul()
    nelly, alex = db.get_student_by_telegram(NELLY), db.get_student_by_telegram(ALEX)
    for st in (nelly, alex):
        db.update_student(st["id"], {"status": "active"})
    gid = nelly["group_id"] or db.create_group("Нелли + Александр", [nelly["id"], alex["id"]])["id"]

    # ── Преподаватель задаёт ДЗ паре ──
    out = send_text(TUTOR, "📝 Домашние задания")
    assert "hw_new" in buttons(last(out))
    out = click(TUTOR, "hw_new")
    assert f"hw_tg_{gid}" in buttons(last(out))
    click(TUTOR, f"hw_tg_{gid}")
    out = send_text(TUTOR, "Easy Korean 2B — стр. 58, 65–67")
    due = [b for b in buttons(last(out)) if b.startswith("hw_due_")]
    assert due[0] != "hw_due_none"                      # первая кнопка — «к следующему занятию»
    out = send_text(TUTOR, "31.13")
    assert "Не понял дату" in texts(out)
    d3 = (today + timedelta(days=3)).isoformat()
    out = click(TUTOR, f"hw_due_{d3}")
    assert "ДЗ задано" in texts(to(out, TUTOR)) and "Уведомлено в Telegram: 2 из 2" in texts(out)
    for uid in (NELLY, ALEX):
        msg = last(to(out, uid))
        assert "Новое домашнее задание" in msg.text and "стр. 58, 65–67" in msg.text
        assert any(b.startswith("hw_sub_") for b in buttons(msg))
    hw_n = db.get_student_homework(nelly["id"])[0]
    hw_a = db.get_student_homework(alex["id"])[0]
    assert hw_n["batch_id"] == hw_a["batch_id"] and hw_n["due_date"] == d3

    # ── Нелли просто присылает альбом из 3 фото — прикрепляется к единственному ДЗ, ответ один ──
    out = send_photo(NELLY, "ph1", album="alb1") + send_photo(NELLY, "ph2", album="alb1") + \
        send_photo(NELLY, "ph3", album="alb1", caption="упр. 4 не поняла")
    assert texts(to(out, NELLY)).count("Прикрепил к ДЗ") == 1
    out = click(NELLY, "hw_done")
    assert "отправлено на проверку" in texts(to(out, NELLY))
    media = [m for m in out if isinstance(m, SendMediaGroup)]
    assert media and len(media[0].media) == 3 and media[0].chat_id == TUTOR
    card = last(to(out, TUTOR))
    assert "ДЗ сдано" in card.text and "Тен Нелли" in card.text and "упр. 4 не поняла" in card.text
    assert f"hw_ok_{hw_n['id']}" in buttons(card)
    assert db.get_homework(hw_n["id"])["status"] == "submitted"

    # ── Александр: «Сдать» без фото нельзя; сдаёт текстом через меню ──
    out = send_text(ALEX, "📝 Домашнее задание")
    assert f"hw_sub_{hw_a['id']}" in buttons(last(out))
    click(ALEX, f"hw_sub_{hw_a['id']}")
    out = click(ALEX, "hw_done")
    assert "Сначала пришлите" in alerts(out)
    send_text(ALEX, "제 숙제 답입니다")
    out = click(ALEX, "hw_done")
    assert "제 숙제 답입니다" in texts(to(out, TUTOR))
    out = send_text(ALEX, "📝 Домашнее задание")
    assert "на проверке" in texts(out)

    # ── Возврат на доработку с комментарием ──
    out = click(TUTOR, f"hw_ret_{hw_n['id']}", message=as_message(card))
    out = send_text(TUTOR, "Исправьте упр. 4 на стр. 66")
    assert "Возвращено на доработку" in texts(to(out, TUTOR))
    msg = last(to(out, NELLY))
    assert "нужно доработать" in msg.text and "Исправьте упр. 4" in msg.text
    assert f"hw_sub_{hw_n['id']}" in buttons(msg)
    assert db.get_homework(hw_n["id"])["status"] == "returned"

    # ── Повторная сдача: преподавателю приходит только новое фото ──
    click(NELLY, f"hw_sub_{hw_n['id']}")
    send_photo(NELLY, "ph4")
    out = click(NELLY, "hw_done")
    photos = [m for m in out if isinstance(m, SendPhoto)]
    assert len(photos) == 1 and photos[0].photo == "ph4"
    assert not [m for m in out if isinstance(m, SendMediaGroup)]
    out = click(TUTOR, f"hw_ok_{hw_n['id']}", message=as_message(last(to(out, TUTOR))))
    assert "принято" in texts(to(out, NELLY))
    assert db.get_homework(hw_n["id"])["status"] == "accepted"

    # ── Принять с комментарием ──
    click(TUTOR, f"hw_okc_{hw_a['id']}")
    out = send_text(TUTOR, "Отлично, 잘했어요!")
    assert "принято" in texts(to(out, ALEX)) and "잘했어요" in texts(to(out, ALEX))

    # ── Автонапоминания: в день срока — один раз в день ──
    hw_t = db.create_homework([nelly["id"]], "Выучить слова урока 12", today)[0]
    out_n = len(sent())
    assert run(main.send_homework_reminders()) == 1
    msg = last(to(sent()[out_n:], NELLY))
    assert "Напоминание" in msg.text and "Выучить слова урока 12" in msg.text and "(сегодня)" in msg.text
    assert run(main.send_homework_reminders()) == 0
    assert db.get_homework(hw_t["id"])["remind_count"] == 1

    # ── Ручное напоминание из бота ──
    out = click(TUTOR, "hw_l_open")
    assert f"hw_rem_{hw_t['id']}" in buttons(last(out))
    out = click(TUTOR, f"hw_rem_{hw_t['id']}")
    assert "отправлено" in alerts(out) and "Напоминание" in texts(to(out, NELLY))

    # ── Просрочено вчера → сводка преподавателю ──
    db.create_homework([alex["id"]], "Прописи", today - timedelta(days=1))
    n = len(sent())
    run(main.send_homework_reminders())
    assert "Не сдано в срок" in texts(to(sent()[n:], TUTOR))

    # ── Запросы веб-панели обрабатывает бот ──
    hw_w = db.create_homework([alex["id"]], "Из веб-панели: стр. 70", None, notice="assigned")[0]
    db.update_homework(hw_n["id"], {"resend_to_tutor": True})
    n = len(sent())
    assert run(main.process_homework_notices()) == 2
    new = sent()[n:]
    assert "Из веб-панели: стр. 70" in texts(to(new, ALEX))
    assert len([m for m in new if isinstance(m, SendMediaGroup)]) == 1        # 4 фото Нелли
    assert db.get_homework(hw_w["id"])["pending_notice"] is None
    assert run(main.process_homework_notices()) == 0

    # ── Отмена сдачи удаляет неотправленные фото ──
    click(ALEX, f"hw_sub_{hw_w['id']}")
    send_photo(ALEX, "phx")
    click(ALEX, "hw_sub_cancel")
    assert db.new_homework_files(db.get_homework(hw_w["id"])) == []

    # ── Несколько открытых ДЗ: бот спрашивает, к какому ──
    out = send_photo(ALEX, "phy")
    picks = [b for b in buttons(last(to(out, ALEX))) if b.startswith("hw_pick_")]
    assert len(picks) == 2
    click(ALEX, f"hw_pick_{hw_w['id']}")
    out = click(ALEX, "hw_done")
    assert "отправлено на проверку" in texts(to(out, ALEX))
    assert [f["file_id"] for f in db.homework_files(hw_w["id"])] == ["phy"]
