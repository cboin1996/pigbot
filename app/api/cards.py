"""how the songbird cog's messages look"""

import dataclasses
from typing import Optional

from discord import Colour, Embed
from discord.utils import escape_markdown, escape_mentions

# songbirdweb's sky blue
SKY = Colour(0x0EA5E9)
GREEN = Colour(0x22C55E)
AMBER = Colour(0xF59E0B)
RED = Colour(0xEF4444)


def clean(text: str) -> str:
    """text from outside discord: no markdown, masked links or mentions"""
    text = escape_mentions(escape_markdown(text.replace("](", "] (")))
    # a leading "#" would make a heading
    return f"\\{text}" if text.startswith("#") else text


@dataclasses.dataclass
class Track:
    """what a card shows about a song, already cleaned"""

    title: str
    line: str = ""
    footer: str = ""
    link: Optional[str] = None
    art_url: Optional[str] = None
    art: Optional[bytes] = None
    art_name: str = "art.jpg"


def notice(text: str, colour: Colour = SKY) -> Embed:
    return Embed(description=text, colour=colour)


def song(heading: str, track: Track, colour: Colour, extra: str = "") -> Embed:
    body = "\n\n".join(p for p in (track.line, extra) if p)
    embed = Embed(
        title=track.title[:256],
        description=body[:4096] or None,
        url=track.link,
        colour=colour,
    )
    embed.set_author(name=heading)
    if track.footer:
        embed.set_footer(text=track.footer)
    if track.art:
        embed.set_thumbnail(url=f"attachment://{track.art_name}")
    elif track.art_url:
        embed.set_thumbnail(url=track.art_url)
    return embed
