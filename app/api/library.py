"""/library: browse and search songbird as cards with play buttons"""

import asyncio
import io
import logging
import re
from typing import Callable, List, Optional

from discord import ButtonStyle, File, Interaction, SeparatorSpacingSize, ui

from api import songbirdapi
from api.cards import clean

logger = logging.getLogger(__name__)

# discord allows 40 components in a message, a card with its divider takes 7
PAGE_SIZE = 4
VIEW_TIMEOUT = 600
MAX_QUERY = 80
# characters that fit beside the artwork, on a phone too
LINE_WIDTH = 34
EDITION = re.compile(
    r"\s*([(\[][^()\[\]]*(edition|remaster|deluxe|expanded|anniversary|soundtrack|bonus)"
    r"[^()\[\]]*[)\]]|- (single|ep)$)",
    re.IGNORECASE,
)


def shorten(text: str, width: int = LINE_WIDTH) -> str:
    """fits a line beside the artwork, keeping a short ending like (Live)"""
    if len(text) <= width:
        return text
    tail = ""
    ending = re.search(r"\s*[(\[][^()\[\]]*[)\]]$", text)
    if ending and len(ending.group().strip()) <= width // 2:
        tail = " " + ending.group().strip()
        text = text[: ending.start()]
    return text[: width - len(tail) - 1].rstrip(" -,:(") + "…" + tail


def short_album(album: str) -> str:
    """without the edition notes that make album names long"""
    name = EDITION.sub("", album).strip()
    return shorten(name or album, LINE_WIDTH - 7)


def _card_text(card: songbirdapi.Card) -> str:
    album = "" if card.album == "Unknown album" else short_album(card.album)
    extra = " · ".join(clean(p) for p in (album, card.date[:4]) if p) or "—"
    return (
        f"**{clean(shorten(card.name))}**\n"
        f"{clean(shorten(card.artist))}\n"
        f"-# {extra}"
    )


class SearchModal(ui.Modal):
    def __init__(self, view: "LibraryView", user_id: int):
        # a fixed id per user, so an abandoned box is replaced, not kept
        super().__init__(
            title="Search songbird",
            custom_id=f"songbird-search:{user_id}",
            timeout=VIEW_TIMEOUT,
        )
        self.view = view
        self.box = ui.InputText(
            label="Song, artist or album", max_length=MAX_QUERY, required=False
        )
        self.add_item(self.box)

    async def callback(self, interaction: Interaction):
        await interaction.response.defer()
        await self.view.refresh(
            interaction, lambda: self.view.search(self.box.value or "")
        )


