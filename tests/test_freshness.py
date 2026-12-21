from datetime import datetime, timedelta, timezone

from jobhunter import freshness as fr

REF = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def test_parse_date_formats():
    assert fr.parse_date("2026-12-01").day == 1
    assert fr.parse_date("2026-12-01T10:00:00Z").hour == 10
    assert fr.parse_date(1765000000000).year == 2025
    assert fr.parse_date("Mon, 15 Dec 2026 10:00:00 GMT").day == 15
    assert fr.parse_date("15.12.2026").month == 12
    assert fr.parse_date("") is None


def test_dates_in_offer_text():
    posted, deadline = fr.dates_from_text(
        "Data publikacji: 10.12.2026. Aplikuj do 31.12.2026 przez formularz.", REF)
    assert posted.date().isoformat() == "2026-12-10"
    assert deadline.date().isoformat() == "2026-12-31"


def test_polish_month_names_and_relative_dates():
    posted, _ = fr.dates_from_text("Opublikowano 5 grudnia 2026", REF)
    assert posted.day == 5
    posted, _ = fr.dates_from_text("Dodano 3 dni temu", REF)
    assert posted == REF - timedelta(days=3)
    posted, _ = fr.dates_from_text("posted yesterday", REF)
    assert posted == REF - timedelta(days=1)


def test_best_posted_prefers_source_then_text_then_first_seen():
    seen = REF
    src = REF - timedelta(days=5)
    assert fr.best_posted(src, None, None, seen) == (src, "source")
    assert fr.best_posted(None, src, None, seen) == (src, "text")
    assert fr.best_posted(None, None, src, seen) == (src, "last-modified")
    assert fr.best_posted(None, None, None, seen) == (seen, "first-seen")


def test_labels_and_expired_text():
    assert fr.label(1) == "fresh" and fr.label(10) == "recent" and fr.label(20) == "aging"
    assert fr.label(45) == "old" and fr.label(None) == "unknown"
    assert fr.looks_expired("Ta oferta jest już nieaktualna")
    assert not fr.looks_expired("Aktualna oferta pracy")
