-- Журнал алертов по Fitbit-скорам.
--
-- Заводится ради теневого режима: правила считаются и пишутся сюда с первого
-- дня, а в Telegram ничего не уходит, пока shadow = true. Пороги в новой шкале
-- выведены из бэктеста на 54 днях, то есть на очень бедной статистике, и
-- проверить их можно только одним способом — посмотреть, что бы они прислали.
--
-- Идемпотентность на (user_id, date, rule): ежедневный прогон перезабирает
-- последние дни и пересчитывает их скоры, дубля при этом быть не должно.

create table if not exists fitbit_alerts (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references users(id),
  date date not null,
  rule text not null,

  -- Чем правило обосновано: значения, пороги, длина серии. Читается глазами
  -- при разборе теневого периода, поэтому текстом, а не только числами.
  details jsonb not null default '{}'::jsonb,

  -- true — алерт посчитан, но в Telegram не отправлен.
  shadow boolean not null default true,
  sent_at timestamptz,

  created_at timestamptz not null default now(),

  unique (user_id, date, rule)
);

create index if not exists fitbit_alerts_user_date_idx
  on fitbit_alerts (user_id, date desc);

-- Признак того, что readiness посчитан не на всех входах: часть метрик
-- Google досчитывает задним числом, и первые сутки запись неполная.
-- Такие дни показываются на дашборде, но пороговые алерты не триггерят.
alter table fitbit_logs add column if not exists readiness_partial boolean;

-- Как у остальных таблиц проекта: RLS включён, policies нет.
-- Доступ только service-role ключом со стороны сервера.
alter table fitbit_alerts enable row level security;
