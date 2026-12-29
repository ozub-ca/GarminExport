#!/usr/bin/env python3
"""Export aktivit z Garmin Connect po měsících do CSV a JSON."""

import argparse
import csv
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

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


class RateLimitExceeded(Exception):
    """Garmin returned 429 again after a retry."""


def garmin_request(path, authorization, method="GET", *, accept="*/*"):
    request = Request(
        BASE_URL + path,
        headers={"Authorization": authorization, "Accept": accept},
        method=method,
        data=b"" if method == "POST" else None,
    )
    for attempt in range(2):
        try:
            with urlopen(request, timeout=30) as response:
                return response.read()
        except HTTPError as error:
            if error.code != 429:
                raise
            error.close()
            if attempt == 1:
                raise RateLimitExceeded from error
            print("Garmin vrátil HTTP 429. Další pokus za 60 s.", flush=True)
            sleep(60)


def month_activities(token, start, end, today):
    # Datové filtry rozšiřujeme kvůli aktivitám z jiných časových pásem.
    first_date = start.date() - timedelta(days=1)
    last_date = min(end.date() + timedelta(days=1), today)
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    result = {}
    seen_pages = set()
    offset = 0

    while True:
        params = urlencode({
            "start": offset,
            "limit": 50,
            "startDate": first_date.isoformat(),
            "endDate": last_date.isoformat(),
        })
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
            if start_utc <= timestamp < end_utc:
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
        "from_utc": start.astimezone(timezone.utc).isoformat(),
        "to_utc": end.astimezone(timezone.utc).isoformat(),
        "activities": records,
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )

    return sum(bool(entry["errors"]) for entry in records)


def parse_month(value):
    if len(value) != 6 or not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError("Zadej měsíc ve formátu YYYYMM, např. 201906.")
    try:
        return datetime(int(value[:4]), int(value[4:]), 1)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"Neplatný měsíc: {value}.") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "start_month", nargs="?", default="201906", type=parse_month,
        metavar="YYYYMM", help="První měsíc exportu (výchozí: 201906)",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=Path("."),
        help="Adresář pro měsíční CSV a JSON (výchozí: aktuální adresář)",
    )
    args = parser.parse_args()
    local_zone = ZoneInfo("Europe/Prague")
    now = datetime.now(local_zone)
    start = args.start_month.replace(tzinfo=local_zone)
    if start > now:
        parser.error("Počáteční měsíc je v budoucnosti.")

    key_path = Path(__file__).resolve().with_name(API_KEY_FILE)
    try:
        api_key = key_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as error:
        sys.exit(f"Soubor s API klíčem nelze načíst: {key_path} ({error})")
    if not api_key:
        sys.exit(f"Soubor s API klíčem je prázdný: {key_path}")

    month = f"{start.year:04d}{start.month:02d}"
    try:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        token = garmin_request(TOKEN_PATH, f"ApiKey {api_key}", method="POST").decode().strip()
        if not token:
            raise ValueError("Garmin vrátil prázdný přístupový token.")

        while True:
            month = f"{start.year:04d}{start.month:02d}"
            next_start = (start + timedelta(days=32)).replace(day=1)
            end = min(next_start, now)
            print(f"{month}: stahuji aktivity.", flush=True)
            activities = month_activities(token, start, end, now.date())

            csv_name = f"garmin_{month}.csv"
            json_name = f"garmin_{month}.json"
            with TemporaryDirectory(dir=args.output_dir) as directory:
                staging = Path(directory)
                errors = export_activity_details(
                    staging / json_name, activities, token, start, end
                )
                write_csv(staging / csv_name, activities, local_zone)
                (staging / json_name).replace(args.output_dir / json_name)
                (staging / csv_name).replace(args.output_dir / csv_name)

            status = f"{month}: export dokončen. Počet aktivit: {len(activities)}."
            if errors:
                status += f" U {errors} aktivit jsou poznámky nebo chyby detailu v JSONu."
            print(status, flush=True)

            if next_start > now:
                break
            print("Pauza 30 s před dalším měsícem.", flush=True)
            sleep(30)
            start = next_start
    except RateLimitExceeded:
        sys.exit(
            f"{month}: Garmin vrátil HTTP 429 i po 60 s. Export byl ukončen. "
            f"Příště spusť skript od {month}."
        )
    except HTTPError as error:
        if error.code in (401, 403):
            sys.exit(f"{month}: Garmin odmítl přístup (HTTP {error.code}). Ověř platnost API klíče.")
        sys.exit(f"{month}: Garmin vrátil HTTP {error.code}.")
    except URLError as error:
        sys.exit(f"{month}: spojení s Garminem selhalo ({error.reason}).")
    except (OSError, KeyError, TypeError, ValueError) as error:
        sys.exit(f"{month}: export se nezdařil ({error}).")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nExport zrušen.")
