#!/usr/bin/env python3
"""Правила алертов по Fitbit-скорам. По умолчанию — теневой режим.

Пороги старых Oura-правил (readiness < 70, sleep < 60, температура ±0.3)
к новой шкале неприменимы: они были откалиброваны вендором под его скоры.
Здесь пороги выведены из бэктеста на 54 днях — статистика бедная, поэтому
правила сначала живут в журнале fitbit_alerts с shadow = true и ничего
не отправляют. Снимать теневой режим флагом --send, когда накопится
месяц наблюдений и станет видно, что срабатывает не впустую.

Readiness проверяется по сглаженному значению: сырой скор меняется день
ко дню почти на всю свою сигму, и пороговое правило на нём ловило бы шум.
"""
from __future__ import annotations

import argparse
import statistics as st
from datetime import date as date_cls, timedelta

import db
import fitbit_scores

EMA_ALPHA = 0.5
# Одно правило не чаще раза в N дней: иначе одна простуда превращается
# в серию одинаковых сообщений.
HYSTERESIS_DAYS = 3

THRESHOLDS = {
    "readiness_low": 62,      # примерно p10 бэктеста, ждём 1-2 срабатывания в месяц
    "sleep_crash": 55,        # ночь заметно короче или сильно рваная
    "sleep_trend_drop": 10,   # падение среднего за 5 ночей против предыдущих 5
    "temperature_sigmas": 2.0,
    "hr_elevated_nights": 3,
}


def _ema(values: list) -> list:
    out = []
    smoothed = None
    for v in values:
        if v is None:
            out.append(None)
            continue
        smoothed = v if smoothed is None else EMA_ALPHA * v + (1 - EMA_ALPHA) * smoothed
        out.append(round(smoothed))
    return out


def evaluate(rows: list) -> list:
    """Алерты по всему ряду. rows — по возрастанию даты, со скорами."""
    scores = fitbit_scores.compute(rows)
    readiness = _ema([scores[r["date"]]["readiness_score"] for r in rows])

    alerts = []
    for i, row in enumerate(rows):
        date = row["date"]
        s = scores[date]
        history = rows[max(0, i - fitbit_scores.WINDOW):i]

        if (readiness[i] is not None and readiness[i] < THRESHOLDS["readiness_low"]
                and not s["readiness_partial"]):
            alerts.append((date, "readiness_low", {
                "readiness_ema": readiness[i],
                "readiness_raw": s["readiness_score"],
                "threshold": THRESHOLDS["readiness_low"],
                "components": s["parts"]["readiness"],
            }))

        night = s["sleep_score"]
        if night is not None and night < THRESHOLDS["sleep_crash"]:
            alerts.append((date, "sleep_crash", {
                "sleep_score": night,
                "threshold": THRESHOLDS["sleep_crash"],
                "hours": round((row.get("total_sleep_duration") or 0) / 3600, 1),
                "components": s["parts"]["sleep"],
            }))

        # Тренд считается по двум соседним пятёркам валидных ночей. Старое
        # правило «пять ночей подряд вниз» ломается одним случайным ап-тиком
        # и не видит плато, которое уже держится на низком уровне.
        past = [scores[r["date"]]["sleep_score"] for r in rows[:i + 1]]
        past = [v for v in past if v is not None]
        if len(past) >= 10:
            recent, previous = st.mean(past[-5:]), st.mean(past[-10:-5])
            if recent <= previous - THRESHOLDS["sleep_trend_drop"]:
                alerts.append((date, "sleep_trend_down", {
                    "last5": round(recent), "prev5": round(previous),
                    "drop": round(previous - recent),
                }))

        sigmas = fitbit_scores.temperature_sigmas(row.get("temperature_deviation"), history)
        if sigmas is not None and abs(sigmas) > THRESHOLDS["temperature_sigmas"]:
            alerts.append((date, "temperature_spike", {
                "sigmas": round(sigmas, 1),
                "deviation_celsius": round(row["temperature_deviation"], 2),
            }))

        # Ночной пульс выше нормы несколько ночей подряд. Берём именно ночной,
        # а не покойный: покойный Fitbit сглаживает сам, и серия на нём
        # набирается автоматически после первого же пересечения.
        window = [r.get("non_rem_hr") for r in rows[max(0, i - THRESHOLDS["hr_elevated_nights"] + 1):i + 1]]
        window = [v for v in window if v is not None]
        baseline = [h.get("non_rem_hr") for h in history]
        baseline = [v for v in baseline if isinstance(v, (int, float))]
        if len(window) == THRESHOLDS["hr_elevated_nights"] and len(baseline) >= fitbit_scores.MIN_HISTORY:
            median = st.median(baseline)
            scale = max(1.4826 * st.median([abs(v - median) for v in baseline]),
                        fitbit_scores.FLOOR["non_rem_hr"])
            if all(v > median + scale for v in window):
                alerts.append((date, "hr_elevated", {
                    "nights": window, "baseline": round(median), "sigma": round(scale, 1),
                }))

    return _apply_hysteresis(alerts)


def _apply_hysteresis(alerts: list) -> list:
    last_fired = {}
    out = []
    for date, rule, details in alerts:
        day = date_cls.fromisoformat(date)
        previous = last_fired.get(rule)
        if previous and (day - previous).days < HYSTERESIS_DAYS:
            continue
        last_fired[rule] = day
        out.append((date, rule, details))
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=90,
                        help="глубина ряда для разбора (по умолчанию 90)")
    parser.add_argument("--send", action="store_true",
                        help="снять теневой режим и отправлять алерты в Telegram")
    parser.add_argument("--dry-run", action="store_true",
                        help="показать срабатывания, ничего не записывая")
    args = parser.parse_args()

    if args.send:
        raise SystemExit("Отправка ещё не подключена: сначала разобрать теневой период")

    for user in db.get_fitbit_users():
        print(f"Пользователь {user['id']}:")
        rows = db.get_fitbit_logs(user["id"], days=args.days)
        if not rows:
            print("  нет данных")
            continue

        alerts = evaluate(rows)
        print(f"  дней в разборе: {len(rows)}, срабатываний: {len(alerts)}"
              f" ({len(alerts) / len(rows) * 7:.1f} в неделю)")
        for date, rule, details in alerts:
            print(f"    {date}  {rule}")
            if not args.dry_run:
                db.upsert_fitbit_alert(user["id"], date, rule, details, shadow=True)


if __name__ == "__main__":
    main()
