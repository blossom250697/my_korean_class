from datetime import date

import pytest

import logic


def test_normalize_time():
    assert logic.normalize_time("9:00") == "09:00"
    assert logic.normalize_time("09.30") == "09:30"
    assert logic.normalize_time("11:00:00") == "11:00"
    assert logic.normalize_time("25:00") is None
    assert logic.normalize_time("утром") is None
    assert logic.normalize_time("") is None


def test_gen_slots_default_matches_web_panel():
    s = logic.tutor_slot_settings({})
    assert [(x["start"], x["end"]) for x in logic.gen_slots(s)] == [(660, 840), (900, 1080), (1140, 1320)]


# 2027-01-04 — понедельник
MON, TUE, THU, SUN = date(2027, 1, 4), date(2027, 1, 5), date(2027, 1, 7), date(2027, 1, 10)


def test_default_day_types_block_work_and_rest_days():
    assert logic.free_slots_for_date({}, MON, []) == []        # Пн — работа
    assert logic.free_slots_for_date({}, THU, []) == []        # Чт — работа
    assert logic.free_slots_for_date({}, SUN, []) == []        # Вс — выходной
    assert logic.free_slots_for_date({}, TUE, []) == ["11:00", "15:00", "19:00"]


def test_store_overrides_day_types_busy_slots_and_custom_time():
    store = {
        "kt_s3_dow_2027_1": {str(i): "normal" for i in range(7)},
        "kt_s3_dtype_2027_1": {"2027-01-05": "rest"},
        "kt_s3_slots_2027_1": {"2027-01-04_slot1": "busy"},
        "kt_s3_ctime_2027_1": {"2027-01-04_slot0": {"fH": 10, "fM": 30, "tH": 13, "tM": 30}},
    }
    assert logic.free_slots_for_date(store, MON, []) == ["10:30", "19:00"]
    assert logic.free_slots_for_date(store, TUE, []) == []


def test_dow_template_falls_back_to_last_saved():
    store = {"kt_s3_dow_last": {str(i): "normal" for i in range(7)}}
    assert logic.free_slots_for_date(store, MON, []) == ["11:00", "15:00", "19:00"]


def test_sessions_block_overlapping_slots_and_cancelled_do_not():
    sessions = [
        {"date": "2027-01-05", "time": "12:00", "status": "scheduled"},   # пересекает 11:00 и 15:00? (12–15) → 11:00 занято
        {"date": "2027-01-05", "time": "19:00", "status": "cancelled"},   # отменено — не мешает
    ]
    assert logic.free_slots_for_date({}, TUE, sessions) == ["15:00", "19:00"]


def test_custom_lesson_duration():
    store = {"kt_s3_settings": {"startHour": 10, "startMin": 0, "lessonDuration": 1.5,
                                "breakDuration": 0.5, "slotsCount": 4}}
    assert logic.lesson_duration_min(store) == 90
    assert logic.free_slots_for_date(store, TUE, [{"date": "2027-01-05", "time": "12:00"}]) == ["10:00", "14:00", "16:00"]


def test_schedule_dates():
    got = logic.schedule_dates({"1": "11:00", "4": "15:00"}, date(2027, 1, 4), date(2027, 1, 12))
    assert got == [(date(2027, 1, 5), "11:00"), (date(2027, 1, 8), "15:00"), (date(2027, 1, 12), "11:00")]


def _held(sid, d, paid=False):
    return {"student_id": sid, "date": d, "held": True, "paid": paid}


def test_debt_per_session_with_free_lessons_and_payments():
    st = {"id": "a", "payment_type": "perSession", "frequency": "2x", "has_free": True, "free_count": 1}
    sessions = [_held("a", "2027-01-05"), _held("a", "2027-01-07"), _held("a", "2027-01-09", paid=True),
                _held("a", "2027-01-12"), {"student_id": "a", "date": "2027-01-14", "held": False}]
    # платные: 07, 09(оплачено), 12 → 2 × 37 500
    assert logic.calc_debt(st, sessions, [], []) == 75_000
    assert logic.calc_debt(st, sessions, [], [{"student_id": "a", "amount": 50_000}]) == 25_000
    assert logic.calc_debt(st, sessions, [], [{"student_id": "a", "amount": 999_999}]) == 0


def test_debt_monthly_does_not_double_count_payments():
    st = {"id": "m", "payment_type": "monthly", "frequency": "2x"}
    sessions = [_held("m", "2027-01-05"), _held("m", "2027-02-02")]
    monthly = [{"student_id": "m", "year": 2027, "month": 1, "paid": True}]
    payments = [{"student_id": "m", "amount": 300_000, "period": "2027-01"}]
    # Январь оплачен (и записан платёж за январь) → долг только за февраль.
    # Раньше платёж вычитался второй раз и долг показывался 0.
    assert logic.calc_debt(st, sessions, monthly, payments) == 300_000


def test_is_lesson_request():
    assert logic.is_lesson_request({"kind": "lesson"})
    assert logic.is_lesson_request({"message": "11111111-1111-1111-1111-111111111111"})   # старый формат
    assert not logic.is_lesson_request({"kind": "trial", "message": "хочу заниматься"})


@pytest.mark.parametrize("bad", ["", None, "abc"])
def test_time_to_min_rejects_bad(bad):
    with pytest.raises(ValueError):
        logic.time_to_min(bad)
