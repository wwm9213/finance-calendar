from __future__ import annotations

import calendar as month_calendar
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup, Tag
from pandas.tseries.holiday import USFederalHolidayCalendar

from src.config import AppConfig
from src.models import CalendarEvent
from src.providers.common import MONTHS, macro_event
from src.utils.timezone import EASTERN

ISM_URL = "https://www.ismworld.org/supply-management-news-and-reports/reports/rob-report-calendar/"
ISM_SOURCE = "Institute for Supply Management (ISM)"
ISM_SCOPE = "macro:ism"
ISM_OFFICIAL = "Official ISM release table"
ISM_PRESS_RELEASE = "Official ISM press release via PR Newswire"
ISM_SYNDICATED_RELEASE = "Official ISM press release syndicated by Health Technology Net"
ISM_REPORT_METHODS = {ISM_PRESS_RELEASE, ISM_SYNDICATED_RELEASE}
ISM_CONFIRMED_METHODS = {ISM_OFFICIAL, *ISM_REPORT_METHODS}
ISM_KINDS = ("ism_manufacturing", "ism_services")
ISM_REPORT_WINDOW = timedelta(days=45)
WIRE_ORIGIN = "https://www.prnewswire.com"
ISM_WIRE_URL = WIRE_ORIGIN + "/news/institute-for-supply-management/"
ISM_SYNDICATION_ORIGIN = "https://healthtechnologynet.com"
_ANNUAL_HEADING = re.compile(
    r"\b(20\d{2})\s+ISM\s+PMI\s*®?\s+Reports?\s+Release\s+Dates\b", re.IGNORECASE
)
_RELEASE_DATE = re.compile(r"(?:([a-z]+),\s*([a-z]+)\.?\s+)?(\d{1,2})\s*[*†‡]*")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WIRE_PATH = re.compile(r"/news-releases/[a-z0-9-]+-ism-(manufacturing|services)-pmi-report-\d+\.html")
_NEXT_RELEASE = re.compile(
    r"\bthe next ism (manufacturing|services) pmi report\b[^.!?]{0,140}?\bwill be released at\s+"
    r"(\d{1,2}:\d{2})\s*(a\.?m\.?|p\.?m\.?)\s+(?:ET|EST|EDT)\s+on\s+"
    r"(?:[a-z]+,\s+)?([a-z]+ \d{1,2}, 20\d{2})\b",
    re.IGNORECASE,
)


def _build_event(
    kind: str, day: date, *, method: str, source_url: str = ISM_URL, release_time: time = time(10)
) -> CalendarEvent:
    summary = "🇺🇸 ISM 制造业 PMI" if kind == "ism_manufacturing" else "🇺🇸 ISM 服务业 PMI"
    name = "Manufacturing PMI" if kind == "ism_manufacturing" else "Services PMI"
    start = datetime.combine(day, release_time, tzinfo=EASTERN)
    return macro_event(
        kind=kind,
        summary=summary,
        start=start,
        period=f"{day.year}-{day.month:02d}",
        source=ISM_SOURCE,
        source_url=source_url,
        scope=ISM_SCOPE,
        release=f"ISM {name} Report",
        extra={"Schedule Method": method},
    )


def parse_ism_schedule(html: str | bytes, config: AppConfig) -> list[CalendarEvent]:
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one('form[name="captcha_form"], form[action*="captcha"]'):
        raise ValueError("ISM returned a CAPTCHA page")

    events: dict[str, CalendarEvent] = {}
    for table in soup.find_all("table"):
        # Inspect headers rather than requiring the whole document to bear
        # specific casing. Older tables can label services non-manufacturing.
        header = table.find("tr")
        if header is None:
            continue
        headers = [cell.get_text(" ", strip=True).lower() for cell in header.find_all(["th", "td"])]
        if (len(headers) < 3 or "manufacturing" not in headers[1] or
                not any(label in headers[2] for label in ("services", "non-manufacturing"))):
            continue
        # The newer table puts its year in a heading before the table.
        heading = table.find_previous(["h1", "h2", "h3", "h4", "h5", "h6", "table"])
        annual_heading = None
        if heading and heading.name != "table":
            annual_heading = _ANNUAL_HEADING.search(heading.get_text(" ", strip=True))
        for row in table.find_all("tr"):
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) < 3:
                continue
            month_cell = re.fullmatch(r"([a-z]+)(?:\s+(20\d{2}))?", cells[0].get_text(" ", strip=True).lower())
            if not month_cell or month_cell[1] not in MONTHS:
                continue
            year = month_cell[2] or (annual_heading[1] if annual_heading else None)
            if year is None:
                continue
            month_name = month_cell[1]
            for kind, cell in zip(ISM_KINDS, cells[1:3]):
                if not config.macro[kind]:
                    continue
                for footnote in cell.find_all("sup"):
                    footnote.decompose()
                match = _RELEASE_DATE.fullmatch(cell.get_text(" ", strip=True).lower())
                if not match:
                    continue
                weekday, release_month, release_day = match.groups()
                try:
                    day = date(int(year), MONTHS[month_name], int(release_day))
                except ValueError:
                    continue
                if weekday and (
                    weekday != _WEEKDAYS[day.weekday()]
                    or release_month not in (month_name, month_name[:3])
                ):
                    continue
                event = _build_event(kind, day, method=ISM_OFFICIAL)
                events[event.uid] = event
    if not events:
        raise ValueError("ISM schedule contained no supported releases")
    return list(events.values())


