"""stand-ins for the parts of discord the songbird cog touches"""

import asyncio
import sys

from api import songbird
from models import config


class Bot:
    loop = None


def make_cog(tmp_path, monkeypatch, client=None):
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    c = config.PigBotSettings(env="test", pigbot_token="t", _env_file=None)
    cog = songbird.Songbird(c, Bot())
    cog.songbirdapi = client
    return cog


class Source:
    def __init__(self, value):
        self.value = value
        self.cleaned = False

    def cleanup(self):
        self.cleaned = True


class Voice:
    """playing, paused or idle, like discord's voice client"""

    def __init__(self, state="idle"):
        self.state = state
        self.played = []
        self.connected = True

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.state == "playing"

    def is_paused(self):
        return self.state == "paused"

    def play(self, source, after):
        assert self.state == "idle", "played over another song"
        self.state = "playing"
        self.played.append(source.value)
        self.after = after

    def stop(self):
        self.state = "idle"


class Response:
    def __init__(self):
        self.done = False

    def is_done(self):
        return self.done


class Followup:
    def __init__(self):
        self.sent = []

    async def send(self, **kw):
        self.sent.append(kw)


class Author:
    voice = None


class Ctx:
    """an application context"""

    guild = None

    def __init__(self, voice=None):
        self.voice_client = voice
        self.author = Author()
        self.followup = Followup()
        self.interaction = type("Interaction", (), {})()
        self.interaction.response = Response()
        self.responded = []

    async def defer(self, **kw):
        self.interaction.response.done = True

    async def respond(self, **kw):
        self.responded.append(kw)

    @property
    def said(self):
        """the text of everything sent, in order of each route"""
        sent = self.responded + self.followup.sent
        return [
            m["embed"].author.name if m["embed"].author else m["embed"].description
            for m in sent
            if "embed" in m
        ]


def slow_sources(cog):
    """makes _get_source wait until the test releases that value"""
    gates = {}

    def gate(value):
        return gates.setdefault(value, asyncio.Event())

    async def source(value):
        await gate(value).wait()
        return Source(value)

    cog._get_source = source
    return gate
