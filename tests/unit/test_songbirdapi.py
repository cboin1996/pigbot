import asyncio
import contextlib
import shlex
import sys
import os

import pytest
from aiohttp import web

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
from api import songbird, songbirdapi
from models import config
from .fakes import make_cog

SHARED = "11111111-1111-1111-1111-111111111111"
PRIVATE = "22222222-2222-2222-2222-222222222222"
TOKEN = "aaa.bbb-1.ccc_2"


def song(uuid, owner=None, name="Jolene"):
    return {
        "uuid": uuid,
        "url": "https://youtu.be/x",
        "owner_id": owner,
        "properties": {"trackName": name, "artistName": "Dolly Parton"},
    }


class FakeApi:
    def __init__(self):
        self.logins = 0
        self.requests = []
        self.seen = []
        self.login_redirect = False
        self.reject_once = False
        self.download_status = 206

    def authed(self, request):
        self.requests.append((request.method, request.path))
        if self.reject_once:
            self.reject_once = False
            raise web.HTTPUnauthorized()
        if request.headers.get("Cookie") != f"access_token={TOKEN}":
            raise web.HTTPUnauthorized()

    async def login(self, request):
        self.logins += 1
        if self.login_redirect:
            self.login_redirect = False
            raise web.HTTPTemporaryRedirect("/v1/auth/login")
        r = web.json_response({})
        r.set_cookie("access_token", TOKEN, secure=True, httponly=True)
        return r

    async def search(self, request):
        self.authed(request)
        return web.json_response([song(SHARED), song(PRIVATE, owner="u1")])

    async def get(self, request):
        self.authed(request)
        owner = "u1" if request.match_info["id"] == PRIVATE else None
        return web.json_response(song(request.match_info["id"], owner))

    async def download(self, request):
        self.authed(request)
        assert request.headers["Range"] == "bytes=0-0"
        if self.download_status == 302:
            # a followable redirect: a client that follows it gets a 206
            self.download_status = 206
            raise web.HTTPFound(request.path)
        return web.Response(status=self.download_status, body=b"x")


@contextlib.asynccontextmanager
async def serve():
    fake = FakeApi()

    @web.middleware
    async def record(request, handler):
        fake.seen.append(f"{request.method} {request.path}")
        return await handler(request)

    app = web.Application(middlewares=[record])
    app.router.add_post("/v1/auth/login", fake.login)
    app.router.add_get("/v1/properties", fake.search)
    app.router.add_get("/v1/songs/{id}", fake.get)
    app.router.add_get("/v1/download/{id}", fake.download)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    try:
        yield fake, base, songbirdapi.SongbirdApiClient(base + "/", "bot", "pw")
    finally:
        await runner.cleanup()


def test_search_returns_only_shared_songs_and_reuses_login():
    async def run():
        async with serve() as (fake, _, client):
            first = await client.search("jol", 15)
            await client.search("jol", 15)
            assert [(s.id, s.title) for s in first] == [
                (SHARED, "Jolene - Dolly Parton")
            ]
            assert fake.logins == 1

    asyncio.run(run())


def test_relogin_once_on_401():
    async def run():
        async with serve() as (fake, _, client):
            fake.reject_once = True
            assert len(await client.search("jol", 15)) == 1
            assert fake.logins == 2

    asyncio.run(run())


def test_stream_input_gives_url_and_cookie_header():
    async def run():
        async with serve() as (fake, base, client):
            _, url, before = await client.stream_input(SHARED)
            assert url == f"{base}/v1/download/{SHARED}"
            args = shlex.split(before)
            assert args[args.index("-headers") + 1] == (
                "Cookie: access_token=aaa.bbb-1.ccc_2\r\n"
            )
            assert args[args.index("-format_whitelist") + 1] == "mp3,mov"
            assert fake.seen == [
                "POST /v1/auth/login",
                f"GET /v1/songs/{SHARED}",
                f"GET /v1/download/{SHARED}",
            ]

    asyncio.run(run())


@pytest.mark.parametrize("status", [302, 200, 404])
def test_stream_input_rejects_anything_but_partial_content(status):
    async def run():
        async with serve() as (fake, _, client):
            fake.download_status = status
            with pytest.raises(songbirdapi.SongbirdApiError):
                await client.stream_input(SHARED)

    asyncio.run(run())


def test_private_song_is_refused():
    async def run():
        async with serve() as (_, _, client):
            with pytest.raises(songbirdapi.SongbirdApiError):
                await client.get_song(PRIVATE)

    asyncio.run(run())


