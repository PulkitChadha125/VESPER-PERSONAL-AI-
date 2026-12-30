# Vesper

A private AI assistant for one person. It chats through Telegram and a web page using local
models in Ollama, searches the web, sends reminders, summarises the news and watches the laptop's
disk and memory.

- [Run it on Windows](#run-it-on-windows-development)
- [Web search](#web-search)
- [News](#news)
- [Add a model](#add-a-model)
- [Install it on Ubuntu](#install-it-on-ubuntu-production)
- [Open the web page on your phone](#open-the-web-page-on-your-phone)
- [Look after it](#look-after-it)

## Run it on Windows (development)

1. In Telegram, message **@BotFather**, send `/newbot` and copy the token. Make one bot for
   development and a second one for the Ubuntu laptop. Two copies cannot share a token.
2. Message **@userinfobot** to get your numeric Telegram ID.
3. In PowerShell, in this folder:

   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
   Copy-Item .env.example .env
   notepad .env
   ```

   Fill in the token and ID. To use the web page, also set `WEB_PASSWORD` (12 characters or more).
4. In a second window, open the tunnel to Ollama and leave it running:

   ```powershell
   ssh -N -L 11434:127.0.0.1:11434 <user>@<ubuntu-laptop>
   ```

   If it says the address is already in use, Ollama is running on Windows. Quit it from the
   system tray, or use `-L 11435:127.0.0.1:11434` and set
   `OLLAMA_BASE_URL=http://127.0.0.1:11435` in `.env`.
5. Start Vesper, then send `/status` to your dev bot:

   ```powershell
   .\.venv\Scripts\python.exe -m vesper.main
   ```

The web page is at <http://127.0.0.1:8765>. Stop Vesper with Ctrl+C.

Tests and style check:

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
```

## Web search

`/web weather in Delhi` searches, reads the best pages and answers with links. A link works too:
`/web summarise https://example.com`. On the web page, press the globe button before sending.
Messages that mention things like weather, news or prices also search by themselves. Set
`automatic: false` under `search:` in `config.yaml` to stop that.

Searches use SearXNG, a private search engine that runs in Docker next to Vesper. On Ubuntu it
starts with everything else. On Windows, start Docker Desktop, fill in `.env`, and then run:

```powershell
docker compose up -d searxng
```

The words you search for are sent to public search engines. Your chat history is not. Some
websites refuse automated readers, and Vesper then uses only the search result's short summary.

## News

An RSS link is an address where a news site lists its newest headlines in a form that programs can
read. Vesper reads the ones you list every morning and sends one summary. Add them in `config.yaml`:

```yaml
    feeds:
      - "https://www.thehindu.com/news/national/feeder/default.rss"
      - "https://feeds.bbci.co.uk/news/world/rss.xml"
      - "https://techcrunch.com/feed/"
```

To find more, search for a site's name plus "RSS".

## Add a model

1. On the Ubuntu laptop: `ollama pull <name>`
2. Add a block under `models:` in `config.yaml`:

   ```yaml
     coder:
       name: "<name>"
       description: "For programming questions"
       context: 4096
       timeout_seconds: 300
   ```
3. Restart Vesper.

`/coder` now works in Telegram and the model appears on the web page. The graphics card has 4 GB,
so a model larger than about 3 GB runs partly on the processor and is slower.

## Install it on Ubuntu (production)

You need Docker with the Compose plugin, and Ollama installed directly on Ubuntu.

1. Check that both are ready:

   ```bash
   docker compose version
   curl http://127.0.0.1:11434/api/tags
   ```

   The second command should list your models. If one is missing: `ollama pull <name>`
2. Copy this folder to the laptop, for example to `~/vesper`, without `.env`, `.venv` and `data`.
3. Create the settings file with the **production** token, and let only you read it:

   ```bash
   cd ~/vesper
   cp .env.example .env
   nano .env
   chmod 600 .env
   ```
4. Create the data folder. Vesper runs as user 1000 inside the container and must own it:

   ```bash
   mkdir -p data
   sudo chown 1000:1000 data
   ```
5. Build and start:

   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

   Look for `Vesper is running`. Ctrl+C leaves the log view and Vesper keeps running.
6. Make sure it starts after a reboot: `sudo systemctl enable docker ollama`

Leave Ollama on its default address, `127.0.0.1:11434`. Do not set `OLLAMA_HOST=0.0.0.0`.

## Open the web page on your phone

The page only listens on the laptop itself. Tailscale is a safe way to reach it: a private
network between your own devices, with HTTPS and no open ports on your router.

1. Install Tailscale on the laptop and the phone and sign in to the same account on both.
2. On the laptop: `sudo tailscale serve --bg 8765`
3. Open the `https://...ts.net` address it prints. To stop sharing: `sudo tailscale serve off`

Do not use `tailscale funnel` and do not set `host: "0.0.0.0"`. Funnel puts the page on the public
internet, and `0.0.0.0` sends your password over the network unencrypted.

## Look after it

Run these in `~/vesper`.

**Logs:** `docker compose logs --tail 100`

**Change settings:** edit `config.yaml`, then `docker compose restart`. After editing `.env`, use
`docker compose up -d` instead.

**Back up.** This is safe while Vesper is running:

```bash
docker compose exec vesper python -c "import sqlite3; a = sqlite3.connect('/app/data/vesper.db'); b = sqlite3.connect('/app/data/backup.db'); a.backup(b); b.close()"
mkdir -p backups
sudo cp data/backup.db backups/vesper-$(date +%F).db
cp config.yaml backups/config-$(date +%F).yaml
```

**Restore:**

```bash
docker compose down
sudo cp backups/vesper-2027-01-31.db data/vesper.db
sudo chown 1000:1000 data/vesper.db
docker compose up -d
```

**Update.** Back up first, and keep the old image so that you can go back:

```bash
docker tag vesper:latest vesper:previous
# copy the new files over the old ones, but keep .env, config.yaml and data
docker compose up -d --build
```

**Roll back:**

```bash
docker tag vesper:previous vesper:latest
docker compose up -d --no-build
```

If the old version then reports a database problem, restore the backup as well.
