from datetime import datetime, timezone

import pytest
import requests

from src.config import load_config
from src.providers import ism, macro

MFG = "/news-releases/manufacturing-pmi-at-55-5-october-2026-ism-manufacturing-pmi-report-302925617.html"
SVC = "/news-releases/services-pmi-at-54-5-october-2026-ism-services-pmi-report-302928112.html"
NOW = datetime(2026, 11, 28, 17, tzinfo=timezone.utc)


def release(series, *, day="Tuesday, December 1, 2026", time="10:00 a.m.", issuer="Institute for Supply Management"):
    return f"""<meta name="author" content="{issuer}">
      <section class="release-body"><div class="release-content"><p>
      The next ISM<sup>®</sup> {series} PMI<sup>®</sup> Report featuring November 2026 data
      will be released at <strong>{time}</strong> ET on {day}.
      </p></div></section>"""


def ism_only():
    config = load_config("config.yaml")
    for kind in config.macro:
        config.macro[kind] = kind in ism.ISM_KINDS
    return config


def test_newsroom_uses_latest_official_series_link_on_expected_host():
    page = f"""
    <a href="https://example.com{MFG}">Other host</a>
    <a href="{SVC}?tracking=1">Services report</a>
    <a href="{MFG}">Manufacturing report</a>
    <a href="{MFG.replace('302925617', '302894520')}">Older manufacturing report</a>
    """
    assert ism.latest_ism_wire_urls(page, set(ism.ISM_KINDS)) == {
        "ism_services": ism.WIRE_ORIGIN + SVC,
        "ism_manufacturing": ism.WIRE_ORIGIN + MFG,
    }


def test_wire_uses_exact_announcement_and_keeps_release_month_uid():
    event = ism.parse_ism_wire_release(
        release("Services", day="Thursday, December 3, 2026", time="11:15 a.m.").encode(),
        kind="ism_services", url=ism.WIRE_ORIGIN + SVC,
    )
    assert event.start.astimezone(timezone.utc) == datetime(2026, 12, 3, 16, 15, tzinfo=timezone.utc)
    assert event.uid == "macro-US-ISM_SERVICES-2026-12@finance-calendar"
    assert event.source_url == ism.WIRE_ORIGIN + SVC
    assert event.description["Schedule Method"] == ism.ISM_PRESS_RELEASE


@pytest.mark.parametrize("html", [
    release("Services", issuer="Not the issuer"),
    release("Manufacturing"),
    release("Services").replace("will be released", "may be released"),
])
def test_wire_does_not_confirm_wrong_issuer_wrong_series_or_estimates(html):
    with pytest.raises(ValueError):
        ism.parse_ism_wire_release(html, kind="ism_services", url=ism.WIRE_ORIGIN + SVC)


def test_wire_fetch_keeps_one_success_if_other_series_fails_or_is_stale(monkeypatch):
    listing = f'<a href="{MFG}">MFG</a><a href="{SVC}">SVC</a>'
    calls = []

    def get_text(_session, url, *, timeout):
        assert timeout <= 8
        calls.append(url)
        if url == ism.ISM_WIRE_URL:
            return listing
        if url == ism.WIRE_ORIGIN + MFG:
            return release("Manufacturing")
        if url == ism.WIRE_ORIGIN + SVC:
            return release("Services", day="Wednesday, November 4, 2026")
        raise AssertionError(url)

    monkeypatch.setattr(ism, "_get_release_html", get_text)
    with requests.Session() as session:
        events, errors = ism.fetch_ism_press_releases(
            session, ism_only(), kinds=set(ism.ISM_KINDS), today=NOW.date(),
        )
    assert [e.kind for e in events] == ["ism_manufacturing"]
    assert len(errors) == 1 and "outside the upcoming window" in errors[0]
    assert len(calls) == 3


def test_press_reports_are_checked_even_when_the_table_has_upcoming_dates(monkeypatch):
    table = """<table><tr><th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th></tr>
    <tr><td>December 2026</td><td>1</td><td></td></tr></table>"""
    service = ism.parse_ism_wire_release(
        release("Services", day="Thursday, December 3, 2026"), kind="ism_services", url=ism.WIRE_ORIGIN + SVC,
    )
    monkeypatch.setattr(macro, "get_text", lambda *_a, **_kw: table)

    def wire(_session, _config, *, kinds, today):
        assert kinds == {"ism_manufacturing", "ism_services"}
        assert today == NOW.date()
        return [service], []

    monkeypatch.setattr(macro, "fetch_ism_press_releases", wire)
    with requests.Session() as session:
        result = macro.fetch_macro_events(ism_only(), [], session=session, now=NOW)
    dec = {e.kind: e.description["Schedule Method"] for e in result.events if e.start.month == 12 and e.start.year == 2026}
    assert dec == {"ism_manufacturing": ism.ISM_OFFICIAL, "ism_services": ism.ISM_PRESS_RELEASE}