@pytest.mark.parametrize(
    "value",
    [
        "songbird:../admin",
        "songbird:",
        "songbird:{11111111-1111-1111-1111-111111111111}",
    ],
)
def test_bad_song_value_is_rejected(value):
    with pytest.raises(songbirdapi.SongbirdApiError):
        songbirdapi.parse_song_value(value)


def test_feature_off_by_default(monkeypatch):
    c = config.PigBotSettings(env="test", pigbot_token="t", _env_file=None)
    assert songbirdapi.from_settings(c) is None


# --- cog ---


class AutoCtx:
    def __init__(self, cog, value):
        self.cog = cog
        self.value = value


def test_autocomplete_lists_songbird_without_local_match(tmp_path, monkeypatch):
    async def run():
        async with serve() as (_, _, client):
            cog = make_cog(tmp_path, monkeypatch, client)
            out = await songbird._get_url_from_title(AutoCtx(cog, "jol"))
            assert [(o.name, o.value) for o in out] == [
                ("🎵 Jolene - Dolly Parton", f"songbird:{SHARED}")
            ]

    asyncio.run(run())


def test_autocomplete_survives_songbird_down(tmp_path, monkeypatch):
    async def run():
        client = songbirdapi.SongbirdApiClient("http://127.0.0.1:1", "bot", "pw")
        cog = make_cog(tmp_path, monkeypatch, client)
        cog.meta_db.add_song_meta(
            "abc",
            songbird.SongMeta(url="https://youtu.be/abc", file_path="x", title="Jolly"),
        )
        out = await songbird._get_url_from_title(AutoCtx(cog, "Jol"))
        assert [o.value for o in out] == ["https://youtu.be/abc"]

    asyncio.run(run())


def test_queue_shows_title_for_songbird_value(tmp_path, monkeypatch):
    async def run():
        async with serve() as (_, _, client):
            cog = make_cog(tmp_path, monkeypatch, client)
            sent = []

            async def respond(**kw):
                sent.append(kw["embed"].description)

            await cog.enqueue(respond, f"songbird:{SHARED}")
            assert sent[0].endswith("**Up next**\n`1.` Jolene - Dolly Parton\n")

    asyncio.run(run())


class Voice:
    def __init__(self):
        self.played = []

    def is_connected(self):
        return True

    def is_playing(self):
        return False

    def is_paused(self):
        return False

    def play(self, source, after):
        self.played.append(source)


class Followup:
    def __init__(self):
        self.sent = []

    async def send(self, msg=None, **kw):
        self.sent.append(msg or kw["embed"].description or kw["embed"].title)


class PlayCtx:
    guild = None

    def __init__(self):
        self.voice_client = Voice()
        self.followup = Followup()


def test_play_next_skips_failed_item(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch, None)
        cog.bot.loop = asyncio.get_running_loop()

        async def source(value):
            if value == "bad":
                raise RuntimeError("boom")
            return "SOURCE"

        cog._get_source = source
        cog.queue = ["bad", "good"]
        ctx = PlayCtx()
        await cog._advance(ctx)
        await asyncio.sleep(0.05)
        assert ctx.voice_client.played == ["SOURCE"]
        assert cog.queue == []
        assert any("bad" in m for m in ctx.followup.sent)

    asyncio.run(run())


def test_login_redirect_is_not_followed():
    async def run():
        async with serve() as (fake, _, client):
            fake.login_redirect = True
            with pytest.raises(songbirdapi.SongbirdApiError):
                await client.search("jol", 15)
            assert fake.logins == 1

    asyncio.run(run())


def test_private_song_cannot_be_streamed():
    async def run():
        async with serve() as (fake, _, client):
            with pytest.raises(songbirdapi.SongbirdApiError):
                await client.stream_input(PRIVATE)
            assert f"GET /v1/download/{PRIVATE}" not in fake.seen

    asyncio.run(run())


def test_stale_token_is_replaced_before_streaming():
    async def run():
        async with serve() as (fake, _, client):
            await client.search("jol", 15)
            client._token_time -= 61
            await client.search("jol", 15)
            assert fake.logins == 1
            await client.stream_input(SHARED)
            assert fake.logins == 2

    asyncio.run(run())


def test_unexpected_song_data_is_a_songbird_error():
    with pytest.raises(songbirdapi.SongbirdApiError):
        songbirdapi._shared_songs({"detail": "nope"})