class LibraryView(ui.DesignerView):
    def __init__(self, cog, catalogue: List[songbirdapi.Card], query: str = ""):
        super().__init__(timeout=VIEW_TIMEOUT, disable_on_timeout=False)
        self.cog = cog
        self.catalogue = catalogue
        self.by_artist = False
        # one redraw at a time, so a page and its artwork stay together
        self.redraw = asyncio.Lock()
        self.interaction: Optional[Interaction] = None
        self.search(query)

    def search(self, query: str):
        self.query = " ".join(query.split())[:MAX_QUERY].strip()
        self.cards = songbirdapi.filter_cards(self.catalogue, self.query)
        self.sort()

    def sort(self):
        order = songbirdapi.artist_order if self.by_artist else songbirdapi.title_order
        self.cards.sort(key=order)
        self.page = 0

    @property
    def pages(self) -> int:
        return max(1, (len(self.cards) + PAGE_SIZE - 1) // PAGE_SIZE)

    @property
    def visible(self) -> List[songbirdapi.Card]:
        return self.cards[self.page * PAGE_SIZE :][:PAGE_SIZE]

    async def build(self) -> List[File]:
        """lays out the current page, returning the artwork files it needs"""
        cards = self.visible
        cached = [c for c in cards if not c.art and c.art_cached]
        api = self.cog.songbirdapi
        images = await asyncio.gather(*(api.artwork(c.id) for c in cached))
        files, urls = [], {c.id: c.art for c in cards if c.art}
        for card, image in zip(cached, images):
            if image:
                files.append(File(io.BytesIO(image), filename=f"{card.id}.jpg"))
                urls[card.id] = f"attachment://{card.id}.jpg"
        self.render(urls, cards)
        return files

    async def refresh(self, interaction: Interaction, change: Callable[[], None]):
        """applies a change and redraws an already deferred interaction's message"""
        async with self.redraw:
            change()
            files = await self.build()
            await interaction.edit_original_response(
                view=self, files=files, attachments=[]
            )

    async def interaction_check(self, interaction: Interaction) -> bool:
        # the newest token can still edit the message when the buttons expire
        self.interaction = interaction
        return True

    async def on_timeout(self):
        """greys the buttons out and lets go of the view and its songs"""
        self.stop()
        self.disable_all_items()
        message = self.message
        try:
            if self.interaction:
                await self.interaction.edit_original_response(view=self)
        except Exception as e:
            logger.info(f"could not grey out library buttons: {type(e).__name__}")
        # py-cord keeps timed out views for good otherwise
        if message:
            store = self.cog.bot._connection._view_store
            store.remove_message_tracking(message.id)

    def render(self, urls: dict, cards: Optional[List[songbirdapi.Card]] = None):
        self.clear_items()
        total = f"{len(self.cards)} of {len(self.catalogue)} songs"
        heading = (
            f"🔍 {clean(self.query)} — {total}"
            if self.query
            else f"🎵 {len(self.catalogue)} songs"
        )
        box = ui.Container(ui.TextDisplay(f"### {heading}"))
        if not self.cards:
            box.add_item(ui.TextDisplay("no songs found"))
        for card in self.visible if cards is None else cards:
            box.add_item(ui.Separator(divider=True, spacing=SeparatorSpacingSize.large))
            text = ui.TextDisplay(_card_text(card))
            art = urls.get(card.id)
            box.add_item(ui.Section(text, accessory=ui.Thumbnail(art)) if art else text)
            box.add_item(
                ui.ActionRow(
                    self._button("▶ Play", ButtonStyle.primary, self._play(card, True)),
                    self._button(
                        "＋ Queue", ButtonStyle.secondary, self._play(card, False)
                    ),
                )
            )
        self.add_item(box)
        self.add_item(
            ui.ActionRow(
                self._button(
                    "◀ Prev", ButtonStyle.secondary, self._turn(-1), self.page == 0
                ),
                self._button(
                    f"{self.page + 1}/{self.pages}",
                    ButtonStyle.secondary,
                    self._turn(0),
                    True,
                ),
                self._button(
                    "Next ▶",
                    ButtonStyle.secondary,
                    self._turn(1),
                    self.page + 1 >= self.pages,
                ),
            )
        )
        tools = [
            self._button("🔍 Search", ButtonStyle.success, self._open_search),
            self._button(
                "Sort: artist" if self.by_artist else "Sort: title",
                ButtonStyle.secondary,
                self._toggle_sort,
            ),
        ]
        if self.query:
            tools.append(
                self._button("✕ All songs", ButtonStyle.secondary, self._clear)
            )
        self.add_item(ui.ActionRow(*tools))

    async def _open_search(self, interaction: Interaction):
        await interaction.response.send_modal(SearchModal(self, interaction.user.id))

    async def _toggle_sort(self, interaction: Interaction):
        def toggle():
            self.by_artist = not self.by_artist
            self.sort()

        await interaction.response.defer()
        await self.refresh(interaction, toggle)

    async def _clear(self, interaction: Interaction):
        await interaction.response.defer()
        await self.refresh(interaction, lambda: self.search(""))

    def _button(self, label, style, callback, disabled=False):
        button = ui.Button(label=label, style=style, disabled=disabled)
        button.callback = callback
        return button

    def _turn(self, step: int):
        async def callback(interaction: Interaction):
            def turn():
                self.page = min(max(self.page + step, 0), self.pages - 1)

            await interaction.response.defer()
            await self.refresh(interaction, turn)

        return callback

    def _play(self, card: songbirdapi.Card, now: bool):
        async def callback(interaction: Interaction):
            logger.info(f"library button: song={card.id} now={now}")
            ctx = await self.cog.bot.get_application_context(interaction)
            await self.cog.play_card(ctx, card, now)

        return callback
