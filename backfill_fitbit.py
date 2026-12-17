#!/usr/bin/env python3
"""Разовый пересчёт истории fitbit_logs: сон заново из API, скоры заново из сна.

Нужен после правки агрегации сна. Ежедневный сбор перезабирает только
последние WINDOW_DAYS дней, поэтому старые записи остались бы с прежними
значениями, а baseline скоров считается именно по ним.

Идемпотентен: гонять можно сколько угодно раз.
"""
from __future__ import annotations

import argparse
from datetime import date as date_cls, timedelta

import db
import fitbit_scores
import fitbit_update as fu

# Поля ночи, которые бэкфилл имеет право обнулить. Если браслет на ночь сняли,
# в базе должен быть NULL: ноль неотличим от реального результата и утянет
# за собой медиану, а с ней и пороги алертов.
NIGHT_FIELDS = [
    "sleep_start", "sleep_end", "time_in_bed", "total_sleep_duration",
    "awake_time", "light_sleep_duration", "deep_sleep_duration",
    "rem_sleep_duration",
]


def backfill_user(user: dict, start: str, dry_run: bool) -> None:
    rows = db.get_fitbit_logs(user["id"], days=3650)
    rows = [r for r in rows if r["date"] >= start]
    if not rows:
        print("  нет записей в этом диапазоне")
        return

    token = fu.get_access_token(user["google_refresh_token"])
    days = {r["date"] for r in rows}
    print(f"  дней в работе: {len(days)} ({min(days)} — {max(days)})")

    nights = fu.collect_sleep(token, days)

    sleep_changed = 0
    for row in rows:
        night = nights.get(row["date"])
        fields = dict(night) if night else {}
        # Ночи нет совсем или остался только дневной сон: ночные поля гасим.
        for key in NIGHT_FIELDS:
            fields.setdefault(key, None)
        if night is None:
            fields.update({"nap_count": None, "nap_duration": None})

        # Postgres отдаёт время как '+00:00', API присылает 'Z' — для сравнения
        # это одно и то же, иначе каждый день выглядит изменившимся.
        def same(a, b):
            if isinstance(a, str) and isinstance(b, str):
                return a.replace("Z", "+00:00") == b.replace("Z", "+00:00")
            return a == b

        diff = {k: (row.get(k), v) for k, v in fields.items() if not same(row.get(k), v)}
        if diff:
            sleep_changed += 1
            shown = {k: f"{a} -> {b}" for k, (a, b) in diff.items()
                     if k in ("total_sleep_duration", "time_in_bed", "nap_duration",
                              "deep_sleep_duration")}
            print(f"    {row['date']}: {shown or list(diff)}")
        if not dry_run:
            db.upsert_fitbit_log(user["id"], row["date"], fields)
        row.update(fields)

    print(f"  сон обновлён: {sleep_changed} дней")

    # Скоры считаются после записи сна: sleep_score входит в readiness,
    # а baseline берётся из соседних дней того же ряда.
    scores = fitbit_scores.compute(rows)
    written = 0
    for row in rows:
        s = scores.get(row["date"])
        if not s:
            continue
        fields = {k: s[k] for k in ("readiness_score", "sleep_score", "activity_score",
                                   "readiness_partial")}
        if any(row.get(k) != v for k, v in fields.items()):
            written += 1
        if not dry_run:
            db.upsert_fitbit_log(user["id"], row["date"], fields)
    print(f"  скоры записаны: {written} дней изменилось")

    ready = [s["readiness_score"] for s in scores.values() if s["readiness_score"] is not None]
    night_scores = [s["sleep_score"] for s in scores.values() if s["sleep_score"] is not None]
    print(f"  readiness: {len(ready)} дней, медиана {sorted(ready)[len(ready) // 2] if ready else '—'}")
    print(f"  sleep: {len(night_scores)} дней, медиана "
          f"{sorted(night_scores)[len(night_scores) // 2] if night_scores else '—'}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="start", default="2026-10-01",
                        help="с какой даты пересчитывать (по умолчанию 2026-10-01)")
    parser.add_argument("--dry-run", action="store_true",
                        help="показать изменения, ничего не записывая")
    args = parser.parse_args()

    for user in db.get_fitbit_users():
        print(f"Пользователь {user['id']}:")
        backfill_user(user, args.start, args.dry_run)


if __name__ == "__main__":
    main()
