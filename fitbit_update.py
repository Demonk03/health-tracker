#!/usr/bin/env python3
"""Сбор данных Fitbit Air через Google Health API в таблицу fitbit_logs.

Запускается по расписанию. Всегда перезабирает последние WINDOW_DAYS дней:
Google досчитывает температуру, HRV и дыхание задним числом, поэтому запись
за сегодня к утру неполная и её надо перезаписывать.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date as date_cls, datetime, timedelta, timezone

import db
import fitbit_scores
from google_health_auth import load_env

load_env()

BASE = "https://health.googleapis.com/v4"
WINDOW_DAYS = 7

# Активность берём только с браслета: иначе в ряд подмешиваются шаги с телефона.
WEARABLES = "users/me/dataSourceFamilies/google-wearables"

# Дневные типы: одна запись на дату, поле date приходит в ответе.
DAILY_TYPES = {
    "daily-heart-rate-variability": "dailyHeartRateVariability",
    "daily-resting-heart-rate": "dailyRestingHeartRate",
    "daily-respiratory-rate": "dailyRespiratoryRate",
    "daily-oxygen-saturation": "dailyOxygenSaturation",
    "daily-sleep-temperature-derivations": "dailySleepTemperatureDerivations",
    "daily-vo2-max": "dailyVo2Max",
}

# Поминутные типы: только через dailyRollUp.
ROLLUP_TYPES = [
    "steps", "distance", "total-calories", "active-energy-burned",
    "sedentary-period", "active-zone-minutes", "heart-rate",
]


def get_access_token(refresh_token: str) -> str:
    data = urllib.parse.urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)["access_token"]


def _api(token: str, path: str, body: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers,
                                 method="POST" if body is not None else "GET")
    # Google отдаёт разовые 503 на серии запросов. Крон ходит раз в сутки,
    # поэтому неповторённая ошибка стоит потерянного дня.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == 2:
                raise
            time.sleep(2 ** attempt)


def fetch_list(token: str, data_type: str, page_size: int = 100) -> list:
    """Фильтры :list по датам в документации не описаны и отличаются от типа
    к типу, поэтому берём последнюю страницу и отсекаем по дате на своей стороне."""
    path = f"/users/me/dataTypes/{data_type}/dataPoints?pageSize={page_size}"
    return _api(token, path).get("dataPoints") or []


def fetch_sessions(token: str, data_type: str, days: set, time_field: str) -> list:
    """Посуточный :list для sleep и exercise. У этих двух типов pageSize жёстко
    ограничен 25, и в окно из WINDOW_DAYS записи не влезают: четырёх прогулок
    в день хватает, чтобы вытеснить теннис за пределы страницы.

    Лечится не пагинацией, а фильтром по гражданскому времени (параметр filter
    описан в discovery-документе, в самой документации его нет). Запрос на сутки
    держит ответ заведомо ниже лимита, поэтому вторая страница не нужна.

    Пагинация для этих типов всё равно нерабочая: API возвращает nextPageToken
    значением вида '5' и на него же отвечает 400 Invalid page token."""
    out = []
    for day in sorted(days):
        nxt = (date_cls.fromisoformat(day) + timedelta(days=1)).isoformat()
        expr = (f'{data_type}.interval.{time_field} >= "{day}" AND '
                f'{data_type}.interval.{time_field} < "{nxt}"')
        path = (f"/users/me/dataTypes/{data_type}/dataPoints"
                f"?pageSize=25&filter={urllib.parse.quote(expr)}")
        out.extend(_api(token, path).get("dataPoints") or [])
    return out


def _exercise_day(pt: dict) -> str:
    iv = ((pt.get("exercise") or {}).get("interval")) or {}
    return _civil_date(iv["startTime"], iv.get("startUtcOffset")) if iv.get("startTime") else ""


def _civil_dt(iso_time: str, utc_offset: str) -> datetime:
    """Локальное время пользователя как naive datetime. Смещение — '10800s'."""
    t = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
    seconds = int((utc_offset or "0s").rstrip("s"))
    return (t.astimezone(timezone.utc) + timedelta(seconds=seconds)).replace(tzinfo=None)


# Ночь считается по локальному времени: сон, целиком уложившийся в дневное окно,
# это дневной сон, всё остальное — фрагменты ночи.
NAP_WINDOW = (11, 20)


def _sleep_day(pt: dict) -> str:
    """Запись относится к дате пробуждения, но вечерний кусок принадлежит
    ночи, которая только началась, то есть следующему дню. Без этой поправки
    сон, прерванный около полуночи, разъезжается по двум датам."""
    iv = ((pt.get("sleep") or {}).get("interval")) or {}
    if not iv.get("endTime"):
        return ""
    end = _civil_dt(iv["endTime"], iv.get("endUtcOffset"))
    if end.hour >= NAP_WINDOW[1]:
        return (end.date() + timedelta(days=1)).isoformat()
    return end.date().isoformat()


def _is_nap(sleep: dict) -> bool:
    iv = sleep.get("interval") or {}
    start = _civil_dt(iv["startTime"], iv.get("startUtcOffset"))
    end = _civil_dt(iv["endTime"], iv.get("endUtcOffset"))
    lo, hi = NAP_WINDOW
    return start.date() == end.date() and start.hour >= lo and end.hour < hi


def fetch_daily_rollup(token: str, data_type: str, start: date_cls, end: date_cls) -> list:
    body = {
        "range": {
            "start": {"date": {"year": start.year, "month": start.month, "day": start.day}},
            "end": {"date": {"year": end.year, "month": end.month, "day": end.day}},
        },
        "windowSizeDays": 1,
        "dataSourceFamily": WEARABLES,
    }
    path = f"/users/me/dataTypes/{data_type}/dataPoints:dailyRollUp"
    return _api(token, path, body).get("rollupDataPoints") or []


def _date(d: dict) -> str:
    return f"{d['year']:04d}-{d['month']:02d}-{d['day']:02d}"


def _civil_date(iso_time: str, utc_offset: str) -> str:
    """Дата в локальном времени пользователя. Смещение приходит как '10800s'."""
    return _civil_dt(iso_time, utc_offset).date().isoformat()


def _int(v):
    return int(float(v)) if v is not None else None


def _seconds(v):
    """Длительности приходят строкой вида '6300s'."""
    return int(float(v.rstrip("s"))) if v else None


def _num(v):
    """Google присылает NaN там, где базовой линии ещё не хватает истории —
    например в baselineTemperatureCelsius в первые недели носки."""
    if v is None:
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def collect_daily(token: str, days: set) -> dict:
    out = defaultdict(dict)
    for data_type, field in DAILY_TYPES.items():
        for pt in fetch_list(token, data_type):
            v = pt.get(field) or {}
            if not v.get("date"):
                continue
            d = _date(v["date"])
            if d not in days:
                continue
            if data_type == "daily-heart-rate-variability":
                out[d].update({
                    "average_hrv": _num(v.get("averageHeartRateVariabilityMilliseconds")),
                    "deep_sleep_rmssd": _num(v.get("deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds")),
                    "hrv_entropy": _num(v.get("entropy")),
                    "non_rem_hr": _int(v.get("nonRemHeartRateBeatsPerMinute")),
                })
            elif data_type == "daily-resting-heart-rate":
                meta = v.get("dailyRestingHeartRateMetadata") or {}
                out[d].update({
                    "resting_hr": _int(v.get("beatsPerMinute")),
                    "resting_hr_method": meta.get("calculationMethod"),
                })
            elif data_type == "daily-respiratory-rate":
                out[d]["average_breath"] = _num(v.get("breathsPerMinute"))
            elif data_type == "daily-oxygen-saturation":
                out[d].update({
                    "spo2_average": _num(v.get("averagePercentage")),
                    "spo2_min": _num(v.get("lowerBoundPercentage")),
                    "spo2_max": _num(v.get("upperBoundPercentage")),
                })
            elif data_type == "daily-sleep-temperature-derivations":
                nightly = _num(v.get("nightlyTemperatureCelsius"))
                baseline = _num(v.get("baselineTemperatureCelsius"))
                out[d].update({
                    "nightly_temp": nightly,
                    "baseline_temp": baseline,
                    "temp_rel_stddev_30d": _num(v.get("relativeNightlyStddev30dCelsius")),
                    "temperature_deviation": (nightly - baseline)
                    if nightly is not None and baseline is not None else None,
                })
            elif data_type == "daily-vo2-max":
                out[d].update({
                    "vo2_max": _num(v.get("vo2Max")),
                    "cardio_fitness_level": v.get("cardioFitnessLevel"),
                })
    return out


def collect_rollups(token: str, start: date_cls, end: date_cls) -> dict:
    out = defaultdict(dict)
    for data_type in ROLLUP_TYPES:
        for pt in fetch_daily_rollup(token, data_type, start, end):
            cs = (pt.get("civilStartTime") or {}).get("date")
            if not cs:
                continue
            d = _date(cs)
            if data_type == "steps":
                out[d]["steps"] = _int((pt.get("steps") or {}).get("countSum"))
            elif data_type == "distance":
                mm = _int((pt.get("distance") or {}).get("millimetersSum"))
                out[d]["distance_m"] = mm // 1000 if mm is not None else None
            elif data_type == "total-calories":
                out[d]["total_calories"] = _int((pt.get("totalCalories") or {}).get("kcalSum"))
            elif data_type == "active-energy-burned":
                out[d]["active_calories"] = _int((pt.get("activeEnergyBurned") or {}).get("kcalSum"))
            elif data_type == "sedentary-period":
                dur = (pt.get("sedentaryPeriod") or {}).get("durationSum")
                out[d]["sedentary_time"] = _int(dur.rstrip("s")) if dur else None
            elif data_type == "active-zone-minutes":
                azm = pt.get("activeZoneMinutes") or {}
                out[d].update({
                    "azm_fat_burn": _int(azm.get("sumInFatBurnHeartZone")),
                    "azm_cardio": _int(azm.get("sumInCardioHeartZone")),
                    "azm_peak": _int(azm.get("sumInPeakHeartZone")),
                })
            elif data_type == "heart-rate":
                hr = pt.get("heartRate") or {}
                out[d].update({
                    "hr_avg": _num(hr.get("beatsPerMinuteAvg")),
                    "hr_min": _int(hr.get("beatsPerMinuteMin")),
                    "hr_max": _int(hr.get("beatsPerMinuteMax")),
                })
    return out


def _session_duration(s: dict) -> float:
    iv = s["interval"]
    start = datetime.fromisoformat(iv["startTime"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(iv["endTime"].replace("Z", "+00:00"))
    return (end - start).total_seconds()


def _stage_seconds(sleep: dict) -> dict:
    """Минуты по стадиям из summary.stagesSummary. Своя сумма по массиву stages
    годится не всегда: у ручной отметки (type CLASSIC) единственная стадия
    называется ASLEEP, и расчёт «LIGHT плюс DEEP плюс REM» давал по такой ночи
    ноль сна при десяти часах в кровати."""
    summary = sleep.get("summary") or {}
    out = defaultdict(int)
    rows = summary.get("stagesSummary") or []
    if rows:
        for row in rows:
            out[row["type"]] += int(float(row["minutes"])) * 60
        return out
    for st in sleep.get("stages") or []:
        start = datetime.fromisoformat(st["startTime"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(st["endTime"].replace("Z", "+00:00"))
        out[st["type"]] += int((end - start).total_seconds())
    return out


def collect_sleep(token: str, days: set) -> dict:
    """За сутки приходит несколько записей, и «самая длинная из них — ночь»
    неверно: ночь бывает разрезана на фрагменты, каждый из которых короче
    дневного сна. Ночь собирается как сумма всех сессий, не попавших
    в дневное окно, дневной сон — остальное."""
    # Вечерний фрагмент относится к следующей дате, поэтому для первого дня окна
    # нужен запрос за день до него — иначе ночь на границе окна недосчитает
    # начало и перезапишет уже правильную запись огрызком.
    probe = set(days)
    if days:
        probe.add((date_cls.fromisoformat(min(days)) - timedelta(days=1)).isoformat())

    by_day = defaultdict(list)
    for pt in fetch_sessions(token, "sleep", probe, "civil_end_time"):
        by_day[_sleep_day(pt)].append(pt["sleep"])

    out = {}
    for d, sessions in by_day.items():
        if d not in days:
            continue
        naps = [s for s in sessions if _is_nap(s)]
        night = sorted((s for s in sessions if not _is_nap(s)),
                       key=lambda s: s["interval"]["startTime"])
        if not night:
            # Спал только днём: ночных полей нет, но дневной сон фиксируем.
            out[d] = {
                "nap_count": len(naps),
                "nap_duration": int(sum(_session_duration(n) for n in naps)),
            }
            continue

        stages = defaultdict(int)
        in_bed = 0
        for s in night:
            in_bed += int(_session_duration(s))
            for stage, seconds in _stage_seconds(s).items():
                stages[stage] += seconds

        staged = stages["LIGHT"] + stages["DEEP"] + stages["REM"]
        # ASLEEP приходит вместо стадий у ручных отметок: сон известен,
        # разбивка по стадиям — нет, поэтому доли считать не из чего.
        asleep = staged + stages["ASLEEP"]
        has_stages = staged > 0
        out[d] = {
            "sleep_start": night[0]["interval"]["startTime"],
            "sleep_end": night[-1]["interval"]["endTime"],
            "time_in_bed": in_bed,
            "total_sleep_duration": asleep,
            "awake_time": stages["AWAKE"],
            "light_sleep_duration": stages["LIGHT"] if has_stages else None,
            "deep_sleep_duration": stages["DEEP"] if has_stages else None,
            "rem_sleep_duration": stages["REM"] if has_stages else None,
            "nap_count": len(naps),
            "nap_duration": int(sum(_session_duration(n) for n in naps)),
        }
    return out


def _workout_row(pt: dict, e: dict, iv: dict) -> dict:
    src = pt.get("dataSource") or {}
    device = src.get("device") or {}
    m = e.get("metricsSummary") or {}
    zones = m.get("heartRateZoneDurations") or {}
    mm = _int(m.get("distanceMillimeters"))
    return {
        "source_point_name": pt["name"],
        "start_time": iv["startTime"],
        "end_time": iv["endTime"],
        "utc_offset_seconds": _seconds(iv.get("startUtcOffset")),
        "active_duration_seconds": _seconds(e.get("activeDuration")),
        "exercise_type": e.get("exerciseType") or "UNKNOWN",
        "display_name": e.get("displayName"),
        # Ручная отметка и автодетект одного занятия приходят разными точками.
        # Не схлопываем: различать на чтении по recording_method.
        "recording_method": src.get("recordingMethod"),
        "device_form_factor": device.get("formFactor"),
        "device_name": device.get("displayName"),
        "avg_hr": _int(m.get("averageHeartRateBeatsPerMinute")),
        "active_zone_minutes": _int(m.get("activeZoneMinutes")),
        "hr_light_seconds": _seconds(zones.get("lightTime")),
        "hr_moderate_seconds": _seconds(zones.get("moderateTime")),
        "hr_vigorous_seconds": _seconds(zones.get("vigorousTime")),
        "hr_peak_seconds": _seconds(zones.get("peakTime")),
        "calories_kcal": _int(m.get("caloriesKcal")),
        "steps": _int(m.get("steps")),
        "distance_m": mm // 1000 if mm is not None else None,
        "avg_pace_sec_per_m": _num(m.get("averagePaceSecondsPerMeter")),
    }


def collect_workouts(token: str, days: set) -> tuple[dict, list]:
    """Возвращает дневной агрегат для fitbit_logs и отдельные строки
    для fitbit_workouts: в агрегате теннис слит с ходьбой, в строках — нет."""
    by_day = defaultdict(list)
    rows = []
    for pt in fetch_sessions(token, "exercise", days, "civil_start_time"):
        e = pt.get("exercise") or {}
        iv = e.get("interval") or {}
        if not (iv.get("startTime") and iv.get("endTime")):
            continue
        by_day[_exercise_day(pt)].append(e)
        rows.append(_workout_row(pt, e, iv))

    out = {}
    for d, items in by_day.items():
        total_seconds = 0
        for e in items:
            iv = e["interval"]
            start = datetime.fromisoformat(iv["startTime"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(iv["endTime"].replace("Z", "+00:00"))
            total_seconds += int((end - start).total_seconds())
        summaries = [e.get("metricsSummary") or {} for e in items]
        out[d] = {
            "workout_count": len(items),
            "workout_types": ", ".join(sorted({e.get("exerciseType", "UNKNOWN") for e in items})),
            "workout_calories": sum(_int(s.get("caloriesKcal")) or 0 for s in summaries),
            "workout_distance": sum(_int(s.get("distanceMillimeters")) or 0 for s in summaries) // 1000,
            "workout_duration": total_seconds,
        }
    return out, rows


def run_for_user(user: dict, window_days: int) -> int:
    token = get_access_token(user["google_refresh_token"])
    end = date_cls.today() + timedelta(days=1)       # end в rollup эксклюзивный
    start = date_cls.today() - timedelta(days=window_days - 1)
    days = {(start + timedelta(days=i)).isoformat() for i in range((end - start).days)}

    workout_days, workout_rows = collect_workouts(token, days)

    merged = defaultdict(dict)
    for part in (collect_daily(token, days), collect_rollups(token, start, end),
                 collect_sleep(token, days), workout_days):
        for d, fields in part.items():
            merged[d].update(fields)

    print(f"  тренировок: {db.upsert_fitbit_workouts(user['id'], workout_rows)}")

    written = 0
    for d in sorted(merged):
        fields = {k: v for k, v in merged[d].items() if v is not None}
        if not fields:
            continue
        db.upsert_fitbit_log(user["id"], d, fields)
        written += 1
        print(f"  {d}: {len(fields)} полей")

    _write_scores(user["id"], set(merged))
    return written


def _write_scores(user_id: str, days: set) -> None:
    """Скоры считаются после записи сырых метрик и отдельным проходом:
    baseline берётся из истории на WINDOW дней назад, а она в окно сбора
    не попадает. Пересчитываются все дни окна — Google досчитывает HRV
    и температуру задним числом, и вчерашний скор к утру меняется."""
    history_days = fitbit_scores.WINDOW + len(days) + 1
    rows = db.get_fitbit_logs(user_id, days=history_days)
    if not rows:
        return

    for date, score in fitbit_scores.compute(rows, dates=days).items():
        db.upsert_fitbit_log(user_id, date, {
            "readiness_score": score["readiness_score"],
            "sleep_score": score["sleep_score"],
            "activity_score": score["activity_score"],
            "readiness_partial": score["readiness_partial"],
        })
    print(f"  скоры пересчитаны: {len(days)} дней")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=WINDOW_DAYS,
                        help=f"сколько последних дней перезабрать (по умолчанию {WINDOW_DAYS})")
    args = parser.parse_args()

    users = db.get_fitbit_users()
    if not users:
        print("Нет пользователей с подключённым Google Health")
        return

    for user in users:
        print(f"Пользователь {user['id']}:")
        try:
            written = run_for_user(user, args.days)
            print(f"  записано дней: {written}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            print(f"  ошибка {e.code}: {body}")
            if e.code in (400, 401) and "invalid_grant" in body:
                print("  refresh token отозван — нужна повторная авторизация")


if __name__ == "__main__":
    main()
