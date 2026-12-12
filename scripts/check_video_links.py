#!/usr/bin/env python3
"""Check the availability of video links from JSON files or spreadsheet."""

import argparse
import concurrent.futures
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "frontend" / "src" / "data"


@dataclass(frozen=True)
class VideoLink:
    song: str
    platform: str
    url: str


@dataclass(frozen=True)
class LinkResult:
    link: VideoLink
    status: str
    detail: str
    ok: bool


def is_youtube(platform: str, url: str) -> bool:
    if platform.strip().casefold() == "youtube":
        return True

    try:
        host = (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return False
    return (
        host == "youtu.be"
        or host.endswith(".youtube.com")
        or host == "youtube.com"
        or host.endswith(".youtube-nocookie.com")
        or host == "youtube-nocookie.com"
    )


def load_video_links(data_dir: Path, link_type: str) -> list[VideoLink]:
    links = []
    for path in sorted(data_dir.glob("*.json")):
        with path.open(encoding="utf-8") as file:
            song_data = json.load(file)

        if not isinstance(song_data, dict):
            raise ValueError(f"{path}: song data must be a JSON object")
        video_links = song_data.get("videoLinks") or {}
        if not isinstance(video_links, dict):
            raise ValueError(f"{path}: videoLinks must be a JSON object")

        for platform, url in video_links.items():
            if not isinstance(platform, str) or not isinstance(url, str):
                raise ValueError(f"{path}: videoLinks entries must be strings")
            url = url.strip()
            if not url or (link_type == "youtube" and not is_youtube(platform, url)):
                continue
            links.append(
                VideoLink(
                    song=song_data.get("title") or path.stem,
                    platform=platform,
                    url=url,
                )
            )
    return links


def parse_sheet_video_links(
    records: list[dict[str, Any]],
    hyperlinks: dict[int, dict[str, str]],
    link_type: str,
) -> list[VideoLink]:
    links = []
    for row_number, record in enumerate(records, start=2):
        song = str(record.get("Song Name") or f"Sheet row {row_number}").strip()
        for column, value in record.items():
            platform = str(column).strip()
            normalized_platform = platform.casefold().replace("_", " ").strip()
            if normalized_platform not in ("youtube", "youtube link", "youtube url"):
                continue

            url = hyperlinks.get(row_number, {}).get(platform) or str(value or "").strip()
            if not url or (link_type == "youtube" and not is_youtube(platform, url)):
                continue
            links.append(VideoLink(song, "YouTube", url))
    return links


def extract_sheet_video_hyperlinks(worksheet) -> dict[int, dict[str, str]]:
    import requests
    from google.auth.transport.requests import Request as GoogleAuthRequest

    credentials = worksheet.spreadsheet.client.auth
    if not getattr(credentials, "token", None) or getattr(credentials, "expired", False):
        credentials.refresh(GoogleAuthRequest())
    access_token = getattr(credentials, "token", None)
    if not access_token:
        raise ValueError("Google Sheets credentials did not provide an access token")

    escaped_title = worksheet.title.replace("'", "''")
    response = requests.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{worksheet.spreadsheet.id}",
        params={
            "includeGridData": "true",
            "ranges": f"'{escaped_title}'!A:Z",
            "fields": (
                "sheets.data.rowData.values.formattedValue,"
                "sheets.data.rowData.values.hyperlink,"
                "sheets.data.rowData.values.chipRuns"
            ),
        },
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()

    sheets = payload.get("sheets") or []
    if not sheets:
        raise ValueError(f"Google Sheets returned no grid data for worksheet {worksheet.title!r}")
    data = sheets[0].get("data") or []
    rows = data[0].get("rowData", []) if data else []
    if not rows:
        return {}

    headers = [cell.get("formattedValue", "") for cell in rows[0].get("values", [])]
    video_columns = {
        index: header
        for index, header in enumerate(headers)
        if str(header).strip().casefold().replace("_", " ").strip()
        in ("youtube", "youtube link", "youtube url")
    }

    hyperlinks_by_row = {}
    for row_number, row in enumerate(rows[1:], start=2):
        row_links = {}
        cells = row.get("values", [])
        for column_index, platform in video_columns.items():
            if column_index >= len(cells):
                continue
            cell = cells[column_index]
            url = cell.get("hyperlink")
            if not url:
                for chip_run in cell.get("chipRuns", []):
                    url = (
                        chip_run.get("chip", {})
                        .get("richLinkProperties", {})
                        .get("uri")
                    )
                    if url:
                        break
            if url:
                row_links[platform] = url
        if row_links:
            hyperlinks_by_row[row_number] = row_links
    return hyperlinks_by_row


def load_sheet_video_links(link_type: str) -> list[VideoLink]:
    import gspread

    if __package__:
        from . import env_config
    else:
        import env_config

    credentials = env_config.get_gdrive_credentials()
    client = gspread.authorize(credentials)
    spreadsheet_id = env_config.get_env_or_fail("GOOGLE_SHEET_ID")
    workbook = client.open_by_key(spreadsheet_id)

    worksheet_name = os.environ.get("GOOGLE_SHEET_WORKSHEET_NAME")
    worksheet_index = os.environ.get("GOOGLE_SHEET_WORKSHEET_INDEX")
    if worksheet_name:
        worksheet = workbook.worksheet(worksheet_name)
    elif worksheet_index:
        index = int(worksheet_index) - 1
        worksheets = workbook.worksheets()
        if index < 0 or index >= len(worksheets):
            raise ValueError("GOOGLE_SHEET_WORKSHEET_INDEX is outside the workbook")
        worksheet = worksheets[index]
    else:
        worksheet = workbook.sheet1

    records = worksheet.get_all_records()
    hyperlinks = extract_sheet_video_hyperlinks(worksheet)
    return parse_sheet_video_links(records, hyperlinks, link_type)


def check_link(link: VideoLink, timeout: float) -> LinkResult:
    try:
        parsed_url = urlsplit(link.url)
    except ValueError as error:
        return LinkResult(link, "INVALID", str(error), False)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return LinkResult(link, "INVALID", "Expected an HTTP or HTTPS URL", False)

    if is_youtube(link.platform, link.url):
        return check_youtube_link(link, timeout)

    return check_http_link(link, timeout)


def check_youtube_link(link: VideoLink, timeout: float) -> LinkResult:
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.utils import DownloadError
    except ImportError:
        return LinkResult(
            link,
            "ERROR",
            "yt-dlp is required; install it with `python -m pip install yt-dlp`",
            False,
        )

    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "geo_bypass": False,
        "socket_timeout": timeout,
        "retries": 1,
        "extractor_retries": 1,
    }
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(link.url, download=False)
    except DownloadError as error:
        message = str(error)
        lowered_message = message.casefold()
        if "copyright" in lowered_message:
            status = "COPYRIGHT_REMOVED"
        elif "private" in lowered_message:
            status = "PRIVATE"
        elif any(
            phrase in lowered_message
            for phrase in (
                "not available in your country",
                "not available in your region",
                "geo-restricted",
            )
        ):
            status = "REGION_BLOCKED"
        elif any(
            phrase in lowered_message
            for phrase in ("video unavailable", "video is unavailable", "video has been removed")
        ):
            status = "UNAVAILABLE"
        elif any(
            phrase in lowered_message
            for phrase in ("sign in", "login required", "age-restricted")
        ):
            status = "REQUIRES_LOGIN"
        else:
            status = "CHECK_ERROR"
        return LinkResult(link, status, message, False)

    availability = (info or {}).get("availability")
    restricted_statuses = {
        "geo_restricted": "REGION_BLOCKED",
        "private": "PRIVATE",
        "unavailable": "UNAVAILABLE",
        "needs_auth": "REQUIRES_LOGIN",
        "premium_only": "PREMIUM_ONLY",
        "subscriber_only": "SUBSCRIBER_ONLY",
        "needs_subscription": "REQUIRES_SUBSCRIPTION",
    }
    if availability in restricted_statuses:
        status = restricted_statuses[availability]
    elif availability in (None, "public", "unlisted", "was_live"):
        status = "AVAILABLE"
    else:
        status = "CHECK_ERROR"
    title = (info or {}).get("title")
    detail = title or availability or "YouTube returned video metadata"
    return LinkResult(link, status, detail, status == "AVAILABLE")


