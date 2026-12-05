# Game Tracker Discord Bot

A lightweight Discord bot for Indian gamers that tracks:

1. **Epic Games Store** giveaways (free now and free next), queried for India.
2. **PC game deals** from IsThereAnyDeal with **verified Indian (INR) pricing**, with CheapShark as a fallback.
3. **Xbox Game Pass** games being added, leaving and announced, parsed from official Xbox Wire posts.
4. A **music player**: `/play` a YouTube, Spotify, Apple Music, SoundCloud, Deezer or Tidal link (or just a song name) and it plays in your voice channel, with a Now Playing card that shows the song's artwork, the playlist or album cover, a progress bar and control buttons.

It posts rich embeds to channels you choose, never posts the same thing twice, reminds you 7 and 2 days before games leave Game Pass, and answers slash commands on demand.

## Data accuracy rules

These are enforced in code and covered by tests.

* **INR is never invented, and an "INR" label is not trusted on its own.** Testing ITAD with a live key showed that for India it labels *every* price INR, but for shops without Indian pricing (GOG, Humble, Fanatical, GamesPlanet and others) it converts the USD price at a fixed rate (exactly ₹92.40 per dollar). So a price counts as an Indian store price only when it comes from a shop verified to sell natively in INR (Steam, Epic Games Store, Microsoft Store) and its regular price is whole rupees. Steam prices were cross-checked against Steam's own India store and matched exactly. For converted figures the bot shows *"unavailable"* with no amount at all. Each price carries its currency code all the way to the embed, so a USD amount cannot be rendered with a rupee sign either.
* **CheapShark is USD-only.** Its API has no country or currency option (verified against the live API). When ITAD has no INR price, CheapShark is checked, but its price can only ever appear as a clearly labelled *"US store reference (USD, not converted)"* while the INR price is shown as **unavailable**. Set `SHOW_USD_REFERENCE=false` to hide even that.
* **Epic "free" is computed, not assumed.** The promotions endpoint also returns ordinary 20% to 70% sales and free-to-play titles, all tagged `freegames`. A game counts as a giveaway only when an offer has `discountPercentage == 0` (Epic's field is the share of the price you still pay), and as *free now* only when the live price is also 0. Free-to-play titles are skipped unless `EPIC_INCLUDE_FREE_TO_PLAY=true`.
* **Only explicit Game Pass news counts.** Articles must say "Game Pass" in the title or be tagged *Xbox Game Pass* by Xbox. Individual games are extracted only from "Coming to Xbox Game Pass" posts and only from recognised sections (*Available Today*, *In Case You Missed It*, *Coming Soon*, *Coming to Game Pass Essential*, *Leaving <date>*). *Game Updates*, *In-Game Benefits* and *Free Play Days* never create catalogue entries.
* **Every notification links its source** (store page, deal link or Xbox Wire article).
* **Game Pass cover art** in `/gamepass` lists comes from the Microsoft Store catalog (which covers console-only games too), then IsThereAnyDeal, accepting exact title matches only, so a wrong game's picture is never shown. The Microsoft title search is not a documented public API; if it stops working, lists fall back to ITAD art or no picture.

## Commands

Discord does not allow a command to be both runnable on its own and have subcommands, so the default views are explicit subcommands (`/epic free` rather than a bare `/epic`).

| Command | What it does |
| :--- | :--- |
| `/help` | List commands |
| `/status` | Bot health, last successful sync, last error and next run per source |
| `/epic free` | Games free on Epic right now |
| `/epic upcoming` | Games that will be free next |
| `/deals latest` | Current deals, verified INR prices first |
| `/deals search <game>` | Best Indian price for a game across stores |
| `/deals top <limit>` | Biggest discounts (1 to 25) |
| `/gamepass recent` | Latest Game Pass announcements |
| `/gamepass added` | Games added in the last 30 days, each with a small cover thumbnail |
| `/gamepass leaving` | Announced departures, soonest first |
| `/gamepass upcoming` | Games announced for a future date |
| `/setup here [feed]` | Post all updates (or one feed) in the channel you run it in (Manage Server) |
| `/setup channel <feed> <channel>` | Choose where a single feed posts (Manage Server) |
| `/setup disable <feed>` | Stop a feed, or all of them (Manage Server) |
| `/setup reminders <on/off>` | 7-day and 2-day departure reminders (Manage Server) |
| `/setup view` | Show this server's configuration |
| `/setup preview` | Privately preview what each kind of automatic update looks like |
| `/play <link or song>` | Play a song, album or playlist in your voice channel (see "Music player" below) |
| `/pause`, `/resume`, `/skip`, `/stop` | Control playback; `/stop` also clears the queue and leaves |
| `/queue`, `/nowplaying` | See what is playing and what comes next |
| `/loop [off/song/queue]`, `/shuffle`, `/remove <number>` | Change the queue |

Automatic updates are easy to tell apart: **Epic freebies** have a gold stripe, a "🎁 EPIC GAMES" header and a big banner; **deals** have a blue stripe, a "🏷️ STEAM DEAL" header (or the store's name) and a compact card with the price first; **Xbox Game Pass** posts all have a green stripe, a "🎮 XBOX GAME PASS" header, then one card per game with a small cover (posts wait up to 10 minutes for new covers to be looked up). Every command reply is private: only the person who ran the command sees it ("Only you can see this"), so lookups never clutter a channel. The automatic updates are still posted publicly in the channel chosen with `/setup`. Multi-result commands are paginated with buttons. Feeds: *Epic Games freebies*, *PC game deals*, *Game Pass: games added*, *Game Pass: games leaving* (reminders go here too), *Game Pass: upcoming games*.

## Setup

### 1. Create the Discord application

1. Go to <https://discord.com/developers/applications>, create an application, open **Bot** and click **Reset Token**. This is `DISCORD_TOKEN`.
2. No privileged intents are needed.
3. Invite the bot with the `bot` and `applications.commands` scopes and these permissions: View Channels, Send Messages, Embed Links, Manage Webhooks, and Connect and Speak for music (permission integer `540036096`):

   `https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot+applications.commands&permissions=540036096`

   Manage Webhooks lets the bot remember each server's `/setup` choices inside Discord and post in read-only announcement channels (see "Where settings are kept" below). The bot doesn't need Administrator.
4. So the **Add App** button on the bot's profile works too, open **Installation** in the Developer Portal and, under **Default Install Settings > Guild Install**, add the `bot` scope next to `applications.commands` and the same four permissions. Without the `bot` scope, that button adds only the slash commands, and the bot cannot post in that server (`/setup` then explains this). **User Install** ("Add to My Apps") is optional: it lets people use the lookup commands, such as `/epic free` and `/deals search`, in DMs and other servers, but never posts feeds; `/setup` is not offered there.

### 2. Get an IsThereAnyDeal API key

Register an app at <https://isthereanydeal.com/apps/my/> and copy its API key into `ITAD_API_KEY`. Without it the bot still runs, but deals come only from CheapShark (USD), so it can show no INR prices and auto-posts no deals.

### 3. Configure

```bash
cp .env.example .env    # then edit .env
```

All settings are documented in [.env.example](.env.example). Secrets are read only from the environment.

### 4a. Run with Docker (recommended)

```bash
docker compose up -d --build
docker compose logs -f
```

The SQLite database lives in `./data` on the host. The container runs as a non-root user and has a health check based on a heartbeat file the scheduler writes every minute.

### 4b. Run locally

Python 3.11 or newer.

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m gamebot
```

The music player needs FFmpeg. Locally it uses the copy bundled with `imageio-ffmpeg` (installed by `requirements-dev.txt`) unless `ffmpeg` is on your PATH or `FFMPEG_PATH` points to one; the Docker image installs it. Deno, the JavaScript runtime yt-dlp needs for YouTube, is installed from PyPI by `requirements.txt`.

### 4c. Deploy on Render's free plan

[render.yaml](render.yaml) is a Blueprint for Render's **free** plan, in the Singapore region (closest to India). The free plan has three limits that would normally break a Discord bot; the bot handles each one:

| Free-plan limit | What the bot does |
| :--- | :--- |
| Only web services are free | Serves a health page at `/healthz` on `$PORT`; Render watches it and restarts the bot if it stays unhealthy for a minute |
| The service sleeps after 15 minutes without incoming traffic (the bot's own Discord connection does not count) | `KEEP_ALIVE=true` makes it request its own public URL every 10 minutes |
| Files, including the SQLite database, are wiped on every deploy, restart or sleep, and Render may restart free services at any time | Each server's `/setup` choices are stored in Discord itself and read back on start (see "Where settings are kept"). `EPHEMERAL_STORAGE=true` makes the first sync after a restart record what already exists instead of posting it again |

**Steps**

1. In the Render Dashboard choose **New > Blueprint** and connect this GitHub repository.
2. Render asks for `DISCORD_TOKEN` and `ITAD_API_KEY` (or import your `.env` file in the service's **Environment** tab; that is safe, because `.env.example` keeps the free-plan switches commented out so an import cannot turn them off).
3. Apply. The logs should show `Health server listening`, `Logged in as ...` and one `Sync ... ok` line per source.
4. **Stop any other copy of the bot**, such as the one on your PC. Two copies with the same token would both answer commands and both post every update.
5. In Discord, run `/setup here` in the channel that should get the updates.

**Adding the bot to more servers:** invite it with the same link and run `/setup here` in a channel there. Nothing to change on Render, no restart. A new server receives news from then on, not past posts.

**What to expect on the free plan**

* **750 free hours a month**, which covers one service running all month. Don't run other free services in the same Render workspace, or the hours run out and Render suspends them all until the next month.
* **Short gaps.** Each deploy or restart takes the bot offline for about a minute. An update that appears and disappears entirely within that gap is missed. After a restart the bot posts only news that appears from then on.
* **No price history across restarts.** Deal tracking starts fresh after each restart; that only affects the "lowest ever" note, which comes from IsThereAnyDeal anyway.
* Optional extra safety: a free uptime monitor (any service that requests a URL every few minutes) pointed at `https://<your-service>.onrender.com/healthz` would wake the bot if Render ever puts it to sleep despite the keep-alive.

**For fully persistent hosting**, use a paid Render Background Worker with a persistent disk instead: in `render.yaml` change `type` to `worker`, `plan` to `0.5c-512mb`, remove `healthCheckPath`, `EPHEMERAL_STORAGE` and `KEEP_ALIVE`, and add a disk (`disk: {name: revenant-data, mountPath: /data, sizeGB: 1}`). Or run `docker compose up -d` on any always-on machine.

### 5. Point the feeds at channels

In your server, run `/setup here` in the channel that should get every update. To split feeds across channels, use `/setup here feed:<feed>` in each channel, or `/setup channel`. `/setup view` shows the result. The bot checks it can post in a channel before saving it.

### Where settings are kept

Each server's `/setup` choices are saved in the database **and** in Discord itself: for every channel that receives updates, the bot keeps one webhook there named after its feeds, for example `REVENANT feeds: epic deals added leaving upcoming`. On start, and when it joins a server, the bot reads these back, so settings survive hosts that wipe the database (Render's free plan) and moving the bot to another host. Deleting a channel deletes its webhook and therefore its setting.

The same webhook is how updates are posted (with the bot's name and avatar). Webhooks can post in channels that are read-only for members, so `/setup here` works in an announcement channel **without anyone editing channel permissions**: the bot only needs to be able to see the channel. Without Manage Webhooks the bot posts as itself instead, which needs Send Messages and Embed Links in the channel, and on hosts that wipe storage `/setup` then lasts only until the next restart (`/setup view` says so). If a webhook is deleted by hand, the bot falls back to posting as itself.

Only people with **Manage Server** can add a bot to a server (a Discord rule) or use `/setup`. A server owner can let other roles use `/setup` under Server Settings > Integrations > REVENANT.

Channels can also be set with environment variables (`ALL_FEEDS_CHANNEL_IDS`, or `EPIC_CHANNEL_ID` and friends, each taking comma-separated IDs, one channel per server). They are applied after the stored settings, so they take priority; leave them empty to manage everything with `/setup`.

## Checking the sources without Discord

`--dry-run` runs every integration and service once against the live APIs, using a throwaway database, and prints exactly what would be posted. It needs no Discord token.

```bash
python -m gamebot --dry-run                  # all sources
python -m gamebot --dry-run --source deals   # just one
python -m gamebot --dry-run --db test.sqlite3  # keep state between runs to see de-duplication
```

Use it after adding your ITAD key: the deals line reports how many deals carry verified INR prices for your `DEALS_SHOPS`.

## Architecture

```
gamebot/
  config.py            Settings from environment variables
  http.py              Shared aiohttp client: retries, exponential backoff, Retry-After, per-host throttling
  models.py            Money (minor units + currency), EpicFreeGame, Deal, PriceQuote, GamePass models
  integrations/        One module per upstream API. Fetch + parse only, no DB or Discord.
    epic.py            freeGamesPromotions (India)
    itad.py            IsThereAnyDeal v2 (header auth, country=IN)
    cheapshark.py      CheapShark (USD reference only)
    xbox.py            Xbox Wire RSS + wave article parser
  services/            Sync logic: diff against the DB, deduplicate, queue notifications
    epic_service.py
    deals_service.py   INR verification, CheapShark fallback, announcement rules
    gamepass_service.py  Ingestion, upcoming-to-added promotion, departure reminders
  db/
    database.py        aiosqlite connection, transactions, migration runner
    repository.py      All SQL
    migrations/        Versioned .sql files
  scheduler.py         One asyncio task per job, overlap lock + SQLite lease, status recording
  discord_ui/
    bot.py             Wires everything together
    notifier.py        Delivers the outbox to every configured guild
    embeds.py          Model to embed rendering
    pagination.py      Button paginator
    cogs/              Slash commands (music.py: /play and friends)
  music/
    sources.py         Links and song names to tracks with artwork (Spotify, Apple Music, Deezer, Tidal, yt-dlp sites)
    ytdl.py            yt-dlp in a worker thread, with Deno for YouTube's challenges
    audio.py           Finds playable audio (YouTube match by length and title, SoundCloud fallback), FFmpeg options
    queue.py           Queue, loop modes, shuffle (no Discord code)
    player.py          Voice connection, playback loop, Now Playing card, idle exit
    views.py           Now Playing card, buttons, queue pages
```

### How an update reaches Discord

```
scheduler ──> service.sync() ──> integration (HTTP) ──> parse to models
                   │
                   ├── upsert state tables (games, deals, price_history, entries)
                   └── INSERT OR IGNORE into notifications (outbox)
                                          │
notifier.dispatch_pending() <─────────────┘
   ├── groups related items (e.g. all games from one Xbox post) into one message
   ├── sends to each guild's configured channel (mentions disabled)
   └── records each delivery in notification_deliveries
```

**De-duplication** is a `UNIQUE (kind, dedup_key)` constraint on the outbox. Keys are chosen per source:

* Epic: offer id plus promotion start, so one game can be announced again in a later giveaway, and a giveaway gets at most one "coming soon" and one "free now" post.
* Deals: announced again only if the price drops below the last announced price, or after `DEALS_REANNOUNCE_DAYS`.
* Game Pass: a game counts as already known if the same normalised title is in the same category within 45 days, so the same game listed in two posts is posted once. Recent posts are rescanned each sync so edits are picked up, and moved release dates are followed.

**Reliability**

* Each source runs in its own task; one failing never blocks the others or slash commands. HTML and RSS parsing runs in a worker thread.
* HTTP retries network errors, timeouts, 429 and 5xx with exponential backoff and jitter, honouring `Retry-After`. Other 4xx errors fail fast.
* Requests to each host are spaced out (ITAD at most 2.5 per second against a documented limit of 1000 per 5 minutes).
* A job never overlaps itself: an in-process lock plus a 15-minute lease row in SQLite, so even two processes sharing one database will not run the same job at once.
* Delivery is crash-safe: a restart resumes undelivered notifications and skips guilds that already got them. Missing permissions or deleted channels are recorded and not retried; transient Discord errors are retried up to 5 times.
* Every sync records its duration, result or error and consecutive failures, shown in `/status`.

**First start** does not flood channels with old news: Game Pass posts older than `GAMEPASS_NOTIFY_MAX_AGE_HOURS` are stored silently, but their future dates still produce "now available" posts and departure reminders. Current Epic giveaways are announced immediately.

## Database and migrations

SQLite in WAL mode. Migrations in `gamebot/db/migrations/NNNN_name.sql` run automatically at startup, each in its own transaction, tracked with `PRAGMA user_version`. To change the schema, add the next numbered file; never edit an applied one.

Tables: `guild_settings`, `epic_giveaways`, `deals`, `price_history`, `gamepass_articles`, `gamepass_entries`, `notifications`, `notification_deliveries`, `sync_status`, `job_locks`.

Back up by copying `data/gamebot.sqlite3` while the bot is stopped, or with `sqlite3 data/gamebot.sqlite3 ".backup backup.sqlite3"` while it runs.

## Tests

```bash
pytest
```

The suite runs offline. Parsers are tested against real responses captured from the live APIs on 30 Nov 2026 (`tests/fixtures/`), including four Game Pass wave posts with different layouts. The ITAD fixture follows ITAD's documented schema and reproduces the cases seen in live India data (native Steam INR, a GOG price converted to "INR", untyped soundtracks). Services are tested with fake clients and an in-memory database; the HTTP client against a local test server; delivery with fake Discord channels.

## Music player

`/play` joins your voice channel and posts a **Now Playing card** in the channel you used it in (or the voice channel's chat if it can't post there). The card shows the song's artwork large, the playlist or album cover in the corner, the artist, a progress bar that updates every 15 seconds, what's up next, and buttons for pause, skip, stop, loop, shuffle and the queue. Only people in the bot's voice channel can use the buttons. Confirmations such as "added to queue" are private like every other command reply.

| Link | What happens |
| :--- | :--- |
| YouTube, YouTube Music, SoundCloud, Bandcamp and most media sites | Streamed directly with yt-dlp |
| Spotify, Apple Music, Deezer, Tidal | Title, artist, length and artwork are read from the service; the same song is then played from YouTube. These services encrypt their audio, so no bot can stream it directly |
| Amazon Music | Refused with a message: its pages expose no song data. Type the song name instead |
| Plain text | Searched on YouTube |

Audio only ever comes from YouTube, or from the link you pasted (a SoundCloud link plays from SoundCloud); nothing is swapped in from other services. For Spotify, Apple Music, Deezer and Tidal songs the bot first looks in YouTube Music's catalogue of official recordings and checks the length; otherwise it picks the YouTube upload whose length is closest to the original and whose title fits, avoiding live, cover, remix, slowed and similar versions unless the original title asks for them. Up to 100 songs are taken from one link and the queue holds 500. YouTube audio is passed to Discord without re-encoding, which keeps CPU use low on small hosts.

YouTube links only start working about 5 seconds after they are issued, so the first song takes a few seconds to start; the next song is prepared while the current one plays. The bot leaves after `MUSIC_IDLE_MINUTES` (default 5) with nothing playing, or 2 minutes after everyone else leaves the channel.

About 90 seconds after starting, the bot checks that it can find a song on YouTube and that FFmpeg can read it. The result is under `music.self_test` in `/healthz`, along with the last playback problem, so you can check a deployment without its logs.

### The Now Playing card

Each song gets one landscape player card (Discord's newer message layout): a banner image with the song's artwork, title, artist and the playlist's own cover, then a live progress bar, what's up next, the queue length and who asked for it, then player buttons (shuffle, pause or resume, skip, loop, stop, and the queue). The buttons keep working on cards posted before a restart. The banner is drawn once per song with Pillow (`gamebot/music/card.py`), for the next song in the rationed helper process, so it costs the playing song nothing; the progress bar is text and updates every 15 seconds. Fonts are bundled in `gamebot/music/fonts` (Noto Sans and Noto Sans Devanagari, SIL Open Font License). Titles the fonts can't draw (Japanese, emoji, or Hindi without text shaping) are written as Discord text under the banner instead. `music.card.hindi_text_shaping` in `/healthz` shows whether Hindi is drawn on the banner.

### Smooth audio on a small CPU

Render's free plan gives the bot 0.15 of a CPU core. Playing a song needs about 2% of a core, but preparing the next one takes about 2 seconds of CPU, and when the bot did that itself the host froze it many times a second, so every song stuttered from about 15 to 32 seconds in. The next song is therefore prepared in a separate helper process (`gamebot/music/extract_worker.py`), and while music plays the bot lets that helper run only in short slices (6 ms of every 100 ms) by pausing and resuming it, which keeps the total under the limit. The helper runs at full speed when nothing is playing. `music.helper` in `/healthz` shows how long it was rationed, `music.cpu` how often the host paused the bot, and each session's `send_timing` the gaps between audio packets. FFmpeg also reads each song at most 1.2 times faster than real time after a 1-second head start, so a song's start no longer arrives as one burst of work. YouTube audio is requested from YouTube's visionos app first, which gives the best Opus stream without a JavaScript challenge; `music.youtube.served_by` counts which app served each song and `re_encoded` how many came as AAC.

### When YouTube cuts a stream

Through a shared address YouTube occasionally refuses a song's audio partway through (FFmpeg gets a 403 when it reconnects). If a song's audio stops more than 10 seconds before its end and nobody skipped it, the bot gets a fresh link and continues from the same point (up to 3 times per song), so you hear a short pause instead of the song ending. A 403 while looking a song up is treated as a refusal of that YouTube app and the next app is tried, and a search that is refused or stalls is tried once more. `music.recent_problems` in `/healthz` lists the last 10 problems with their time and error text (video ids and links removed).

### YouTube on cloud hosts (Cloudflare WARP)

YouTube answers data-center addresses such as Render's with "Sign in to confirm you're not a bot". No Google account is used to get around this. Instead the Docker image includes two open-source tools, [wgcf](https://github.com/ViRb3/wgcf) and [wireproxy](https://github.com/windtf/wireproxy) (pinned versions, checked against their published SHA-256), and at start the bot:

1. registers an anonymous Cloudflare WARP device (no email or login; this accepts Cloudflare's terms for that device),
2. sends YouTube traffic out of **one exit at a time, IPv6 or IPv4**. YouTube ties each audio link to the address that requested it, so lookups and audio must leave from the same address. Which exit YouTube accepts depends on the Cloudflare location: in testing it accepted IPv6 and refused IPv4 through Manchester, but refused IPv6 through Singapore, and through Frankfurt (where the bot runs now) it refused IPv6 on 2 Dec and right after the restarts on 4 and 5 Dec while accepting IPv4. The tunnel starts on IPv4 (`WARP_EXIT=ipv6` to start on IPv6) and switches to the other exit by itself when YouTube refuses the current one; a refused exit is skipped for 30 minutes,
3. runs the tunnel as a proxy that only the bot itself can reach (127.0.0.1), restarting it if it stops.

Only YouTube lookups and YouTube audio use it; Discord, the game feeds and Spotify/Apple lookups stay direct. Each audio link is tried before playing, and if YouTube refuses it the bot asks again as other YouTube apps (iOS, TV, mobile web). If YouTube refuses the server outright, the player stops with a message and YouTube is left alone for 5 minutes.

`music.warp` in `/healthz` shows whether the tunnel runs, which exit and Cloudflare location it uses, and which exits YouTube refused recently; `music.youtube` counts songs another app rescued. Set `YOUTUBE_WARP=off` to go direct. Without the tools (a local run outside Docker) the tunnel is skipped automatically, which is fine on a home connection.

## Known limitations

* **The list of INR-native shops is maintained by hand** (`NATIVE_INR_SHOPS` in `gamebot/integrations/itad.py`). It was derived from live data on 30 Nov 2026. If another store launches real Indian pricing, add its ITAD shop ID there after checking that its INR to USD ratios vary per game instead of sitting on one exchange rate. Until then, that store's prices show as unavailable, which is the safe failure.
* **Deals are ordered by ITAD's `rank` sort** (most popular games first). It is accepted by the API but not in ITAD's documented examples, so if ITAD ever rejects it the bot logs a warning and falls back to the default order. Set `DEALS_SORT=default` to opt out.
* **The Game Pass parser depends on Xbox Wire's article layout**, which has been stable from July to November 2026. If Xbox changes it, posts will still appear under `/gamepass recent` but individual games may not be extracted until the parser is updated. `/status` and the logs show the number of catalogue posts found.
* Game Pass dates come without a year or time; the year is inferred from the post date and the day is evaluated in `TIMEZONE`.
* **Music depends on YouTube accepting one of WARP's exits at the bot's location.** Through Manchester it accepted the IPv6 exit (30 Nov 2026); through Singapore it refused the IPv6 one, so the bot tries IPv4 there. YouTube could start refusing both. The player would then stop with a "YouTube is refusing this server" message (it never plays substitutes), and the remaining options are hosting the bot on a home connection or a paid residential proxy.
* **There is no volume command.** Audio is passed through without re-encoding to save CPU; each listener can set the bot's volume in Discord (right-click the bot, User Volume).
* Spotify playlist links give the first 50 songs (the most Spotify shares without an API key).
