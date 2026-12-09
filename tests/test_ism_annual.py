from datetime import datetime, timedelta, timezone

from src.config import load_config
from src.providers.ism import ISM_KINDS, ISM_OFFICIAL, parse_ism_schedule
from src.utils.timezone import EASTERN


ANNUAL_ROWS = (
    ("January", "Tuesday, Jan. 5*", "Thursday, Jan. 7"),
    ("February", "Monday, Feb. 1", "Wednesday, Feb. 3"),
    ("March", "Monday, Mar. 1", "Wednesday, Mar. 3"),
    ("April", "Thursday, Apr. 1", "Monday, Apr. 5"),
    ("May", "Monday, May 3", "Wednesday, May 5"),
    ("SC Planning Forecast", "Monday, May 17", "Monday, May 17"),
    ("June", "Tuesday, Jun. 1", "Thursday, Jun. 3"),
    ("July", "Thursday, Jul. 1", "Tuesday, Jul. 6"),
    ("August", "Monday, Aug. 2", "Wednesday, Aug. 4"),
    ("September", "Wednesday, Sep. 1", "Friday, Sep. 3"),
    ("October", "Friday, Oct. 1", "Tuesday, Oct. 5"),
    ("November", "Monday, Nov. 1", "Wednesday, Nov. 3"),
    ("December", "Wednesday, Dec. 1", "Friday, Dec. 3"),
    ("SC Planning Forecast", "Thursday, Dec. 16", "Thursday, Dec. 16"),
)


def table(rows):
    body = "".join(f"<tr><th>{month}</th><td>{mfg}</td><td>{svc}</td></tr>" for month, mfg, svc in rows)
    return (
        "<table><thead><tr><th>Month</th><th>Manufacturing PMI<sup>®</sup></th>"
        f"<th>Services PMI<sup>®</sup></th></tr></thead><tbody>{body}</tbody></table>"
    )


def test_ism_annual_table_matches_all_2027_release_dates_and_uids():
    html = "<h3>2027 ISM PMI<sup>®</sup> Reports Release Dates</h3>" + table(ANNUAL_ROWS)
    events = parse_ism_schedule(html, load_config("config.yaml"))

    official_days = ((5, 7), (1, 3), (1, 3), (1, 5), (3, 5), (1, 3), (1, 6), (2, 4), (1, 3), (1, 5), (1, 3), (1, 3))
    assert len(events) == 24
    by_uid = {event.uid: event for event in events}
    assert len(by_uid) == 24
    for month, days in enumerate(official_days, start=1):
        for kind, day in zip(ISM_KINDS, days):
            event = by_uid[f"macro-US-{kind.upper()}-2027-{month:02d}@finance-calendar"]
            assert event.start.tzinfo == EASTERN
            assert event.start == datetime(2027, month, day, 10, tzinfo=EASTERN)
            utc_hour = 14 if 4 <= month <= 11 else 15
            assert event.start.astimezone(timezone.utc) == datetime(2027, month, day, utc_hour, tzinfo=timezone.utc)
            assert event.end - event.start == timedelta(minutes=30)
            assert event.description["Schedule Method"] == ISM_OFFICIAL


def test_ism_annual_table_rejects_invalid_dates_and_preserves_legacy_rows():
    html = "<h3>2027 ISM PMI Reports Release Dates</h3>" + table((
        ("January", "Monday, Jan. 5", "Thursday, Feb. 7"),
        ("February", "Monday, Feb. 31", "Wednesday, Feb. 3<sup>1</sup>"),
    )) + table((
        ("October", "Friday, Oct. 1", "Tuesday, Oct. 5"),
        ("December 2026", "1*", "3"),
    ))

    events = parse_ism_schedule(html, load_config("config.yaml"))

    assert [(event.kind, event.start.date().isoformat()) for event in events] == [
        ("ism_services", "2027-02-03"),
        ("ism_manufacturing", "2026-12-01"),
        ("ism_services", "2026-12-03"),
    ]
