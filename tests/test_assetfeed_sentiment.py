"""
Tests for the optional AssetFeed sentiment source.

All API replies are mocked: no network access and no real key are needed.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils.assetfeed_sentiment import (
    AssetFeedSentimentFetcher,
    create_sentiment_fetcher,
)
from utils.sentiment_client import SentimentDataFetcher

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
GET = "utils.assetfeed_sentiment.requests.get"


def reply(values, last_day_age=2, status=200):
    """Mocked get_chart_data reply: one point per day, ending `last_day_age` days ago."""
    last = NOW.date() - timedelta(days=last_day_age)
    series = [
        {"date": (last - timedelta(days=len(values) - 1 - i)).isoformat(), "value": value}
        for i, value in enumerate(values)
    ]
    response = Mock(status_code=status)
    response.json.return_value = {
        "success": True,
        "data": {"kind": "index", "days": 7, "series": series},
        "meta": None,
    }
    return response


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")


def test_requests_seven_days_of_the_bitcoin_index():
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 63])) as get:
        AssetFeedSentimentFetcher(clock=Clock()).fetch()

    args, kwargs = get.call_args
    assert args[0] == "https://api.assetfeed.com/api/v2/get_chart_data"
    assert kwargs["params"] == {
        "class": "crypto",
        "identifier": "bitcoin",
        "kind": "index",
        "days": 7,
    }
    assert kwargs["headers"] == {"Authorization": "Bearer test-key"}
    assert kwargs["timeout"] == 10


def test_maps_latest_value_to_the_strategy_structure():
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 63])):
        data = AssetFeedSentimentFetcher(clock=Clock()).fetch()

    assert data["positive_ratio"] == pytest.approx(0.63)
    assert data["negative_ratio"] == pytest.approx(0.37)
    assert data["net_sentiment"] == pytest.approx(0.26)
    assert data["data_time"] == "2026-03-18 00:00:00"
    assert data["data_delay_minutes"] == 60 * 60
    assert data["classification"] == "AssetFeed index 63"


def test_null_latest_day_is_skipped_not_read_as_zero():
    with patch(GET, return_value=reply([40, 42, 45, None, 50, 55, None])):
        data = AssetFeedSentimentFetcher(clock=Clock()).fetch()

    assert data["positive_ratio"] == pytest.approx(0.55)
    assert data["data_time"] == "2026-03-17 00:00:00"


def test_zero_is_a_real_value():
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 0])):
        data = AssetFeedSentimentFetcher(clock=Clock()).fetch()

    assert data["net_sentiment"] == -1.0


def test_all_null_means_unavailable():
    with patch(GET, return_value=reply([None] * 7)):
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None


def test_value_older_than_three_days_means_unavailable():
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 63], last_day_age=4)):
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None


def test_yesterday_is_accepted_too():
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 63], last_day_age=1)):
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is not None


def test_missing_key_means_no_request(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY")
    with patch(GET) as get:
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None

    get.assert_not_called()


def test_reply_is_reused_for_twelve_hours():
    clock = Clock()
    fetcher = AssetFeedSentimentFetcher(clock=clock)
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 63])) as get:
        fetcher.fetch()
        clock.now = NOW + timedelta(hours=11, minutes=59)
        later = fetcher.fetch()
        assert get.call_count == 1
        assert later["data_delay_minutes"] == 71 * 60 + 59

        clock.now = NOW + timedelta(hours=12)
        fetcher.fetch()
        assert get.call_count == 2


def test_failed_request_is_retried_only_after_an_hour():
    clock = Clock()
    fetcher = AssetFeedSentimentFetcher(clock=clock)
    with patch(GET, return_value=reply([], status=429)) as get:
        assert fetcher.fetch() is None
        clock.now = NOW + timedelta(minutes=45)
        assert fetcher.fetch() is None
        assert get.call_count == 1

        clock.now = NOW + timedelta(hours=1)
        fetcher.fetch()
        assert get.call_count == 2


def test_network_error_means_unavailable():
    with patch(GET, side_effect=OSError("offline")):
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None


def test_unexpected_body_means_unavailable():
    response = Mock(status_code=200)
    response.json.return_value = {"success": False, "error": {"code": "x"}}
    with patch(GET, return_value=response):
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None


def test_unknown_token_means_no_request():
    with patch(GET) as get:
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch("DOGE") is None

    get.assert_not_called()


def test_default_provider_is_unchanged():
    assert type(create_sentiment_fetcher()) is SentimentDataFetcher
    assert type(create_sentiment_fetcher("alternative_me")) is SentimentDataFetcher


def test_assetfeed_provider_is_opt_in():
    assert type(create_sentiment_fetcher("AssetFeed")) is AssetFeedSentimentFetcher


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError, match="SENTIMENT_PROVIDER"):
        create_sentiment_fetcher("asetfeed")


def test_strategy_prompt_and_log_line_accept_the_data():
    from utils.deepseek_client import DeepSeekAnalyzer

    fetcher = AssetFeedSentimentFetcher(clock=Clock())
    with patch(GET, return_value=reply([40, 42, 45, 48, 50, 55, 63])):
        data = fetcher.fetch()

    prompt = DeepSeekAnalyzer._format_sentiment_data(None, data)
    assert "Bullish 63.0% | Bearish 37.0% | Net +0.260" in prompt
    assert "(AssetFeed index 63)" in fetcher.format_for_display(data)


def test_strategy_uses_the_configured_provider():
    from strategy.deepseek_strategy import DeepSeekAIStrategy, DeepSeekAIStrategyConfig

    config = DeepSeekAIStrategyConfig(
        instrument_id="BTCUSDT-PERP.BINANCE",
        bar_type="BTCUSDT-PERP.BINANCE-15-MINUTE-LAST-EXTERNAL",
        deepseek_api_key="test-key",
        sentiment_provider="assetfeed",
        enable_telegram=False,
    )

    strategy = DeepSeekAIStrategy(config)

    assert type(strategy.sentiment_fetcher) is AssetFeedSentimentFetcher


@pytest.mark.parametrize(
    "status,words",
    [
        (401, "refused the API key"),
        (403, "refused the API key"),
        (429, "request limit reached"),
    ],
)
def test_refusals_are_explained(status, words, capsys):
    with patch(GET, return_value=reply([], status=status)):
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None

    assert words in capsys.readouterr().out


def test_days_can_be_raised_and_a_refusal_says_so(monkeypatch, capsys):
    monkeypatch.setenv("ASSETFEED_DAYS", "30")
    with patch(GET, return_value=reply([], status=403)) as get:
        assert AssetFeedSentimentFetcher(clock=Clock()).fetch() is None

    assert get.call_args.kwargs["params"]["days"] == 30
    out = capsys.readouterr().out
    assert "30 days" in out and "ASSETFEED_DAYS" in out