def latest_ism_wire_urls(html: str | bytes, kinds: set[str]) -> dict[str, str]:
    """Read the latest report of each requested series from ISM's newsroom."""
    links: dict[str, str] = {}
    for link in BeautifulSoup(html, "html.parser").select("a[href]"):
        try:
            url = urlsplit(link["href"])
        except ValueError:
            continue
        if url.scheme not in ("", "https") or url.netloc not in ("", "www.prnewswire.com"):
            continue
        match = _WIRE_PATH.fullmatch(url.path)
        if match:
            kind = f"ism_{match[1]}"
            if kind in kinds:
                # The issuer listing is newest first.
                links.setdefault(kind, WIRE_ORIGIN + url.path)
    return links


def parse_ism_wire_release(html: str | bytes, *, kind: str, url: str) -> CalendarEvent:
    """Use the next release announced by ISM, not the news article's date."""
    soup = BeautifulSoup(html, "html.parser")
    author = soup.select_one('meta[name="author"]')
    if not author or author.get("content", "").replace("®", "").strip().casefold() != "institute for supply management":
        raise ValueError("PR Newswire article is not attributed to ISM")
    return _parse_next_release(soup.select("section.release-body .release-content p"), kind, url, ISM_PRESS_RELEASE)


def _parse_next_release(paragraphs: Iterable[Tag], kind: str, url: str, method: str) -> CalendarEvent:
    for paragraph in paragraphs:
        text = " ".join(paragraph.get_text(" ", strip=True).replace("®", "").split())
        match = _NEXT_RELEASE.search(text)
        if match and f"ism_{match[1].lower()}" == kind:
            release_time = datetime.strptime(f"{match[2]} {match[3].replace('.', '')}", "%I:%M %p").time()
            day = datetime.strptime(match[4], "%B %d, %Y").date()
            return _build_event(kind, day, method=method, source_url=url, release_time=release_time)
    raise ValueError("ISM article contained no explicit next release for this series")


def parse_ism_wire_snapshot(html: bytes) -> CalendarEvent:
    canonical = BeautifulSoup(html, "html.parser").select_one('link[rel="canonical"][href]')
    if canonical:
        url = urlsplit(canonical["href"])
        match = _WIRE_PATH.fullmatch(url.path)
        if url.scheme == "https" and url.netloc == "www.prnewswire.com" and match:
            return parse_ism_wire_release(html, kind=f"ism_{match[1]}", url=WIRE_ORIGIN + url.path)
    raise ValueError("saved HTML lacks a canonical PR Newswire ISM PMI article URL")


def _get_release_html(session: requests.Session, url: str, *, timeout: int) -> bytes:
    # Let BeautifulSoup read the HTML metadata if the server omits a charset.
    response = session.get(url, timeout=timeout, headers={"Accept": "text/html,application/xhtml+xml"})
    response.raise_for_status()
    return response.content


def ism_source_error(exc: requests.RequestException | ValueError) -> str:
    if isinstance(exc, requests.RequestException):
        if exc.response is not None:
            return f"HTTP {exc.response.status_code}"
        return type(exc).__name__
    return str(exc)


