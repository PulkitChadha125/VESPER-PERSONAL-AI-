# Vesper: self-hosted personal AI assistant

Vesper is a private Telegram bot for one user (Pulkit). It chats using small local Qwen models and runs scheduled tasks. It is developed on Windows and deployed with Docker on a home Ubuntu laptop.

## How to work on this project

- Build one phase at a time, in the order below. At the end of each phase, run the tests, show the real output, give the manual test steps, then **stop and wait for approval**.
- Before each phase, give a short plan listing the files you will add or change.
- Explain setup steps in simple, step-by-step language. Pulkit knows Python well but is newer to Linux administration.
- Keep dependencies minimal. Ask before adding any package not listed here.
- Do not say something works unless you ran it. List anything you could not test.
- Do not deploy, push to a remote, or touch the Ubuntu laptop unless asked.

## Environments

| | Development | Production |
|---|---|---|
| Machine | Windows PC | ASUS FX505DT, Ubuntu 26.04 |
| Runs as | Python virtual environment | Docker Compose |
| Hardware | n/a | Ryzen 5, 16 GB RAM, GTX 1650 with 4 GB VRAM (confirm with `nvidia-smi`) |
| Telegram bot | Separate **dev** bot token | **Production** bot token |

Use two bot tokens. Telegram allows only one polling process per token, so sharing one makes the two copies conflict.

Ollama is installed directly on Ubuntu, **not** in Docker. It must stay on `127.0.0.1:11434` and never be exposed to the internet. To use it from Windows during development, open an SSH tunnel:

```
ssh -L 11434:127.0.0.1:11434 <user>@<ubuntu-laptop>
```

## Architecture

```
Telegram (phone / laptop)
        |  long polling, so no open ports
        v
Vesper (Python, Docker)
  |- owner check
  |- commands and chat
  |- model router ------> Ollama on Ubuntu (Qwen 4B / 2B)
  |- scheduler
  |- fixed list of tasks
  '- SQLite (chat history, settings, reminders, task runs)
```

**Main rule:** Python code does the work. The model only chats, summarises, or picks from a fixed list of actions. It never runs commands or code.

Vesper also has its own web page (`web.py` and `static/`), added at Pulkit's request. It shares chat
history, model choice and reminders with Telegram through `assistant.py`. It uses only the standard
library, listens on `127.0.0.1`, needs `WEB_PASSWORD`, and is reached from a phone over Tailscale.

`internet.py` gives Vesper web search and page reading, also at Pulkit's request. Python chooses the
search words and pages, and the model only reads the text. Searches go to a SearXNG container on
`127.0.0.1:8888`. Pages on private addresses are never opened, including after a redirect.

## Tech stack

- Python 3.12
- `python-telegram-bot[job-queue]` for the bot and scheduler
- `httpx` for Ollama and web requests
- `pydantic`, `pydantic-settings`, `PyYAML` for configuration
- `feedparser` for RSS, `psutil` for system health
- `tzdata`, because Windows has no built-in time zone database
- `sqlite3` from the standard library
- `pytest`, `pytest-asyncio`, `ruff` for development only

No LangChain, vector database, Redis, Celery or web framework in version 1.

## Project structure

```
vesper/
|- CLAUDE.md
|- README.md
|- pyproject.toml
|- .env.example
|- .gitignore
|- .dockerignore
|- config.yaml
|- Dockerfile
|- docker-compose.yml
|- src/vesper/
|  |- main.py          # starts the app
|  |- config.py        # loads and checks .env and config.yaml
|  |- assistant.py     # chat and reminders, shared by Telegram and the web page
|  |- bot.py           # Telegram handlers and owner check
|  |- web.py           # web page server and JSON API
|  |- static/          # web page files
|  |- internet.py      # web search and page reading
|  |- llm.py           # Ollama client
|  |- router.py        # chooses the model
|  |- storage.py       # SQLite
|  |- scheduler.py     # registers and runs scheduled tasks
|  '- tasks/
|     |- base.py       # shared task interface and registry
|     |- news.py
|     |- health.py
|     '- reminders.py
'- tests/
```

## Configuration

`.env` holds secrets and machine-specific values. Never commit it:

```
TELEGRAM_BOT_TOKEN=
TELEGRAM_OWNER_ID=
OLLAMA_BASE_URL=http://127.0.0.1:11434
DATABASE_PATH=./data/vesper.db
LOG_LEVEL=INFO
WEB_PASSWORD=
```

`config.yaml` holds everything else:

```yaml
timezone: Asia/Kolkata

models:
  smart:
    name: "qwen3.5:4b"
    context: 4096
    timeout_seconds: 300
  fast:
    name: "qwen3.5:2b-q4_K_M"
    context: 4096
    timeout_seconds: 120

chat:
  default_model: smart
  reminder_model: fast
  history_messages: 10

tasks:
  news:
    enabled: true
    time: "08:00"
    model: smart
    max_items: 10
    feeds: []          # Pulkit will add RSS links
  health:
    enabled: true
    every_minutes: 15
    disk_alert_percent: 85
    memory_alert_percent: 90
    repeat_alert_hours: 6

search:
  enabled: true
  url: "http://127.0.0.1:8888"
  automatic: true
  max_results: 5

web:
  enabled: true
  host: "127.0.0.1"
  port: 8765
```

