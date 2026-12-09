"""Import a saved official ISM annual table or PR Newswire report into the macro cache."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.config import load_config
from src.providers.ism import ISM_CONFIRMED_METHODS, ISM_REPORT_WINDOW, parse_ism_schedule, parse_ism_wire_snapshot
from src.utils.cache import CacheStore
from src.utils.timezone import EASTERN


def refresh(root: Path, html: bytes, *, press_report: bool, now: datetime) -> int:
    config = load_config(root / "config.yaml")
    today = now.astimezone(EASTERN).date()
    lookahead = timedelta(days=config.lookahead_days)
    last = today + (min(lookahead, ISM_REPORT_WINDOW) if press_report else lookahead)
    releases = [parse_ism_wire_snapshot(html)] if press_report else parse_ism_schedule(html, config)
    upcoming = [event for event in releases if config.macro[event.kind] and today <= event.start.date() <= last]
    if not upcoming:
        raise ValueError("saved HTML has no enabled upcoming ISM release within the import window")

    store = CacheStore(root / "data")
    previous = store.load("macro")
    by_uid = {event.uid: event for event in previous.events}
    updates = 0
    for event in upcoming:
        old = by_uid.get(event.uid)
        if (old and old.description.get("Schedule Method") in ISM_CONFIRMED_METHODS
                and old.start == event.start and old.end == event.end):
            continue
        by_uid[event.uid] = event
        updates += 1
    if updates:
        store.save_if_changed("macro", list(by_uid.values()), previous, now=now)
    return updates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--annual-html", type=Path, help="saved HTML of the official ISM annual table")
    source.add_argument("--press-html", type=Path, help="saved HTML of an ISM report on PR Newswire")
    args = parser.parse_args()
    path = args.annual_html or args.press_html
    try:
        updates = refresh(
            args.root.resolve(), path.read_bytes(), press_report=args.press_html is not None, now=datetime.now(timezone.utc),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(f"Verified ISM dates added or changed: {updates}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
