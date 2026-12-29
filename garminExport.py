#!/usr/bin/env python3
"""Export Garmin Connect activities started in the last 168 hours to CSV."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from garmin_fit_sdk import Decoder, Stream


BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
CSV_HEADERS = (
    "ID aktivity", "ID nadřazené aktivity", "Datum a čas (Europe/Prague)", "Typ aktivity", "Název",
    "Čas (s)", "Čas pohybu (s)", "Vzdálenost (km)", "Průměrná rychlost (km/h)",
    "Průměrný tep (bpm)", "Maximální tep (bpm)", "Aerobní TE",
)
API_KEY_FILE = "api_key.txt"


def garmin_request(path, authorization, method="GET", *, accept="*/*"):
    request = Request(
        BASE_URL + path,
        headers={"Authorization": authorization, "Accept": accept},
        method=method,
        data=b"" if method == "POST" else None,
    )
    with urlopen(request, timeout=30) as response:
        return response.read()


def recent_activities(token, start, end):
    # Garmin filtruje podle data. Přesný čas vybereme až z UTC času startu.
    date_filter = (start.date() - timedelta(days=1)).isoformat()
    result = {}
    seen_pages = set()
    offset = 0

    while True:
        params = urlencode({"start": offset, "limit": 50, "startDate": date_filter})
        raw_page = garmin_request(f"{ACTIVITIES_PATH}?{params}", f"Bearer {token}")
        page = json.loads(raw_page) if raw_page else []
        if not isinstance(page, list):
            raise ValueError("Garmin vrátil neočekávaný formát seznamu aktivit.")
        if not page:
            break

        page_ids = tuple(activity["activityId"] for activity in page)
        if page_ids in seen_pages:
            raise ValueError("Garmin opakuje stejnou stránku aktivit. Export byl přerušen.")
        seen_pages.add(page_ids)
        for activity in page:
            time_text = activity["startTimeGMT"].replace("Z", "+00:00")
            timestamp = datetime.fromisoformat(time_text)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            if start <= timestamp <= end:
                result[activity["activityId"]] = (timestamp, activity)
        offset += len(page)

    return sorted(result.values(), key=lambda entry: entry[0], reverse=True)


def csv_row(timestamp, activity, local_zone):
    distance = activity.get("distance")
    speed = activity.get("averageSpeed")
    return (
        activity["activityId"],
        activity.get("parentId"),
        timestamp.astimezone(local_zone).isoformat(timespec="seconds"),
        (activity.get("activityType") or {}).get("typeKey"),
        activity.get("activityName"),
        activity.get("duration"),
        activity.get("movingDuration"),
        None if distance is None else round(distance / 1000, 3),
        None if speed is None else round(speed * 3.6, 2),
        activity.get("averageHR"),
        activity.get("maxHR"),
        activity.get("aerobicTrainingEffect"),
    )


def write_csv(target, activities, local_zone):
    with NamedTemporaryFile(
        mode="w", encoding="utf-8-sig", newline="", dir=target.parent, delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
        try:
            writer = csv.writer(temporary)
            writer.writerow(CSV_HEADERS)
            writer.writerows(
                csv_row(timestamp, activity, local_zone)
                for timestamp, activity in activities
            )
            temporary.close()
            temporary_path.replace(target)
        finally:
            temporary_path.unlink(missing_ok=True)

def export_activity_details(target, activities, token, start, end):
    authorization = f"Bearer {token}"
    records = []

    for _, summary in activities:
        activity_id = summary["activityId"]
        entry = {"summary": summary, "detail": None, "fit": {}, "errors": []}

        try:
            raw = garmin_request(
                f"/activity-service/activity/{activity_id}", authorization
            )
            entry["detail"] = json.loads(raw)
        except (OSError, ValueError) as error:
            entry["errors"].append(f"Detail: {error}")

        try:
            archive = garmin_request(
                f"/download-service/files/activity/{activity_id}",
                authorization,
                accept="application/zip, application/x-zip-compressed, application/octet-stream",
            )
            with ZipFile(BytesIO(archive)) as files:
                for name in files.namelist():
                    if name.lower().endswith(".fit"):
                        stream = Stream.from_byte_array(bytearray(files.read(name)))
                        messages, errors = Decoder(stream).read()
                        entry["fit"][name] = messages
                        entry["errors"].extend(f"{name}: {error}" for error in errors)

            if not entry["fit"]:
                entry["errors"].append("Originál neobsahuje soubor FIT.")
        except (OSError, BadZipFile, ValueError) as error:
            entry["errors"].append(f"FIT: {error}")

        records.append(entry)

    payload = {
        "from_utc": start.isoformat(),
        "to_utc": end.isoformat(),
        "activities": records,
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Cesta k výstupnímu CSV")
    args = parser.parse_args()
    local_zone = ZoneInfo("Europe/Prague")
    key_path = Path(__file__).resolve().with_name(API_KEY_FILE)
    try:
        api_key = key_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as error:
        sys.exit(f"Soubor s API klíčem nelze načíst: {key_path} ({error})")

    if not api_key:
        sys.exit(f"Soubor s API klíčem je prázdný: {key_path}")

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=7)
    local_end = end.astimezone(local_zone)
    target = args.output or Path(f"garmin_7dni_{local_end:%Y-%m-%d_%H%M}.csv")

    try:
        token = garmin_request(TOKEN_PATH, f"ApiKey {api_key}", method="POST").decode().strip()
        if not token:
            raise ValueError("Garmin vrátil prázdný přístupový token.")
        activities = recent_activities(token, start, end)
        write_csv(target, activities, local_zone)
        json_target = target.with_suffix(".json")
        export_activity_details(json_target, activities, token, start, end)
        print(f"JSON: {json_target.resolve()}")
    except HTTPError as error:
        if error.code in (401, 403):
            sys.exit(f"Garmin odmítl přístup (HTTP {error.code}). Ověř platnost API klíče.")
        sys.exit(f"Garmin vrátil HTTP {error.code}. CSV nebylo vytvořeno.")
    except URLError as error:
        sys.exit(f"Spojení s Garminem selhalo ({error.reason}). CSV nebylo vytvořeno.")
    except (OSError, KeyError, TypeError, ValueError) as error:
        sys.exit(f"Export se nezdařil ({error}).")

    local_start = start.astimezone(local_zone)
    print(f"Období: {local_start:%d.%m.%Y %H:%M} až {local_end:%d.%m.%Y %H:%M}")
    print(f"Počet aktivit: {len(activities)}")
    print(f"CSV: {target.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nExport zrušen.")