@pytest.mark.parametrize("has_verified_date", [True, False])
def test_disagreeing_official_sources_keep_verified_cache_or_annual_table(monkeypatch, has_verified_date):
    table = """<table><tr><th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th></tr>
    <tr><td>December 2026</td><td>1</td><td>3</td></tr></table>"""
    wire_event = ism.parse_ism_wire_release(
        release("Manufacturing", day="Wednesday, December 2, 2026"),
        kind="ism_manufacturing", url=ism.WIRE_ORIGIN + MFG,
    )
    monkeypatch.setattr(macro, "get_text", lambda *_a, **_kw: table)
    monkeypatch.setattr(macro, "fetch_ism_press_releases", lambda *_a, **_kw: ([wire_event], []))
    with requests.Session() as session:
        result = macro.fetch_macro_events(
            ism_only(), [wire_event] if has_verified_date else [], session=session, now=NOW,
        )

    event = next(event for event in result.events if event.uid == wire_event.uid)
    assert event.start.day == (2 if has_verified_date else 1)
    assert any("conflicting official sources" in msg and wire_event.uid in msg for msg in result.warnings)


def test_official_cache_survives_captcha_and_wire_403(monkeypatch):
    wire_event = ism.parse_ism_wire_release(
        release("Manufacturing", day="Wednesday, December 2, 2026"),
        kind="ism_manufacturing", url=ism.WIRE_ORIGIN + MFG,
    )
    config = ism_only()
    table_event, = ism.parse_ism_schedule("""
        <h3>2027 ISM PMI Reports Release Dates</h3>
        <table><tr><th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th></tr>
        <tr><td>January</td><td>Tuesday, Jan. 5*</td><td></td></tr></table>
    """, config)

    def get(url, **_kwargs):
        response = requests.Response()
        response.url = url
        if url == ism.ISM_URL:
            response.status_code = 200
            response._content = b"<form name='captcha_form'></form>"
        else:
            assert url == ism.ISM_WIRE_URL
            response.status_code = 403
            response.reason = "Forbidden"
            response.url += "?token=not-for-logs"
        return response

    with requests.Session() as session:
        monkeypatch.setattr(session, "get", get)
        result = macro.fetch_macro_events(config, [wire_event, table_event], session=session, now=NOW)
    by_uid = {event.uid: event for event in result.events}
    assert by_uid[wire_event.uid] == wire_event
    assert by_uid[table_event.uid] == table_event
    assert any("CAPTCHA" in msg for msg in result.warnings)
    assert any("PR Newswire fallback incomplete" in msg and "403" in msg for msg in result.warnings)
    assert any("ism_services uses estimated date 2026-12-03" in msg for msg in result.warnings)
    assert all("not-for-logs" not in msg for msg in result.warnings)
    assert by_uid["macro-US-ISM_SERVICES-2026-12@finance-calendar"].description["Schedule Method"].startswith("Fallback:")


@pytest.mark.parametrize("source_valid, has_confirmed_date", [(True, False), (False, False), (True, True)])
def test_syndicated_release_requires_provenance_and_preserves_confirmed_cache(monkeypatch, source_valid, has_confirmed_date):
    archive = ism.ISM_SYNDICATION_ORIGIN + "/2026/12/01/"
    page_two = archive + "page/2/"
    article = archive + "manufacturing-pmi-at-55-4-november-2026-ism-manufacturing-pmi-report/"
    original = ism.WIRE_ORIGIN + (MFG if source_valid else SVC)
    pages = {
        ism.ISM_URL: (200, "<form name='captcha_form'></form>"),
        ism.ISM_WIRE_URL: (403, "Forbidden"),
        archive: (200, f'<a class="next page-numbers" href="{page_two}">Next</a>'),
        page_two: (200, f'<a href="{article}">Manufacturing PMI</a>'),
        article: (200, f"""<main class="entry-content"><p><a href="{original}">View original</a></p>
          <p>The next ISM Manufacturing PMI Report will be released at 10:00 a.m. ET on Tuesday, January 5, 2027.</p>
          <p>SOURCE Institute for Supply Management</p></main>"""),
    }

    def get(url, **_kwargs):
        response = requests.Response()
        response.url = url
        response.status_code, body = pages[url]
        response._content = body.encode()
        return response

    config = ism_only()
    config.macro["ism_services"] = False
    previous = ism.parse_ism_wire_release(release("Manufacturing"), kind="ism_manufacturing", url=ism.WIRE_ORIGIN + MFG)
    cached = [previous]
    if has_confirmed_date:
        cached.extend(ism.parse_ism_schedule("""
            <table><tr><th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th></tr>
            <tr><td>January 2027</td><td>6</td><td></td></tr></table>
        """, config))
    now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
    with requests.Session() as session:
        monkeypatch.setattr(session, "get", get)
        result = macro.fetch_macro_events(config, cached, session=session, now=now)

    january = next(e for e in result.events if e.uid == "macro-US-ISM_MANUFACTURING-2027-01@finance-calendar")
    if has_confirmed_date:
        assert january == cached[1]
        assert any("syndicated report disagrees with confirmed cache" in msg for msg in result.warnings)
    elif source_valid:
        assert january.start.isoformat() == "2027-01-05T10:00:00-05:00"
        assert january.source_url == article
        assert january.description["Schedule Method"] == ism.ISM_SYNDICATED_RELEASE
    else:
        assert january.description["Schedule Method"].startswith("Fallback:")
        assert any("matching PR Newswire link" in msg for msg in result.warnings)
