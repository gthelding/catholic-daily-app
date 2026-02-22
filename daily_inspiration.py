import argparse
import asyncio
import datetime
import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser

import requests

from catholic_mass_readings import USCCB, models


class HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "hr"}:
            self.parts.append("\n")
        if tag in {"div", "p", "h4", "table", "tr", "th"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"div", "p", "h4", "table", "tr", "th"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def get_text(self) -> str:
        return "".join(self.parts)


def html_to_text(html_fragment: str) -> str:
    parser = HTMLTextExtractor()
    parser.feed(html_fragment)
    raw = parser.get_text()
    lines = [line.strip() for line in raw.splitlines()]
    cleaned: list[str] = []
    last_blank = False
    for line in lines:
        if not line:
            if not last_blank:
                cleaned.append("")
            last_blank = True
        else:
            cleaned.append(line)
            last_blank = False
    return "\n".join(cleaned).strip()


def extract_universalis_section(html_text: str, section_title: str) -> str | None:
    marker = f'<th align="left">{section_title}</th>'
    start_index = html_text.find(marker)
    if start_index == -1:
        return None
    table_end = html_text.find("</table>", start_index)
    if table_end == -1:
        return None
    table_end += len("</table>")
    next_table = html_text.find('<table class="each"', table_end)
    if next_table == -1:
        next_table = len(html_text)
    return html_text[table_end:next_table]


def fetch_universalis_office_second_reading(
    date: datetime.date,
    calendar: str = "usa",
) -> dict[str, str | None]:
    ymd = date.strftime("%Y%m%d")
    url = f"https://universalis.com/{calendar}/{ymd}/readings.htm"
    result: dict[str, str | None] = {
        "second_reading": None,
        "source": None,
        "url": url,
        "error": None,
        "attribution": "Universalis Publishing Ltd (universalis.com)",
    }
    try:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        result["error"] = str(exc)
        return result

    html_text = response.text
    section_html = extract_universalis_section(html_text, "Second Reading")
    if not section_html:
        result["error"] = "Second Reading not found on Universalis page."
        return result

    source_match = re.search(
        r'<th align="left">Second Reading</th>.*?<th align="right">(.*?)</th>',
        html_text,
        re.S,
    )
    if source_match:
        result["source"] = html_to_text(source_match.group(1))

    result["second_reading"] = html_to_text(section_html)
    return result


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def build_day_title(
    season: str,
    season_week: int | None,
    weekday: str,
) -> str | None:
    if not season or season_week is None or not weekday:
        return None

    weekday_title = weekday.title()
    season_title = season.replace("_", " ").title()

    if season == "lent" and season_week == 0:
        if weekday_title == "Wednesday":
            return "Ash Wednesday"
        if weekday_title in {"Thursday", "Friday", "Saturday"}:
            return f"{weekday_title} after Ash Wednesday"

    if weekday_title == "Sunday" and season_week > 0:
        return f"{ordinal(season_week)} Sunday of {season_title}"

    if season == "ordinary" and season_week > 0:
        return f"{weekday_title} of the {ordinal(season_week)} week in Ordinary Time"

    if season_week > 0:
        return f"{weekday_title} of the {ordinal(season_week)} week of {season_title}"

    return f"{weekday_title} of {season_title}"


def get_day_title_calendarium(date: datetime.date) -> str | None:
    ruby_path = shutil.which("ruby")
    if not ruby_path:
        return None

    ruby_script = f"""
    require 'json'
    require 'calendarium-romanum'
    I18n.locale = :en
    date = Date.new({date.year}, {date.month}, {date.day})
    sanctorale = CalendariumRomanum::Data::GENERAL_ROMAN_ENGLISH.load
    calendar = CalendariumRomanum::Calendar.for_day(date, sanctorale)
    day = calendar[date]
    title = day.celebrations.first.title
    puts JSON.generate({{ title: title }})
    """

    try:
        result = subprocess.run(
            [ruby_path, "-e", ruby_script],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return None

    try:
        payload = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        return None

    title = payload.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    return None


async def get_daily_inspiration_for_date(day: datetime.date) -> dict:
    """Fetch daily Catholic readings and return as a dictionary."""
    today = day

    # 1. Fetch the Liturgical Day and Saints from the Calendar API
    cal_url = f"http://calapi.inadiutorium.cz/api/v0/en/calendars/default/{today.year}/{today.month:02d}/{today.day:02d}"
    celebrations = []
    season = ""
    season_week = None
    weekday = ""
    try:
        response = requests.get(cal_url, timeout=10)
        cal_data = response.json()
        celebrations = [c.get("title", "") for c in cal_data.get("celebrations", [])]
        season = cal_data.get("season", "")
        season_week = cal_data.get("season_week")
        weekday = cal_data.get("weekday", "")
    except Exception:
        pass

    # 2. Fetch Mass Readings via catholic-mass-readings (USCCB)
    mass_readings: dict[str, str | None] = {
        "first_reading": None,
        "psalm": None,
        "second_reading": None,
        "gospel": None,
        "alleluia": None,
    }

    try:
        async with USCCB() as usccb:
            mass = await usccb.get_mass(today, models.MassType.DEFAULT)
            if mass and mass.sections:
                for section in mass.sections:
                    section_text = str(section)
                    if section.type_.is_reading:
                        if "1" in section.header or "first" in section.header.lower():
                            mass_readings["first_reading"] = section_text
                        elif (
                            "2" in section.header or "second" in section.header.lower()
                        ):
                            mass_readings["second_reading"] = section_text
                        else:
                            # Fallback - assign to first reading if not matched
                            mass_readings["first_reading"] = section_text
                    elif section.type_.is_gospel:
                        if "verse before" not in section.header.lower():
                            mass_readings["gospel"] = section_text
                    elif section.type_ == models.SectionType.PSALM:
                        mass_readings["psalm"] = section_text
                    elif section.type_ == models.SectionType.ALLELUIA:
                        mass_readings["alleluia"] = section_text
    except Exception as e:
        mass_readings["error"] = str(e)

    # Build the result dictionary
    office_second_reading = fetch_universalis_office_second_reading(today, "usa")
    day_title = get_day_title_calendarium(today)
    if not day_title:
        day_title = build_day_title(season, season_week, weekday)

    result = {
        "date": today.isoformat(),
        "date_formatted": today.strftime("%A, %B %d, %Y"),
        "liturgical_season": season,
        "day_title": day_title,
        "feast": celebrations[0] if celebrations else "Ferial Day",
        "celebrations": celebrations,
        "mass_readings": mass_readings,
        "office_of_readings": {
            "second_reading": office_second_reading["second_reading"],
            "source": office_second_reading["source"],
            "url": office_second_reading["url"],
            "error": office_second_reading["error"],
            "attribution": office_second_reading["attribution"],
        },
    }

    return result


def format_output(data: dict, format_type: str) -> str:
    """Format the data as JSON or human-readable text."""
    if format_type == "json":
        return json.dumps(data, indent=2)

    # Text format
    lines = [
        f"Daily Catholic Inspiration - {data['date_formatted']}",
        f"Liturgical Season: {data['liturgical_season']}",
    ]

    if data.get("day_title"):
        lines.append(f"Liturgical Day: {data['day_title']}")

    lines.extend(
        [
            f"Feast / Saint of the Day: {data['feast']}",
            "=" * 50,
            "",
        ]
    )

    if data["celebrations"] and len(data["celebrations"]) > 1:
        lines.append("All Celebrations:")
        for c in data["celebrations"]:
            lines.append(f"  - {c}")
        lines.append("")

    # Mass Readings
    if data["mass_readings"].get("error"):
        lines.append(f"Error retrieving readings: {data['mass_readings']['error']}")
    else:
        readings = data["mass_readings"]
        if readings["first_reading"]:
            lines.extend(["First Reading", "-" * 50, readings["first_reading"], ""])
        if readings["psalm"]:
            lines.extend(["Responsorial Psalm", "-" * 50, readings["psalm"], ""])
        if readings["second_reading"]:
            lines.extend(["Second Reading", "-" * 50, readings["second_reading"], ""])
        if readings["alleluia"]:
            lines.extend(["Alleluia Verse", "-" * 50, readings["alleluia"], ""])
        if readings["gospel"]:
            lines.extend(["Gospel", "-" * 50, readings["gospel"], ""])

    # Office of Readings - Second Reading
    office = data.get("office_of_readings", {})
    if office.get("error"):
        lines.append(f"Office of Readings (Second Reading) error: {office['error']}")
    elif office.get("second_reading"):
        lines.append("Office of Readings - Second Reading")
        lines.append("-" * 50)
        if office.get("source"):
            lines.append(str(office["source"]))
            lines.append("")
        lines.append(str(office["second_reading"]))
        lines.append("")

    if office.get("attribution"):
        lines.extend(["=" * 50, f"Office of Readings source: {office['attribution']}"])

    return "\n".join(lines)


async def main(args: argparse.Namespace) -> None:
    output_format = "json" if args.json else "text"
    test_tomorrow = args.tomorrow
    quiet = args.quiet
    json_stdout = args.json_stdout

    raw_path = os.path.expanduser(args.path)
    is_dir_path = raw_path.endswith(os.sep) or os.path.isdir(raw_path)
    if is_dir_path:
        if not os.path.isdir(raw_path):
            raise SystemExit(f"Output directory does not exist: {raw_path}")
        output_dir = os.path.abspath(raw_path)
        json_path = os.path.join(output_dir, "daily_catholic_readings.json")
        text_path = os.path.join(output_dir, "daily_catholic_readings.txt")
    else:
        output_path = os.path.abspath(raw_path)
        output_dir = os.path.dirname(output_path)
        if output_dir and not os.path.isdir(output_dir):
            raise SystemExit(f"Output directory for file does not exist: {output_dir}")
        json_path = output_path
        text_path = output_path

    # Fetch data
    if test_tomorrow:
        data = await get_daily_inspiration_for_date(
            datetime.date.today() + datetime.timedelta(days=1)
        )
    else:
        data = await get_daily_inspiration_for_date(datetime.date.today())

    # Format and output
    output = format_output(data, output_format)
    if output_format == "json":
        with open(json_path, "w", encoding="utf-8") as f:
            f.write(output)
        if json_stdout:
            print(output)
        return

    if not quiet:
        print(output)

    with open(text_path, "w", encoding="utf-8") as f:
        f.write(output)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch daily Catholic readings and saints.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Write JSON output to file only.",
    )
    parser.add_argument(
        "--json-stdout",
        action="store_true",
        help="Print JSON output to stdout (use with --json).",
    )
    parser.add_argument(
        "--tomorrow",
        action="store_true",
        help="Fetch tomorrow's readings instead of today's.",
    )
    parser.add_argument(
        "--path",
        default=os.getcwd(),
        help=(
            "Output file or directory. Directories must already exist; file "
            "paths require an existing parent directory."
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress stdout in text mode.",
    )
    return parser.parse_args()


def cli() -> None:
    asyncio.run(main(parse_args()))


if __name__ == "__main__":
    cli()
