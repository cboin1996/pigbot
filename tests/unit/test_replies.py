"""what the cog says, and the limits it keeps"""

import asyncio
import contextlib
import io
import threading
import time

import pytest
from aiohttp import web
from discord import File

from api import songbird, songbirdapi
from models import config
from .fakes import Ctx, Source, Voice, make_cog

SONG = "11111111-1111-1111-1111-111111111111"
LINK = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def card(**kw):
    values = dict(
        id=SONG,
        name="Jolene",
        artist="Dolly Parton",
        album="Jolene",
        date="1973-01-01",
        track="1 of 10",
        art=None,
        art_cached=False,
    )
    values.update(kw)
    return songbirdapi.Card(**values)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def test_next_song_is_announced_without_mentions(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)

        async def source(value):
            return Source(value)

        cog._get_source = source
        cog.songbird_titles["a"] = "Song A"
        cog.queue = ["a", "b"]
        ctx = Ctx(Voice())
        await cog._advance(ctx)
        await settle()
        sent = ctx.followup.sent[0]
        assert sent["embed"].author.name == "▶  Now playing"
        assert sent["embed"].title == "Song A"
        assert sent["embed"].description == "1 more in queue"
        assert sent["allowed_mentions"] is songbird.NO_MENTIONS
        assert not songbird.NO_MENTIONS.everyone and not songbird.NO_MENTIONS.users

    asyncio.run(run())


@pytest.mark.parametrize(
    "state,label", [("playing", "▶️ Now playing"), ("paused", "⏸️ Paused")]
)
def test_list_shows_current_song_and_queue(tmp_path, monkeypatch, state, label):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        cog.songbird_titles.update(a="Song A", b="Song B")
        cog.now_playing = "a"
        cog.queue = ["b"]
        ctx = Ctx(Voice(state))
        await cog.list.callback(cog, ctx)
        embed = ctx.responded[0]["embed"]
        assert embed.author.name == "📜  Queue · 1 song"
        assert embed.description == f"**{label}**\nSong A\n\n**Up next**\n`1.` Song B\n"

    asyncio.run(run())


