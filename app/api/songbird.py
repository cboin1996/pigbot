import asyncio
import collections
import dataclasses
import enum
import glob
import io
import json
import logging
import os
import re
import sys
import threading
import time
from typing import Dict, Optional
from urllib.parse import urlsplit

import aiohttp
import pydantic
import requests
from bs4 import BeautifulSoup
from discord import (
    AllowedMentions,
    AudioSource,
    AutocompleteContext,
    Bot,
    FFmpegPCMAudio,
    File,
    OptionChoice,
    PCMVolumeTransformer,
    option,
    slash_command,
)
from discord.ext import commands
from api import cards, library, songbirdapi
from models import config
from songbirdcore import youtube
from util import trie
import abc

logger = logging.getLogger(__name__)

SONG_MATCH_SPLIT_KEY = "--> "
# discord drops autocomplete replies after 3s and shows at most 25 choices
SONGBIRD_SEARCH_TIMEOUT = 2
SONGBIRD_SEARCH_BACKOFF = 30
SONGBIRD_MAX_CHOICES = 15
MAX_CHOICES = 25
# discord allows 2000 characters in a message
MAX_QUEUE_RENDER = 1500
NO_MENTIONS = AllowedMentions.none()
NOT_CONNECTED = "🔌 I am not connected to a voice channel.."
STREAM_START_TIMEOUT = 15
# a frame is 20 ms. streams start with 2 s in hand and read up to 60 s ahead
# (about 11 MB), so a slow or dropped connection is not heard
STREAM_START_FRAMES = 100
STREAM_AHEAD_FRAMES = 3000
LINK_INFO_TIMEOUT = 3
# how long a link that gave no information is left alone
LINK_RETRY = 60
MAX_URL = 1000
NOT_PLAYABLE = (
    "🔗 No song found. Use a YouTube, Vimeo or SoundCloud link, or pick from search."
)
LIBRARY_ICON = "🎵"
DOWNLOADED_ICON = "💾"


def local_name(title: Optional[str]) -> str:
    """a downloaded song's title without page title boilerplate"""
    title = title or ""
    suffix = "| Listen online for free on SoundCloud"
    if title.endswith(suffix):
        return title.removesuffix(suffix).strip().removeprefix("Stream ")
    return title.removesuffix(" - YouTube").strip()


def local_label(title: Optional[str], url: str) -> str:
    """autocomplete label of a downloaded song"""
    return f"{DOWNLOADED_ICON} {local_name(title) or url}"[:100]


class SongMetaProviders(enum.StrEnum):
    YOUTUBE = "youtube"
    VIMEO = "vimeo"
    SOUNDCLOUD = "soundcloud"


# links are matched on their host, never on a word somewhere in the text
SITE_HOSTS = {
    "youtube.com": SongMetaProviders.YOUTUBE,
    "www.youtube.com": SongMetaProviders.YOUTUBE,
    "m.youtube.com": SongMetaProviders.YOUTUBE,
    "music.youtube.com": SongMetaProviders.YOUTUBE,
    "youtu.be": SongMetaProviders.YOUTUBE,
    "vimeo.com": SongMetaProviders.VIMEO,
    "www.vimeo.com": SongMetaProviders.VIMEO,
    "player.vimeo.com": SongMetaProviders.VIMEO,
    "soundcloud.com": SongMetaProviders.SOUNDCLOUD,
    "www.soundcloud.com": SongMetaProviders.SOUNDCLOUD,
    "m.soundcloud.com": SongMetaProviders.SOUNDCLOUD,
    "on.soundcloud.com": SongMetaProviders.SOUNDCLOUD,
}

OEMBED_URLS = {
    SongMetaProviders.YOUTUBE: ("YouTube", "https://www.youtube.com/oembed"),
    SongMetaProviders.VIMEO: ("Vimeo", "https://vimeo.com/api/oembed.json"),
    SongMetaProviders.SOUNDCLOUD: ("SoundCloud", "https://soundcloud.com/oembed"),
}


