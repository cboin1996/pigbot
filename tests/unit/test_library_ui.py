"""/library as a person uses it, with discord faked"""

import asyncio

import pytest
from discord import ui

from api import library, songbirdapi
from .fakes import Ctx, make_cog


def card(n, **kw):
    values = dict(
        name=f"Song {n:02}",
        artist=f"Artist {99 - n:02}",
        album="Album",
        date="1973-01-01",
        track="",
        art=None,
        art_cached=False,
    )
    values.update(kw)
    return songbirdapi.Card(f"id{n}", **values)


class Api:
    def __init__(self, cards, slow=()):
        self.cards = cards
        self.slow = set(slow)

    async def catalogue(self):
        return list(self.cards)

    async def artwork(self, song_id):
        if song_id in self.slow:
            await asyncio.sleep(0.05)
        return b"jpg"


class Press:
    """a button press"""

    def __init__(self):
        self.edits = []
        self.modals = []
        self.deferred = False
        self.user = type("User", (), {"id": 7})()
        self.response = self

    async def defer(self):
        self.deferred = True

    async def send_modal(self, modal):
        self.modals.append(modal)

    async def edit_original_response(self, **kw):
        text = str(kw["view"].to_components())
        files = [f.filename for f in kw.get("files", [])]
        self.edits.append((text, files))


def buttons(view, label):
    return [
        i for i in view.walk_children() if isinstance(i, ui.Button) and i.label == label
    ]


async def press(view, label, index=0):
    interaction = Press()
    await buttons(view, label)[index].callback(interaction)
    return interaction


async def open_library(tmp_path, monkeypatch, cards, query=""):
    cog = make_cog(tmp_path, monkeypatch, Api(cards))
    ctx = Ctx()
    await cog.library.callback(cog, ctx, query)
    return cog, ctx, ctx.responded[0]


def test_library_is_private_and_takes_a_query(tmp_path, monkeypatch):
    async def run():
        cards = [card(1), card(2, name="Jolene", art_cached=True)]
        _, ctx, sent = await open_library(tmp_path, monkeypatch, cards, "jolene")
        text = str(sent["view"].to_components())
        assert sent["ephemeral"] is True
        assert "🔍 jolene — 1 of 2 songs" in text
        assert "**Jolene**\\nArtist 97\\n-# Album · 1973" in text
        assert [f.filename for f in sent["files"]] == ["id2.jpg"]
        assert sent["view"].interaction is ctx.interaction

    asyncio.run(run())


def test_pages_sort_search_and_clear(tmp_path, monkeypatch):
    async def run():
        _, _, sent = await open_library(
            tmp_path, monkeypatch, [card(n) for n in range(6)]
        )
        view = sent["view"]
        assert "Song 04" in (await press(view, "Next ▶")).edits[0][0]
        assert "Song 00" in (await press(view, "◀ Prev")).edits[0][0]
        text = (await press(view, "Sort: title")).edits[0][0]
        assert text.index("Song 05") < text.index("Song 02")
        modal = (await press(view, "🔍 Search")).modals[0]
        assert (modal.custom_id, modal.timeout) == ("songbird-search:7", 600)
        modal.box.refresh_state({"value": "song 03"})
        found = Press()
        await modal.callback(found)
        assert "1 of 6 songs" in found.edits[0][0]
        assert "6 songs" in (await press(view, "✕ All songs")).edits[0][0]

    asyncio.run(run())


@pytest.mark.parametrize("label,now", [("▶ Play", True), ("＋ Queue", False)])
def test_card_buttons_play_or_queue_that_song(tmp_path, monkeypatch, label, now):
    async def run():
        cog, _, sent = await open_library(tmp_path, monkeypatch, [card(1), card(2)])
        asked = []

        async def context(interaction):
            return "ctx"

        async def play_card(ctx, chosen, now):
            asked.append((ctx, chosen.id, now))

        cog.bot.get_application_context = context
        cog.play_card = play_card
        await press(sent["view"], label, 1)
        assert asked == [("ctx", "id2", now)]

    asyncio.run(run())


def test_quick_page_turns_keep_art_with_its_page():
    async def run():
        cards = [card(n, art_cached=True) for n in range(12)]
        cog = type("Cog", (), {"songbirdapi": Api(cards, slow=["id4"])})()
        view = library.LibraryView(cog, cards)
        view.render({})
        first, second = Press(), Press()
        one = asyncio.create_task(buttons(view, "Next ▶")[0].callback(first))
        await asyncio.sleep(0.01)
        two = asyncio.create_task(buttons(view, "Next ▶")[0].callback(second))
        await asyncio.gather(one, two)
        for press_, ids in ((first, range(4, 8)), (second, range(8, 12))):
            text, files = press_.edits[0]
            assert files == [f"id{n}.jpg" for n in ids]
            assert all(f"attachment://{name}" in text for name in files)

    asyncio.run(run())


def test_expired_view_is_greyed_out_and_forgotten():
    async def run():
        forgotten = []
        store = type(
            "Store", (), {"remove_message_tracking": lambda s, i: forgotten.append(i)}
        )()
        bot = type("Bot", (), {})()
        bot._connection = type("State", (), {"_view_store": store})()
        cog = type("Cog", (), {"songbirdapi": None, "bot": bot})()
        view = library.LibraryView(cog, [card(1)])
        assert view.timeout == 600
        view.render({})
        view.message = type("Message", (), {"id": 5})()
        view.interaction = Press()
        await view.on_timeout()
        assert view.is_finished() and forgotten == [5]
        assert all(i.disabled for i in view.walk_children() if isinstance(i, ui.Button))
        assert view.interaction.edits

    asyncio.run(run())