def check_http_link(link: VideoLink, timeout: float) -> LinkResult:
    request = Request(
        link.url,
        headers={
            "Range": "bytes=0-0",
            "User-Agent": "VocaloidLeadSheetsLinkChecker/1.0",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            status = response.status
            return LinkResult(link, str(status), response.reason or "", status < 400)
    except HTTPError as error:
        return LinkResult(link, str(error.code), error.reason, error.code < 400)
    except (URLError, TimeoutError, OSError, ValueError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        return LinkResult(link, "ERROR", str(reason), False)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def positive_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--type",
        choices=("youtube", "all"),
        default="all",
        help="check only YouTube links or all entries in videoLinks (default: all)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help=f"directory containing song JSON files (default: {DEFAULT_DATA_DIR})",
    )
    parser.add_argument(
        "--from-sheet",
        action="store_true",
        help="read every row from the configured Google Sheet instead of local JSON files",
    )
    parser.add_argument(
        "--workers",
        type=positive_int,
        default=4,
        help="maximum simultaneous checks (default: 4)",
    )
    parser.add_argument(
        "--timeout",
        type=positive_float,
        default=10,
        help="timeout per link in seconds (default: 10)",
    )
    args = parser.parse_args()

    if not args.from_sheet and not args.data_dir.is_dir():
        parser.error(f"data directory does not exist: {args.data_dir}")

    try:
        if args.from_sheet:
            links = load_sheet_video_links(args.type)
        else:
            links = load_video_links(args.data_dir, args.type)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        print(f"Could not load video links: {error}", file=sys.stderr)
        return 2

    if not links:
        print(f"No {args.type} video links found in {args.data_dir}")
        return 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        results = list(executor.map(lambda link: check_link(link, args.timeout), links))

    for result in results:
        label = "OK" if result.ok else "FAIL"
        detail = f" ({result.detail})" if result.detail else ""
        print(
            f"{label:4} {result.status:7} | "
            f"{result.link.song} [{result.link.platform}] - {result.link.url}{detail}"
        )

    passed = sum(result.ok for result in results)
    failed = len(results) - passed
    print(f"\nChecked {len(results)} links: {passed} reachable, {failed} failed.")
    if failed:
        print("HTTP errors can also mean the site blocks automated requests.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
