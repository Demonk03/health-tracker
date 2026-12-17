# health-tracker — Project Context

## Obsidian-заметка
`02 Private_projects/Трекер здоровья.md`

---

## Что это

Личный health-трекер. Собирает данные с носимого устройства через API, хранит в Supabase (PostgreSQL), отправляет алерты и weekly-дайджест в Telegram через GPT-анализ. Фронтенд — статичный дашборд на GitHub Pages.

Поддерживает до 5 независимых пользователей. Регистрация — через Telegram-бот.

**Переход с Oura Ring на Google Fitbit Air состоялся.** Кольцо не носится, данные Oura обрываются на 16.08.2026 (197 записей). Три Oura-workflow (`update.yml`, `alert_check.yml`, `send_telegram_weekly.yml`) переведены GitHub в `disabled_inactivity`: последний сбор 17.08.2026, последние алерты 20.06.2026. Код Oura-ветки не трогаем, `health_logs` храним как историю.

Актуальная ветка — Fitbit: план в `plan.md`, контекст API в `docs/fitbit-migration/00-google-health-setup.md`, формула скоров в `docs/fitbit-migration/02-scores.md`.

Скоры считаются с 17.12.2026, алерты работают в теневом режиме: пишутся в `fitbit_alerts`, в Telegram не уходят. Weekly-дайджест по Fitbit пока не включён.

Состояние на 17.12.2026, проверено прогонами на раннерах GitHub (Python 3.11,
локально 3.9): сбор пишет скоры, теневые алерты отрабатывают, в журнале 12 записей
за 55 дней. Скоры в базе — readiness за 36 дней (медиана 71), sleep за 50 (77),
activity за 55 (74). readiness начинается с 10.11: раньше окно baseline не набрано.

Открытый вопрос, без которого пороги не проверить: нет разметки дней, когда было
объективно плохо. Пока её нет, 12 срабатываний — числа без интерпретации, и снимать
теневой режим рано.

Репозиторий и папка переименованы в `health-tracker` 01.11.2026. Исторические имена
с `oura-v2` остались у внешних сущностей и менять их не надо — они не связаны
с именем репозитория:

| Сущность | Имя | Где |
|---|---|---|
| Сервис Render | `oura-v2.onrender.com` | хостинг бота, прописан в `docs/config.js` и webhook Telegram |
| Проект Google Cloud | `oura-v2-health` | OAuth-приложение Google Health |
| OAuth-клиент | `oura-v2-local` | локальная авторизация |

---

## Архитектура

```
Oura API → update_missing_dates.py (GitHub Actions) → Supabase (health_logs)
                                                              ↓
                                          alert_checker.py (GitHub Actions) → Telegram
                                          send_telegram_message.py (GitHub Actions) → Telegram
                                                              ↓
                                          bot.py (Flask, Render) → API proxy → GitHub Pages (дашборд)
```

### Компоненты

| Файл | Назначение |
|---|---|
| `bot.py` | Flask-сервер: Telegram webhook + API proxy для дашборда + /auth/telegram |
| `db.py` | Все обращения к Supabase (users, health_logs, weekly_summaries) |
| `update_missing_dates.py` | Сбор данных за пропущенные даты для всех активных пользователей |
| `alert_checker.py` | Проверка алертов + GPT-анализ + отправка в Telegram |
| `send_telegram_message.py` | Weekly-дайджест через GPT → Telegram |
| `gpt_table_analyzer.py` | Форматирование данных для GPT weekly-анализа |
| `docs/` | Фронтенд дашборда (index.html, login.html, dashboard.js, dashboard.css, config.js) |

### Внешние сервисы

| Сервис | Роль |
|---|---|
| Supabase | PostgreSQL: users, health_logs, weekly_summaries |
| Render.com | Хостинг Flask-бота (`https://oura-v2.onrender.com`) |
| GitHub Pages | Дашборд (`https://demonk03.github.io/health-tracker/`) |
| GitHub Actions | Расписание: сбор данных, алерты, weekly |
| OpenAI GPT-4 | Текст алертов и weekly-дайджестов |
| Telegram | Бот `@good_morning_oura_bot` |

---

## База данных (Supabase)

### Таблица `users`
- `id` UUID PK
- `telegram_id` BIGINT UNIQUE
- `oura_pat` TEXT
- `timezone` TEXT (default `Europe/Moscow`)
- `is_active` BOOLEAN