def _provider(url: str) -> Optional[SongMetaProviders]:
    """the site a link points at, None for anything else"""
    # parsers disagree about backslashes and user@host, so neither is allowed
    if len(url) > MAX_URL or "\\" in url or any(c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
        if parts.scheme not in ("http", "https") or "@" in parts.netloc:
            return None
        return SITE_HOSTS.get(parts.hostname or "")
    except ValueError:
        return None


def _site_for(url: str) -> Optional[tuple]:
    """(name, oembed url) for a link pigbot can show as a card"""
    provider = _provider(url) if url.startswith("https://") else None
    return OEMBED_URLS[provider] if provider else None


def _fetcher_for(url: str) -> Optional["SongMetaFetcher"]:
    provider = _provider(url)
    if provider == SongMetaProviders.YOUTUBE:
        return YoutubeMetaFetcher(url.split("&list")[0])
    if provider == SongMetaProviders.VIMEO:
        return VimeoMetaFetcher(url)
    if provider == SongMetaProviders.SOUNDCLOUD:
        return SoundcloudMetaFetcher(url)
    return None


def _video_id(url: str) -> Optional[str]:
    """the id pigbot saves a link under, None if it cannot be played"""
    fetcher = _fetcher_for(url)
    if fetcher is None:
        return None
    try:
        return fetcher.get_video_id()
    except ValueError:
        return None


class BufferedSource(AudioSource):
    """reads a source ahead on its own thread.

    py-cord reads one 20 ms frame at a time on its send thread, so with a
    network stream every stall longer than ffmpeg's small pipe is heard.
    """

    def __init__(self, source, ahead: int = STREAM_AHEAD_FRAMES):
        self.source = source
        self.ahead = ahead
        self.frames: collections.deque = collections.deque()
        self.ended = False
        self.closed = False
        self.changed = threading.Condition()
        threading.Thread(target=self._fill, daemon=True).start()

    def _fill(self):
        try:
            while True:
                with self.changed:
                    self.changed.wait_for(
                        lambda: self.closed or len(self.frames) < self.ahead
                    )
                    if self.closed:
                        return
                data = self.source.read()
                with self.changed:
                    if self.closed:
                        return
                    if not data:
                        break
                    self.frames.append(data)
                    self.changed.notify_all()
        except Exception as e:
            logger.error(f"stream read failed: {type(e).__name__}")
        with self.changed:
            self.ended = True
            self.changed.notify_all()

    def wait_for(self, frames: int, timeout: float) -> bool:
        """waits until frames are in hand or the stream ended, True if any audio"""
        with self.changed:
            self.changed.wait_for(
                lambda: self.ended or len(self.frames) >= frames, timeout
            )
            return bool(self.frames)

    def read(self) -> bytes:
        with self.changed:
            self.changed.wait_for(lambda: self.frames or self.ended or self.closed)
            if not self.frames:
                return b""
            frame = self.frames.popleft()
            self.changed.notify_all()
            return frame

    def cleanup(self):
        with self.changed:
            self.closed = True
            self.frames.clear()
            self.changed.notify_all()
        # also ends a read still blocked on ffmpeg
        self.source.cleanup()


async def prime(source) -> Optional[BufferedSource]:
    """starts reading a network stream ahead, None if it gives no audio in time.

    py-cord starts its clock before the first read, so a slow one makes it
    send a burst of frames to catch up, heard as popping.
    """
    buffered = BufferedSource(source)
    loop = asyncio.get_running_loop()
    ready = await loop.run_in_executor(
        None, buffered.wait_for, STREAM_START_FRAMES, STREAM_START_TIMEOUT
    )
    if not ready:
        buffered.cleanup()
        return None
    return buffered


class SongMeta(pydantic.BaseModel):
    url: str
    file_path: str
    # set title via best-effort.
    title: Optional[str]


class MetaDbManager:

    def __init__(self, path: str):
        self.path = path
        self.trie = trie.Trie()

        # initialize metadata db
        if not os.path.exists(path):
            with open(path, "w") as f:
                json.dump({}, f)
                self.db = {}

        # ingest metadb into trie for rapid memory lookup of song names
        # and associated metadb keys
        self.load()

    def write(self) -> bool:
        try:
            with open(self.path, "w") as f:
                json.dump(self.db, f)
                logger.info(f"wrote meta db '{self.path}'")
                return True
        except Exception as e:
            logger.exception(f"error while writing metadata to {self.path}", e)
            return False

    def load(self) -> bool:
        try:
            with open(self.path, "r") as f:
                self.db = json.load(f)
                logger.info(f"loaded meta db '{self.path}'")

            for id, item in self.db.items():
                parsed_item = SongMeta.model_validate(item)
                if parsed_item.title:
                    self.trie.insert(parsed_item.title, terminator=id)
                else:
                    logger.info(
                        f"skipping insertion of song w/ url {parsed_item.url} as no title exists for it within meta db."
                    )
            logger.info(f"trie constructed successfully")
            return True

        except Exception as e:
            logger.exception(f"error while initializing metadatadb: ", e)
            return False

    def get_song_meta(self, id: str) -> Optional[SongMeta]:
        """retrieve song metadata given an id, and song provider
        Args:
            song_provider (MetaDbSongProviders): the song provider
            id (str): the id of the song

        Returns (dict): song metadata
        """
        item = self.db.get(id, None)
        if not item:
            logger.error(f"no item in meta db for id: {id}")
            return None
        try:
            return SongMeta.model_validate(item)
        except pydantic.ValidationError as e:
            logger.exception(f"could not parse metadata item: {item}", e)
            return None

    def add_song_meta(self, id: str, song_meta: SongMeta) -> bool:
        # update meta db
        self.db[id] = song_meta.model_dump()
        # update trie if title exists for song
        if song_meta.title:
            self.trie.insert(song_meta.title, terminator=id)
        return self.write()


async def _get_url_from_title(ctx: AutocompleteContext):
    """nothing until typing starts, then downloads followed by songbird songs"""
    if not ctx.value:
        return []
    remote = await ctx.cog.search_songbird(ctx.value)  # pyright: ignore
    local = await _get_local_url_from_title(ctx)
    # many downloads must not crowd songbird out of the list
    return local[: MAX_CHOICES - len(remote)] + remote


async def _get_local_url_from_title(ctx: AutocompleteContext):
    db_lock = ctx.cog.meta_db_lock  # pyright: ignore
    db = ctx.cog.meta_db  # pyright: ignore
    trie = ctx.cog.meta_db.trie  # pyright: ignore
    output_to_user = []
    try:
        async with db_lock:
            trie_matches = trie.starts_with(ctx.value)  # pyright: ignore

        # must recieve trie matches and their terminators,
        # which correspond to watch ids
        if not trie_matches:
            logger.info(f"no matches from trie for query: {ctx.value}")
            return []

        logger.info(f"recieved matches from trie: {trie_matches}")
        # load matching data from meta_db
        # for each match from the trie
        # retrieve the termination value -- which is the watch id

        for match in trie_matches:
            async with db_lock:
                # search in trie takes iterations O(k)
                # where k is length of match
                match_terminators = trie.search(match)

            # perform constant lookup for each terminator,
            # and add result to output
            for terminator in match_terminators:
                async with db_lock:
                    song_meta = db.get_song_meta(terminator)
                label = local_label(song_meta.title, song_meta.url)
                output_to_user.append(OptionChoice(name=label, value=song_meta.url))
                logger.info(f"output to user = {output_to_user}")

        return output_to_user
    except Exception as e:
        logger.exception(f"error while attempting autocomplete: ", e)
        return []


@dataclasses.dataclass(frozen=True)
class LinkInfo:
    """what the site says about a link"""

    title: str
    author: str
    thumbnail: Optional[str]


class SongMetaFetcher(abc.ABC):
    def __init__(self, url: str):
        self.url = url

    @abc.abstractmethod
    def get_video_id(self) -> str:
        pass

    def get_video_title(self) -> Optional[str]:
        try:
            r = requests.get(self.url)
            soup = BeautifulSoup(r.text, "html.parser")
            return self.parse_title_from_soup(soup)

        except Exception as e:
            logger.exception(
                f"could not get title for video '{self.url}'. Continuing without", e
            )
            return None

    @abc.abstractmethod
    def parse_title_from_soup(self, soup: BeautifulSoup):
        pass


class YoutubeMetaFetcher(SongMetaFetcher):
    def __init__(self, url: str):
        super().__init__(url)

    def get_video_id(self) -> str:
        pattern = r"(?:v=|\/)([0-9A-Za-z_-]{11}).*"
        regex = re.compile(pattern)
        results = regex.search(self.url)
        if not results:
            raise ValueError(f"No match for regex pattern {pattern} within {self.url}.")
        return results.group(1)

    def parse_title_from_soup(self, soup: BeautifulSoup):
        return soup.find("title").string


class VimeoMetaFetcher(SongMetaFetcher):
    def __init__(self, url: str):
        super().__init__(url)

    def get_video_id(self) -> str:
        pattern = r"(?:http:|https:|)\/\/(?:player.|www.)?vimeo\.com\/(?:video\/|embed\/|watch\?\S*v=|v\/)?(\d*)"
        regex = re.compile(pattern)
        results = regex.search(self.url)
        if not results or not results.group(1):
            raise ValueError(f"No match for regex pattern {pattern} within {self.url}.")
        return results.group(1)

    def parse_title_from_soup(self, soup: BeautifulSoup):
        return soup.find("title").string


class SoundcloudMetaFetcher(SongMetaFetcher):
    def __init__(self, url: str):
        super().__init__(url)

    def get_video_id(self) -> str:
        parts = self.url.rstrip("/").split("/")[-2:]
        if len(parts) < 2 or any(p in ("", ".", "..") for p in parts):
            raise ValueError(f"no song id within {self.url}")
        return "/".join(parts)

    def parse_title_from_soup(self, soup: BeautifulSoup):
        return soup.find("title").string


class Songbird(commands.Cog):
    def __init__(self, config: config.PigBotSettings, bot: Bot) -> None:
        logger.info(f"initializing songbird api")
        self.bot = bot
        self.queue_lock = asyncio.Lock()
        # held from choosing a song until it plays, so only one starts at a time
        self.play_lock = asyncio.Lock()
        # "Play" presses waiting for that lock, a queued song gives way to them
        self.jumping = 0
        self.tasks: set = set()
        self.queue = []
        self.downloads_folder = os.path.join(sys.path[0], "downloads")
        self.config = config
        self.song_format = "mp3"
        if not os.path.exists(self.downloads_folder):
            os.mkdir(self.downloads_folder)
        logger.info(
            f"songbird api initialized: downloads will be saved in '{self.downloads_folder}'"
        )
        self.meta_db = MetaDbManager(
            path=os.path.join(sys.path[0], "downloads", "metadb.json")
        )
        self.meta_db_lock = asyncio.Lock()
        self.songbirdapi = songbirdapi.from_settings(config)
        self.songbird_titles: Dict[str, str] = {}
        self.songbird_cards: Dict[str, songbirdapi.Card] = {}
        self.now_playing: Optional[str] = None
        self.link_info: Dict[str, LinkInfo] = {}
        self.link_failed: Dict[str, float] = {}
        self.songbird_search_down_until = 0.0

    async def search_songbird(self, query: str):
        """songbird choices for autocomplete, empty on any failure"""
        if self.songbirdapi is None or len(query or "") < 2:
            return []
        if time.monotonic() < self.songbird_search_down_until:
            return []
        try:
            search = asyncio.ensure_future(
                self.songbirdapi.search(query, SONGBIRD_MAX_CHOICES)
            )
            # a slow login carries on after the timeout, so its token gets cached
            search.add_done_callback(lambda t: t.cancelled() or t.exception())
            songs = await asyncio.wait_for(
                asyncio.shield(search), SONGBIRD_SEARCH_TIMEOUT
            )
            return [
                OptionChoice(
                    name=f"{LIBRARY_ICON} {song.title}"[:100],
                    value=f"{songbirdapi.VALUE_PREFIX}{song.id}",
                )
                for song in songs
            ]
        except Exception as e:
            self.songbird_search_down_until = time.monotonic() + SONGBIRD_SEARCH_BACKOFF
            detail = e if isinstance(e, songbirdapi.SongbirdApiError) else ""
            logger.error(f"songbird search failed: {type(e).__name__} {detail}")
            if isinstance(e, asyncio.TimeoutError):
                search.add_done_callback(self._log_late_search)
            return []

    @staticmethod
    def _log_late_search(search):
        """why a search that was given up on failed in the end"""
        error = None if search.cancelled() else search.exception()
        if isinstance(error, songbirdapi.SongbirdApiError):
            logger.error(f"songbird search later failed: {error}")

    async def _load_details(self, value: str):
        """fetch and remember the title of a songbird value, best effort"""
        if not value.startswith(songbirdapi.VALUE_PREFIX):
            await self._link_info(value)
            return
        if self.songbirdapi is None or value in self.songbird_cards:
            return
        try:
            song = await self.songbirdapi.get_song(songbirdapi.parse_song_value(value))
            self._remember_song(value, song)
        except songbirdapi.SongbirdApiError as e:
            logger.error(f"could not get songbird title: {e}")

    def _remember_song(self, value: str, song: songbirdapi.Song):
        self._remember_title(value, song.title)
        if song.card:
            self.songbird_cards[value] = song.card

    def _remember_title(self, value: str, title: str):
        title = " ".join(title.split())[:80]
        if title:
            self.songbird_titles[value] = cards.clean(title)

    def _error_message(self, value: str) -> str:
        return f"⚠️ An error occured while trying to obtain a song for '{self._display(value)}'."

    async def _fetch_oembed(self, endpoint: str, url: str) -> dict:
        timeout = aiohttp.ClientTimeout(total=LINK_INFO_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            params = {"url": url, "format": "json"}
            async with session.get(endpoint, params=params) as resp:
                resp.raise_for_status()
                return await resp.json(content_type=None)

    async def _link_info(self, url: str) -> Optional[LinkInfo]:
        """title, uploader and thumbnail of a link, best effort"""
        site = _site_for(url)
        if site is None or url in self.link_info:
            return self.link_info.get(url)
        if time.monotonic() - self.link_failed.get(url, -LINK_RETRY) < LINK_RETRY:
            return None
        try:
            data = await self._fetch_oembed(site[1], url.split("&list")[0])
            title = " ".join(str(data.get("title") or "").split())[:80]
            if not title:
                raise ValueError("no title")
            author = " ".join(str(data.get("author_name") or "").split())[:80]
            thumbnail = str(data.get("thumbnail_url") or "")
        except Exception as e:
            logger.info(f"no link info for '{url}': {type(e).__name__}")
            self.link_failed[url] = time.monotonic()
            return None
        if len(thumbnail) > MAX_URL or not thumbnail.startswith("https://"):
            thumbnail = None
        self.link_info[url] = LinkInfo(title, author, thumbnail)
        return self.link_info[url]

    def _local_meta(self, url: str) -> Optional[SongMeta]:
        """metadata of a link already downloaded"""
        video_id = _video_id(url)
        item = self.meta_db.db.get(video_id) if video_id else None
        try:
            return SongMeta.model_validate(item) if item else None
        except pydantic.ValidationError:
            return None

    def _display(self, value: str) -> str:
        """a queued value as safe card text"""
        if value in self.songbird_titles:
            return self.songbird_titles[value]
        if value in self.link_info:
            return cards.clean(self.link_info[value].title)
        meta = self._local_meta(value)
        name = local_name(meta.title) if meta else ""
        if name:
            return cards.clean(name[:80])
        # a playable link is shown as it is, escaping would break it
        return value if _provider(value) else cards.clean(value[:100])

    async def _track(self, value: str) -> cards.Track:
        """card details for a queued value, best effort"""
        card = self.songbird_cards.get(value)
        if card:
            extra = (LIBRARY_ICON + " songbird library", card.track, card.date[:4])
            track = cards.Track(
                title=cards.clean(card.name),
                line=" · ".join(
                    cards.clean(p)
                    for p in (card.artist, card.album)
                    if p != "Unknown album"
                ),
                footer=" · ".join(p for p in extra if p),
                art_url=card.art,
                art_name=f"{card.id}.jpg",
            )
            if not card.art and card.art_cached and self.songbirdapi:
                track.art = await self.songbirdapi.artwork(card.id)
            return track
        info = await self._link_info(value)
        track = cards.Track(title=self._display(value))
        site = _site_for(value)
        if site:
            track.link = value
        footer = [f"▶️ {site[0]}" if site else ""]
        if self._local_meta(value):
            footer.append(f"{DOWNLOADED_ICON} downloaded")
        track.footer = " · ".join(p for p in footer if p)
        if info:
            track.line = cards.clean(info.author)
            track.art_url = info.thumbnail
        return track

    async def _song_message(
        self, heading: str, value: str, colour, extra: str = ""
    ) -> dict:
        """keyword arguments that send a song card"""
        track = await self._track(value)
        message = {
            "embed": cards.song(heading, track, colour, extra),
            "allowed_mentions": NO_MENTIONS,
        }
        if track.art:
            message["file"] = File(io.BytesIO(track.art), filename=track.art_name)
        return message

    async def _now_playing(self, value: str) -> dict:
        self.now_playing = value
        waiting = f"{len(self.queue)} more in queue" if self.queue else ""
        return await self._song_message("▶  Now playing", value, cards.SKY, waiting)

    async def _reply(self, send, text: str, colour=cards.SKY):
        return await send(
            embed=cards.notice(text, colour), allowed_mentions=NO_MENTIONS
        )

    async def _get_source(self, value: str):
        """an audio source for a url or songbird value, None if unavailable"""
        if value.startswith(songbirdapi.VALUE_PREFIX):
            if self.songbirdapi is None:
                logger.error("songbird value received but songbirdapi is not set up")
                return None
            try:
                song_id = songbirdapi.parse_song_value(value)
                song, url, before_options = await self.songbirdapi.stream_input(song_id)
            except songbirdapi.SongbirdApiError as e:
                logger.error(f"could not stream from songbird: {e}")
                return None
            self._remember_song(value, song)
            stream = await prime(
                FFmpegPCMAudio(url, before_options=before_options, options="-vn")
            )
            if stream is None:
                logger.error(f"songbird stream gave no audio for song {song_id}")
                return None
            return PCMVolumeTransformer(stream)
        song_path = await self.get_song(value)
        if not song_path:
            return None
        return PCMVolumeTransformer(FFmpegPCMAudio(song_path))

    async def _notify(self, ctx, message: dict):
        """followup tokens expire after 15 minutes, fall back to the channel"""
        try:
            await ctx.followup.send(**message)
        except Exception as e:
            logger.info(f"followup failed ({type(e).__name__}), sending to channel")
            if "file" in message:
                message["file"].reset()
            await ctx.channel.send(**message)

    def render_queue(self, limit: Optional[int] = None) -> str:
        """render the queue as a formatted str"""
        message = ""
        for i, item in enumerate(self.queue):
            line = f"`{i + 1}.` {self._display(item)}\n"
            if i == limit or len(message) + len(line) > MAX_QUEUE_RENDER:
                return message + f"...and {len(self.queue) - i} more\n"
            message += line

        return message

    @slash_command(description="resets the song queue")
    async def reset(self, ctx):
        async with self.queue_lock:
            self.queue.clear()
        await self._reply(ctx.respond, "🧹 Queue cleared.", cards.GREEN)

    def _find_song(self, watch_id) -> Optional[str]:
        """finds song matching the watch_id on disk, returning the file path.
        If no song is found, return None
        """
        songs = glob.glob(os.path.join(self.downloads_folder, f"*.{self.song_format}"))
        for song in songs:
            if watch_id in song:
                logger.info(f"watch_id={watch_id} found on disk: {song}")
                return song.replace(f".{self.song_format}", "")

    async def get_song(self, url: str) -> Optional[str]:
        """downloads a song from youtube if not on disk,
        otherwise returns song from disk

        Args:
            url (str): the url to download
            song_path (str): the name of the file to save the download to, excluding extension

        Returns:
            the file-path to the song, otherwise None if error occured.
        """
        id = _video_id(url)
        if id is None:
            logger.error(
                f"unsupported url {url} not one of expected providers {list(SongMetaProviders)}"
            )
            return None
        meta_fetcher = _fetcher_for(url)
        url = meta_fetcher.url
        song_path = os.path.join(self.downloads_folder, id)
        # query metadata db
        async with self.meta_db_lock:
            song_meta = self.meta_db.get_song_meta(id)

        if song_meta:
            return song_meta.file_path

        # allow concurrent downloads
        # since songbird is blocking
        loop = self.bot.loop or asyncio.get_event_loop()
        result_path = await loop.run_in_executor(
            None,
            lambda: youtube.run_download(
                url=url, file_path_no_format=song_path, file_format=self.song_format
            ),
        )
        if not result_path:
            return None
        # add song meta to db
        async with self.meta_db_lock:
            success = self.meta_db.add_song_meta(
                id=id,
                song_meta=SongMeta(
                    url=url, title=meta_fetcher.get_video_title(), file_path=result_path
                ),
            )
            if not success:
                return None
        return result_path

    @staticmethod
    def _busy(voice) -> bool:
        return voice.is_playing() or voice.is_paused()

    @staticmethod
    def _log_failure(future):
        if not future.cancelled() and future.exception():
            error = type(future.exception()).__name__
            logger.error(f"could not play or announce the next song: {error}")

    def _spawn(self, coroutine):
        """runs a coroutine alongside, logging it if it fails"""
        task = asyncio.ensure_future(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self._log_failure)

    def _play_next(self, ctx):
        """py-cord calls this on its audio thread when a song ends"""
        loop = self.bot.loop or asyncio.get_event_loop()
        future = asyncio.run_coroutine_threadsafe(self._advance(ctx), loop)
        future.add_done_callback(self._log_failure)

    async def _advance(self, ctx):
        """plays the next queued song"""
        async with self.play_lock:
            await self._advance_locked(ctx)

    async def _advance_locked(self, ctx):
        def notify(text, colour):
            message = {"embed": cards.notice(text, colour)}
            self._spawn(self._notify(ctx, {**message, "allowed_mentions": NO_MENTIONS}))

        async def announce(value):
            await self._notify(ctx, await self._now_playing(value))

        while True:
            # stop/disconnect also lands here: leave the queue alone
            voice = ctx.voice_client
            if voice is None or not voice.is_connected() or self._busy(voice):
                return
            if self.jumping:
                return
            if len(self.queue) == 0:
                self.now_playing = None
                return notify(
                    "🐷 No songs left in queue. Add more with `/play` or `/library`.",
                    cards.AMBER,
                )
            async with self.queue_lock:
                value = self.queue.pop(0)
            source = await self._fetch(value)
            if source is not None:
                # stop or "Play" may have landed during the fetch
                if not voice.is_connected() or self._busy(voice) or self.jumping:
                    source.cleanup()
                    async with self.queue_lock:
                        self.queue.insert(0, value)
                    return
                self._start_source(ctx, value, source)
                return self._spawn(announce(value))
            msg = self._error_message(value)
            logger.error(msg)
            notify(msg, cards.RED)

    async def _fetch(self, value: str):
        """_get_source, giving None on any failure"""
        try:
            return await self._get_source(value)
        except Exception as e:
            if value.startswith(songbirdapi.VALUE_PREFIX):
                logger.error(f"could not get song: {type(e).__name__}")
            else:
                logger.exception("could not get song")
            return None

    def _start_source(self, ctx, value: str, source):
        ctx.voice_client.play(source, after=lambda e: self._play_next(ctx))
        self.now_playing = value

    async def _defer(self, ctx):
        # play may run twice for one command, when url and search are both given
        if not ctx.interaction.response.is_done():
            await ctx.defer()

    async def enqueue(self, response_func, url: str = ""):
        if url != "":
            # queue first: the current song may end while the title is fetched
            async with self.queue_lock:
                self.queue.append(url)
            await self._load_details(url)
            msg = f"added '{url}' to queue.. queue length is '{len(self.queue)}'"
            logger.info(msg)
            # it may have started playing while the details were fetched
            places = [i + 1 for i, item in enumerate(self.queue) if item == url]
            position = f" · #{places[-1]}" if places else ""
            return await response_func(
                **await self._song_message(
                    f"＋  Added to queue{position}",
                    url,
                    cards.GREEN,
                    f"**Up next**\n{self.render_queue(limit=5)}",
                )
            )

    async def _play(self, ctx, url: str = ""):
        """routes play command to various tasks."""
        if url and not url.startswith(songbirdapi.VALUE_PREFIX):
            if _video_id(url) is None:
                # never queue what cannot be played
                return await self._reply(ctx.respond, NOT_PLAYABLE, cards.AMBER)
        if ctx.voice_client is None and not ctx.author.voice:  # pyright: ignore
            await self._not_in_voice(ctx)
        await self._defer(ctx)
        voice = ctx.voice_client
        if voice is not None and self._busy(voice):
            return await self._add(ctx, url)
        async with self.play_lock:
            await self._start(ctx, url)

    async def _not_in_voice(self, ctx):
        await self._reply(
            ctx.respond,
            "🔇 You must be connected to a voice channel to use `/play`.",
            cards.AMBER,
        )
        raise commands.CommandError("Author not connected to a voice channel.")

    async def _add(self, ctx, url: str):
        """/play while a song is playing or paused"""
        if url == "":
            return await self._reply(
                ctx.respond, "🎶 A song is already playing or paused.", cards.AMBER
            )
        await self.enqueue(ctx.respond, url)

    async def _start(self, ctx, url: str):
        """joins voice if needed and plays url, or the next song. Needs play_lock"""
        if ctx.voice_client is None:
            if not ctx.author.voice:  # pyright: ignore
                await self._not_in_voice(ctx)
            await ctx.author.voice.channel.connect()  # pyright: ignore
        elif self._busy(ctx.voice_client):
            return await self._add(ctx, url)
        # check if song is in queue if no url provided
        if url == "":
            if len(self.queue) == 0:
                logger.info(
                    "no songs in queue. please use 'play', providing a url to add one"
                )
                return await self._reply(
                    ctx.respond,
                    "🐷 No songs in queue. Add one with `/play` or `/library`.",
                    cards.AMBER,
                )
            async with self.queue_lock:
                url = self.queue.pop(0)

        source = await self._fetch(url)
        if source is None:
            msg = self._error_message(url)
            logger.error(msg)
            return await self._reply(ctx.respond, msg, cards.RED)

        # stop may have landed during the fetch
        if ctx.voice_client is None or not ctx.voice_client.is_connected():
            source.cleanup()
            async with self.queue_lock:
                self.queue.insert(0, url)
            return await self._reply(
                ctx.respond, "🔌 Disconnected before the song could play.", cards.AMBER
            )
        self._start_source(ctx, url, source)
        await ctx.followup.send(**await self._now_playing(url))

    @slash_command(description="play a song. add's song to queue if already playing")
    @option(
        "url",
        type=str,
        description="url of song to play (youtube, vimeo, or soundcloud). If unspecified, next song in queue is played.",
    )
    @option(
        "search",
        type=str,
        description=f"type to find {DOWNLOADED_ICON} downloads, then {LIBRARY_ICON} songbird songs (2+ letters)",
        autocomplete=_get_url_from_title,
    )
    async def play(self, ctx, url: str = "", search: str = ""):
        logger.info(f"received play command: url='{url}', search='{search}'")
        if url != "":
            await self._play(ctx, url)
        if search != "":
            await self._play(ctx, await self._best_match(ctx, search))

    async def _best_match(self, ctx, text: str) -> str:
        """typed text sent without picking a choice: the first download, then
        songbird song, whose title has every word. Links and picks pass through"""
        if text.startswith(songbirdapi.VALUE_PREFIX) or _video_id(text):
            return text
        await self._defer(ctx)
        words = text.casefold().split()
        for meta in self.meta_db.db.values():
            title = (meta.get("title") or "").casefold()
            if words and all(w in title for w in words):
                return meta["url"]
        if self.songbirdapi is not None:
            try:
                songs = await self.songbirdapi.search(text, 1)
            except songbirdapi.SongbirdApiError as e:
                logger.error(f"songbird search failed: {e}")
                songs = []
            if songs:
                value = f"{songbirdapi.VALUE_PREFIX}{songs[0].id}"
                self._remember_song(value, songs[0])
                return value
        return text

    @slash_command(description="browse and search songbird with cover art")
    @option(
        "query",
        type=str,
        max_length=library.MAX_QUERY,
        description="song, artist or album. Empty to browse",
    )
    async def library(self, ctx, query: str = ""):
        logger.info(f"received library command: query='{query}'")
        if self.songbirdapi is None:
            return await ctx.respond(
                embed=cards.notice("songbird is not set up", cards.AMBER),
                ephemeral=True,
            )
        await ctx.defer(ephemeral=True)
        try:
            catalogue = await self.songbirdapi.catalogue()
        except songbirdapi.SongbirdApiError as e:
            logger.error(f"library failed: {e}")
            return await ctx.respond(
                embed=cards.notice("⚠️ Could not reach songbird.", cards.RED),
                ephemeral=True,
            )
        view = library.LibraryView(self, catalogue, query)
        view.interaction = ctx.interaction
        files = await view.build()
        await ctx.respond(
            view=view, files=files, ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    async def play_card(self, ctx, card, now: bool):
        value = f"{songbirdapi.VALUE_PREFIX}{card.id}"
        self._remember_song(
            value, songbirdapi.Song(card.id, f"{card.name} - {card.artist}", card)
        )
        # answer the button before looking at what is playing, which this can change
        await self._defer(ctx)
        if not now or (ctx.voice_client is None and not ctx.author.voice):
            return await self._play(ctx, value)
        self.jumping += 1
        try:
            await self.play_lock.acquire()
        finally:
            self.jumping -= 1
        try:
            voice = ctx.voice_client
            if voice is not None and self._busy(voice):
                if self.now_playing == value:
                    return await self._reply(
                        ctx.followup.send, "🎶 That song is already on.", cards.AMBER
                    )
                # its after callback finds the lock held, then this song playing
                voice.stop()
            await self._start(ctx, value)
            # if that failed, carry on with the queue
            await self._advance_locked(ctx)
        finally:
            self.play_lock.release()

    @slash_command(description="skip current song.")
    async def next(self, ctx):
        logger.info(f"received next command")
        if ctx.voice_client is None:
            return await self._reply(ctx.respond, NOT_CONNECTED, cards.AMBER)
        if ctx.voice_client.is_playing():
            logger.info(f"stopping current song")
            await self._reply(ctx.respond, "⏭️ Skipping current song!")
            return ctx.voice_client.stop()
        else:
            return await self._reply(
                ctx.respond,
                "☝️ Uh-uh-uh.. I can't skip a song if there isn't one playing",
                cards.AMBER,
            )

    @slash_command(
        description="disconnect pigbot from the voice channel, quitting the current song."
    )
    async def stop(self, ctx):
        """Stops and disconnects the bot from voice"""
        logger.info(f"received stop command")
        if ctx.voice_client is None:
            return await self._reply(ctx.respond, NOT_CONNECTED, cards.AMBER)
        await ctx.defer()
        await ctx.voice_client.disconnect(force=True)  # pyright: ignore
        await self._reply(ctx.followup.send, "⏹️ Roger.")

    @slash_command(description="resume the current song")
    async def resume(self, ctx):
        """resume's the current song"""
        logger.info(f"received resume command")
        if ctx.voice_client is None:
            return await self._reply(ctx.respond, NOT_CONNECTED, cards.AMBER)

        if ctx.voice_client.is_paused():
            ctx.voice_client.resume()
            await self._reply(ctx.respond, "▶️ Resuming.", cards.GREEN)
        else:
            await self._reply(ctx.respond, "Nothing to resume.", cards.AMBER)

    @slash_command(description="resume the current song")
    async def pause(self, ctx):
        """pause the current song"""
        logger.info(f"received pause command")
        if ctx.voice_client is None:
            return await self._reply(ctx.respond, NOT_CONNECTED, cards.AMBER)

        if ctx.voice_client.is_playing():
            ctx.voice_client.pause()
            await self._reply(ctx.respond, "⏸️ Paused.")
        else:
            await self._reply(ctx.respond, "Nothing to pause :(", cards.AMBER)

    @slash_command(description="change volume")
    @option("volume", type=int, description="enter an integer, as loud as you want?")
    async def volume(self, ctx, volume: int):
        """Changes the player's volume"""
        logger.info(f"received volume command for volume={volume}")
        if ctx.voice_client is None:
            return await self._reply(ctx.respond, NOT_CONNECTED, cards.AMBER)

        await ctx.defer()
        ctx.voice_client.source.volume = volume / 100  # pyright: ignore
        bar = "▰" * max(0, min(10, round(volume / 10)))
        await self._reply(ctx.followup.send, f"🔊 `{bar.ljust(10, '▱')}` **{volume}%**")

    @slash_command(description="List the contents of the queue")
    async def list(self, ctx):
        """list the contents of the queue"""
        voice = ctx.voice_client
        playing = voice is not None and self._busy(voice)
        async with self.queue_lock:
            queued = self.render_queue()
            count = len(self.queue)
        parts = []
        if playing and self.now_playing:
            state = "⏸️ Paused" if voice.is_paused() else "▶️ Now playing"
            parts.append(f"**{state}**\n{self._display(self.now_playing)}")
        parts.append(f"**Up next**\n{queued}" if queued else "Queue is empty.")
        embed = cards.notice("\n\n".join(parts))
        embed.set_author(name=f"📜  Queue · {count} song{'' if count == 1 else 's'}")
        await ctx.respond(embed=embed, allowed_mentions=NO_MENTIONS)
