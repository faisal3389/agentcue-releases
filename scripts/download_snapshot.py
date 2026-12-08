"""Send one nightly read of AgentCue's public release asset counters to PostHog."""

from datetime import datetime, timezone
from itertools import count
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4, uuid5
from zoneinfo import ZoneInfo


REPOSITORY = "faisal3389/agentcue-releases"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases"
SITE_ANALYTICS_URL = "https://agentcueai.app/analytics.js"
POSTHOG_BATCH_URL = "https://us.i.posthog.com/batch/"
PAGE_SIZE = 100
ASSET_KINDS = {"AgentCue.dmg": "dmg", "AgentCue.zip": "zip"}
TORONTO = ZoneInfo("America/Toronto")
CAPTURE_KEY = re.compile(r"""^\s*const token = (["'])(phc_[A-Za-z0-9]+)\1;\s*$""", re.MULTILINE)


def release_pages(github_token):
    for page in count(1):
        request = Request(
            f"{RELEASES_URL}?per_page={PAGE_SIZE}&page={page}",
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "agentcue-release-download-snapshot",
            },
        )
        request.add_unredirected_header("Authorization", f"Bearer {github_token}")
        with urlopen(request, timeout=15) as response:
            releases = json.load(response)
        if not isinstance(releases, list):
            raise RuntimeError("GitHub did not return a list of releases")
        yield from releases
        if len(releases) < PAGE_SIZE:
            return


def asset_counters(releases):
    assets = {}
    for release in releases:
        if release["draft"] or not release["published_at"]:
            continue
        published_at = datetime.fromisoformat(release["published_at"])
        for asset in release["assets"]:
            kind = ASSET_KINDS.get(asset["name"])
            if not kind or asset["state"] != "uploaded" or asset["id"] in assets:
                continue
            downloads = asset["download_count"]
            if type(downloads) is not int or downloads < 0:
                raise ValueError("GitHub returned an invalid release asset counter")
            available_at = max(published_at, datetime.fromisoformat(asset["created_at"]))
            assets[asset["id"]] = {
                "asset_id": str(asset["id"]),
                "asset_kind": kind,
                "release_tag": release["tag_name"],
                "available_at": available_at.isoformat(),
                "download_count": downloads,
            }
    return list(assets.values())


def site_capture_key():
    with urlopen(SITE_ANALYTICS_URL, timeout=15) as response:
        source = response.read().decode("utf-8")
    matches = CAPTURE_KEY.findall(source)
    if len(matches) != 1:
        raise RuntimeError("Expected one public PostHog capture key in the live site analytics script")
    return matches[0][1]


def capture_snapshot(assets, observed_at, capture_key):
    snapshot_id = uuid4()
    timestamp = observed_at.isoformat()
    sample_day = observed_at.astimezone(TORONTO).date().isoformat()
    batch = [
        {
            "event": "github_release_asset_snapshot",
            "uuid": str(uuid5(snapshot_id, asset["asset_id"])),
            "timestamp": timestamp,
            "properties": {
                **asset,
                "distinct_id": "agentcue-release-download-snapshot",
                "snapshot_id": str(snapshot_id),
                "snapshot_asset_count": len(assets),
                "sample_day": sample_day,
                "surface": "release_snapshot",
                "$process_person_profile": False,
                "$geoip_disable": True,
            },
        }
        for asset in assets
    ]
    request = Request(
        POSTHOG_BATCH_URL,
        data=json.dumps({"api_key": capture_key, "batch": batch}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"PostHog did not accept the snapshot (HTTP {response.status})")
    print(f"Sent {len(assets)} release asset counters for the {sample_day} Toronto snapshot.")


def main():
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise RuntimeError(f"This collector runs only in {REPOSITORY}")
    assets = asset_counters(release_pages(os.environ["GITHUB_TOKEN"]))
    observed_at = datetime.now(timezone.utc)
    if not assets:
        raise RuntimeError("Found no published AgentCue DMG or ZIP assets")
    capture_snapshot(assets, observed_at, site_capture_key())


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"Snapshot request failed (HTTP {error.code})") from None
    except URLError:
        raise SystemExit("Could not reach a snapshot service") from None
