from datetime import datetime, timezone
from pathlib import Path
from shutil import copy2

import pytest

from src.config import load_config
from src.providers import ism
from src.providers.common import macro_event
from src.refresh_ism_cache import refresh
from src.utils.cache import CacheStore


NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
ANNUAL = b"""
<h3>2027 ISM PMI Reports Release Dates</h3>
<table><tr><th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th></tr>
<tr><td>January</td><td>Tuesday, Jan. 5*</td><td>Thursday, Jan. 7</td></tr></table>
"""
ARTICLE_URL = ism.WIRE_ORIGIN + "/news-releases/sample-ism-manufacturing-pmi-report-302952974.html"
PRESS = f"""
<link rel="canonical" href="{ARTICLE_URL}">
<meta name="author" content="Institute for Supply Management">
<section class="release-body"><div class="release-content"><p>
The next ISM Manufacturing PMI Report will be released at 11:15 a.m. ET on Wednesday, January 6, 2027.
</p></div></section>
""".encode()


@pytest.fixture
def cache(tmp_path):
    copy2(Path(__file__).parents[1] / "config.yaml", tmp_path)
    config = load_config(tmp_path / "config.yaml")
    rules = ism.derived_ism_schedule(config, 2027, 2027)
    other = macro_event(
        kind="cpi", summary="CPI", start=NOW, period="2026-11", source="BLS",
        source_url="https://www.bls.gov/", scope="macro:bls", release="CPI",
    )
    store = CacheStore(tmp_path / "data")
    store.save_if_changed("macro", [*rules, other], store.load("macro"), now=NOW)
    return store


def test_saved_annual_table_updates_only_matching_rows_and_is_idempotent(tmp_path, cache):
    before = {e.uid: e.to_dict() for e in cache.load("macro").events}
    assert refresh(tmp_path, ANNUAL, press_report=False, now=NOW) == 2
    after = {e.uid: e.to_dict() for e in cache.load("macro").events}
    assert before.keys() == after.keys()
    changed = {uid for uid in before if before[uid] != after[uid]}
    assert changed == {
        "macro-US-ISM_MANUFACTURING-2027-01@finance-calendar",
        "macro-US-ISM_SERVICES-2027-01@finance-calendar",
    }
    assert all(after[uid]["description"]["Schedule Method"] == ism.ISM_OFFICIAL for uid in changed)
    current = cache.path_for("macro").read_bytes()
    assert refresh(tmp_path, ANNUAL, press_report=False, now=NOW) == 0
    assert cache.path_for("macro").read_bytes() == current


def test_saved_issuer_report_corrects_an_official_annual_date(tmp_path, cache):
    refresh(tmp_path, ANNUAL, press_report=False, now=NOW)
    assert refresh(tmp_path, PRESS, press_report=True, now=NOW) == 1
    event = next(e for e in cache.load("macro").events if e.uid == "macro-US-ISM_MANUFACTURING-2027-01@finance-calendar")
    assert event.start.isoformat() == "2027-01-06T11:15:00-05:00"
    assert event.source_url == ARTICLE_URL
    assert event.description["Schedule Method"] == ism.ISM_PRESS_RELEASE


@pytest.mark.parametrize("html, press_report", [
    (b'<form name="captcha_form"></form>', False),
    (ANNUAL.replace(b"2027", b"2026"), False),
    (PRESS.replace(b"www.prnewswire.com", b"example.com"), True),
    (PRESS.replace(b"Institute for Supply Management", b"Other issuer"), True),
    (PRESS.replace(b"January 6", b"March 6"), True),
])
def test_invalid_or_out_of_window_snapshot_leaves_cache_untouched(tmp_path, cache, html, press_report):
    original = cache.path_for("macro").read_bytes()
    with pytest.raises(ValueError):
        refresh(tmp_path, html, press_report=press_report, now=NOW)
    assert cache.path_for("macro").read_bytes() == original
