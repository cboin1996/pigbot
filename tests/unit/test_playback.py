"""one song starts at a time, whatever is pressed while it is fetched"""

import asyncio

import pytest

from api import songbird, songbirdapi
from .fakes import Ctx, Source, Voice, make_cog, slow_sources


def card(n):
    return songbirdapi.Card(f"id{n}", f"Song {n}", "a", "b", "", "", None, False)


def instant(cog):
    async def source(value):
        return Source(value)

    cog._get_source = source


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_play_button_skips_to_its_song(tmp_path, monkeypatch, state):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        instant(cog)
        cog.queue = ["earlier"]
        ctx = Ctx(Voice(state))
        await cog.play_card(ctx, card(1), True)
        assert ctx.voice_client.played == ["songbird:id1"]
        assert cog.queue == ["earlier"]
        assert ctx.said == ["▶  Now playing"]

    asyncio.run(run())


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_queue_button_goes_to_the_back(tmp_path, monkeypatch, state):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        cog.queue = ["earlier"]
        ctx = Ctx(Voice(state))
        await cog.play_card(ctx, card(1), False)
        assert cog.queue == ["earlier", "songbird:id1"]
        assert ctx.voice_client.state == state
        assert ctx.said == ["＋  Added to queue · #2"]

    asyncio.run(run())


