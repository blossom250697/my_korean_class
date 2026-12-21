-- ═══════════════════════════════════════════════════════════════════════════
-- ЕДИНАЯ СХЕМА БАЗЫ ДАННЫХ — Korean Tutor (бот + веб-панель)
--
-- Supabase → SQL Editor → New Query → вставить весь файл → Run.
-- Скрипт безопасно запускать ПОВТОРНО и на уже существующей базе:
-- он только создаёт недостающие таблицы/колонки и обновляет функции,
-- существующие данные не удаляются.
--
-- Заменяет старые файлы: supabase_schema.sql, migration_stage3.sql,
-- add_preferred_days.sql.
-- ═══════════════════════════════════════════════════════════════════════════

-- ── Ученики ──────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS students (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name          TEXT NOT NULL,
  level         TEXT,
  start_date    DATE,
  has_free      BOOLEAN DEFAULT FALSE,
  free_count    INTEGER DEFAULT 0,
  frequency     TEXT DEFAULT '2x',        -- '2x' | '3x'
  payment_type  TEXT DEFAULT 'monthly',   -- 'monthly' | 'perSession'
  notes         TEXT,
  telegram_id   BIGINT UNIQUE,
  telegram_lang TEXT DEFAULT 'ru',        -- 'ru' | 'en'
  created_at    TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE students ADD COLUMN IF NOT EXISTS username TEXT;
ALTER TABLE students ADD COLUMN IF NOT EXISTS zoom_link TEXT;      -- личная ссылка на Zoom (необязательно)
-- Статус ученика: active — занимается; waiting — ожидает (начала, решения, места);
-- paused — приостановлен. Для waiting/paused бот не создаёт занятия по расписанию.
ALTER TABLE students ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active';
ALTER TABLE students ADD COLUMN IF NOT EXISTS status_changed_at TIMESTAMPTZ;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'students_status_check') THEN
    ALTER TABLE students ADD CONSTRAINT students_status_check CHECK (status IN ('active', 'waiting', 'paused'));
  END IF;
END $$;

