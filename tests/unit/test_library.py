import asyncio
import sys

import pytest
from aiohttp import web

from api import library, songbird, songbirdapi
from models import config


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Highwayman", "Highwayman"),
        (
            "A Child of a Few Hours Is Burning to Death",
            "A Child of a Few Hours Is Burning…",
        ),
        (
            "A Very Long Song Title That Goes On And On (Live)",
            "A Very Long Song Title Tha… (Live)",
        ),
    ],
)
def test_shorten(text, expected):
    assert library.shorten(text) == expected
    assert len(library.shorten(text)) <= library.LINE_WIDTH


@pytest.mark.parametrize(
    "album,expected",
    [
        ("Abbey Road (2019 Remastered Edition)", "Abbey Road"),
        ("Jolene - Single", "Jolene"),
        ("MTV Unplugged (Live)", "MTV Unplugged (Live)"),
    ],
)
def test_short_album(album, expected):
    assert library.short_album(album) == expected


def count(component: dict) -> int:
    children = component.get("components", [])
    return 1 + sum(map(count, children)) + ("accessory" in component)


def test_full_page_fits_discords_component_limit():
    async def run():
        cards = [
            songbirdapi.Card(str(i), "n", "a", "b", "2000", "", "https://x", False)
            for i in range(20)
        ]
        view = library.LibraryView(None, cards, "n")
        view.page = 1
        view.render({c.id: c.art for c in cards})
        assert sum(map(count, view.to_components())) <= 40
        assert str(view.to_components()).count("'divider': True") == 4

    asyncio.run(run())


def card(n, name="Jolene", artist="Dolly Parton", **kw):
    values = dict(album="Jolene", date="1973", track="", art=None, art_cached=False)
    values.update(kw)
    return songbirdapi.Card(f"id{n}", name, artist, **values)


class Api:
    async def artwork(self, song_id):
        return b"jpg"


class Cog:
    songbirdapi = Api()


def test_titles_sort_like_songbirdweb():
    cards = [card(1, "99 Luftballons"), card(2, "banana"), card(3, "Apple")]
    names = [c.name for c in sorted(cards, key=songbirdapi.title_order)]
    assert names == ["Apple", "banana", "99 Luftballons"]


def test_filter_matches_every_word_in_any_order():
    cards = [card(1, "A Lot's Gonna Change", "Weyes Blood"), card(2)]
    assert songbirdapi.filter_cards(cards, "blood lots") == [cards[0]]
    assert songbirdapi.filter_cards(cards, "") == cards


@pytest.mark.parametrize(
    "art,expected",
    [
        (
            "https://is1-ssl.mzstatic.com/a/100x100bb.jpg",
            "https://is1-ssl.mzstatic.com/a/200x200bb.jpg",
        ),
        ("https://evil.example/100x100bb.jpg", None),
        ("http://is1-ssl.mzstatic.com/a.jpg", None),
        ("https://evil.example/?x=.mzstatic.com/a.jpg", None),
    ],
)
def test_only_itunes_art_is_linked(art, expected):
    item = {
        "uuid": "11111111-1111-1111-1111-111111111111",
        "properties": {"artworkUrl100": art},
    }
    assert songbirdapi._to_card(item).art == expected


def test_catalogue_lists_shared_songs_once_a_minute():
    async def run():
        client = songbirdapi.SongbirdApiClient("http://x", "u", "p")
        calls = []

        async def get(path, **kw):
            calls.append(path)
            return "t", [
                {"uuid": "11111111-1111-1111-1111-111111111111", "properties": {}},
                {"uuid": "22222222-2222-2222-2222-222222222222", "owner_id": "u1"},
            ]

        client._get = get
        first = await client.catalogue()
        await client.catalogue()
        assert [c.id for c in first] == ["11111111-1111-1111-1111-111111111111"]
        assert calls == ["/v1/songs/"]

    asyncio.run(run())


def test_view_pages_search_and_sort():
    async def run():
        cards = [card(n, f"Song {n}", f"Artist {9 - n}") for n in range(6)]
        view = library.LibraryView(Cog(), cards)
        assert (view.pages, len(view.visible)) == (2, 4)
        view.by_artist = True
        view.sort()
        assert view.visible[0].name == "Song 5"
        view.search("song 3")
        assert [c.name for c in view.visible] == ["Song 3"]
        view.search("nothing")
        assert view.pages == 1 and view.visible == []

    asyncio.run(run())


def test_songbird_art_is_attached():
    async def run():
        view = library.LibraryView(Cog(), [card(1, art_cached=True)])
        files = await view.build()
        assert [f.filename for f in files] == ["id1.jpg"]
        assert "attachment://id1.jpg" in str(view.to_components())

    asyncio.run(run())


@pytest.mark.parametrize(
    "album",
    ["Live - Epic Nights", "Hits - Singles Collection", "Red (Taylor's Version)"],
)
def test_album_names_are_not_mangled(album):
    assert library.short_album(album) == album


def test_long_query_is_cut():
    async def run():
        view = library.LibraryView(Cog(), [card(1)], "a " * 3000)
        assert len(view.query) <= library.MAX_QUERY

    asyncio.run(run())
    options = {o.name: o for o in songbird.Songbird.library.options}
    assert options["query"].max_length == 80


def test_accents_sort_beside_their_letter():
    cards = [card(1, "Az"), card(2, "Éa"), card(3, "Fa"), card(4, "Ab")]
    names = [c.name for c in sorted(cards, key=songbirdapi.title_order)]
    assert names == ["Ab", "Az", "Éa", "Fa"]


def test_search_looks_past_what_a_card_keeps():
    item = {
        "uuid": "11111111-1111-1111-1111-111111111111",
        "properties": {"collectionName": "x" * 90 + " hidden"},
    }
    made = songbirdapi._to_card(item)
    assert songbirdapi.filter_cards([made], "hidden") == [made]


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("ok", b"x" * 10),
        ("chunked-too-big", None),
        ("too-big", None),
        ("redirect", None),
        ("missing", None),
    ],
)
def test_artwork_is_bounded(reply, expected):
    async def handler(request):
        if reply == "redirect" and "moved" not in request.query:
            raise web.HTTPFound(request.path + "?moved=1")
        if reply == "missing":
            raise web.HTTPNotFound()
        if reply == "too-big":
            return web.Response(body=b"x" * (songbirdapi.MAX_ART_BYTES + 1))
        if reply == "chunked-too-big":
            response = web.StreamResponse()
            response.enable_chunked_encoding()
            await response.prepare(request)
            for _ in range(11):
                await response.write(b"x" * 100_000)
            return response
        return web.Response(body=b"x" * 10)

    async def run():
        app = web.Application()
        app.router.add_get("/v1/songs/{id}/artwork/thumb", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        client = songbirdapi.SongbirdApiClient(
            f"http://127.0.0.1:{runner.addresses[0][1]}", "u", "p"
        )
        try:
            assert await client.artwork("id") == expected
        finally:
            await runner.cleanup()

    asyncio.run(run())