### Таблица `health_logs`
- Одна строка = один день для одного пользователя
- UNIQUE(user_id, date) — upsert-безопасна
- Поля: readiness/sleep/activity/stress/resilience scores + детальные метрики сна (HRV, HR, stages) + SpO2 + теги + тренировки
- `activity_score` IS NULL используется как маркер неполной записи (см. Особенности API)

### Таблица `weekly_summaries`
- `weekly_data` JSONB — данные текущей недели
- `weekly_history` JSONB — история предыдущих недель
- UNIQUE(user_id, week_start)

---

## GitHub Actions

| Файл | Расписание | Скрипт |
|---|---|---|
| `update.yml` | `0 7 * * *` (07:00 UTC) | `update_missing_dates.py` |
| `alert_check.yml` | `30 7 * * *` (07:30 UTC) | `alert_checker.py` |
| `send_telegram_weekly.yml` | `0 21 * * 0` (21:00 UTC воскресенье) | `send_telegram_message.py` |
| `fitbit_update.yml` | `0 9 * * *` (09:00 UTC) | `fitbit_update.py` |
| `fitbit_alerts.yml` | `30 9 * * *` (09:30 UTC) | `fitbit_alert_checker.py` |

Первые три — Oura, переведены GitHub в `disabled_inactivity`. У `fitbit_alerts.yml`
в секретах только Supabase: в теневом режиме отправлять нечем и незачем.

**Порядок двух Fitbit-прогонов не гарантирован.** Полчаса между ними — номинальные:
задержка раннеров произвольная, и алерты регулярно стартуют раньше сбора. Поэтому
`fitbit_alert_checker.py` считает весь ряд за 90 дней и идемпотентно переписывает
свои же записи — день, посчитанный до прихода данных, чинится следующим прогоном.
Не строить здесь логику, которая предполагает, что сбор уже прошёл.

Все запускаются через `workflow_dispatch` вручную.

Secrets в репозитории: `SUPABASE_URL`, `SUPABASE_KEY`, `OPENAI_API_KEY`, `TG_TOKEN`.

---

## Авторизация дашборда

```
1. login.html → Telegram Login Widget
2. Telegram → POST /auth/telegram (Render)
3. bot.py проверяет HMAC-SHA256 подпись через TG_TOKEN
4. Ищет пользователя по telegram_id в Supabase
5. Генерирует JWT (HS256, APP_SECRET, срок 7 дней)
6. JWT в localStorage → запросы к /api/logs и /api/weekly
7. bot.py декодирует JWT → достаёт user_id → запрашивает Supabase с service_role ключом
```

Прямой доступ фронтенда к Supabase невозможен: Supabase использует ES256, приватный ключ у них. Решение — API proxy через Render.

**CORS:** `DASHBOARD_ORIGIN` env var (default `https://demonk03.github.io`).

---

## Telegram-бот: команды

| Команда | Действие |
|---|---|
| `/start` | Приветствие. Если не зарегистрирован — показывает inline-кнопку для получения токена |
| `/register <token>` | Регистрация или реактивация. Валидирует токен через Oura API (`/personal_info`) |
| `/status` | Последняя запись из health_logs (readiness, sleep, HRV, HR) |
| `/stop` | Деактивация (is_active = False) |

---

## Известные особенности Oura API

**`daily_activity` и `sleep` — exclusive `end_date`**

Оба эндпоинта с эксклюзивным `end_date`. При `start_date == end_date` возвращают 0 записей.
Фикс: в `update_missing_dates.py` для обоих эндпоинтов `end_date = date + 1 day` (переменная `next_day`).
`get_missing_dates` включает даты с `activity_score IS NULL` — позволяет перезалить неполные записи.

**`daily_stress` — секунды, не минуты**

`stress_high` и `recovery_high` приходят в секундах. В Supabase хранятся as-is.
Конвертация → минуты только на фронте: функция `secToMin` в `dashboard.js`.

---

## Переменные окружения

| Переменная | Где нужна |
|---|---|
| `SUPABASE_URL` | Все скрипты, bot.py |
| `SUPABASE_KEY` | Все скрипты, bot.py (service_role key `sb_secret_...`) |
| `TG_TOKEN` | bot.py, alert_checker.py, send_telegram_message.py |
| `OPENAI_API_KEY` | alert_checker.py, send_telegram_message.py |
| `APP_SECRET` | bot.py — подпись JWT дашборда (32 байта hex) |
| `DASHBOARD_ORIGIN` | bot.py — CORS origin (default: `https://demonk03.github.io`) |
| `GOOGLE_CLIENT_ID` | google_health_auth.py, google_health_probe.py |
| `GOOGLE_CLIENT_SECRET` | google_health_auth.py, google_health_probe.py |
| `GOOGLE_HEALTH_REFRESH_TOKEN` | google_health_probe.py (пишется скриптом авторизации) |