-- ── Группы / пары: ученики, которые занимаются вместе ─────────────────────────
CREATE TABLE IF NOT EXISTS student_groups (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name        TEXT NOT NULL,
  zoom_link   TEXT,                                               -- ссылка на Zoom для группы
  created_at  TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE students ADD COLUMN IF NOT EXISTS group_id UUID REFERENCES student_groups(id) ON DELETE SET NULL;

-- ── Заявки (новые ученики + запросы на занятия от существующих) ───────────────
CREATE TABLE IF NOT EXISTS applications (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  telegram_id    BIGINT NOT NULL,
  name           TEXT NOT NULL,
  level          TEXT,
  frequency      TEXT,
  preferred_time TEXT,
  message        TEXT,
  lang           TEXT DEFAULT 'ru',
  status         TEXT DEFAULT 'new',      -- 'new' | 'approved' | 'rejected' | 'cancelled'
  created_at     TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE applications ADD COLUMN IF NOT EXISTS username             TEXT;
ALTER TABLE applications ADD COLUMN IF NOT EXISTS kind                 TEXT DEFAULT 'trial'; -- 'trial' | 'lesson'
ALTER TABLE applications ADD COLUMN IF NOT EXISTS student_id           UUID;
ALTER TABLE applications ADD COLUMN IF NOT EXISTS session_date         TEXT;
ALTER TABLE applications ADD COLUMN IF NOT EXISTS session_time         TEXT;
ALTER TABLE applications ADD COLUMN IF NOT EXISTS confirmed_session_id UUID;
ALTER TABLE applications ADD COLUMN IF NOT EXISTS preferred_days       INTEGER[] DEFAULT '{}';

-- Старые запросы на занятия хранили id ученика в поле message, а дату/время
-- в preferred_time ("2026-01-05 11:00"). Переносим в нормальные колонки.
UPDATE applications
SET kind         = 'lesson',
    student_id   = message::uuid,
    session_date = COALESCE(session_date, split_part(preferred_time, ' ', 1)),
    session_time = COALESCE(session_time, NULLIF(split_part(preferred_time, ' ', 2), ''))
WHERE COALESCE(kind, 'trial') <> 'lesson'
  AND message ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$';

-- ── Занятия ───────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sessions (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  student_id    UUID REFERENCES students(id) ON DELETE CASCADE,
  date          DATE NOT NULL,
  held          BOOLEAN DEFAULT FALSE,
  paid          BOOLEAN DEFAULT FALSE,
  created_at    TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS time              TEXT;               -- 'HH:MM'
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS status            TEXT DEFAULT 'scheduled'; -- scheduled | completed | cancelled | rescheduled
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS cancelled_at      TIMESTAMPTZ;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS rescheduled_from  UUID;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS reschedule_reason TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS zoom_sent_at      TIMESTAMPTZ;      -- когда бот отправил ссылку
UPDATE sessions SET status = 'scheduled' WHERE status IS NULL;

-- Старое ограничение «одно занятие ученика в день» мешало перенести занятие
-- на другое время того же дня и записаться на дату, где было отменённое занятие.
ALTER TABLE sessions DROP CONSTRAINT IF EXISTS sessions_student_id_date_key;
-- Вместо него: один ученик не может иметь два АКТИВНЫХ занятия в одно и то же время.
CREATE UNIQUE INDEX IF NOT EXISTS sessions_student_date_time_unique
  ON sessions(student_id, date, time)
  WHERE status = 'scheduled';
CREATE INDEX IF NOT EXISTS sessions_date_idx ON sessions(date);

-- ── Помесячные оплаты (отметка «месяц оплачен») ──────────────────────────────
CREATE TABLE IF NOT EXISTS monthly_payments (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  student_id    UUID REFERENCES students(id) ON DELETE CASCADE,
  year          INTEGER NOT NULL,
  month         INTEGER NOT NULL,
  paid          BOOLEAN DEFAULT FALSE,
  paid_at       TIMESTAMPTZ,
  created_at    TIMESTAMPTZ DEFAULT NOW(),
  UNIQUE(student_id, year, month)
);

-- ── Платежи (история внесённых денег, чеки) ──────────────────────────────────
CREATE TABLE IF NOT EXISTS payments (
  id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  student_id        UUID REFERENCES students(id) ON DELETE CASCADE,
  amount            INTEGER NOT NULL DEFAULT 0,
  note              TEXT,
  created_at        TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS period            TEXT;  -- 'YYYY-MM' для помесячной оплаты
ALTER TABLE payments ADD COLUMN IF NOT EXISTS receipt_issued    BOOLEAN DEFAULT FALSE;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS receipt_issued_at TIMESTAMPTZ;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS paid_at           TIMESTAMPTZ DEFAULT NOW();

-- ── Постоянное расписание ученика (день недели + время) ──────────────────────
CREATE TABLE IF NOT EXISTS student_schedule (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  student_id  UUID REFERENCES students(id) ON DELETE CASCADE,
  dow         INTEGER NOT NULL,           -- 0 = Пн … 6 = Вс
  time        TEXT NOT NULL,              -- 'HH:MM'
  created_at  TIMESTAMPTZ DEFAULT NOW()
);

-- ── Настройки (расписание преподавателя из веб-панели; читает и бот) ─────────
CREATE TABLE IF NOT EXISTS app_settings (
  key         TEXT PRIMARY KEY,
  value       JSONB,
  updated_at  TIMESTAMPTZ DEFAULT NOW()
);

-- ── Лог напоминаний ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS reminders_log (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  student_id    UUID REFERENCES students(id) ON DELETE CASCADE,
  session_id    UUID REFERENCES sessions(id) ON DELETE CASCADE,
  type          TEXT,
  sent_at       TIMESTAMPTZ DEFAULT NOW()
);

-- ── Домашние задания ─────────────────────────────────────────────────────────
-- Статусы: assigned — задано; submitted — сдано, на проверке;
--          accepted — проверено и принято; returned — возвращено на доработку.
-- pending_notice: уведомление, которое бот должен отправить ученику
--   (так веб-панель «просит» бота: assigned | remind | accepted | returned).
CREATE TABLE IF NOT EXISTS homework (
  id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  student_id       UUID NOT NULL REFERENCES students(id) ON DELETE CASCADE,
  batch_id         UUID,                       -- одно задание сразу нескольким ученикам (группе)
  description      TEXT NOT NULL,
  due_date         DATE,
  status           TEXT NOT NULL DEFAULT 'assigned',
  tutor_comment    TEXT,
  assigned_at      TIMESTAMPTZ DEFAULT NOW(),
  submitted_at     TIMESTAMPTZ,
  checked_at       TIMESTAMPTZ,
  remind_count     INTEGER NOT NULL DEFAULT 0,
  last_reminded_at TIMESTAMPTZ,
  pending_notice   TEXT,
  resend_to_tutor  BOOLEAN NOT NULL DEFAULT FALSE,  -- веб-панель: «прислать мне фото в Telegram»
  created_at       TIMESTAMPTZ DEFAULT NOW()
);
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'homework_status_check') THEN
    ALTER TABLE homework ADD CONSTRAINT homework_status_check
      CHECK (status IN ('assigned','submitted','accepted','returned'));
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS homework_student_idx ON homework(student_id);
CREATE INDEX IF NOT EXISTS homework_status_idx ON homework(status);

-- Что ученик прислал: фото / файл (Telegram file_id) или текст ответа
CREATE TABLE IF NOT EXISTS homework_files (
  id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  homework_id  UUID NOT NULL REFERENCES homework(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL DEFAULT 'photo',   -- 'photo' | 'document' | 'text'
  file_id      TEXT,
  text         TEXT,
  created_at   TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS homework_files_hw_idx ON homework_files(homework_id);

-- ── Row Level Security ───────────────────────────────────────────────────────
-- ВНИМАНИЕ: политики ниже открывают таблицы для любого, у кого есть ключ
-- проекта (так было и раньше — веб-панель работает на anon-ключе).
-- Не публикуйте anon-ключ, а боту на Railway давайте service_role-ключ.
DO $$
DECLARE t TEXT;
BEGIN
  FOREACH t IN ARRAY ARRAY['students','student_groups','applications','sessions','monthly_payments',
                           'payments','student_schedule','app_settings','reminders_log',
                           'homework','homework_files']
  LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS "service_all" ON %I', t);
    EXECUTE format('CREATE POLICY "service_all" ON %I FOR ALL USING (true) WITH CHECK (true)', t);
  END LOOP;
END $$;

-- ═══════════════════════════════════════════════════════════════════════════
-- RPC-функции (атомарные операции бота)
-- Удаляем старые версии: у них другой набор параметров, и PostgREST
-- не смог бы выбрать между старой и новой.
-- ═══════════════════════════════════════════════════════════════════════════
DROP FUNCTION IF EXISTS confirm_lesson(UUID, UUID, TEXT, TEXT, UUID);
DROP FUNCTION IF EXISTS reschedule_lesson(UUID, UUID, UUID, TEXT, TEXT, TEXT);
DROP FUNCTION IF EXISTS lesson_time_conflict(DATE, TEXT, INTEGER, UUID);

-- Есть ли АКТИВНОЕ занятие, пересекающееся по времени с [p_time, p_time + p_duration).
-- Занятия учеников из той же группы, что и p_student_id, конфликтом не считаются
-- (это одно общее занятие).
CREATE OR REPLACE FUNCTION lesson_time_conflict(
    p_date       DATE,
    p_time       TEXT,
    p_duration   INTEGER,
    p_exclude_id UUID DEFAULT NULL,
    p_student_id UUID DEFAULT NULL
) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM sessions s
        LEFT JOIN students st ON st.id = s.student_id
        WHERE s.date = p_date
          -- занятие другого ученика той же группы — это общее занятие, не конфликт
          -- (COALESCE: у ученика без группы сравнение с NULL не должно «прятать» чужие занятия)
          AND NOT COALESCE(p_student_id IS NOT NULL AND st.group_id IS NOT NULL
                   AND st.group_id = (SELECT g.group_id FROM students g WHERE g.id = p_student_id)
                   AND s.student_id <> p_student_id, FALSE)
          AND COALESCE(s.status, 'scheduled') NOT IN ('cancelled', 'rescheduled')
          AND NULLIF(s.time::text, '') IS NOT NULL
          AND (p_exclude_id IS NULL OR s.id <> p_exclude_id)
          AND EXTRACT(EPOCH FROM NULLIF(s.time::text, '')::time) / 60 < EXTRACT(EPOCH FROM p_time::time) / 60 + p_duration
          AND EXTRACT(EPOCH FROM NULLIF(s.time::text, '')::time) / 60 + p_duration > EXTRACT(EPOCH FROM p_time::time) / 60
    );
$$;

-- Подтверждение занятия преподавателем (защита от двойного нажатия и двойной записи)
CREATE OR REPLACE FUNCTION confirm_lesson(
    p_app_id     UUID,
    p_student_id UUID,
    p_date       TEXT,
    p_time       TEXT,
    p_session_id UUID,
    p_duration   INTEGER DEFAULT 180
) RETURNS JSON LANGUAGE plpgsql AS $$
DECLARE
    v_app applications%ROWTYPE;
BEGIN
    SELECT * INTO v_app FROM applications WHERE id = p_app_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN json_build_object('ok', false, 'reason', 'app_not_found');
    END IF;

    IF v_app.status IN ('approved', 'rejected', 'cancelled') THEN
        RETURN json_build_object('ok', false, 'reason', 'already_processed',
                                 'status', v_app.status,
                                 'session_id', v_app.confirmed_session_id);
    END IF;

    -- Блокировка на дату, чтобы два подтверждения на один день не прошли одновременно
    PERFORM pg_advisory_xact_lock(hashtext('lesson_' || p_date));

    IF lesson_time_conflict(p_date::date, p_time, p_duration, p_session_id, p_student_id) THEN
        RETURN json_build_object('ok', false, 'reason', 'time_conflict');
    END IF;

    INSERT INTO sessions (id, student_id, date, time, held, paid, status)
    VALUES (p_session_id, p_student_id, p_date::date, p_time, false, false, 'scheduled')
    ON CONFLICT (id) DO NOTHING;

    UPDATE applications
    SET status = 'approved',
        confirmed_session_id = p_session_id,
        session_date = p_date,
        session_time = p_time
    WHERE id = p_app_id;

    RETURN json_build_object('ok', true, 'session_id', p_session_id);
EXCEPTION WHEN unique_violation THEN
    RETURN json_build_object('ok', false, 'reason', 'time_conflict');
END;
$$;

-- Перенос занятия
CREATE OR REPLACE FUNCTION reschedule_lesson(
    p_old_session_id UUID,
    p_new_session_id UUID,
    p_student_id     UUID,
    p_new_date       TEXT,
    p_new_time       TEXT,
    p_reason         TEXT DEFAULT '',
    p_duration       INTEGER DEFAULT 180
) RETURNS JSON LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('lesson_' || p_new_date));

    -- Старое занятие не считается конфликтом (можно сдвинуть в пределах того же дня)
    IF lesson_time_conflict(p_new_date::date, p_new_time, p_duration, p_old_session_id, p_student_id) THEN
        RETURN json_build_object('ok', false, 'reason', 'time_conflict');
    END IF;

    UPDATE sessions
    SET status = 'rescheduled', cancelled_at = NOW(), reschedule_reason = p_reason
    WHERE id = p_old_session_id AND student_id = p_student_id AND status = 'scheduled';

    IF NOT FOUND THEN
        RETURN json_build_object('ok', false, 'reason', 'old_session_not_found');
    END IF;

    INSERT INTO sessions (id, student_id, date, time, held, paid, status, rescheduled_from, reschedule_reason)
    VALUES (p_new_session_id, p_student_id, p_new_date::date, p_new_time, false, false, 'scheduled',
            p_old_session_id, p_reason)
    ON CONFLICT (id) DO NOTHING;

    RETURN json_build_object('ok', true, 'new_session_id', p_new_session_id);
EXCEPTION WHEN unique_violation THEN
    RETURN json_build_object('ok', false, 'reason', 'time_conflict');
END;
$$;

-- Отмена занятия
CREATE OR REPLACE FUNCTION cancel_lesson(
    p_session_id UUID,
    p_reason     TEXT DEFAULT ''
) RETURNS JSON LANGUAGE plpgsql AS $$
BEGIN
    UPDATE sessions
    SET status = 'cancelled', cancelled_at = NOW(), reschedule_reason = p_reason
    WHERE id = p_session_id AND status = 'scheduled';

    IF NOT FOUND THEN
        RETURN json_build_object('ok', false, 'reason', 'not_found_or_not_scheduled');
    END IF;
    RETURN json_build_object('ok', true);
END;
$$;

-- Чтобы PostgREST сразу увидел новые колонки и функции
NOTIFY pgrst, 'reload schema';

-- Проверка:
-- SELECT routine_name FROM information_schema.routines
-- WHERE routine_name IN ('confirm_lesson','reschedule_lesson','cancel_lesson','lesson_time_conflict');
