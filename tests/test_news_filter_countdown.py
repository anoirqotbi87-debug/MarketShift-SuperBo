"""Tests unitaires pour le compte à rebours d'embargo NewsFilter (PR #84)."""

import logging
from datetime import datetime, timedelta, timezone

import core.news_filter as nf_mod
from core.news_filter import NewsFilter


def _freeze_now(monkeypatch, fixed_now: datetime):
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now.astimezone(tz)

    monkeypatch.setattr(nf_mod, "datetime", _FixedDatetime)


def test_embargo_logs_remaining_minutes_before_and_after_release(monkeypatch, caplog):
    news_time = datetime(2026, 11, 25, 13, 30, 0, tzinfo=timezone.utc)
    nf = NewsFilter(pause_before_min=30, pause_after_min=30)
    nf.news_events = [
        {
            "title": "Core PCE Price Index m/m",
            "country": "USD",
            "impact": "High",
            "date": news_time.isoformat(),
            "parsed_date": news_time,
        }
    ]

    # 10 min avant l'annonce -> encore 10 + 30 = 40 min d'embargo
    _freeze_now(monkeypatch, news_time - timedelta(minutes=10))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert nf.is_news_embargo("EURUSD") is True
    assert "reprise dans 40 min" in caplog.text

    # 9 min après l'annonce -> encore 21 min d'embargo
    _freeze_now(monkeypatch, news_time + timedelta(minutes=9))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert nf.is_news_embargo("EURUSD") is True
    assert "sortie il y a 9 mins" in caplog.text
    assert "reprise dans 21 min" in caplog.text

    # 31 min après l'annonce -> embargo levé
    _freeze_now(monkeypatch, news_time + timedelta(minutes=31))
    assert nf.is_news_embargo("EURUSD") is False


def test_detailed_events_exposes_remaining_minutes(monkeypatch):
    news_time = datetime(2026, 11, 25, 13, 30, 0, tzinfo=timezone.utc)
    nf = NewsFilter(pause_before_min=30, pause_after_min=30)
    nf.news_events = [
        {
            "title": "Core PCE Price Index m/m",
            "country": "USD",
            "impact": "High",
            "date": news_time.isoformat(),
            "parsed_date": news_time,
        }
    ]

    _freeze_now(monkeypatch, news_time + timedelta(minutes=9))
    events = nf.get_detailed_events(["EURUSD", "EURJPY"])
    assert len(events) == 1
    assert events[0]["isInEmbargo"] is True
    assert events[0]["remainingMinutes"] == 21.0

    _freeze_now(monkeypatch, news_time + timedelta(minutes=35))
    events_after = nf.get_detailed_events(["EURUSD"])
    assert events_after[0]["isInEmbargo"] is False
    assert events_after[0]["remainingMinutes"] == 0.0