def fetch_ism_press_releases(
    session: requests.Session, config: AppConfig, *, kinds: set[str], today: date
) -> tuple[list[CalendarEvent], list[str]]:
    if not kinds:
        return [], []
    timeout = min(config.request_timeout_seconds, 8)
    try:
        listing = _get_release_html(session, ISM_WIRE_URL, timeout=timeout)
        links = latest_ism_wire_urls(listing, kinds)
    except (requests.RequestException, ValueError) as exc:
        return [], [f"newsroom: {ism_source_error(exc)}"]

    def fetch_one(kind: str) -> tuple[CalendarEvent | None, str | None]:
        if kind not in links:
            return None, f"{kind}: no matching report in newsroom"
        try:
            url = links[kind]
            release = parse_ism_wire_release(_get_release_html(session, url, timeout=timeout), kind=kind, url=url)
            if not today <= release.start.date() <= today + ISM_REPORT_WINDOW:
                return None, f"{kind}: next release outside the upcoming window"
            return release, None
        except (requests.RequestException, ValueError) as exc:
            return None, f"{kind}: {ism_source_error(exc)}"

    with ThreadPoolExecutor(max_workers=len(kinds)) as executor:
        outcomes = list(executor.map(fetch_one, sorted(kinds)))
    return (
        [event for event, _ in outcomes if event is not None],
        [error for _, error in outcomes if error is not None],
    )


def fetch_ism_syndicated_releases(
    session: requests.Session, config: AppConfig, *, last_releases: dict[str, date], today: date,
) -> tuple[list[CalendarEvent], list[str]]:
    """Find the issuer's reprinted report on a known, confirmed release day."""
    if not last_releases:
        return [], []
    timeout = min(config.request_timeout_seconds, 5)

    def fetch_one(item: tuple[str, date]) -> tuple[CalendarEvent | None, str | None]:
        kind, day = item
        series = kind.removeprefix("ism_")
        archive = f"{ISM_SYNDICATION_ORIGIN}/{day:%Y/%m/%d}/"
        article_url = re.compile(rf"^{re.escape(archive)}{series}-pmi-[a-z0-9-]+-ism-{series}-pmi-report(?:-\d+)?/$")
        try:
            listing = BeautifulSoup(_get_release_html(session, archive, timeout=timeout), "html.parser")
            link = listing.find("a", href=article_url)
            second_page = archive + "page/2/"
            if not link and listing.select_one(f'a.next.page-numbers[href="{second_page}"]'):
                listing = BeautifulSoup(_get_release_html(session, second_page, timeout=timeout), "html.parser")
                link = listing.find("a", href=article_url)
            if not link:
                raise ValueError("no matching article on the confirmed report date")
            url = link["href"]
            soup = BeautifulSoup(_get_release_html(session, url, timeout=timeout), "html.parser")
            body = soup.select_one(".entry-content")
            if body is None:
                raise ValueError("missing syndicated release body")
            paragraphs = body.find_all("p")
            attribution = any(
                " ".join(paragraph.stripped_strings).casefold() == "source institute for supply management"
                for paragraph in paragraphs
            )
            original = body.select(f'a[href^="{WIRE_ORIGIN}/news-releases/"]')
            original_paths = [_WIRE_PATH.fullmatch(urlsplit(link["href"]).path) for link in original]
            if not attribution or not any(match and match[1] == series for match in original_paths):
                raise ValueError("syndicated article lacks ISM attribution or a matching PR Newswire link")
            release = _parse_next_release(paragraphs, kind, url, ISM_SYNDICATED_RELEASE)
            if not today <= release.start.date() <= today + ISM_REPORT_WINDOW:
                raise ValueError("next release outside the upcoming window")
            return release, None
        except (requests.RequestException, ValueError) as exc:
            return None, f"{kind}: {ism_source_error(exc)}"

    with ThreadPoolExecutor(max_workers=len(last_releases)) as executor:
        outcomes = list(executor.map(fetch_one, sorted(last_releases.items())))
    return (
        [event for event, _ in outcomes if event is not None],
        [error for _, error in outcomes if error is not None],
    )


def derived_ism_schedule(config: AppConfig, start_year: int, end_year: int) -> list[CalendarEvent]:
    """Fallback based on ISM's published first/third-business-day rule."""
    federal = USFederalHolidayCalendar()
    holidays = set(
        timestamp.date()
        for timestamp in federal.holidays(
            start=f"{start_year}-01-01", end=f"{end_year}-12-31"
        )
    )
    events: list[CalendarEvent] = []
    for year in range(start_year, end_year + 1):
        for month in range(1, 13):
            business_days = [
                date(year, month, day)
                for day in range(1, month_calendar.monthrange(year, month)[1] + 1)
                if date(year, month, day).weekday() < 5 and date(year, month, day) not in holidays
            ]
            if config.macro["ism_manufacturing"]:
                events.append(
                    _build_event(
                        "ism_manufacturing",
                        business_days[0],
                        method="Fallback: ISM first-business-day rule",
                    )
                )
            if config.macro["ism_services"]:
                events.append(
                    _build_event(
                        "ism_services",
                        business_days[2],
                        method="Fallback: ISM third-business-day rule",
                    )
                )
    return events