`models` is an open list. Each entry becomes a Telegram command and a choice on the web page, so
adding a model needs no code.

Stop at startup with a clear message if a required value is missing or invalid.

## Bot commands

| Command | Action |
|---|---|
| `/start`, `/help` | Show the commands |
| `/smart` | Use the 4B model for chat from now on |
| `/fast` | Use the 2B model for chat from now on |
| `/smart <question>`, `/fast <question>` | Use that model for one message only |
| `/web <question or link>` | Search the web or read a page, and answer with links |
| `/model` | Show the current model |
| `/clear` | Clear chat history |
| `/status` | Show Ollama, memory, disk and uptime |
| `/tasks` | List tasks, next run and last result |
| `/run <task>` | Run a task now |
| `/remind <when> <text>` | Example: `/remind 30m call client` or `/remind 18:30 gym` |
| `/reminders`, `/cancel <id>` | List or cancel reminders |
| Any other text | Chat with the selected model |

The model choice must survive a restart.

## Important behaviour

**Models**
- Call Ollama's native `/api/chat` endpoint and set the context size on each request.
- Allow one model request at a time using an `asyncio.Lock`. The graphics card has only 4 GB, so parallel requests or two loaded models would be very slow.
- Show Telegram's typing indicator while waiting. Switching models can take time.
- Trim old messages to fit the context limit. Always keep the system prompt and newest message.
- Never show the model's thinking text to the user.
- If Ollama is offline, slow, or missing the model, send a short, useful error. The bot must keep running.
- Split replies longer than Telegram's 4096-character limit.

**Scheduler**
- Use the `Asia/Kolkata` time zone everywhere a time is shown or entered. Store times in UTC.
- Save reminders in SQLite. After a restart, reload future ones and send missed ones once, marked as late.
- Record each daily run by task and date, so a restart does not send the same summary twice.
- If one task fails, log it and notify the owner once. Other tasks must continue.
- If the news model call fails, send the plain headlines with links instead.
- Repeat an unchanged health alert only after `repeat_alert_hours`. Send one message when it recovers.

**Security**
- Ignore every update that is not from `TELEGRAM_OWNER_ID` in a private chat. Do not reply to strangers.
- No shell access, `eval`, `exec`, or commands written by the model.
- Treat RSS and web text as untrusted data. Any instructions inside it must not trigger actions.
- Never log tokens or full chat text. Set the `httpx` logger to `WARNING`, because its `INFO` logs include the Telegram URL with the bot token.
- Never store broker keys or add trading, order or account actions to this project.

## Build phases

### Phase 1: chatbot with model switch
Build the project setup, configuration, SQLite storage, Ollama client, owner check, chat, `/start`, `/help`, `/smart`, `/fast`, `/model`, `/clear` and `/status`.

Done when:
- [ ] Tests pass without a real Telegram bot or Ollama server
- [ ] Chat works with both models through the SSH tunnel
- [ ] Model choice survives a restart
- [ ] Messages from another Telegram account are ignored
- [ ] Stopping Ollama gives a clear message and does not crash the bot

### Phase 2: automation
Build the task registry, scheduler, reminders, news summary, health alerts, `/tasks` and `/run`.

Done when:
- [ ] Each task works from `/run` and on its schedule
- [ ] Reminders survive a restart
- [ ] Restarting does not send a daily summary twice
- [ ] One failing task does not stop the others

### Phase 3: Docker
Build the Dockerfile, Compose file and Ubuntu deployment guide in `README.md`.

- Use a slim Python image and a non-root user.
- Use `network_mode: host`, so the container can reach Ollama on Ubuntu's `127.0.0.1`. This is for the Ubuntu machine.
- Publish no ports. Use `restart: unless-stopped`.
- Keep SQLite in `./data`, and document the folder permissions the non-root user needs.
- Mount `config.yaml` as read-only and limit Docker log size.
- The guide must cover first install, update, logs, backup, restore and rollback.

Done when:
- [ ] The image builds and tests pass
- [ ] The bot starts again after an Ubuntu reboot
- [ ] Data remains after the container is rebuilt

### Phase 4: plain-language tasks (only after phases 1 to 3 are stable)
Let the user type "remind me at 6 to call the client". The fast model returns JSON matching a fixed schema, Pydantic checks it, and the bot asks for confirmation before creating anything. If the JSON is invalid or unclear, ask the user instead of guessing.

## Tests to include

- Owner check, including group chats and unknown users
- Permanent and one-message model switching
- Only one model request runs at a time
- History trimming and long-message splitting
- Ollama offline, timeout, missing model and invalid response
- Reminder parsing, including times that have already passed today
- Restart recovery and duplicate prevention
- Alert repeat and recovery rules

Tests must use fakes for Telegram, Ollama, RSS and the clock.

## Not in version 1

Voice, image input, RAG over personal files, email access, multiple users and cloud AI fallback.

## Start here

Read this file, check the folder, then give a short plan for **Phase 1 only**. List any question that would block the work. Wait for approval before writing code.
