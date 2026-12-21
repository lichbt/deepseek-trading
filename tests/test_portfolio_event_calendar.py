"""A dry FRED calendar must be refreshed before portfolio reconstruction, not
silently turn every news sleeve into zero signals and abort as generic "failed
to reconstruct"."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fred_events
import portfolio


def test_news_sleeve_refreshes_dry_calendar(monkeypatch):
    calls = []
    monkeypatch.setattr(fred_events, "calendar_fresh", lambda: False)
    monkeypatch.setattr(fred_events, "refresh_release_dates", lambda: calls.append(1) or 1)

    portfolio.ensure_event_calendar([{"archetype": "news", "code": ""}])
    assert calls == [1]


def test_fresh_calendar_or_non_news_does_not_refresh(monkeypatch):
    calls = []
    monkeypatch.setattr(fred_events, "calendar_fresh", lambda: True)
    monkeypatch.setattr(fred_events, "refresh_release_dates", lambda: calls.append(1) or 1)

    portfolio.ensure_event_calendar([{"archetype": "news", "code": ""}])
    portfolio.ensure_event_calendar([{"archetype": "standard", "code": "pass"}])
    assert calls == []
