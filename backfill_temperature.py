"""Independent, one-time historical temperature backfill."""
import argparse
import datetime as dt
import json
import math
import pathlib
import re
import time
import urllib.request
import urllib.parse
import urllib.error
from collections import defaultdict

UTC = dt.timezone.utc
MODEL = "ecmwf_ifs"
START = dt.datetime(2026, 11, 26, tzinfo=UTC).timestamp()
ENDPOINT = "https://single-runs-api.open-meteo.com/v1/forecast"


def timestamp(s):
    d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("Missing timezone")
    return d.timestamp()


def read(p):
    return json.loads(p.read_text(encoding="utf-8"))


def write(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8"
    )
    tmp.replace(p)


def identity(x):
    return json.dumps(
        [
            x["issue"], x["start"], x["end"],
            " ".join(x["raw"].split()).rstrip("=")
        ],
        ensure_ascii=False,
        separators=(",", ":")
    )


def native_temperature(x):
    return all(
        re.search(
            r"(?<!\S)T" + k + r"M?\d{2}/\d{4}Z(?=\s|=|$)",
            x["raw"]
        )
        for k in ("N", "X")
    )


def retrieve(runstr, lat, lon):
    q = urllib.parse.urlencode({
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m",
        "timezone": "GMT",
        "models": MODEL,
        "run": runstr,
        "forecast_days": 5
    })

    req = urllib.request.Request(
        ENDPOINT + "?" + q,
        headers={"User-Agent": "ELLX-Historical-Temperature-Backfill"}
    )

    time.sleep(2)

    with urllib.request.urlopen(req, timeout=60) as response:
        d = json.load(response)

    if d.get("utc_offset_seconds") != 0:
        raise ValueError("Unexpected timezone")

    if d["hourly_units"]["temperature_2m"] != "°C":
        raise ValueError("Unexpected temperature unit")

    ts = d["hourly"]["time"]
    vs = d["hourly"]["temperature_2m"]

    if len(ts) != len(vs):
        raise ValueError("Mismatched hourly arrays")

    hourly = {
        t + "Z": v
        for t, v in zip(ts, vs)
        if type(v) in (int, float) and math.isfinite(v)
    }

    if not hourly:
        raise ValueError("No valid temperature samples")

    return {
        "source": "Open-Meteo",
        "model": MODEL,
        "model_run_utc": runstr + "Z",
        "retrieved_utc": dt.datetime.now(UTC).isoformat(),
        "hourly": hourly,
        "requested_coordinates": [lat, lon],
        "grid_coordinates": [d.get("latitude"), d.get("longitude")]
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--lux", required=True, type=pathlib.Path)
    p.add_argument("--outstations", required=True, type=pathlib.Path)
    p.add_argument("--budget", type=int, default=1000)
    args = p.parse_args()

    source_root = args.lux / "docs/test-v22"
    coords = read(source_root / "temperature_airports.json")

    if len(coords) != 79:
        raise ValueError("Expected 79 airports")

    root = pathlib.Path("results")
    out = root / "temperature_associations"
    cache = root / "temperature_backfill_runs"

    out.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)

    jobs = defaultdict(list)
    stores = {}
    errors = []
    calls = 0
    added = 0
    preserved = 0
    native = 0
    stopped = None

    for icao in coords:
        dest = out / (icao + ".json")
        stores[icao] = read(dest) if dest.exists() else {}

        existing = (
            source_root / "temperature_associations" / (icao + ".json")
        )
        original = read(existing) if existing.exists() else {}

        source = (
            args.lux / "docs"
            if icao == "ELLX"
            else args.outstations / "docs/outstations" / icao
        )

        rows = read(source / "taf_archive.json")

        for x in rows:
            issue, start, end = (
                timestamp(x[k]) for k in ("issue", "start", "end")
            )

            if issue < START or issue > time.time():
                continue

            if not 0 < end - start <= 72 * 3600:
                continue

            key = identity(x)

            if key in original or key in stores[icao]:
                preserved += 1
                continue

            if native_temperature(x):
                native += 1
                continue

            run = int((issue - 12 * 3600) // 21600) * 21600
            jobs[(run, icao)].append(x)

    pending = sum(len(v) for v in jobs.values())

    print(f"Airports: {len(coords)}", flush=True)
    print(f"Existing associations preserved: {preserved}", flush=True)
    print(f"Official TX/TN forecasts skipped: {native}", flush=True)
    print(f"Pending TAFs: {pending}", flush=True)
    print(f"Airport/run pairs: {len(jobs)}", flush=True)

    for (run, icao), rows in sorted(jobs.items()):
        runstr = dt.datetime.fromtimestamp(
            run, UTC
        ).strftime("%Y-%m-%dT%H:%M")

        f = cache / (icao + "_" + runstr.replace(":", "") + ".json")

        try:
            if f.exists():
                s = read(f)
            else:
                if calls >= args.budget:
                    stopped = "Request budget reached"
                    break

                calls += 1
                lat, lon = coords[icao]
                s = retrieve(runstr, lat, lon)
                write(f, s)

            for x in rows:
                start, end = (
                    timestamp(x[k]) for k in ("start", "end")
                )

                keys = [
                    dt.datetime.fromtimestamp(h, UTC).strftime(
                        "%Y-%m-%dT%H:%MZ"
                    )
                    for h in range(
                        math.ceil(start / 3600) * 3600,
                        math.ceil(end),
                        3600
                    )
                ]

                vals = {
                    k: s["hourly"][k]
                    for k in keys
                    if k in s["hourly"]
                }

                if not vals:
                    errors.append({
                        "airport": icao,
                        "issue": x["issue"],
                        "error": "No samples within TAF validity"
                    })
                    continue

                stores[icao][identity(x)] = {
                    "taf": {
                        k: x[k]
                        for k in ("issue", "start", "end", "raw")
                    },
                    "source": "Open-Meteo",
                    "model": MODEL,
                    "model_run_utc": s["model_run_utc"],
                    "retrieved_utc": s["retrieved_utc"],
                    "snapshot": f.name,
                    "backfill": True,
                    "availability_assumption_hours": 12,
                    "min": min(vals.values()),
                    "max": max(vals.values()),
                    "samples": len(vals),
                    "expected_samples": len(keys),
                    "partial": len(vals) != len(keys),
                    "first_sample_utc": min(vals),
                    "last_sample_utc": max(vals)
                }

                added += 1

            write(out / (icao + ".json"), stores[icao])

            print(f"{icao} {runstr}: saved", flush=True)

        except urllib.error.HTTPError as e:
            errors.append({
                "airport": icao,
                "run": runstr,
                "error": str(e)
            })

            print(f"{icao} {runstr}: {e}", flush=True)

            if e.code in (400, 401, 403, 429, 503):
                stopped = f"Stopped safely after HTTP {e.code}"
                break

        except Exception as e:
            errors.append({
                "airport": icao,
                "run": runstr,
                "error": str(e)
            })
            print(f"{icao} {runstr}: {e}", flush=True)

    remaining = pending - added

    summary = {
        "updated_utc": dt.datetime.now(UTC).isoformat(),
        "start_date": "2026-11-26",
        "airports": len(coords),
        "model": MODEL,
        "existing_preserved": preserved,
        "official_temperature_skipped": native,
        "new_associations": added,
        "total_backfilled": sum(len(v) for v in stores.values()),
        "requests": calls,
        "remaining": remaining,
        "errors": errors,
        "stopped": stopped,
        "status": "complete" if remaining == 0 else "partial"
    }

    write(root / "backfill_status.json", summary)

    print(json.dumps(summary, indent=2), flush=True)

    return int(remaining > 0 or bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