def test_play_pressed_twice_starts_it_once(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        gate = slow_sources(cog)
        voice = Voice()
        first, second = Ctx(voice), Ctx(voice)
        tasks = [
            asyncio.create_task(cog.play_card(c, card(1), True))
            for c in (first, second)
        ]
        await settle()
        gate("songbird:id1").set()
        await asyncio.gather(*tasks)
        assert voice.played == ["songbird:id1"]
        assert cog.queue == []
        assert second.said == ["🎶 That song is already on."]

    asyncio.run(run())


def test_play_during_next_song_fetch_goes_first(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        gate = slow_sources(cog)
        voice = Voice()
        cog.queue = ["next", "later"]
        advance = asyncio.create_task(cog._advance(Ctx(voice)))
        await settle()
        press = asyncio.create_task(cog.play_card(Ctx(voice), card(1), True))
        await settle()
        gate("next").set()
        gate("songbird:id1").set()
        await asyncio.gather(advance, press)
        assert voice.played == ["songbird:id1"]
        assert cog.queue == ["next", "later"]

    asyncio.run(run())


def test_queue_during_next_song_fetch_waits_its_turn(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        gate = slow_sources(cog)
        voice = Voice()
        cog.queue = ["next", "later"]
        advance = asyncio.create_task(cog._advance(Ctx(voice)))
        await settle()
        press = asyncio.create_task(cog.play_card(Ctx(voice), card(1), False))
        await settle()
        gate("next").set()
        await asyncio.gather(advance, press)
        assert voice.played == ["next"]
        assert cog.queue == ["later", "songbird:id1"]

    asyncio.run(run())


def test_failed_play_button_carries_on_with_the_queue(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)

        async def source(value):
            return None if value == "songbird:id1" else Source(value)

        cog._get_source = source
        cog.queue = ["earlier"]
        ctx = Ctx(Voice("playing"))
        await cog.play_card(ctx, card(1), True)
        await settle()
        assert ctx.voice_client.played == ["earlier"]

    asyncio.run(run())


def test_second_press_while_joining_voice_waits(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        instant(cog)
        joined = asyncio.Event()
        voice = Voice()
        voice.connected = False

        class Channel:
            async def connect(self):
                # py-cord registers the client before it has connected
                first.voice_client = second.voice_client = voice
                await joined.wait()
                voice.connected = True

        first, second = Ctx(), Ctx()
        for ctx in (first, second):
            ctx.author = type("A", (), {})()
            ctx.author.voice = type("V", (), {"channel": Channel()})()
        one = asyncio.create_task(cog._play(first, "songbird:one"))
        await settle()
        two = asyncio.create_task(cog._play(second, "songbird:two"))
        await settle()
        joined.set()
        await asyncio.gather(one, two)
        assert voice.played == ["songbird:one"]
        assert cog.queue == ["songbird:two"]
        assert second.said == ["＋  Added to queue · #1"]

    asyncio.run(run())


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_next_song_never_replaces_a_live_player(tmp_path, monkeypatch, state):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        voice = Voice()
        made = []

        async def source(value):
            # someone else's song got going during the fetch
            voice.state = state
            made.append(Source(value))
            return made[-1]

        cog._get_source = source
        cog.queue = ["a"]
        await cog._advance(Ctx(voice))
        assert voice.played == [] and made[0].cleaned
        assert cog.queue == ["a"]

    asyncio.run(run())


def test_no_position_once_the_song_has_started(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)

        async def details(value):
            cog.queue.remove(value)

        cog._load_details = details
        ctx = Ctx(Voice("playing"))
        await cog.enqueue(ctx.respond, "songbird:id1")
        assert ctx.said == ["＋  Added to queue"]

    asyncio.run(run())


def test_announce_failure_is_logged(tmp_path, monkeypatch, caplog):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        instant(cog)

        async def broken(ctx, message):
            raise RuntimeError("no permission")

        cog._notify = broken
        cog.queue = ["a"]
        await cog._advance(Ctx(Voice()))
        await settle()

    asyncio.run(run())
    assert "could not play or announce the next song: RuntimeError" in caplog.text


def test_late_search_failure_is_logged(tmp_path, monkeypatch, caplog):
    class Slow:
        async def search(self, query, limit):
            await asyncio.sleep(0.05)
            raise songbirdapi.SongbirdApiError("login failed with 401")

    async def run():
        monkeypatch.setattr(songbird, "SONGBIRD_SEARCH_TIMEOUT", 0.01)
        cog = make_cog(tmp_path, monkeypatch, Slow())
        assert await cog.search_songbird("jol") == []
        await asyncio.sleep(0.1)

    asyncio.run(run())
    assert "songbird search later failed: login failed with 401" in caplog.text


@pytest.mark.parametrize("reply", ["timeout", {"title": ""}, {"title": None}])
def test_useless_link_reply_shows_the_url_and_is_not_retried(
    tmp_path, monkeypatch, reply
):
    async def run():
        cog = make_cog(tmp_path, monkeypatch)
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        calls = []

        async def oembed(endpoint, link):
            calls.append(link)
            if reply == "timeout":
                raise asyncio.TimeoutError()
            return reply

        cog._fetch_oembed = oembed
        ctx = Ctx(Voice("playing"))
        await cog.enqueue(ctx.respond, url)
        assert ctx.responded[0]["embed"].title == url
        assert len(calls) == 1

    asyncio.run(run())


class Search:
    def __init__(self, songs):
        self.songs = songs
        self.asked = []

    async def search(self, query, limit):
        self.asked.append(query)
        return self.songs[:limit]


@pytest.mark.parametrize(
    "typed,downloaded,found,expected",
    [
        ("flowers", None, ["f1"], "songbird:f1"),
        ("FLOWERS miley", "Miley Cyrus - Flowers - YouTube", ["f1"], "dl"),
        ("flowers", None, [], "flowers"),
        ("songbird:abc", None, ["f1"], "songbird:abc"),
        ("https://youtu.be/dQw4w9WgXcQ", None, ["f1"], "https://youtu.be/dQw4w9WgXcQ"),
    ],
)
def test_typed_search_plays_the_best_match(
    tmp_path, monkeypatch, typed, downloaded, found, expected
):
    async def run():
        api = Search([songbirdapi.Song(i, "Flowers - Miley Cyrus") for i in found])
        cog = make_cog(tmp_path, monkeypatch, api)
        if downloaded:
            cog.meta_db.add_song_meta(
                "x", songbird.SongMeta(url="dl", file_path="x", title=downloaded)
            )
        assert await cog._best_match(Ctx(), typed) == expected

    asyncio.run(run())


def test_typed_search_with_no_match_is_refused(tmp_path, monkeypatch):
    async def run():
        cog = make_cog(tmp_path, monkeypatch, Search([]))
        ctx = Ctx(Voice("playing"))
        await cog.play.callback(cog, ctx, "", "nothing like this")
        assert cog.queue == []
        assert ctx.said == [songbird.NOT_PLAYABLE]

    asyncio.run(run())
