"""Optional, privacy-conscious TMDB cover enrichment."""

from __future__ import annotations

import re

import aiohttp

from .model import InfuseItem


_V3_API_KEY = re.compile(r"[0-9a-fA-F]{32}")


def normalize_tmdb_token(token: str | None) -> str:
    """Trim a pasted token, including a copied "Bearer " prefix."""
    return re.sub(r"^bearer\s+", "", (token or "").strip(), flags=re.IGNORECASE)


def _credentials(token: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return (headers, params) for a Read Access Token or a v3 API key."""
    headers = {"Accept": "application/json"}
    if _V3_API_KEY.fullmatch(token):
        return headers, {"api_key": token}
    return {**headers, "Authorization": f"Bearer {token}"}, {}


async def tmdb_refuses_token(session: aiohttp.ClientSession, token: str) -> bool:
    """Return True only if TMDB clearly rejects the token.

    Artwork is optional, so an unreachable TMDB must not block the setup.
    """
    headers, params = _credentials(token)
    try:
        async with session.get(
            "https://api.themoviedb.org/3/authentication",
            params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=5),
        ) as response:
            return response.status == 401
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return False


async def fetch_tmdb_artwork(
    session: aiohttp.ClientSession, token: str, item: InfuseItem, language: str,
) -> str | None:
    """Return a cover URL, or None if TMDB does not know the item."""
    if not item.tmdb_id or not item.tmdb_id.isdecimal():
        return None
    media_type = "movie" if item.kind == "movie" else "tv"
    url = f"https://api.themoviedb.org/3/{media_type}/{int(item.tmdb_id)}"
    headers, params = _credentials(token)
    async with session.get(
        url,
        params={"language": language, **params},
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=5),
    ) as response:
        response.raise_for_status()
        data = await response.json()
    path = data.get("poster_path") if isinstance(data, dict) else None
    if not isinstance(path, str) or not path.startswith("/") or ".." in path:
        return None
    return "https://image.tmdb.org/t/p/w500" + path