Генерация APP_SECRET: `python3 -c "import secrets; print(secrets.token_hex(32))"`

---

## Алерты (alert_checker.py)

Правила срабатывания:
- `readiness_low` — readiness < 70
- `sleep_crash` — sleep score < 60
- `temperature_spike` — отклонение температуры > ±0.3°C
- `sleep_trend_down` — sleep score ниже медианы 30 дней, 5 дней подряд
- `sleep_duration_trend` — длительность сна ниже нормы 5 дней подряд
- `rem_trend_down` — REM ниже нормы 5 дней подряд
- `hr_elevated` — ночной пульс выше нормы на 3+ уд/мин, 3 ночи подряд
- `stress_balance_worsening` — баланс stress/recovery ухудшился на 15%+ за 2 недели
- `hrv_trend_down` — HRV ниже нормы на 10%+ за 14 дней

Базовая линия = медиана за последние 30 дней. При срабатывании — GPT-4 формирует текст, отправляется в Telegram.

---

## Render.com

- Build: `pip install -r requirements.txt`
- Start: `python3 bot.py`
- Auto-deploy может не срабатывать — при необходимости ручной деплой через dashboard.

После деплоя или смены токена зарегистрировать webhook:
```bash
curl "https://api.telegram.org/bot<TG_TOKEN>/setWebhook?url=https://oura-v2.onrender.com/webhook"
```

---

## Локальная разработка

`.env` (не коммитится):
```
SUPABASE_URL=...
SUPABASE_KEY=...
OPENAI_API_KEY=...
TG_TOKEN=...
APP_SECRET=...
```

```bash
python3 update_missing_dates.py   # ручной сбор данных
python3 bot.py                    # запуск бота локально (webhook не работает без публичного URL)
```

---

## Fitbit Air / Google Health API

Fitbit Web API отключается 02.11.2026. Замена — Google Health API
(`https://health.googleapis.com/v4`), OAuth 2.0 от Google вместо PAT.

| Файл | Назначение |
|---|---|
| `google_health_auth.py` | разовый локальный OAuth-флоу, пишет refresh token в `.env` |
| `google_health_probe.py` | разведка data types, сырые ответы в `probe_output/` (gitignored) |
| `fitbit_update.py` | ежедневный сбор в `fitbit_logs` и `fitbit_workouts`, workflow `fitbit_update.yml`. В cron стоит 09:00 UTC, фактическое время прогона произвольное: за неделю 12–17.12.2026 это 00:41, 01:01, 02:18, 04:13, 06:23, 19:22, 15:41 UTC. Задержка на бесплатных раннерах доходит до суток, окна «примерно в такое-то время» нет. Некритично: каждый прогон перезабирает последние 7 дней |
| `fitbit_scores.py` | формула readiness/sleep/activity, общая для сбора, бэкфилла и алертов |
| `fitbit_alert_checker.py` | правила алертов, workflow `fitbit_alerts.yml` в 09:30 UTC. Теневой режим |
| `backfill_fitbit.py` | разовый пересчёт истории: сон заново из API, скоры заново из сна. Идемпотентен |
| `docs/fitbit-migration/` | инструкция по настройке GCP, находки по API, формула скоров |

Refresh token хранится в `users.google_refresh_token`, в секретах GitHub его нет —
там только `GOOGLE_CLIENT_ID` и `GOOGLE_CLIENT_SECRET`.

Каждый прогон перезабирает последние 7 дней: Google досчитывает HRV, температуру
и дыхание задним числом, поэтому запись за сегодня к утру неполная.

Активность собирается только с `users/me/dataSourceFamilies/google-wearables` —
без этого фильтра в ряд попадают шаги с телефона.

Ключевые ограничения, которые определяют архитектуру:

- **Скоров в API нет.** Ни sleep score, ни readiness, ни cardio load, ни stress —
  это app-level метрики Google Health. Доступны сырые: `sleep` (стадии, efficiency),
  `heart-rate-variability`, `daily-resting-heart-rate`, `daily-oxygen-saturation`,
  `daily-respiratory-rate`, `steps`, `active-zone-minutes`, `exercise` и прочие.
  Скоры считаем сами — `fitbit_scores.py`.
  Проверено 17.12.2026 по discovery обеих версий (`?version=v4` и `v4beta`):
  слова `readiness` нет вовсе, `score` встречается один раз в описании
  `DailyVO2Max`. Readiness из приложения Fitbit наружу не отдаётся. Не спрашивать
  об этом API повторно без повода — ответ зафиксирован
