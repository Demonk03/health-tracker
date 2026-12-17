#!/usr/bin/env python3
"""Композитные скоры readiness/sleep/activity из сырых метрик Fitbit.

Google Health API скоров не отдаёт — ни в v4, ни в v4beta их нет даже
в discovery-документе. Readiness, который виден в приложении Fitbit,
считается на стороне приложения и наружу не выходит, поэтому шкалу
приходится строить свою.

Два принципа, от которых всё остальное:

- Физиология нормируется только персональным baseline. Диапазоны узкие
  (HRV 23-45 мс, ночной пульс 43-55), абсолютные медицинские пороги
  на них не ложатся.
- Сон и активность нормируются фиксированными якорями. Скользящий baseline
  подстроится под хронический недосып и перестанет его замечать — ровно то,
  ради чего скор и заводится.

Baseline робастный: медиана и MAD, а не среднее и sigma. Одна ночь болезни
не должна сдвигать норму.
"""
from __future__ import annotations

import statistics as st

WINDOW = 28          # кратно неделе: убирает разницу будни/выходные
MIN_HISTORY = 14     # меньше — оценка разброса слишком шумная

# Нижняя граница масштаба z. Без неё две спокойные недели схлопывают MAD
# почти в ноль, и обычное суточное колебание выглядит провалом на три сигмы.
FLOOR = {
    "average_hrv": 2.0,
    "deep_sleep_rmssd": 2.0,
    "non_rem_hr": 1.5,
    "average_breath": 0.4,
    "temperature_deviation": 0.15,
}

# Якоря сна: (значение на 75 баллов, значение на 100). Откалиброваны разово
# по 49 валидным ночам 24.10-16.12.2026 — медиана даёт 75, p95 даёт 100.
# Пересматривать руками раз в квартал, не скользящим окном.
SLEEP_ANCHORS = {
    "duration_hours": (8.1, 9.7),
    "efficiency_pct": (94.7, 98.0),
    "deep_share_pct": (18.9, 24.7),
    "rem_share_pct": (25.1, 31.0),
}
SLEEP_WEIGHTS = {"duration": 0.45, "efficiency": 0.20, "deep": 0.20, "rem": 0.15}

READINESS_WEIGHTS = {"hrv": 0.35, "heart_rate": 0.25, "sleep": 0.20,
                     "breath": 0.10, "temperature": 0.10}
# Блок пульса обязателен, и суммарно нужно хотя бы 60% веса: иначе от скора
# остаётся пара второстепенных входов, и он перестаёт что-либо значить.
READINESS_MIN_WEIGHT = 0.60

# Активность — выполнение дневной нормы, а не отклонение от привычного.
ACTIVITY_TARGETS = {"steps": 10000, "workout_seconds": 2700,
                    "sedentary_best": 25000, "sedentary_worst": 45000}
ACTIVITY_WEIGHTS = {"steps": 0.50, "workout": 0.30, "sedentary": 0.20}

MIN_SLEEP_SECONDS = 2 * 3600
MIN_IN_BED_SECONDS = 3 * 3600


def _nums(values) -> list:
    return [v for v in values if isinstance(v, (int, float))]


def robust_z(history, value, field: str, lo: float = -3.0, hi: float = 2.0):
    """Отклонение от персональной нормы в робастных сигмах.

    Сверху обрезается жёстче, чем снизу: «сильно лучше обычного» —
    чаще артефакт измерения, чем реальный скачок формы."""
    hist = _nums(history)
    if len(hist) < MIN_HISTORY or not isinstance(value, (int, float)):
        return None
    median = st.median(hist)
    mad = st.median([abs(v - median) for v in hist])
    scale = max(1.4826 * mad, FLOOR.get(field, 1e-9))
    return max(lo, min(hi, (value - median) / scale))


def to_points(z) -> float | None:
    """Обычный день — 75 баллов, +2 sigma — 100, -2 sigma — 50."""
    return None if z is None else max(0.0, min(100.0, 75 + 12.5 * z))


def _anchor(value: float, key: str) -> float:
    at_75, at_100 = SLEEP_ANCHORS[key]
    return max(0.0, min(100.0, 75 + 25 * (value - at_75) / (at_100 - at_75)))


def night_is_valid(row: dict) -> bool:
    """Ночь, пригодная для оценки. Браслет, снятый на ночь, обязан давать
    NULL, а не ноль: ноль отравит медиану и выдаст ложный провал.

    Ночь, отмеченная в приложении руками, тоже не оценивается. Стадий у неё
    нет, и остаётся одна длительность — а по ней такая ночь получает высший
    балл просто за то, что её вписали длинной, и этим задирает baseline."""
    asleep = row.get("total_sleep_duration")
    in_bed = row.get("time_in_bed")
    return bool(asleep and asleep >= MIN_SLEEP_SECONDS
                and in_bed and in_bed >= MIN_IN_BED_SECONDS
                and row.get("deep_sleep_duration") is not None)