def test_get_source_streams_songbird_with_options(tmp_path, monkeypatch):
    async def run():
        async with serve() as (_, base, client):
            cog = make_cog(tmp_path, monkeypatch, client)
            made = []

            def ffmpeg(url, **kw):
                made.append((url, kw))
                return Frames([b"one"])

            monkeypatch.setattr(songbird, "FFmpegPCMAudio", ffmpeg)
            wrapped = []
            monkeypatch.setattr(
                songbird,
                "PCMVolumeTransformer",
                lambda s: wrapped.append(s) or "SOURCE",
            )
            assert await cog._get_source(f"songbird:{SHARED}") == "SOURCE"
            url, kw = made[0]
            assert url == f"{base}/v1/download/{SHARED}"
            assert "access_token=aaa.bbb-1.ccc_2" in kw["before_options"]
            assert "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5" in (
                kw["before_options"]
            )
            assert isinstance(wrapped[0], songbird.BufferedSource)

    asyncio.run(run())


def test_title_cannot_form_link_or_mention(tmp_path, monkeypatch):
    cog = make_cog(tmp_path, monkeypatch, None)
    cog._remember_title("v", "[Free [HD]](https://evil.example/x) @everyone")
    assert "](" not in cog._display("v")
    assert "@everyone" not in cog._display("v")


def test_long_queue_is_truncated(tmp_path, monkeypatch):
    cog = make_cog(tmp_path, monkeypatch, None)
    cog.queue = ["x" * 100] * 50
    out = cog.render_queue()
    assert len(out) < 1600
    assert out.endswith("...and 36 more\n")


def test_stop_during_fetch_keeps_the_song(tmp_path, monkeypatch):
    class Source:
        cleaned = False

        def cleanup(self):
            self.cleaned = True

    async def run():
        cog = make_cog(tmp_path, monkeypatch, None)
        cog.bot.loop = asyncio.get_running_loop()
        ctx = PlayCtx()
        source = Source()

        async def fetch(value):
            ctx.voice_client.is_connected = lambda: False
            return source

        cog._get_source = fetch
        cog.queue = ["a", "b"]
        await cog._advance(ctx)
        assert cog.queue == ["a", "b"]
        assert source.cleaned
        assert ctx.voice_client.played == []

    asyncio.run(run())


def test_short_or_failed_search(tmp_path, monkeypatch):
    class Broken:
        calls = 0

        async def search(self, query, limit):
            self.calls += 1
            raise songbirdapi.SongbirdApiError("down")

    async def run():
        client = Broken()
        cog = make_cog(tmp_path, monkeypatch, client)
        assert await cog.search_songbird("j") == []
        assert client.calls == 0
        await cog.search_songbird("jol")
        await cog.search_songbird("jole")
        assert client.calls == 1

    asyncio.run(run())


def test_password_not_in_validation_error(monkeypatch):
    monkeypatch.delenv("PIGBOT_TOKEN", raising=False)
    with pytest.raises(ValueError) as e:
        config.PigBotSettings(
            env="test", pigbot_songbirdapi_password="hunter2pw", _env_file=None
        )
    assert "hunter2pw" not in str(e.value)


class Frames:
    def __init__(self, frames):
        self.frames = list(frames)
        self.reads = 0
        self.cleaned = False

    def read(self):
        self.reads += 1
        return self.frames.pop(0) if self.frames else b""

    def cleanup(self):
        self.cleaned = True


def test_stream_is_primed_before_playing():
    # a slow first read inside the player makes it burst frames to catch up
    async def run():
        raw = Frames([b"one", b"two"])
        source = await songbird.prime(raw)
        assert [source.read(), source.read(), source.read()] == [b"one", b"two", b""]
        source.cleanup()
        assert raw.cleaned

    asyncio.run(run())


def test_stream_with_no_audio_is_refused():
    async def run():
        raw = Frames([])
        assert await songbird.prime(raw) is None
        assert raw.cleaned

    asyncio.run(run())


@pytest.mark.parametrize(
    "title,label",
    [
        ("Dolly Parton - Jolene (Audio) - YouTube", "💾 Dolly Parton - Jolene (Audio)"),
        (
            "Stream HARD LIFE by NLE Choppa | Listen online for free on SoundCloud",
            "💾 HARD LIFE by NLE Choppa",
        ),
        ("Dolly Parton - Jolene - 1973", "💾 Dolly Parton - Jolene - 1973"),
        (" - YouTube", "💾 https://youtu.be/abc"),
    ],
)
def test_downloaded_label(title, label):
    assert songbird.local_label(title, "https://youtu.be/abc") == label


