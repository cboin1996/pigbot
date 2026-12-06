"""Read-only client for songbirdapi: search songs and stream them with ffmpeg.

Nothing here writes to songbird. Use a dedicated non-admin account: songbird
caps live sessions per user, so sharing one signs other devices out.
"""

import asyncio
import dataclasses
import logging
import re
import shlex
import time
import unicodedata
import uuid
from typing import List, Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)

VALUE_PREFIX = "songbird:"
# access tokens live 15 minutes
TOKEN_MAX_AGE = 600
# ffmpeg reconnects with the token it started with, so start streams with a new one
STREAM_TOKEN_MAX_AGE = 60
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._-]+")
# songbird stores only mp3 and m4a. without this, ffmpeg picks a demuxer from the
# file's content, and a crafted playlist file could send the token elsewhere
FORMAT_WHITELIST = "mp3,mov"


class SongbirdApiError(Exception):
    """messages carry no credentials, tokens or headers"""


@dataclasses.dataclass(frozen=True)
class Song:
    id: str
    title: str
    card: Optional["Card"] = dataclasses.field(default=None, compare=False)


def parse_song_value(value: str) -> str:
    """returns the song id from a 'songbird:<uuid>' play value"""
    raw = value[len(VALUE_PREFIX) :]
    try:
        song_id = str(uuid.UUID(raw))
    except ValueError:
        raise SongbirdApiError("invalid songbird song id")
    if song_id != raw.lower():
        raise SongbirdApiError("invalid songbird song id")
    return song_id


def _to_song(item: dict) -> Song:
    props = item.get("properties") or {}
    parts = [str(props.get(k) or "").strip() for k in ("trackName", "artistName")]
    title = " - ".join(p for p in parts if p) or item.get("url") or item["uuid"]
    try:
        card = _to_card(item)
    except ValueError:
        card = None
    return Song(id=str(item["uuid"]), title=str(title), card=card)


def _shared_songs(items) -> List[Song]:
    """only shared songs: anyone in discord can play what is listed"""
    try:
        return [_to_song(i) for i in items if not i.get("owner_id")]
    except (AttributeError, KeyError, TypeError):
        raise SongbirdApiError("unexpected song data") from None


# public artwork discord can load itself, other art is fetched and attached
ART_PATTERN = re.compile(r"https://[a-z0-9-]+\.mzstatic\.com/\S+")
MAX_ART_BYTES = 1_000_000
MAX_ART_URL = 500
CATALOGUE_MAX_AGE = 60


@dataclasses.dataclass(frozen=True)
class Card:
    id: str
    name: str
    artist: str
    album: str
    date: str
    track: str
    art: Optional[str]
    art_cached: bool
    # untruncated title, artist and album
    text: str = dataclasses.field(default="", compare=False)


def _to_card(item: dict) -> Card:
    props = item.get("properties") or {}

    def full(key):
        return " ".join(str(props.get(key) or "").split())

    def text(key):
        return full(key)[:80]

    art = str(props.get("artworkUrl100") or "")
    number, count = text("trackNumber"), text("trackCount")
    return Card(
        id=str(uuid.UUID(str(item["uuid"]))),
        name=text("trackName") or "Unknown title",
        artist=text("artistName") or "Unknown artist",
        album=text("collectionName") or "Unknown album",
        date=text("releaseDate")[:10],
        track=f"{number} of {count}" if number and count else "",
        art=(
            art.replace("100x100bb", "200x200bb")
            if len(art) <= MAX_ART_URL and ART_PATTERN.fullmatch(art)
            else None
        ),
        art_cached=bool(item.get("artwork_cached")),
        text=" ".join(full(k) for k in ("trackName", "artistName", "collectionName")),
    )


def _shared_cards(items) -> List[Card]:
    try:
        return [_to_card(i) for i in items if not i.get("owner_id")]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise SongbirdApiError("unexpected song data") from None


def _fold(text: str) -> str:
    """for sorting: no case or accents"""
    letters = unicodedata.normalize("NFKD", text.strip())
    return "".join(c for c in letters if not unicodedata.combining(c)).casefold()


def title_order(card: Card):
    """songbirdweb's order: by title, anything not starting A-Z last"""
    name = _fold(card.name)
    return (not "a" <= name[:1] <= "z", name)


def artist_order(card: Card):
    artist = _fold(card.artist)
    return (not "a" <= artist[:1] <= "z", artist, title_order(card))


def _plain(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum() or c.isspace())


def filter_cards(cards: List[Card], query: str) -> List[Card]:
    """every word, any order, over title, artist and album"""
    words = set(_plain(query).split())

    def matches(card):
        text = _plain(card.text or f"{card.name} {card.artist} {card.album}")
        return all(w in text for w in words)

    return [c for c in cards if matches(c)]


class SongbirdApiClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: int = 10):
        self.base_url = base_url.rstrip("/").removesuffix("/v1")
        self._username = username
        self._password = password
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._token: Optional[str] = None
        self._token_time = 0.0
        self._login_lock = asyncio.Lock()

    def _session(self) -> aiohttp.ClientSession:
        # cookies are handled by hand so Secure cookies work on any scheme
        return aiohttp.ClientSession(
            timeout=self._timeout, cookie_jar=aiohttp.DummyCookieJar()
        )

    async def _get_token(self, max_age: float) -> str:
        async with self._login_lock:
            if self._token and time.monotonic() - self._token_time < max_age:
                return self._token
            async with self._session() as session:
                async with session.post(
                    f"{self.base_url}/v1/auth/login",
                    json={"username": self._username, "password": self._password},
                    allow_redirects=False,
                ) as resp:
                    if resp.status != 200:
                        raise SongbirdApiError(f"login failed with {resp.status}")
                    cookie = resp.cookies.get("access_token")
            if cookie is None or not TOKEN_PATTERN.fullmatch(cookie.value):
                raise SongbirdApiError("login gave no usable access token")
            self._token = cookie.value
            self._token_time = time.monotonic()
            return self._token

    async def _get(
        self,
        path: str,
        expected: int = 200,
        max_age: float = TOKEN_MAX_AGE,
        params: Optional[dict] = None,
        headers: Optional[dict] = None,
    ):
        """authenticated GET, logging in again once on 401.

        Returns (token used, decoded json for a 200, otherwise None).
        """
        try:
            for attempt in range(2):
                token = await self._get_token(max_age)
                async with self._session() as session:
                    async with session.get(
                        f"{self.base_url}{path}",
                        params=params,
                        headers={
                            **(headers or {}),
                            "Cookie": f"access_token={token}",
                        },
                        allow_redirects=False,
                    ) as resp:
                        if resp.status == 401 and attempt == 0:
                            self._token = None
                            continue
                        if resp.status != expected:
                            raise SongbirdApiError(
                                f"GET {path} failed with {resp.status}"
                            )
                        body = await resp.json() if expected == 200 else None
                        return token, body
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            # the exception itself may carry request headers
            raise SongbirdApiError(f"GET {path} failed: {type(e).__name__}") from None

    async def search(self, query: str, limit: int) -> List[Song]:
        _, items = await self._get(
            "/v1/properties", params={"query": query, "limit": limit}
        )
        return _shared_songs(items)

    async def catalogue(self) -> List[Card]:
        """every shared song, kept for a minute"""
        cached = getattr(self, "_catalogue", None)
        if cached and time.monotonic() - cached[0] < CATALOGUE_MAX_AGE:
            return cached[1]
        _, items = await self._get("/v1/songs/")
        cards = _shared_cards(items)
        self._catalogue = (time.monotonic(), cards)
        return cards

    async def artwork(self, song_id: str) -> Optional[bytes]:
        """songbird's own thumbnail, None if it cannot be had"""
        try:
            async with self._session() as session:
                async with session.get(
                    f"{self.base_url}/v1/songs/{song_id}/artwork/thumb",
                    allow_redirects=False,
                ) as resp:
                    if resp.status != 200:
                        logger.info(f"no artwork for {song_id}: status {resp.status}")
                        return None
                    # not every reply declares its length, so count what arrives
                    data = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        data += chunk
                        if len(data) > MAX_ART_BYTES:
                            logger.info(f"artwork for {song_id} is too big")
                            return None
                    return bytes(data) or None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.info(f"no artwork for {song_id}: {type(e).__name__}")
            return None

    async def get_song(self, song_id: str) -> Song:
        _, item = await self._get(f"/v1/songs/{song_id}")
        songs = _shared_songs([item])
        if not songs:
            raise SongbirdApiError("song is private")
        return songs[0]

    async def stream_input(self, song_id: str) -> Tuple[Song, str, str]:
        """returns (song, url, ffmpeg before_options)"""
        song = await self.get_song(song_id)
        path = f"/v1/download/{song_id}"
        token, _ = await self._get(
            path,
            expected=206,
            max_age=STREAM_TOKEN_MAX_AGE,
            headers={"Range": "bytes=0-0"},
        )
        before_options = shlex.join(
            [
                "-format_whitelist",
                FORMAT_WHITELIST,
                "-headers",
                f"Cookie: access_token={token}\r\n",
                "-reconnect",
                "1",
                "-reconnect_streamed",
                "1",
                "-reconnect_delay_max",
                "5",
            ]
        )
        return song, f"{self.base_url}{path}", before_options


def from_settings(settings) -> Optional[SongbirdApiClient]:
    """a client when url, username and password are all set, otherwise None"""
    url = settings.pigbot_songbirdapi_url
    username = settings.pigbot_songbirdapi_username
    password = settings.pigbot_songbirdapi_password.get_secret_value()
    if not (url and username and password):
        if url or username or password:
            logger.warning("songbird search off: url, username and password all needed")
        else:
            logger.info("songbird search off: not configured")
        return None
    if url.startswith("http://"):
        logger.warning("songbirdapi url is plain http: credentials are not encrypted")
    logger.info("songbird search on")
    return SongbirdApiClient(url, username, password)
