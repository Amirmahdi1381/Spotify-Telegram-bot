"""One authorized Spotify track per Apify run."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from math import isfinite
from urllib.parse import urlsplit

import aiohttp

from .audio import AudioError, TRACK_ID, Track


ACTOR = "acts/maximedupre~spotify-downloader"
API = "https://api.apify.com/v2/"
HANDLE = re.compile(r"[A-Za-z0-9_-]{1,80}")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
PENDING = {"READY", "RUNNING", "TIMING-OUT", "ABORTING"}


def split_csv(value: str) -> set[str]:
    return {entry.strip() for entry in value.split(",") if entry.strip()}


class Apify:
    def __init__(
        self, http: aiohttp.ClientSession, token: str, allowed_tracks: str,
        media_hosts: str, max_usd: str, daily_runs: str,
    ):
        self.http = http
        self.token = token
        self.allowed_tracks = split_csv(allowed_tracks)
        self.media_hosts = split_csv(media_hosts.lower())
        self.max_usd = float(max_usd)
        self.daily_runs = int(daily_runs)
        if (not all(TRACK_ID.fullmatch(key) for key in self.allowed_tracks)
                or not self.media_hosts or not all(HOST.fullmatch(host) for host in self.media_hosts)
                or not 0 < self.max_usd <= 1 or not 1 <= self.daily_runs <= 100):
            raise ValueError("Invalid Apify configuration")

    async def request(self, method: str, path: str, **kwargs):
        try:
            async with self.http.request(
                method, API + path, headers={"Authorization": f"Bearer {self.token}"},
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=15), **kwargs,
            ) as response:
                if response.status in (401, 403):
                    raise AudioError("Apify access denied. Check the API token and Actor access.")
                if response.status in (402, 429):
                    raise AudioError("Apify spending, quota, or rate limit reached.")
                if response.status not in (200, 201):
                    raise AudioError("Apify API request failed. Check the Actor input and Apify console.")
                return await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise AudioError("Apify did not respond. Check the Apify console before retrying.") from None

    async def check_pricing(self) -> None:
        try:
            actor = (await self.request("GET", ACTOR))["data"]
            dates = [
                (datetime.fromisoformat(price["startedAt"]), price)
                for price in actor["pricingInfos"]
            ]
            active = sorted(
                (entry for entry in dates if entry[0] <= datetime.now(timezone.utc)),
                key=lambda entry: entry[0],
            )[-1][1]
            model = active["pricingModel"]
            if model == "PAY_PER_EVENT":
                minimum = active.get("minimalMaxTotalChargeUsd") or 0
                if minimum <= self.max_usd and active.get("isPPEPlatformUsagePaidByUser") is not True:
                    return
            elif model == "PRICE_PER_DATASET_ITEM":
                prices = [v["tieredPricePerUnitUsd"] for v in active.get("tieredPricing", {}).values()]
                if "pricePerUnitUsd" in active:
                    prices.append(active["pricePerUnitUsd"])
                if prices and all(isfinite(price) and 0 <= price <= self.max_usd for price in prices):
                    return
            elif model == "FREE":
                return
        except (TypeError, KeyError, ValueError, IndexError, AttributeError):
            pass
        raise AudioError("Apify pricing could not be verified within the configured limit.")

    @staticmethod
    def media_url(url: str, allowed_hosts: set[str]) -> bool:
        try:
            parts = urlsplit(url)
            return (parts.scheme == "https" and bool(parts.hostname)
                    and parts.port in (None, 443) and parts.username is None
                    and not any(ch.isspace() or ch == "\\" for ch in url))
        except ValueError:
            return False

    def track(self, item: dict, key: str) -> Track:
        try:
            if item["trackId"] != key:
                raise AudioError("Apify returned a different recording.")
            url = (item.get("media") or {}).get("downloadUrl")
            if not url:
                raise AudioError("Apify did not return a downloadable recording.")
            title = item["trackName"]
            names = item["artistNames"]
            if not isinstance(names, list) or not names:
                raise ValueError
            artist = ", ".join(names)
            album = item.get("albumName") or ""
            artwork = item.get("coverImageUrl") or ""
            if (not all(isinstance(v, str) and "\x00" not in v
                        for v in (url, title, artist, album, artwork))
                    or not title.strip() or not artist.strip()):
                raise ValueError
        except (TypeError, KeyError, ValueError, AttributeError):
            raise AudioError("Apify output did not match the Actor schema.") from None
        if not self.media_url(url, self.media_hosts) or (
            artwork and not self.media_url(artwork, self.media_hosts | {"i.scdn.co"})
        ):
            raise AudioError("Apify returned a media URL outside the configured hosts.")
        return Track(url, title, artist, album, artwork)

    async def find(
        self, key: str, reserve: Callable[[str, int], Awaitable[bool]],
    ) -> Track:
        if not TRACK_ID.fullmatch(key):
            raise AudioError("Invalid Spotify track ID.")
        if self.allowed_tracks and key not in self.allowed_tracks:
            raise AudioError("This track is not approved for Apify downloads.")
        try:
            async with asyncio.timeout(105):
                await self.check_pricing()
                if not await reserve(key, self.daily_runs):
                    raise AudioError("Apify run limit or track retry cooldown reached.")
                run = (await self.request(
                    "POST", f"{ACTOR}/runs",
                    json={
                        "includeAudioPreview": False, "includeSavedMp3File": False,
                        "maxTracks": 1, "trackUrls": [f"https://open.spotify.com/track/{key}"],
                        "maxTracksPerSearch": 5, "explicitContent": "all",
                    },
                    params={"timeout": 90, "maxItems": 1, "maxTotalChargeUsd": self.max_usd},
                ))["data"]
                run_id = run["id"]
                if not isinstance(run_id, str) or not HANDLE.fullmatch(run_id):
                    raise ValueError
                while run["status"] in PENDING:
                    await asyncio.sleep(3)
                    run = (await self.request("GET", f"actor-runs/{run_id}"))["data"]
                if run["status"] != "SUCCEEDED":
                    raise AudioError("Apify run did not complete successfully. Check the Apify console.")
                dataset = run["defaultDatasetId"]
                if not isinstance(dataset, str) or not HANDLE.fullmatch(dataset):
                    raise ValueError
                items = await self.request("GET", f"datasets/{dataset}/items", params={"limit": 2})
                if not isinstance(items, list) or len(items) != 1:
                    raise AudioError("Apify did not return exactly one recording.")
                return self.track(items[0], key)
        except TimeoutError:
            raise AudioError("Apify run timed out. Check the Apify console before retrying.") from None
        except (TypeError, KeyError, ValueError):
            raise AudioError("Apify returned an unexpected response. Check the Apify console.") from None