def test_search_option_has_description():
    options = {o.name: o for o in songbird.Songbird.play.options}
    assert options["search"].description == (
        "type to find 💾 downloads, then 🎵 songbird songs (2+ letters)"
    )


def test_link_gets_the_same_card_as_a_songbird_song(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch, None)
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

        async def oembed(endpoint, link):
            return {
                "title": "Never Gonna Give You Up",
                "author_name": "Rick Astley",
                "thumbnail_url": "https://i.ytimg.com/vi/x/hqdefault.jpg",
            }

        cog._fetch_oembed = oembed
        sent = []

        async def respond(**kw):
            sent.append(kw["embed"].to_dict())

        await cog.enqueue(respond, url)
        assert sent[0]["title"] == "Never Gonna Give You Up"
        assert sent[0]["url"] == url
        assert sent[0]["description"].startswith("Rick Astley")
        assert sent[0]["description"].endswith("`1.` Never Gonna Give You Up\n")
        assert sent[0]["thumbnail"]["url"] == "https://i.ytimg.com/vi/x/hqdefault.jpg"
        assert sent[0]["footer"]["text"] == "▶️ YouTube"

    asyncio.run(run())


def test_link_card_survives_the_site_not_answering(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch, None)
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

        async def oembed(endpoint, link):
            raise asyncio.TimeoutError()

        cog._fetch_oembed = oembed
        message = await cog._now_playing(url)
        assert message["embed"].title == url

    asyncio.run(run())


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://vimeo.com/123456789",
        "https://soundcloud.com/artist/track",
    ],
)
def test_playable_links(url):
    assert songbird._video_id(url)


@pytest.mark.parametrize(
    "url",
    [
        "soundcloud",
        "soundcloud mix",
        "https://evil.example/youtube/dQw4w9WgXcQ",
        "http://10.0.0.1/?youtube",
        "https://evil.example\\@youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com@evil.example/watch?v=dQw4w9WgXcQ",
        "https://soundcloud.com/../..",
        "https://vimeo.com/about",
        "[Free](https://youtube.com/watch?v=dQw4w9WgXcQ)",
    ],
)
def test_unplayable_text(url):
    assert songbird._video_id(url) is None


@pytest.mark.parametrize("value", ["soundcloud", "[Free](https://evil.example/x)"])
def test_unplayable_text_is_not_queued(tmp_path, monkeypatch, value):
    async def run():
        cog = make_cog(tmp_path, monkeypatch, None)
        sent = []

        class Ctx:
            voice_client = None

            async def respond(self, **kw):
                sent.append(kw["embed"].description)

        await cog._play(Ctx(), value)
        assert cog.queue == []
        assert sent == [songbird.NOT_PLAYABLE]

    asyncio.run(run())


def test_odd_queue_entry_cannot_break_the_list(tmp_path, monkeypatch):
    cog = make_cog(tmp_path, monkeypatch, None)
    cog.queue = ["soundcloud", "[Free](https://evil.example/x)", "# big"]
    out = cog.render_queue()
    assert "soundcloud" in out
    assert "](" not in out
    assert "\\# big" in out


def test_autocomplete_is_empty_until_typing(tmp_path, monkeypatch):
    class Never:
        async def search(self, query, limit):
            raise AssertionError("searched without any text")

    async def run():
        cog = make_cog(tmp_path, monkeypatch, Never())
        cog.meta_db.add_song_meta(
            "abc",
            songbird.SongMeta(url="https://youtu.be/abc", file_path="x", title="Jolly"),
        )
        assert await songbird._get_url_from_title(AutoCtx(cog, "")) == []

    asyncio.run(run())


def test_downloads_come_first_and_leave_room_for_songbird(tmp_path, monkeypatch):
    class Many:
        async def search(self, query, limit):
            return [songbirdapi.Song(f"{n}", f"Jo {n}") for n in range(limit)]

    async def run():
        cog = make_cog(tmp_path, monkeypatch, Many())
        for n in range(30):
            cog.meta_db.add_song_meta(
                f"id{n}",
                songbird.SongMeta(
                    url=f"https://youtu.be/{n:011}", file_path="x", title=f"Jo {n}"
                ),
            )
        out = await songbird._get_url_from_title(AutoCtx(cog, "Jo"))
        marks = "".join(o.name[0] for o in out)
        assert marks == "💾" * 10 + "🎵" * 15

    asyncio.run(run())