def sleep_score(row: dict):
    """0-100 и разбивка по компонентам. Стадии берутся долями от общего сна:
    в секундах они почти целиком объясняются длительностью (r=0.82 и 0.91),
    и три компонента из четырёх мерили бы одно и то же."""
    if not night_is_valid(row):
        return None, {}

    asleep = row["total_sleep_duration"]
    parts = {
        "duration": _anchor(asleep / 3600, "duration_hours"),
        "efficiency": _anchor(asleep / row["time_in_bed"] * 100, "efficiency_pct"),
        "deep": _anchor(row["deep_sleep_duration"] / asleep * 100, "deep_share_pct"),
    }
    if row.get("rem_sleep_duration") is not None:
        parts["rem"] = _anchor(row["rem_sleep_duration"] / asleep * 100, "rem_share_pct")

    weight = sum(SLEEP_WEIGHTS[k] for k in parts)
    score = sum(SLEEP_WEIGHTS[k] * v for k, v in parts.items()) / weight
    return round(score), {k: round(v) for k, v in parts.items()}


def readiness_score(row: dict, history: list):
    """0-100, разбивка и признак неполного расчёта.

    Коллинеарные входы сведены в блоки: HRV и RMSSD глубокого сна (r=0.73)
    усредняются в один, из пары ночного и покойного пульса (r=0.75) берётся
    только ночной — покойный Fitbit уже сгладил, и правило «три ночи подряд»
    срабатывало бы на нём автоматически после первого пересечения."""
    blocks = {}

    hrv_z = [z for z in (robust_z([h.get("average_hrv") for h in history],
                                  row.get("average_hrv"), "average_hrv"),
                         robust_z([h.get("deep_sleep_rmssd") for h in history],
                                  row.get("deep_sleep_rmssd"), "deep_sleep_rmssd"))
             if z is not None]
    if hrv_z:
        blocks["hrv"] = to_points(sum(hrv_z) / len(hrv_z))

    hr_z = robust_z([h.get("non_rem_hr") for h in history],
                    row.get("non_rem_hr"), "non_rem_hr")
    if hr_z is not None:
        blocks["heart_rate"] = to_points(-hr_z)

    breath_z = robust_z([h.get("average_breath") for h in history],
                        row.get("average_breath"), "average_breath")
    if breath_z is not None:
        blocks["breath"] = to_points(-breath_z)

    temp = temperature_sigmas(row.get("temperature_deviation"), history)
    if temp is not None:
        # Односторонний штраф: отклонение в любую сторону — только минус,
        # а внутри одной сигмы компонент вообще не наказывает. Метрика день
        # ко дню почти неотличима от шума, большего она не выдерживает.
        blocks["temperature"] = to_points(-max(0.0, abs(temp) - 1.0))

    night, _ = sleep_score(row)
    if night is not None:
        blocks["sleep"] = float(night)

    weight = sum(READINESS_WEIGHTS[k] for k in blocks)
    if "heart_rate" not in blocks or weight < READINESS_MIN_WEIGHT:
        return None, {}, False

    score = sum(READINESS_WEIGHTS[k] * v for k, v in blocks.items()) / weight
    partial = weight < 0.999
    return round(score), {k: round(v) for k, v in blocks.items()}, partial


def temperature_sigmas(deviation, history):
    """Отклонение температуры в робастных сигмах от собственной медианы.

    Google отдаёт отклонение от своего baseline уже посчитанным, но центр
    у него смещён — по нашему ряду медиана около +0.2 °C. Без перецентровки
    любой симметричный порог ловит смещение, а не событие."""
    hist = _nums([h.get("temperature_deviation") for h in history])
    if len(hist) < MIN_HISTORY or not isinstance(deviation, (int, float)):
        return None
    median = st.median(hist)
    mad = st.median([abs(v - median) for v in hist])
    scale = max(1.4826 * mad, FLOOR["temperature_deviation"])
    return (deviation - median) / scale


def activity_score(row: dict):
    """0-100. Честно говоря, это шаги с косметикой: зоны пульса у Fitbit Air
    почти всегда нулевые, так что алерты на этом скоре строить не стоит."""
    if row.get("steps") is None:
        return None, {}

    t = ACTIVITY_TARGETS
    parts = {
        "steps": min(1.0, row["steps"] / t["steps"]) * 100,
        "workout": min(1.0, (row.get("workout_duration") or 0) / t["workout_seconds"]) * 100,
    }
    sedentary = row.get("sedentary_time")
    if sedentary is not None:
        span = t["sedentary_worst"] - t["sedentary_best"]
        parts["sedentary"] = 100 * max(0.0, min(1.0, (t["sedentary_worst"] - sedentary) / span))

    weight = sum(ACTIVITY_WEIGHTS[k] for k in parts)
    score = sum(ACTIVITY_WEIGHTS[k] * v for k, v in parts.items()) / weight
    return round(score), {k: round(v) for k, v in parts.items()}


def compute(rows: list, dates=None) -> dict:
    """Скоры по датам. rows — весь доступный ряд по возрастанию даты,
    включая историю раньше dates: без неё baseline не на чем строить."""
    by_date = {}
    for i, row in enumerate(rows):
        date = row["date"]
        if dates is not None and date not in dates:
            continue
        history = rows[max(0, i - WINDOW):i]
        readiness, ready_parts, partial = readiness_score(row, history)
        night, night_parts = sleep_score(row)
        activity, activity_parts = activity_score(row)
        by_date[date] = {
            "readiness_score": readiness,
            "sleep_score": night,
            "activity_score": activity,
            "readiness_partial": partial,
            "parts": {"readiness": ready_parts, "sleep": night_parts,
                      "activity": activity_parts},
        }
    return by_date
