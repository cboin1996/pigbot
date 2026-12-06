# pigbot

Discord bot playground written in python as practice for docker and python.

## Features

- Music player via [songbird](https://github.com/cboin1996/songbirdcore)
- Dalle-mini interface compatible with fastAPI dalle server [dalle-ays](https://github.com/cboin1996/dalle-ays)
  - Image generation via text
  - Model downloading/loading of any dalle-mini and vqgan models
  - Image search
- Minecraft serverstatus updates:
  - Players joined/left detection
  - Server status
  - Automatic IP change detection
  - Notifications for server downtime

Author: Christian Boin

## Configuration

Note any env vars with a `None` default value are needed to run the server.

| Variable                                           | Default     | Type      | Description                                        |
| -------------------------------------------------- | ----------- | --------- | -------------------------------------------------- |
| PIGBOT_TOKEN                                       |             | str       | discord bot api token                              |
| PIGBOT_MINECRAFT_SERVER_IP                         |             | str       | ip of the minecraft server                         |
| PIGBOT_MINECRAFT_SERVER_PORT                       | 25565       | int       | port of the minecraft server                       |
| PIGBOT_MINECRAFT_RUNNING_ON_SERVER                 | False       | bool      | enable when running pigbot and mc on the same pc   |
| PIGBOT_DISCORD_CHANNELS                            |             | List[str] | channel ids to post messages too within the server |
| PIGBOT_FAILED_QUERY_LIMIT                          | 3           | int       | number of failed queries before notifying admin    |
| PIGBOT_MINECRAFT_ADMIN_UNAME                       |             | str       | admin dev username (copied as id from discord)     |
| PIGBOT_LOG_FAILED_QUERIES                          | False       | bool      | log failed queries to chat                         |
| PIGBOT_MINECRAFT_ENABLE                            | True        | bool      | enable minecraft api                               |
| PIGBOT_MINECRAFT_ONLINE_CHECK_ENABLE               | True        | bool      | enable checks for the server being online          |
| PIGBOT_MINECRAFT_LOCAL_SERVER_IP_DETECTION_ENABLED | False       | bool      | enable auto-detection of ip changes for the server |
| DALLE_ENABLE                                       | True        | bool      | enable dalle-ays api                               |
| PIGBOT_DALLE_IP                                    | "localhost" | str       | ip of dalle-ays server                             |
| PIGBOT_DALLE_PORT                                  | 8000        | int       | port of dalle-ays                                  |
| PIGBOT_DALLE_MAX_NUMBER_OF_IMAGES                  | 2           | int       | number of images to return by default for dalle    |
| PIGBOT_SONGBIRD_ENABLE                             | True        | bool      | whether to enable songbird api                     |
| PIGBOT_SONGBIRDAPI_URL                             | ""          | str       | songbirdapi base url, without `/v1`                |
| PIGBOT_SONGBIRDAPI_USERNAME                        | ""          | str       | songbirdapi account for pigbot                     |
| PIGBOT_SONGBIRDAPI_PASSWORD                        | ""          | str       | password of that account                           |

## Songbird library search

When the three `PIGBOT_SONGBIRDAPI_*` variables are set, pigbot can browse and stream the
shared songs of a [songbirdapi](https://github.com/cboin1996/songbirdapi) library. Pigbot only reads.

- `/library` shows shared songs as cards with art, search, sorting and buttons, visible only
  to you. **Play** skips whatever is on for everyone; **Queue** adds to the back.
- `/play search:` lists nothing until you type, then pigbot's downloads (💾) followed by
  songbird songs (🎵, from two letters), which are streamed.

YouTube, Vimeo and SoundCloud links (`youtu.be` included) get the same card, with or without
songbird. Pigbot asks that site's oEmbed endpoint for the title and thumbnail, and the card
replaces Discord's inline player. Other links and plain text are refused.

- Create a **dedicated, non-admin** user for pigbot. songbirdapi caps sessions per user, so a
  shared account would sign your other devices out.
- Only shared songs are listed, and everyone in your Discord server can play them.
- Anyone who adds the bot to their server gets this too: turn off "Public Bot" in the Discord
  developer portal.
- With docker, env file values are taken literally: don't quote them.
- `make run` needs `app/downloads/` owned by you (`sudo chown -R $USER app/downloads`).
- Use `https` outside a trusted network. The short-lived access token is visible in the
  container's process list while ffmpeg streams.

## Development

Setup your environment:

```bash
make setup
```

Run locally (loads env from `<ENV>.env`):

```bash
ENV=dev make run-local
```

Run tests:

```bash
make test
```

Lint:

```bash
make lint
```

### Docker

Build the image:

```bash
make build
```

Run (loads env from `<ENV>.env`, mounts `app/downloads/` for shared song cache, runs as your user so it can write there):

```bash
ENV=dev make run
```

Build and run:

```bash
ENV=dev make dev
```

### Configuring a custom bot with permissions

In [discord developer portal](https://discord.com/developers/applications), set the following under Oauth2 generator

- Scope
  - bot
  - applications.commands
- Bot Permissions
  - Manage Channels
  - Read Messages/View Channels
  - Send Messages
  - Send Messages in Threads
  - Embed Links
  - Attach Files
  - Read Message History
  - Mention Everyone
  - Use Slash Commands
  - Connect
  - Speak