- **OAuth-приложение должно быть `In production`.** В статусе `Testing` refresh token
  истекает через 7 дней, крон умирает с `invalid_grant`
- `pageSize` для `sleep` и `exercise` — максимум 25, а пагинация у них сломана:
  `nextPageToken` приходит значением вида `5`, и на него же API отвечает
  400 `Invalid page token`. Окно берётся посуточными запросами с параметром
  `filter` (`exercise.interval.civil_start_time`, `sleep.interval.civil_end_time`) —
  он есть только в discovery-документе, в документации его нет
- Google отдаёт разовые 503 на серии запросов — в `_api` ретрай на 5xx
- Шесть типов не поддерживают `:list`, только rollup: `floors`, `total-calories`,
  `active-minutes`, `calories-in-heart-rate-zone`, `time-in-heart-rate-zone`,
  `daily-heart-rate-zones`

Данные Oura и Fitbit не смешиваются: Fitbit пишется в отдельную таблицу `fitbit_logs`,
`health_logs` сохраняет историю Oura с февраля 2026. Шкалы скоров несравнимы.

### Таблица `fitbit_workouts`

Строка на тренировку, UNIQUE по `source_point_name` — имени dataPoint в API,
поэтому перезабор окна идемпотентен. Дневной агрегат в `fitbit_logs`
(`workout_types`, `workout_duration`) остаётся, но он слипает теннис с ходьбой:
для разбора отдельной сессии годится только `fitbit_workouts`.

Перекрывающиеся записи не схлопываются: ручная отметка в приложении и автодетект
одного занятия приходят разными dataPoint'ами, различать на чтении
по `recording_method` (`MANUAL` / `PASSIVELY_MEASURED`).

Таблицу читает только этот проект. `tennis-coach` живёт в той же базе, но в неё
не ходит — решение зафиксировано в `plan.md`.

### Агрегация сна: две ловушки API

За сутки приходит несколько сессий, и обе очевидные трактовки неверны.

**Стадии берём из `summary.stagesSummary`, а не считаем по массиву `stages`.**
У ночи, отмеченной в приложении руками, `type: CLASSIC` и единственная стадия
`ASLEEP` — расчёт «LIGHT плюс DEEP плюс REM» давал по такой ночи ноль сна
при десяти часах в кровати. Такие ночи не оцениваются вовсе: стадий нет,
а эффективность у них вырождена в 100%, потому что время сна равно времени
в кровати по построению.

**Ночь определяется по локальному времени, а не по длительности сессии.**
Правило «самая длинная сессия — это ночь» ломается на фрагментированной ночи,
где каждый кусок короче дневного сна. Сейчас дневной сон — это сессия, целиком
уложившаяся в окно 11:00–20:00 (`NAP_WINDOW`), всё остальное суммируется в ночь.
Сессия, закончившаяся после 20:00, относится к следующей дате: это начало
только что начавшейся ночи.

Из второго следует, что `collect_sleep` запрашивает на день больше, чем окно
сбора, и отфильтровывает лишнее — иначе ночь на границе окна недосчитает
начало и перезапишет правильную запись огрызком.

### Таблица `fitbit_alerts`

Журнал срабатываний, UNIQUE по (`user_id`, `date`, `rule`). Заведён ради
теневого режима: правила считаются с первого дня, а `shadow = true` означает,
что в Telegram ничего не ушло. Пороги выведены из бэктеста на 54 днях, то есть
на бедной статистике, и проверяются наблюдением.

Снимать теневой режим — флагом `--send`, он намеренно заглушён до разбора
накопленного периода.

---

## Статус реализации

Oura-ветка реализована полностью. Планы из `docs/superpowers/plans/` выполнены по состоянию на 2026-03-29:
- Мультипользовательская архитектура (Supabase)
- Онбординг бота (/start с inline-кнопкой)
- Дашборд (login + index + CSS + JS)
- API proxy (Flask на Render вместо прямого Supabase)
- Фикс activity_score (exclusive end_date)
- Фикс stress в секундах (конвертация на фронте)
- Фикс alert_check workflow