def test_commands_reply_with_styled_notices(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        ctx = Ctx(Voice("playing"))
        ctx.voice_client.pause = lambda: None
        await cog.pause.callback(cog, ctx)
        assert ctx.said == ["⏸️ Paused."]

    asyncio.run(run())


def test_play_while_playing_without_a_url_says_so(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        ctx = Ctx(Voice("paused"))
        await cog._play(ctx)
        assert ctx.said == ["🎶 A song is already playing or paused."]

    asyncio.run(run())


def test_stop_during_play_keeps_the_song(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        ctx = Ctx(Voice())

        async def source(value):
            ctx.voice_client.connected = False
            return Source(value)

        cog._get_source = source
        await cog._play(ctx, LINK)
        assert cog.queue == [LINK] and ctx.voice_client.played == []
        assert ctx.said == ["🔌 Disconnected before the song could play."]

    asyncio.run(run())


def test_song_is_queued_before_its_details_arrive(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        seen = []

        async def details(value):
            seen.extend(cog.queue)

        cog._load_details = details
        await cog.enqueue(Ctx().respond, "songbird:x")
        assert seen == ["songbird:x"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "art,cached,url,attached",
    [
        ("https://a.mzstatic.com/x.jpg", True, "https://a.mzstatic.com/x.jpg", False),
        (None, True, f"attachment://{SONG}.jpg", True),
        (None, False, None, False),
    ],
)
def test_songbird_card_art(tmp_path, monkeypatch, art, cached, url, attached):
    class Api:
        async def artwork(self, song_id):
            return b"jpg"

    async def run():
        cog = make_cog(tmp_path, monkeypatch, Api())
        cog.songbird_cards["v"] = card(art=art, art_cached=cached)
        message = await cog._song_message("heading", "v", songbird.cards.SKY)
        embed = message["embed"].to_dict()
        assert embed["title"] == "Jolene"
        assert embed["description"] == "Dolly Parton · Jolene"
        assert embed["footer"]["text"] == "🎵 songbird library · 1 of 10 · 1973"
        assert embed.get("thumbnail", {}).get("url") == url
        assert ("file" in message) is attached

    asyncio.run(run())


@pytest.mark.parametrize(
    "url,site",
    [
        (LINK, "YouTube"),
        ("https://vimeo.com/123456789", "Vimeo"),
        ("https://soundcloud.com/artist/track", "SoundCloud"),
    ],
)
def test_each_site_gets_a_card_with_https_art_only(tmp_path, monkeypatch, url, site):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)

        async def oembed(endpoint, link):
            assert endpoint == dict(songbird.OEMBED_URLS.values())[site]
            return {"title": "T", "thumbnail_url": "http://plain.example/a.jpg"}

        cog._fetch_oembed = oembed
        track = await cog._track(url)
        assert (track.title, track.link, track.art_url) == ("T", url, None)
        assert track.footer == f"▶️ {site}"

    asyncio.run(run())


@contextlib.asynccontextmanager
async def server(path, handler):
    app = web.Application()
    app.router.add_route("*", path, handler)
    runner = web.AppRunner(app, shutdown_timeout=0)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def test_slow_site_is_given_up_on(tmp_path, monkeypatch):
    async def slow(request):
        await asyncio.sleep(1)
        return web.json_response({"title": "late"})

    async def run():
        assert songbird.LINK_INFO_TIMEOUT == 3
        monkeypatch.setattr(songbird, "LINK_INFO_TIMEOUT", 0.05)
        cog = make_cog(tmp_path, monkeypatch)
        async with server("/oembed", slow) as base:
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await cog._fetch_oembed(f"{base}/oembed", LINK)
            assert time.monotonic() - started < 0.5

    asyncio.run(run())


def test_catalogue_is_fetched_again_after_a_minute():
    async def run():
        client = songbirdapi.SongbirdApiClient("http://x", "u", "p")
        calls = []

        async def get(path, **kw):
            calls.append(path)
            return "t", []

        client._get = get
        await client.catalogue()
        client._catalogue = (client._catalogue[0] - 61, [])
        await client.catalogue()
        assert len(calls) == 2

    asyncio.run(run())


def test_slow_login_finishes_after_search_gives_up(tmp_path, monkeypatch):
    done = []

    class Slow:
        async def search(self, query, limit):
            await asyncio.sleep(0.05)
            done.append(query)
            return []

    async def run():
        monkeypatch.setattr(songbird, "SONGBIRD_SEARCH_TIMEOUT", 0.01)
        cog = make_cog(tmp_path, monkeypatch, Slow())
        await cog.search_songbird("jol")
        await asyncio.sleep(0.1)
        assert done == ["jol"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "settings",
    [
        {"pigbot_songbirdapi_url": "https://x"},
        {"pigbot_songbirdapi_url": "https://x", "pigbot_songbirdapi_username": "u"},
        {"pigbot_songbirdapi_username": "u", "pigbot_songbirdapi_password": "p"},
    ],
)
def test_partial_settings_leave_songbird_off(settings):
    c = config.PigBotSettings(env="test", pigbot_token="t", _env_file=None, **settings)
    assert songbirdapi.from_settings(c) is None


def test_channel_fallback_resends_the_whole_file(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        got = []

        class Expired:
            async def send(self, **kw):
                kw["file"].fp.read()
                raise RuntimeError("token expired")

        class Channel:
            async def send(self, **kw):
                got.append(kw["file"].fp.read())

        ctx = Ctx()
        ctx.followup, ctx.channel = Expired(), Channel()
        await cog._notify(ctx, {"file": File(io.BytesIO(b"art"), filename="a.jpg")})
        assert got == [b"art"]

    asyncio.run(run())


class Frames:
    def __init__(self, frames, delay=0):
        self.frames, self.delay, self.cleaned = list(frames), delay, False

    def read(self):
        time.sleep(self.delay)
        return self.frames.pop(0) if self.frames else b""

    def cleanup(self):
        self.cleaned = True


@pytest.mark.parametrize("source", [Frames([]), Frames([b"late"], delay=0.2)])
def test_stream_without_audio_in_time_is_dropped(monkeypatch, source):
    async def run():
        assert songbird.STREAM_START_TIMEOUT == 15
        monkeypatch.setattr(songbird, "STREAM_START_TIMEOUT", 0.05)
        assert await songbird.prime(source) is None
        assert source.cleaned

    asyncio.run(run())


class Stream:
    """an ffmpeg stand-in that can stall"""

    def __init__(self, n, stall_at=None):
        self.left = list(range(n))
        self.stall_at = stall_at
        self.go = threading.Event()
        self.cleaned = False
        self.reads = 0

    def read(self):
        if self.cleaned:
            return b""
        if self.left and self.left[0] == self.stall_at:
            self.go.wait()
        self.reads += 1
        return f"{self.left.pop(0)};".encode() if self.left else b""

    def cleanup(self):
        self.cleaned = True
        self.go.set()


def test_buffer_plays_every_frame_in_order_then_ends():
    source = songbird.BufferedSource(Stream(50), ahead=8)
    frames = iter(source.read, b"")
    assert b"".join(frames) == b"".join(f"{n};".encode() for n in range(50))
    assert source.read() == b""


def test_buffer_reads_ahead_only_so_far():
    stream = Stream(100)
    source = songbird.BufferedSource(stream, ahead=10)
    assert source.wait_for(10, 1)
    time.sleep(0.05)
    assert stream.reads == 10
    source.read()
    time.sleep(0.05)
    assert stream.reads == 11


def test_stall_is_covered_by_what_was_read_ahead():
    stream = Stream(40, stall_at=30)
    source = songbird.BufferedSource(stream, ahead=100)
    assert source.wait_for(30, 1)
    started = time.monotonic()
    assert [source.read() for _ in range(30)][-1] == b"29;"
    assert time.monotonic() - started < 0.1
    stream.go.set()
    assert source.read() == b"30;"


def test_cleanup_ends_a_stalled_stream():
    stream = Stream(10, stall_at=0)
    source = songbird.BufferedSource(stream)
    source.cleanup()
    assert stream.cleaned and source.read() == b""


def test_stream_starts_with_two_seconds_in_hand():
    async def run():
        assert songbird.STREAM_START_FRAMES == 100
        stream = Stream(500)
        source = await songbird.prime(stream)
        assert len(source.frames) >= 100
        source.cleanup()

    asyncio.run(run())


def test_short_stream_still_plays():
    async def run():
        source = await songbird.prime(Stream(3))
        assert source.read() == b"0;"

    asyncio.run(run())
