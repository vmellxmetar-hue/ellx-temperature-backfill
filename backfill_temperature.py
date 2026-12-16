"""One-time daily historical temperature collection."""
import argparse
import datetime as dt
import json
import math
import pathlib
import time
import urllib.request
import urllib.parse
import urllib.error

UTC = dt.timezone.utc
START = dt.date(2026, 11, 26)
MODEL = "ecmwf_ifs"
ENDPOINT = "https://archive-api.open-meteo.com/v1/archive"


def read(p):
    return json.loads(p.read_text(encoding="utf-8"))


def write(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8"
    )
    tmp.replace(p)


def valid(v):
    return type(v) in (int, float) and math.isfinite(v)


def retrieve(lat, lon, end):
    q = urllib.parse.urlencode({
        "latitude": lat,
        "longitude": lon,
        "start_date": START.isoformat(),
        "end_date": end.isoformat(),
        "daily": "temperature_2m_min,temperature_2m_max",
        "timezone": "GMT",
        "temperature_unit": "celsius",
        "models": MODEL
    })

    req = urllib.request.Request(
        ENDPOINT + "?" + q,
        headers={"User-Agent": "ELLX-Historical-Temperature"}
    )

    with urllib.request.urlopen(req, timeout=30) as response:
        d = json.load(response)

    if d.get("utc_offset_seconds") != 0:
        raise ValueError("Unexpected timezone")

    units = d["daily_units"]

    for k in ("temperature_2m_min", "temperature_2m_max"):
        if units[k] != "°C":
            raise ValueError("Unexpected temperature unit")

    daily = d["daily"]
    dates = daily["time"]
    lows = daily["temperature_2m_min"]
    highs = daily["temperature_2m_max"]

    if not len(dates) == len(lows) == len(highs):
        raise ValueError("Mismatched daily arrays")

    values = {}

    for day, low, high in zip(dates, lows, highs):
        if valid(low) and valid(high) and low <= high:
            values[day] = {
                "min": low,
                "max": high
            }

    if not values:
        raise ValueError("No valid daily temperatures")

    return {
        "source": "Open-Meteo Historical Weather",
        "model": MODEL,
        "type": "historical_daily_estimate",
        "timezone": "UTC",
        "unit": "°C",
        "retrieved_utc": dt.datetime.now(UTC).isoformat(),
        "requested_coordinates": [lat, lon],
        "grid_coordinates": [
            d.get("latitude"),
            d.get("longitude")
        ],
        "daily": values
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--lux", required=True, type=pathlib.Path)
    p.add_argument("--outstations", type=pathlib.Path)
    p.add_argument("--budget", type=int, default=1000)
    args = p.parse_args()

    coords = read(
        args.lux / "docs/test-v22/temperature_airports.json"
    )

    if len(coords) != 79:
        raise ValueError("Expected 79 airports")

    end = dt.datetime.now(UTC).date() - dt.timedelta(days=1)

    expected = {
        (START + dt.timedelta(days=i)).isoformat()
        for i in range((end - START).days + 1)
    }

    root = pathlib.Path("results")
    out = root / "historical_daily"
    out.mkdir(parents=True, exist_ok=True)

    errors = {}
    calls = 0
    stopped = False

    print(f"Airports: {len(coords)}", flush=True)
    print(f"Period: {START} to {end} UTC", flush=True)
    print(f"Days per airport: {len(expected)}", flush=True)

    for attempt in range(1, 4):
        for icao, (lat, lon) in coords.items():
            dest = out / (icao + ".json")
            old = read(dest) if dest.exists() else {}

            if expected.issubset(old.get("daily", {})):
                errors.pop(icao, None)
                continue

            if calls >= args.budget:
                stopped = True
                break

            try:
                calls += 1
                time.sleep(2)

                data = retrieve(lat, lon, end)

                merged = dict(old.get("daily", {}))
                merged.update(data["daily"])
                data["daily"] = merged

                write(dest, data)

                missing = expected - set(merged)

                if missing:
                    errors[icao] = (
                        f"{len(missing)} missing dates"
                    )
                else:
                    errors.pop(icao, None)

                print(
                    f"{icao}: {len(expected & set(merged))}"
                    f"/{len(expected)} days saved",
                    flush=True
                )

            except urllib.error.HTTPError as e:
                errors[icao] = str(e)
                print(f"{icao}: {e}", flush=True)

                if e.code in (400, 401, 403, 429):
                    stopped = True
                    break

            except Exception as e:
                errors[icao] = str(e)
                print(
                    f"{icao}: attempt {attempt}: {e}",
                    flush=True
                )

        if stopped:
            break

        if not errors:
            break

        if attempt < 3:
            time.sleep(30)

    complete = 0
    covered = 0
    total_days = 0
    missing_airports = []

    for icao in coords:
        f = out / (icao + ".json")
        days = read(f).get("daily", {}) if f.exists() else {}
        count = len(expected & set(days))
        total_days += count

        if count:
            covered += 1

        if count == len(expected):
            complete += 1
        else:
            missing_airports.append(icao)

    summary = {
        "source": "Open-Meteo Historical Weather",
        "model": MODEL,
        "start_date": START.isoformat(),
        "end_date": end.isoformat(),
        "updated_utc": dt.datetime.now(UTC).isoformat(),
        "expected_airports": len(coords),
        "covered_airports": covered,
        "complete_airports": complete,
        "expected_airport_days": len(coords) * len(expected),
        "collected_airport_days": total_days,
        "requests": calls,
        "missing_airports": missing_airports,
        "errors": errors,
        "status": "complete" if complete == 79 else "partial"
    }

    write(root / "backfill_status.json", summary)
    print(json.dumps(summary, indent=2), flush=True)

    return int(complete != 79)


if __name__ == "__main__":
    raise SystemExit(main())
