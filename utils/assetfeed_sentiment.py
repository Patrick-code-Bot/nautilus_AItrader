"""
Optional AssetFeed sentiment source.

Enabled with SENTIMENT_PROVIDER=assetfeed and ASSETFEED_API_KEY. The default
source (alternative.me Fear & Greed Index) is unchanged.

AssetFeed publishes a daily sentiment index per coin, from 0 (very bearish)
to 100 (very bullish). It is mapped to the same positive/negative/net
structure as the Fear & Greed Index, so the strategy and the LLM prompt do
not change. The data is delayed: the latest day can be the day before
yesterday.

API reference:
https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=nautilus_AItrader
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

import requests

from .sentiment_client import SentimentDataFetcher


PROBLEMS = {
    401: "refused the API key (HTTP 401), check ASSETFEED_API_KEY",
    403: "refused the API key (HTTP 403), check ASSETFEED_API_KEY",
    429: "request limit reached (HTTP 429), trying again in an hour",
}


class AssetFeedSentimentFetcher(SentimentDataFetcher):
    """Fetches the AssetFeed daily sentiment index for the traded coin."""

    API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
    IDENTIFIERS = {"BTC": "bitcoin", "ETH": "ethereum"}
    DAYS = 7
    # An older value is reported as unavailable instead of being traded on.
    MAX_AGE_DAYS = 3
    # The index is daily, so it is not requested on every analysis cycle.
    CACHE_TTL = timedelta(hours=12)
    RETRY_AFTER = timedelta(hours=1)

    def __init__(
        self,
        lookback_hours: int = 4,
        timeframe: str = "15m",
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        super().__init__(lookback_hours=lookback_hours, timeframe=timeframe)
        self._clock = clock
        try:
            self.days = max(self.DAYS, int(os.getenv("ASSETFEED_DAYS") or self.DAYS))
        except ValueError:
            self.days = self.DAYS
        # identifier -> (expires_at, latest point or None after a failure)
        self._cache: Dict[str, Tuple[datetime, Optional[Tuple[datetime, float]]]] = {}

    def fetch(self, token: str = "BTC") -> Optional[Dict[str, Any]]:
        """
        Return the latest available index value, or None if there is none.

        The dictionary has the same keys as the one returned by
        SentimentDataFetcher.fetch().
        """
        identifier = self.IDENTIFIERS.get(token.upper())
        if identifier is None:
            print(f"AssetFeed sentiment: unsupported token {token}")
            return None

        api_key = os.getenv("ASSETFEED_API_KEY", "").strip()
        if not api_key:
            print("AssetFeed sentiment: ASSETFEED_API_KEY is not set")
            return None

        now = self._clock()
        cached = self._cache.get(identifier)
        if cached and now < cached[0]:
            point = cached[1]
        else:
            point = self._request_latest(identifier, api_key)
            ttl = self.CACHE_TTL if point else self.RETRY_AFTER
            self._cache[identifier] = (now + ttl, point)

        if point is None:
            return None

        data_time, value = point
        if (now.date() - data_time.date()).days > self.MAX_AGE_DAYS:
            print(f"AssetFeed sentiment: latest value is too old ({data_time:%Y-%m-%d})")
            return None

        positive = value / 100.0
        return {
            "positive_ratio": positive,
            "negative_ratio": 1.0 - positive,
            "net_sentiment": (value - 50.0) / 50.0,
            "data_time": data_time.strftime("%Y-%m-%d %H:%M:%S"),
            "data_delay_minutes": int((now - data_time).total_seconds() // 60),
            "classification": f"AssetFeed index {value:.0f}",
        }

    def _request_latest(
        self, identifier: str, api_key: str
    ) -> Optional[Tuple[datetime, float]]:
        """Request the last days and return the newest one that has a value."""
        try:
            response = requests.get(
                self.API_URL,
                params={
                    "class": "crypto",
                    "identifier": identifier,
                    "kind": "index",
                    "days": self.days,
                },
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10,
            )
            if response.status_code != 200:
                problem = PROBLEMS.get(
                    response.status_code, f"API returned status {response.status_code}"
                )
                if response.status_code == 403 and self.days > self.DAYS:
                    problem = (
                        f"{self.days} days not allowed with this key (HTTP 403), "
                        "lower ASSETFEED_DAYS or check ASSETFEED_API_KEY"
                    )
                print(f"AssetFeed sentiment: {problem}")
                return None

            # A null value is a day with too few posts to tell, not a zero.
            points = [
                (item["date"], float(item["value"]))
                for item in response.json()["data"]["series"]
                if item["value"] is not None
            ]
            if not points:
                print(f"AssetFeed sentiment: no value in the last {self.days} days")
                return None

            date, value = max(points)
            data_time = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return data_time, value

        except Exception as e:
            # Only the type is printed, so request details never reach the log.
            print(f"AssetFeed sentiment: request failed ({type(e).__name__})")
            return None


def create_sentiment_fetcher(
    provider: str = "alternative_me",
    lookback_hours: int = 4,
    timeframe: str = "15m",
) -> SentimentDataFetcher:
    """Return the sentiment fetcher selected by SENTIMENT_PROVIDER."""
    fetchers = {
        "alternative_me": SentimentDataFetcher,
        "assetfeed": AssetFeedSentimentFetcher,
    }
    fetcher = fetchers.get((provider or "alternative_me").strip().lower())
    if fetcher is None:
        raise ValueError(
            f"Unknown SENTIMENT_PROVIDER {provider!r}; expected one of: {', '.join(fetchers)}"
        )
    return fetcher(lookback_hours=lookback_hours, timeframe=timeframe)
