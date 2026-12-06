"""Client release info read live from the public GitHub repo, so the bot never needs a manual update.

- Latest client version + download link: the newest published release (pre-releases included; every Torio
  release so far is a pre-release, so /releases/latest would 404).
- Supported Minecraft versions: the "Supported Versions: v26.30 – v26.65" line at the top of the README.

Results are cached for CACHE_TTL seconds. If GitHub cannot be reached, the last good value is kept; before the
first success the FALLBACK_* values are used.
"""
import os
import re
import time
import aiohttp

REPO = "Uncle-Awrt/Torio-Client"
RELEASES_URL = f"https://github.com/{REPO}/releases"
API_RELEASES = f"https://api.github.com/repos/{REPO}/releases?per_page=25"
DOCS_URL = "https://torioghost.net/docs"
RAW_README = f"https://raw.githubusercontent.com/{REPO}/main/README.md"
CACHE_TTL = 600  # unauthenticated API limit is 60 requests/hour; this uses at most 12

FALLBACK_VERSION = "v2.3.0-beta.1"
FALLBACK_SUPPORTED = "v26.30 – v26.65"

_SUPPORTED_RE = re.compile(r"Supported Versions:\s*\**\s*([^*\n]+?)\s*\**\s*$", re.IGNORECASE | re.MULTILINE)

_cache: dict[str, tuple[float, object]] = {}


def _headers() -> dict:
    h = {"User-Agent": "TorioClientBot", "Accept": "application/vnd.github+json"}
    token = os.getenv("GITHUB_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


async def _cached(key: str, fetch):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(headers=_headers(), timeout=timeout) as session:
            value = await fetch(session)
        if value is not None:
            _cache[key] = (now, value)
            return value
    except Exception as e:
        print(f"[github_info] {key} fetch failed: {e}")
    return hit[1] if hit else None


def _release_info(rel: dict) -> dict:
    exe = next((a["browser_download_url"] for a in rel.get("assets", [])
                if a.get("name", "").lower().endswith(".exe")), None)
    return {
        "tag": rel.get("tag_name") or FALLBACK_VERSION,
        "url": rel.get("html_url") or RELEASES_URL,
        "exe": exe,
        "published": rel.get("published_at"),
        "prerelease": bool(rel.get("prerelease")),
        "body": (rel.get("body") or "").replace("\r\n", "\n"),
    }


async def _fetch_releases(session: aiohttp.ClientSession):
    async with session.get(API_RELEASES) as r:
        if r.status != 200:
            return None
        releases = await r.json()
    out = [_release_info(rel) for rel in releases if not rel.get("draft")]
    return out or None


async def _fetch_supported(session: aiohttp.ClientSession):
    async with session.get(RAW_README) as r:
        if r.status != 200:
            return None
        text = await r.text()
    m = _SUPPORTED_RE.search(text)
    return m.group(1).strip() if m else None


async def get_releases() -> list[dict]:
    """Newest first. Empty if GitHub has never been reachable."""
    return await _cached("releases", _fetch_releases) or []


async def get_latest_release() -> dict:
    releases = await get_releases()
    if releases:
        return releases[0]
    return {"tag": FALLBACK_VERSION, "url": RELEASES_URL, "exe": None, "published": None,
            "prerelease": True, "body": ""}


async def get_supported_versions() -> str:
    return await _cached("supported", _fetch_supported) or FALLBACK_SUPPORTED
