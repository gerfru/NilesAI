# Niles AI -- Deployment Guide

> **Updated:** 2026-06-11

This guide describes the complete setup of Niles AI -- from a blank machine to a running system.

For technical details on architecture and development, see [Development.md](Development.md).

---

## Table of Contents

1. [Prerequisites](#1-prerequisites)
2. [Quick Start](#2-quick-start)
3. [Ollama (LLM Backend)](#3-ollama-llm-backend)
4. [Google OAuth (Web UI Login)](#4-google-oauth-web-ui-login)
5. [WhatsApp (Evolution API)](#5-whatsapp-evolution-api)
6. [Signal (signal-cli-rest-api)](#6-signal-signal-cli-rest-api)
7. [Contacts (CardDAV)](#7-contacts-carddav)
8. [Calendar (CalDAV + Google Calendar)](#8-calendar-caldav--google-calendar)
9. [Tasks (Vikunja)](#9-tasks-vikunja)
10. [Briefing (Daily/Weekly)](#10-briefing-dailyweekly)
11. [Web Search & Fetch](#11-web-search--fetch)
12. [Notion (Knowledge Base)](#12-notion-knowledge-base)
13. [HTTPS & Remote Access (Tailscale + Caddy)](#13-https--remote-access-tailscale--caddy)
14. [Backup & Maintenance](#14-backup--maintenance)
15. [Troubleshooting](#15-troubleshooting)
16. [LLM Tracing & Token Monitoring (Langfuse)](#16-llm-tracing--token-monitoring-langfuse)
17. [Reference](#17-reference)

---

## 1. Prerequisites

### Hardware

- Mac Mini (Apple Silicon recommended for local LLM inference)
- At least 8 GB RAM (16 GB recommended)
- At least 20 GB free storage

### Software

| Software | Version | Purpose |
| -------- | ------- | ------- |
| Docker Desktop | current | Container runtime (PostgreSQL, Evolution API, Vikunja) |
| Ollama | >= 0.13 | Local LLM inference (GPU accelerated) |
| Git | current | Clone repository |
| Tailscale | optional | Secure remote access from anywhere |

### Accounts (optional, depending on desired features)

| Account | Purpose |
| ------- | ------- |
| Google Cloud | OAuth login for web UI + Google Calendar (via gws MCP) |
| CardDAV provider (e.g., mailbox.org) | Contact sync |
| CalDAV provider (e.g., mailbox.org) | Calendar sync |

---

## 2. Quick Start

### Clone Repository

```bash
git clone https://github.com/gerfru/NilesAI.git Niles
cd Niles
```

### Create .env

```bash
cp .env.example .env
```

Set the three **required variables**:

```bash
# Freely chosen -- set as DB password on first start
EVOLUTION_POSTGRES_PASSWORD=a-secure-password

# Freely chosen -- authenticates Niles against Evolution API
EVOLUTION_API_KEY=a-secure-api-key

# Fernet key for column-level credential encryption (REQUIRED in production)
# Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# WARNING: Changing this key makes all existing encrypted credentials unreadable.
#          There is no key rotation support yet — back up the old key before replacing.
CREDENTIAL_ENCRYPTION_KEY=<generated-key>
```

### Start homelab-gateway (prerequisite)

Niles requires the [homelab-gateway](../../homelab-gateway) for HTTPS routing. Start it first:

```bash
cd <path-to-homelab-gateway>
cp .env.example .env          # set TAILSCALE_IP (tailscale ip -4)
make generate                 # generate DNS config from templates
make up                       # start CoreDNS + Caddy
```

Then configure Tailscale Split-DNS (once): [Tailscale Admin → DNS](https://login.tailscale.com/admin/dns) → Add nameserver → your Tailscale IP → restrict to `example.local`.

### Start Niles

```bash
./scripts/start.sh
```

The script:
1. Checks if Docker is running
2. Builds the Niles Core image
3. Starts all containers (PostgreSQL, Evolution API, Vikunja, Niles Core)
4. Applies database migrations automatically (Alembic)
5. Automatically creates the `vikunja_db` database
6. Outputs the service URLs

### Health Check

```bash
curl -sk https://niles.example.local/health
# Expected response: {"status":"ok"}
```

Web UI: `https://niles.example.local/ui/login` (self-signed certificate -- accept browser warning)

> Niles binds no host port and ships no TLS -- the homelab-gateway terminates HTTPS and routes the subdomain. There is no `https://localhost` endpoint.

---

## 3. Ollama (LLM Backend)

Ollama runs **natively on the host** (not in Docker) to utilize full GPU performance. See [Ollama documentation](https://docs.ollama.com/) for details.

### Installation

```bash
brew install ollama
```

### Load Model

```bash
ollama pull llama3.1:8b
```

Ollama starts automatically and listens on port `11434`.

### Verification

```bash
curl http://localhost:11434/v1/models
```

### Configuration

The default values in `.env` work for most setups:

```bash
# Only change if a different model or host is desired
#LLM_BASE_URL=http://host.docker.internal:11434/v1
#LLM_MODEL=llama3.1:8b
```

`host.docker.internal` is Docker's internal address for the host system -- this is how Niles Core (in the container) reaches the Ollama server (on the host).

---

## 4. Google OAuth (Web UI Login)

Without Google OAuth, the web UI is only accessible via API key. With Google OAuth, users can conveniently log in via Google.

> Official guides: [OAuth 2.0 for Web Server Applications](https://developers.google.com/identity/protocols/oauth2/web-server) | [Configure OAuth Consent](https://developers.google.com/workspace/guides/configure-oauth-consent)

### Step 1: Google Cloud Project

1. Open [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project (e.g., "Niles AI")
3. **Enable APIs** -- Go to **APIs & Services > Library** and enable:
   - **Google Calendar API** ([docs](https://developers.google.com/workspace/calendar/api/guides/overview))
4. Configure **APIs & Services > OAuth consent screen**:
   - User Type: External
   - App name: "Niles AI"
   - Scopes: `email`, `profile`, `openid`
   - For Google Calendar additionally: `https://www.googleapis.com/auth/calendar` (full read/write access)
   - Add yourself as **test user** (required while the app is in "Testing" publishing status)

### Step 2: Create OAuth Client

1. **APIs & Services > Credentials > Create Credentials > OAuth client ID**
2. Application type: **Web application**
3. Name: "Niles"
4. **Authorized redirect URIs** -- add both on the **same** client:

```
https://<YOUR-URL>/ui/callback/google
https://<YOUR-URL>/ui/callback/google/calendar
```

Examples:
- Local: `https://localhost/ui/callback/google`
- Tailscale: `https://niles.example.ts.net/ui/callback/google`

> **Important:** Use a single OAuth client for both login and calendar. Both redirect URIs must be on the same client that matches `GOOGLE_CLIENT_ID` in `.env`.

### Step 3: Configure .env

```bash
GOOGLE_CLIENT_ID=123456789-abc.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=GOCSPX-xxxxxxxxxxxx

# Comma-separated whitelist (empty = all Google accounts allowed)
GOOGLE_ALLOWED_EMAILS=user@gmail.com

# Must be set when behind a reverse proxy
BASE_URL=https://niles.example.ts.net
```

### Step 4: Restart & Test

```bash
./scripts/start.sh
```

Open `https://<YOUR-URL>/ui/login` -- the Google login button should appear.

> **Note:** While your app is in "Testing" mode (not verified by Google), you will see a warning page: "Google has not verified this app". Click **Continue** to proceed. This is normal for personal/private apps and only visible to test users. Verification is only required for apps used by external users.

---

## 5. WhatsApp (Evolution API)

> [Evolution API documentation](https://doc.evolution-api.com/)

### How It Works

- Niles uses the **Evolution API** for WhatsApp integration
- Each user gets their own WhatsApp instance (`niles-wa-<user-id>`)
- WhatsApp sessions are persisted in `~/.evolution/instances/`
- Webhooks are configured automatically

> **Upgrade note (webhook security):** The webhook now authenticates with a
> dedicated token derived from `SESSION_SECRET` instead of the Evolution admin
> key, so a leaked webhook URL can no longer expose admin access. The token is
> baked into the registered webhook URL, so **after upgrading, reconnect
> WhatsApp once** (Settings → WhatsApp → Connect) to re-register with the new
> token. Until then, inbound messages on an already-connected instance return
> 401. New connections need no extra step.

### Connecting

1. Log in to the web UI: `https://localhost/ui/login`
2. Open **Settings**
3. In the "WhatsApp" section, click **Connect**
4. **Scan the QR code with WhatsApp** (Phone > Linked Devices > Link a Device)
5. Status changes to "Connected"

### Self-Chat ("Hey Niles")

Niles can be addressed directly in your own WhatsApp chat -- without a second person involved.

**How it works:**

1. In your own WhatsApp chat (message to yourself), write a message starting with a trigger:
   - `Hey Niles, what's on tomorrow?`
   - `Hi Niles, remind me about the appointment`
   - `Hello Niles!`
   - `Niles appointment tomorrow`
2. Niles recognizes the trigger, processes the message, and replies directly in the same chat
3. Messages without a trigger (e.g., a normal shopping list) are ignored

**Behavior by channel:**

| Channel | Processing | Auto-reply |
| ------- | ---------- | ---------- |
| Self-chat with trigger | yes | yes (always) |
| Self-chat without trigger | no | no |
| Incoming (other people) | yes (stored by Evolution API) | no (never) |
| Web UI | yes | yes (streaming) |

**Web UI WhatsApp log:** At `/ui/chat?channel=whatsapp`, the self-chat history is viewable as a read-only log. The tab appears automatically once a WhatsApp connection exists.

### Evolution API Manager

The Evolution API has its own web interface:

```
https://whatsapp.example.local/manager
```

Login with the `EVOLUTION_API_KEY` from `.env`.

### Troubleshooting

| Problem | Solution |
| ------- | -------- |
| QR code doesn't appear | Restart container: `docker restart niles_evolution_api` |
| Session lost | Reconnect via Settings > WhatsApp > Connect |
| Messages not arriving | Check webhook: `./scripts/status.sh` |
| Messages missing (LID) | WhatsApp uses LID addresses since 2025. Niles supports this automatically (PR #29). If messages are missing after an update: check `DATABASE_SAVE_DATA_NEW_MESSAGE=true` in Evolution API. |

---

## 6. Signal (signal-cli-rest-api)

> [signal-cli-rest-api documentation](https://github.com/bbernhard/signal-cli-rest-api)

### How It Works

- Niles uses **signal-cli-rest-api** as a Docker container for Signal integration
- Signal runs as a **Linked Device** to your existing Signal account (like Signal Desktop)
- Messages are received via WebSocket, sent via REST API
- Signal is single-instance: one phone number for the entire deployment
- Message history is stored locally in PostgreSQL (signal-cli has no message query API)

### Third-Party License Notice

Signal integration uses the following third-party components:

- **signal-cli** (GPLv3) -- [Source code](https://github.com/AsamK/signal-cli)
- **signal-cli-rest-api** (MIT) -- [Source code](https://github.com/bbernhard/signal-cli-rest-api)
- **GPLv3 License** -- [Full text](https://www.gnu.org/licenses/gpl-3.0.html)

The `docker-compose.yml` includes signal-cli-rest-api which bundles signal-cli (GPLv3). No modifications are made to signal-cli or signal-cli-rest-api.

> **Note:** This is an unofficial integration. Signal availability is not guaranteed by an SLA.

### Setup

The stack starts the internal Signal API without publishing a host port.
The pinned multi-platform image selects ARM64 or AMD64 automatically.
Keep the executable `/run` tmpfs owned by UID/GID 1000 for rootless s6.
Before upgrading an existing installation, stop `signal_api` and back up
`signal_cli_config` securely. Recreate the service with the same volume.
An HTTP 200 from `/v1/about` confirms API availability, not a linked account.

#### 1. Link Signal Account

1. In Settings, click **Signal verbinden** (Connect Signal)
2. Scan the QR code with your Signal app (Settings > Linked Devices > Link New Device)
3. Wait until Niles discovers and saves your number. Status polling does not start a listener.
4. Restart Niles manually to activate the listener. Disconnecting stops it immediately
   and keeps it disabled across restarts, even with a phone number in the environment.

Use your existing account; no second SIM is required. Niles supports one account
with a phone number. The account status checks the local API, not live delivery.
Disconnecting in Niles does **not** revoke the device. On your phone, remove
**niles** under **Signal > Settings > Linked Devices** to stop the gateway from
receiving messages. Do not delete the volume to troubleshoot linking.

### Self-Chat ("Hey Niles")

The bundled signal-cli includes the fix for [signal-cli #1930](https://github.com/AsamK/signal-cli/issues/1930).
After linking and restarting Niles, send "Hey Niles, hallo" in **Note to Self** and check for one reply.

Messages from **other Signal users** are stored in the local database. Niles does **not** auto-reply to incoming Signal messages -- the agent only responds when explicitly triggered via self-chat. Stored messages can be retrieved by the agent via `get_signal_messages` when the user asks about them.

### Troubleshooting

| Problem | Solution |
| ------- | -------- |
| Signal card not visible | Signal activates automatically when `signal_api_url` is configured |
| s6 exits with code 2 writing to `/run` | Check the `/run` tmpfs and UID/GID in Compose, then recreate `signal_api` without deleting its volume |
| QR code not loading | Check if signal_api container is running: `docker ps` |
| QR code disappears quickly | Keep Settings open until the number is saved, then restart Niles |
| Connection lost | Check the API and retry the account check first. If the device is no longer linked, reconnect via Settings and restart Niles |
| Messages not arriving | Check WebSocket listener in logs: `docker logs niles_core` |

---

## 7. Contacts (CardDAV)

Contacts are synchronized via CardDAV (e.g., from mailbox.org, Nextcloud, iCloud).

### Configuration via .env

```bash
CARDDAV_USER=your-username
CARDDAV_PASSWORD=your-password
```

Alternatively via the web UI: **Settings > Contacts**.

### Sync Schedule

- Automatic sync: daily at 03:00 UTC
- Manual sync: Settings > Contacts > **Sync Now**

### Default URL

By default, `https://dav.example.com/carddav/` is used. For other providers, adjust `CARDDAV_URL` in `.env`:

```bash
CARDDAV_URL=https://cloud.example.com/remote.php/dav/addressbooks/users/USER/contacts/
```

---

## 8. Calendar (CalDAV + Google Calendar)

Niles supports multiple calendar sources simultaneously. Management is done via the **web UI** (Settings > Calendar Sources).

### Adding CalDAV Sources

1. Open web UI: Settings > Calendar Sources
2. **Add New Source**
3. Type: CalDAV
4. Enter URL, username, and password
5. **Save** -- Niles syncs automatically

### Connecting Google Calendar

Google Calendar uses per-user gws (Google Workspace CLI) MCP server instances. Each user gets a dedicated subprocess with their own OAuth token.

1. Google OAuth must be configured (see [Section 4](#4-google-oauth-web-ui-login))
2. Settings > Calendar Sources > **Connect Google Calendar**
3. Complete Google login and allow calendar access
4. Tokens are stored per-user in `user_google_tokens`
5. The gws MCP subprocess starts lazily on first tool call (auto-refreshes tokens, auto-stops after 30 min idle)

To disconnect: Settings > Calendar Sources > **Trennen** (removes tokens and stops the gws instance).

### Legacy Migration

The old `CALDAV_*` variables from `.env` are automatically migrated to the database on first start. New calendar sources are managed exclusively via the web UI.

### Sync Schedule

- Automatic sync: daily at 03:20 UTC
- Manual sync: Settings > Calendar Sources > **Sync Now**

---

## 9. Tasks (Vikunja)

[Vikunja](https://vikunja.io/docs/) is an open-source task manager. Niles can create, list, and complete tasks through it. Vikunja accounts are **auto-provisioned** -- each Niles user automatically gets a Vikunja account and API token on first login.

### Setup

#### 1. Generate JWT Secret

```bash
openssl rand -hex 32
```

Enter in `.env`:

```bash
VIKUNJA_JWT_SECRET=<generated-hex-string>
```

#### 2. Set .env Variables

```bash
VIKUNJA_API_URL=http://vikunja:3456/api/v1

# External URL for nav link + Vikunja web UI
VIKUNJA_PUBLIC_URL=https://vikunja.example.local
```

**Important:** `VIKUNJA_API_URL` must use the Docker-internal hostname `vikunja` (not `localhost`). `VIKUNJA_PUBLIC_URL` must be the **externally reachable** URL.

#### 3. Start Containers

```bash
./scripts/start.sh
```

Automatically creates the `vikunja_db` database.

### Auto-Provisioning

When a user logs in to Niles (via Google OAuth or API key), a Vikunja account is automatically created:

1. Niles registers a Vikunja user (username derived from email, password derived via HMAC)
2. Niles logs in to obtain a JWT
3. Niles creates a persistent API token (`tk_...`)
4. The token is stored in `vikunja_credentials` (per-user)

No manual account creation or token generation required. The Vikunja web UI (`https://vikunja.example.local`) is available for direct task management.

### Verification

Ask in chat: "What's on my todo list?" -- Niles calls `list_tasks` with the user's auto-provisioned credentials.

### Vikunja Web UI

The nav bar shows a "Vikunja" link when `VIKUNJA_PUBLIC_URL` is set. Users can manage tasks directly in the Vikunja web UI using the same credentials that Niles auto-provisioned.

### Known Limitations

**Vikunja runs as root:** The official Vikunja Docker image requires root (tracked upstream in [go-vikunja/vikunja#2205](https://github.com/go-vikunja/vikunja/issues/2205)). The `docker-compose.yml` applies mitigations: `read_only: true`, `no-new-privileges: true`, and isolated `tmpfs` mounts for writable paths.

---

## 10. Briefing (Daily/Weekly)

Niles can automatically send morning overviews via WhatsApp, Signal, or both:

- **Daily (Mon-Fri):** Today's appointments, overdue/due tasks, open tasks
- **Weekly (Mon):** Week overview with appointments by day (Mon-Fri)

No LLM needed. Pure database queries + template formatting.

### Prerequisites

1. **Messenger must be connected** (WhatsApp and/or Signal, depending on channel setting). The recipient number is automatically detected from the connected session.
2. **Enable feature flag** (see below)

### Configuration

In `.env`:

```bash
FEATURE_BRIEFING_DAILY=true
FEATURE_BRIEFING_WEEKLY=true

# Times (optional, defaults)
BRIEFING_DAILY_TIME=07:30
BRIEFING_WEEKLY_TIME=07:15

# Briefing delivery channel (default: whatsapp)
#BRIEFING_CHANNEL=whatsapp    # or: signal, both
```

Alternatively via the web UI: **Settings > Briefing** (toggles + times).

### Schedule

| Briefing | When | Condition |
| -------- | ---- | --------- |
| Weekly overview | Monday at `BRIEFING_WEEKLY_TIME` | `FEATURE_BRIEFING_WEEKLY=true` |
| Daily briefing | Mon-Fri at `BRIEFING_DAILY_TIME` | `FEATURE_BRIEFING_DAILY=true` |

On Monday both arrive: first the weekly overview, then the daily briefing. Nothing on weekends.

### Verification

- Startup log shows: `Daily briefing scheduled Mon-Fri at 07:30` (or configured time)
- At briefing time the log shows: `Daily briefing sent to <number>` or `Briefing: No connected WhatsApp session found`
- Check WhatsApp message on own number

### Troubleshooting

| Symptom | Cause | Solution |
| ------- | ----- | -------- |
| No briefing, no log | Feature flag not active | Set `FEATURE_BRIEFING_DAILY=true` in `.env` or Settings UI, restart |
| "No connected WhatsApp session" | WhatsApp/Signal not connected | In web UI: Settings > WhatsApp/Signal > Connect |
| Briefing without tasks | Vikunja not configured | Normal -- briefing only shows calendar appointments |
| Wrong time | Timezone wrong | Check `TIMEZONE=Europe/Vienna` in `.env` |

### Disable

Set `FEATURE_BRIEFING_DAILY=false` and `FEATURE_BRIEFING_WEEKLY=false` in `.env` (or toggles in the Settings UI).

---

## 11. Web Search & Fetch

Niles can search the web and read web pages via two MCP tools.

### MCP permissions and upgrades

**Before upgrading**, merge the `tools` maps from the shipped `config/mcp_servers.yaml` into any local copy. Servers without a nonempty map no longer start. Keep `weather` (`get_current_weather`, `get_forecast`), `search` (`web_search`) and `fetch` (`fetch_url`) classified as `read`. The existing search feature flag and chat toggle still apply. `search` and `fetch` cannot register writes.

Only deployment administrators should be able to edit this file or the configured executables. For each additional server, review its implementation, credentials and data access before adding exact, case-sensitive tool names under that server, for example:

```yaml
servers:
  inventory:
    command: /opt/inventory/bin/mcp
    tools:
      list_items: read
      create_item: write
```

`read` permits immediate execution; `write` requires a confirmation in the same chat by the same mapped user within five minutes. Reply `ja` to execute once or `nein` to cancel. Arguments appear in the chat preview and history; never pass credentials through chat. The server receives arguments on execution. Approvals are deployment-wide, not per-user credentials. Only expose tools safe for all users. Names and server annotations do not establish safety; unlisted or invalid classifications and destructive name prefixes remain blocked.

Restart `niles_core` after edits (including revocations); policy is loaded at startup and pending confirmations are discarded on restart. Check startup logs for blocked tools and registration counts. Re-review approvals when changing any server version.

### Web Search (Brave LLM Context API)

The model marks a standalone lookup with `follow_up: "none"`. Only a single such search switches to a short answer using the question, date and sources, without tools or private history. Missing or uncertain hints, additional actions and multiple calls keep the enabled tools available. The hint never executes an action and is not sent to Brave. Web passages are shortened as needed to reserve up to 512 response tokens and a 256-token safety margin.

Niles sends model-generated search terms to the external [Brave LLM Context API](https://api-dashboard.search.brave.com/documentation/services/llm-context). The API subscription must include `llm_context`. Requests may incur charges. Only use search for public information. Each search returns extracted passages (target: 2,048 tokens). The model can request additional searches or individual pages, but neither happens automatically.

1. Set `BRAVE_SEARCH_API_KEY` and `FEATURE_SEARCH=true` in your local `.env`. Do not put the key in chat or version control. Search is off by default. A saved admin setting takes precedence over the environment flag. If search is enabled, startup requires the key.
2. From the project root, recreate the application with the updated environment:

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml up -d --build --no-deps niles_core
   ```

3. Enable the chat magnifier and ask for a current fact. The model decides whether to call `mcp__search__web_search`. Each call returns up to five results in provider order. The model is asked to cite supporting links inline; Niles does not append all hits. Turning off the magnifier blocks both search and page fetch in chat.

**Migration from SearXNG:** Remove obsolete `SEARXNG_URL` and `SEARXNG_SECRET_KEY` entries. No search profile is needed. Existing SearXNG containers may remain as orphans; review them separately. There is no automatic fallback.

### Web Fetch

The Web Fetch MCP server extracts clean text from web pages. It is **always active** (no feature flag, no external container).

#### How It Works

- Runs as a Python MCP server (`niles.mcp.fetch`) inside `niles_core`
- Uses `trafilatura` to extract main content (strips navigation, ads, footer)
- SSRF protection: private/internal IP addresses are blocked
- Supports HTML and plain text only (PDFs, images, etc. are rejected)
- Automatic truncation at 8000 characters (configurable via `FETCH_MAX_CHARS`)

#### Use Cases

- User shares a URL: "What does this page say?"
- After a web search: agent reads full article from a search result
- "Summarize this article: https://..."

#### Combined Research Flow

When both search and fetch are active, the agent can perform deep research:

1. Search with `mcp__search__web_search` for a topic
2. Read 1-2 relevant results with `mcp__fetch__fetch_url`
3. Summarize findings with source URLs

### Search & Fetch Troubleshooting

| Problem | Solution |
| ------- | -------- |
| Search tool not available | Check `FEATURE_SEARCH=true` in `.env`, restart |
| Search rejected or rate-limited | Check the server-side API key and Brave account quota |
| "Zugriff auf interne Adressen nicht erlaubt" | SSRF protection working correctly -- internal URLs are blocked by design |
| Fetch returns "Content-Type" error | Only HTML/text pages are supported (no PDFs, images) |

---

## 12. Notion (Knowledge Base)

Niles can use a Notion workspace as a knowledge base via RAG (Retrieval-Augmented Generation). Pages are synced, chunked, and embedded locally using Ollama. Queries are answered via pgvector similarity search.

### Prerequisites

- **Ollama embedding model**: `ollama pull nomic-embed-text-v2-moe`
- **Notion Internal Integration Token**: Create at [notion.so/my-integrations](https://www.notion.so/my-integrations) with "Read content" capability
- **Share pages/databases** with the integration in Notion

### Setup

1. Create a Notion integration at [notion.so/my-integrations](https://www.notion.so/my-integrations):
   - Name: "Niles" (or any name)
   - Capabilities: Read content (no write needed)
   - Copy the Internal Integration Token (`ntn_...`)

2. In Notion, share the pages/databases you want Niles to search with the integration (Share > Invite > select integration).

3. Pull the embedding model on the host:
   ```bash
   ollama pull nomic-embed-text-v2-moe
   ```

4. **Option A: Via Settings UI** (recommended)

   Open Settings > Notion, paste the token, click "Verbinden". Niles tests and
   saves the connection. Restart Niles manually to start syncing. To switch
   workspaces, disconnect first. Disconnect stops sync and removes local Notion
   data; if cleanup fails, retry disconnect before reconnecting. A normal
   shutdown preserves the local data.

5. **Option B: Via `.env`**

   ```bash
   FEATURE_NOTION=true
   NOTION_TOKEN=ntn_xxxxxxxxxxxxxxxxxxxx
   # Optional:
   # NOTION_SYNC_INTERVAL=30       # minutes between syncs
   # NOTION_EMBEDDING_MODEL=nomic-embed-text-v2-moe  # default set in config.py
   ```
   Then restart: `./scripts/start.sh`

   > **Note:** `NOTION_EMBEDDING_MODEL` is optional — the default (`nomic-embed-text-v2-moe`) is set in `config.py`. Only override via `.env` if you need a different model. When changing models, call `POST /api/notion/reembed` to regenerate all embeddings.

### How It Works

1. **Sync**: Niles discovers all accessible pages via the Notion Search API, fetches block content recursively with markdown formatting (headings, lists, code blocks, quotes), and stores it in `notion_pages`. MD5 change detection avoids redundant work.
2. **Embed**: Changed pages go through a hierarchical chunking pipeline:
   - **Level 0 (Summary)**: LLM-generated 2-4 sentence summary per page (via Ollama). Skipped for pages < 100 chars.
   - **Level 1 (Detail)**: Heading-aware splitting — text is split at `#`/`##`/`###` boundaries first, then by character limit (600 chars) within each section. No cross-section overlap.
   - Each chunk is prefixed with navigation context: `[Parent > Page > # Section > ## Sub-Section]` using breadcrumbs from the `parent_id` chain (max 2 ancestors).
   - Chunks are embedded via Ollama (`nomic-embed-text-v2-moe`, 768 dimensions) and stored in `notion_embeddings` using pgvector.
3. **Search**: The `search_notion` agent tool (or the Notion toggle in the chat UI) embeds the query and runs a cosine similarity search against stored embeddings. Auto-merge scoring combines summary and detail hits.

### Monitoring

Check sync and embedding progress:

```sql
docker exec niles_evolution_postgres psql -U evolution -d evolution_db -c "
SELECT
  COUNT(*) FILTER (WHERE content_md5 != '') AS synced,
  COUNT(*) FILTER (WHERE content_md5 = '') AS sync_pending,
  COUNT(*) FILTER (WHERE embedded_at IS NOT NULL) AS embedded
FROM notion_pages"
```

### Force Re-sync

After a code change to `_block_to_text()` (e.g. new markdown markers), existing `content_text` must be re-fetched from Notion. Reset both `content_md5` and `last_edited` so the sync bypasses its skip checks:

```sql
docker exec niles_evolution_postgres psql -U evolution -d evolution_db -c "
UPDATE notion_pages SET content_md5 = '', embedded_at = NULL, last_edited = NULL"
```

Then trigger a sync via the Settings UI. For embedding-only changes (e.g. chunk size), use the "Re-embed" button in the UI or `POST /api/notion/reembed`.

### Troubleshooting

| Problem | Solution |
| ------- | -------- |
| "Notion-Integration nicht konfiguriert" | Enable `FEATURE_NOTION=true` or connect via Settings UI |
| Connection test fails | Verify token is correct and integration has access to at least one page |
| No search results | Check that sync has completed (`docker logs niles_core \| grep notion`), and that `nomic-embed-text-v2-moe` model is pulled |
| Slow embedding | Normal for first sync with many pages. Subsequent syncs only re-embed changed pages |
| Sync shows "unchanged" after code change | Reset `content_md5` and `last_edited` (see Force Re-sync above) |
| 0 summaries generated | Check Ollama is reachable and summary model supports `"think": false` |

---

## 13. HTTPS & Remote Access (homelab-gateway + Tailscale)

### homelab-gateway (Reverse Proxy)

HTTPS termination and routing is handled by the **homelab-gateway** repository (separate docker-compose with CoreDNS + Caddy). Niles no longer ships its own Caddy configuration.

#### How It Works

- homelab-gateway runs Caddy as a reverse proxy on a shared `proxy` Docker network
- Niles services connect to the `proxy` external network
- Routing is subdomain-based (no port-based routing)
- TLS certificates are managed by homelab-gateway's Caddy instance

#### Subdomains

| Subdomain | Service |
| --------- | ------- |
| niles.example.local | Niles Core (Web UI + API) |
| whatsapp.example.local | Evolution API Manager |
| vikunja.example.local | Vikunja Web UI |

#### Other Ports

| Port | Service | Access |
| ---- | ------- | ------ |
| 11434 | Ollama API | HTTP local only |

For homelab-gateway setup details, see the homelab-gateway README.

### Tailscale (Remote Access)

[Tailscale](https://tailscale.com/kb/1081/magicdns) enables secure access from anywhere -- without port forwarding or VPN configuration.

#### Setup

1. [Install Tailscale](https://tailscale.com/download)
2. Log in on the Mac Mini: `tailscale up`
3. Configure Tailscale Split-DNS to route `*.example.local` to the Mac Mini's Tailscale IP
4. Set `BASE_URL` in `.env`:

```bash
BASE_URL=https://niles.example.local
```

5. Restart: `./scripts/start.sh`

Niles is now accessible from any device on the Tailscale network via `https://niles.example.local`.

---

## 14. Backup & Maintenance

### Create Backup

```bash
./scripts/backup.sh
```

Backs up:
- WhatsApp sessions (`~/.evolution/`)
- PostgreSQL database (Docker volume)
- Configuration files (`docker/`, `config/`, `scripts/`, `.env`)
- Restore script

Storage location: `~/Backups/Niles/` (compressed `.tar.gz` archive). Old backups are automatically cleaned up (last 7 kept).

### Restore

```bash
tar -xzf niles-backup-YYYYMMDD_HHMMSS.tar.gz
cd YYYYMMDD_HHMMSS
./restore.sh
```

Then: `./scripts/start.sh`

### Container Updates

```bash
# Rebuild images (with cache)
./scripts/build.sh

# Rebuild images (without cache, when having issues)
./scripts/build.sh --clean

# Start
./scripts/start.sh
```

All code changes to `src/` require rebuilding the Docker image (`./scripts/build.sh && ./scripts/start.sh`). For local development with auto-reload, use `./scripts/dev.sh` instead.

### Version Pinning & Rollback

`./scripts/start.sh` reads the released version from `.github/.release-please-manifest.json` and tags the
built image as `niles-core:<version>` (e.g. `niles-core:0.2.1`). Because each release builds a
distinctly tagged image, **previous version images remain locally available** as immutable rollback
targets — no `:latest` overwrite.

```bash
# List locally available Niles image versions
docker images niles-core

# Roll back to a previous version WITHOUT rebuilding (uses the existing local image)
NILES_VERSION=0.2.0 docker compose -f docker/docker-compose.yml --env-file .env up -d
```

Override `NILES_VERSION` explicitly in `.env` or the environment to pin a specific deploy.
If the target version image is no longer present locally, check out the matching git tag and rebuild.

### Full Reset

```bash
./scripts/cleanup.sh
```

Deletes all containers and Docker volumes (PostgreSQL data). WhatsApp sessions (`~/.evolution/`) are **not** deleted.

---

## 15. Troubleshooting

### Service Won't Start

```bash
# Show logs for all containers
docker compose -f docker/docker-compose.yml logs -f

# Niles Core only
docker compose -f docker/docker-compose.yml logs -f niles_core

# Check status
./scripts/status.sh
```

| Symptom | Cause | Solution |
| ------- | ----- | -------- |
| `ValidationError` on start | Required variable missing in `.env` | Set `EVOLUTION_POSTGRES_PASSWORD` and `EVOLUTION_API_KEY` |
| Port 443 in use | Another service using the port | Check `docker ps`, stop other service if needed |
| Container starts and stops immediately | Error in startup | Check `docker logs niles_core` |

### WhatsApp

| Symptom | Cause | Solution |
| ------- | ----- | -------- |
| QR code doesn't appear | Evolution API unreachable | `docker restart niles_evolution_api`, then reconnect |
| Session lost after restart | Volume not mounted | Check if `~/.evolution/instances/` exists |
| "Device was removed" | Offline for too long | Reconnect via Settings > WhatsApp |

### LLM Not Responding

| Symptom | Cause | Solution |
| ------- | ----- | -------- |
| Timeout / no response | Ollama not started | `ollama serve` or `brew services start ollama` |
| Model not found | Model not loaded | `ollama pull llama3.1:8b` |
| Connection error | Wrong LLM_BASE_URL | Check: `curl http://localhost:11434/v1/models` |

### OAuth Errors

| Symptom | Cause | Solution |
| ------- | ----- | -------- |
| "redirect_uri_mismatch" | Redirect URI wrong in Google Console | Check both URIs: `/ui/callback/google` and `/ui/callback/google/calendar` |
| Login works, calendar doesn't | Second redirect URI missing | Add `<BASE_URL>/ui/callback/google/calendar` in Google Console |
| "access_denied" | Email not in whitelist | Check `GOOGLE_ALLOWED_EMAILS` in `.env` (empty = all allowed) |
| Error after IP change | BASE_URL no longer correct | Update `BASE_URL` in `.env`, `./scripts/start.sh` |

### Vikunja

| Symptom | Cause | Solution |
| ------- | ----- | -------- |
| 400 Bad Request | `due_date` without time | Niles normalizes automatically since v0.8. For older versions: update |
| "tasks" tool not available | No Vikunja credentials | Check if `VIKUNJA_API_URL` is set; log in again to trigger auto-provisioning |
| Provisioning failed | Vikunja unreachable | Check container: `docker ps`, check logs: `docker logs vikunja` |
| Database error | `vikunja_db` doesn't exist | `docker exec niles_evolution_postgres createdb -U evolution vikunja_db` |

---

## 16. LLM Tracing & Token Monitoring (Langfuse)

### Langfuse einrichten

Langfuse ist ein optionaler Self-hosted LLM-Tracing-Service, der jeden LLM-Aufruf
(Prompt, Response, Latenz, Token-Verbrauch, Tool-Calls) aufzeichnet.

Das Python-SDK v5 benoetigt **Langfuse Server >= 4.59.0**. Das Compose-Image
ist auf diese Version mit Digest gepinnt. Vor einem Upgrade eines bestehenden
Servers Datenbanken und weitere persistente Langfuse-Daten sichern und den
[offiziellen Upgrade-Leitfaden](https://langfuse.com/self-hosting/upgrade)
beachten. Den Server zuerst aktualisieren; fuer aeltere Server SDK v4 verwenden.
Der Image-Pin aktualisiert keinen bereits laufenden Container automatisch.

```bash
# Vorbereitung: Secrets generieren
openssl rand -hex 32   # → LANGFUSE_NEXTAUTH_SECRET
openssl rand -hex 16   # → LANGFUSE_SALT

# In .env eintragen (Werte aus obigen Befehlen):
# LANGFUSE_NEXTAUTH_SECRET=<32-byte-hex>
# LANGFUSE_SALT=<16-byte-hex>
# LANGFUSE_URL=http://localhost:3000

# Service starten
docker compose -f docker/docker-compose.yml --profile langfuse up -d langfuse

# Langfuse-Datenbank anlegen (einmalig)
docker exec niles_evolution_postgres psql -U evolution -d evolution_db \
  -c "CREATE DATABASE langfuse_db OWNER evolution;"
```

Langfuse UI aufrufen: `http://localhost:3000`

1. Account registrieren
2. Organization und Project anlegen
3. **Settings → API Keys** → Public Key + Secret Key kopieren

In `.env` eintragen und Niles neustarten:
```
LANGFUSE_HOST=http://langfuse:3000
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```

Langfuse-Paket fuer lokalen Betrieb installieren (bei `uv run` ebenfalls
`--extra tracing` angeben, damit das optionale Paket installiert bleibt):
```bash
uv sync --frozen --extra tracing
uv run --extra tracing uvicorn niles.main:app --host 127.0.0.1 --port 8000
```

Das Standard-Docker-Image enthaelt das optionale SDK nicht. Fuer Tracing das
Niles-Image mit dem Build-Argument bauen und den Core neu erstellen:

```bash
docker compose --env-file .env -f docker/docker-compose.yml build --build-arg INSTALL_TRACING=true niles_core
docker compose --env-file .env -f docker/docker-compose.yml up -d --no-deps niles_core
```

### Upgrade pruefen

SDK-Regressionstests mit synthetischen Daten, ohne laufendes LLM oder Langfuse:

```bash
uv sync --frozen --extra dev --extra tracing
uv run --frozen --extra dev --extra tracing pytest tests/test_tracing.py -v
```

Diese Tests pruefen den echten SDK-Wrapper fuer normale und gestreamte Antworten
einschliesslich Modell, Ein-/Ausgabe und Token-Verbrauch mit einem In-Memory-
Exporter. Sie ersetzen keinen Test gegen den eigenen Langfuse-Server:

1. Server-Version im Langfuse-UI pruefen: mindestens 4.59.0.
2. Niles mit den eigenen Langfuse-Zugangsdaten starten.
3. Je eine synthetische Chat-Anfrage ohne Streaming und ueber den Web-Chat mit
   Streaming ausfuehren, z. B. "Antworte nur mit Hallo.".
4. Im eigenen Langfuse-Projekt auf beide Generations warten und Modell,
   Ein-/Ausgabe und Token-Verbrauch pruefen, soweit das LLM diese liefert.
5. Bei fehlenden Traces die Niles-Logs auf Exportfehler pruefen. Eine erfolgreiche
   Chat-Antwort allein bestaetigt keinen erfolgreichen Trace-Export.

Ohne vollstaendige `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY` und
`LANGFUSE_SECRET_KEY` bleibt der normale lokale Client aktiv. Traces enthalten
Chat-Inhalte; nur einen bewusst konfigurierten eigenen Server verwenden.

### Token Budget Alert (Prometheus)

Niles exportiert Token-Metriken unter `/metrics` (Prometheus-Format):

```
niles_llm_tokens_total{type="prompt"} 12345
niles_llm_tokens_total{type="completion"} 6789
```

Empfohlene Alert-Rule für einen externen Prometheus:

```yaml
groups:
  - name: niles_llm
    rules:
      - alert: NilesTokenRateHigh
        expr: rate(niles_llm_tokens_total[10m]) > 5000
        for: 2m
        labels:
          severity: warning
        annotations:
          summary: "Niles LLM Token-Rate > 5000 tokens/min"
          description: "Möglicher Kostentreiber wenn API statt Ollama genutzt wird."
```

Ohne externen Prometheus: Metriken manuell abrufen. `niles_core` exponiert
keinen Host-Port (Zugriff nur über das homelab-gateway), und `/metrics` ist
API-Key-geschützt (`require_api_key`, prüft den `X-API-Key`-Header gegen
`NILES_API_KEY`):
```bash
curl -sk -H "X-API-Key: $NILES_API_KEY" https://niles.example.local/metrics | grep niles_llm_tokens
```

---

## 17. Observability (Metrics, Alerts, Uptime, Logs)

Niles is built to plug into the existing **homelab-gateway** observability stack
(`gateway-prometheus`, `gateway-loki` + `gateway-promtail`, `gateway-grafana`,
`gateway-uptime` / Uptime-Kuma, `gateway-tempo`) — no external SaaS needed.

### Already wired in the app

| Signal | How | Where |
| ------ | --- | ----- |
| Error tracking | Sentry (opt-in via `SENTRY_DSN`) | `main.py` lifespan |
| Metrics | Prometheus exposition at `/metrics` (API-key protected) | `metrics.py`, `niles_*` series |
| Structured logs | structlog JSON → stdout, with `X-Request-ID` correlation | `logging_config.py` |
| Liveness / readiness | `GET /health` (liveness) · `GET /ready` (DB + migration check) | `main.py` |

### Uptime (Uptime-Kuma)

In `gateway-uptime` add two HTTP(s) monitors:

- `https://niles.example.local/health` — liveness, 60 s interval.
- `https://niles.example.local/ready` — readiness; expect `200` (it returns `503`
  when the DB or migrations are not ready, which Kuma will flag).

### Metrics scrape (Prometheus)

`/metrics` is **API-key protected** (`X-API-Key`) and `niles_core` exposes no host
port. Scrape it through the gateway and let **Caddy inject the API key** for the
scrape route (so the key never lives in the Prometheus config):

```caddy
# homelab-gateway Caddyfile (metrics route for Prometheus)
@metrics path /metrics
handle @metrics {
    request_header X-API-Key {env.NILES_API_KEY}
    reverse_proxy niles_core:8000
}
```

```yaml
# gateway-prometheus prometheus.yml
scrape_configs:
  - job_name: niles
    scheme: https
    metrics_path: /metrics
    static_configs:
      - targets: ["niles.example.local"]
```

### Alert rules

Ship [`docker/monitoring/niles-alerts.yml`](../docker/monitoring/niles-alerts.yml)
to `gateway-prometheus` via its `rule_files:` and route through Alertmanager.
Covered thresholds (app-rules.md → Monitoring):

- **Error rate > 1%** (`NilesHighErrorRate`, 5xx ratio over 5 m)
- **p95 latency > 2 s** (`NilesHighLatencyP95`)
- **DB pool exhausted** (`NilesDbPoolExhausted`) and elevated tool-call repairs
- **Target down** (`NilesDown`)
- **Host CPU/memory > 80%** (`HostHighCpu` / `HostHighMemory`) — host-wide, via
  the homelab node-exporter (not Niles-scoped)

### Log shipping (Loki)

Niles already emits JSON to stdout, so no app change is needed: configure
`gateway-promtail` to tail the `niles_core` container logs and label them
(`service="niles"`), shipping to `gateway-loki`. Query/correlate in Grafana by
`request_id`.

### OpenTelemetry readiness

Distributed tracing via OTel is **not wired** — acceptable for a single-process
monolith ([ADR-0001](adr/ADR-0001-single-worker.md)). The building blocks are in
place if it is ever needed: structured logs with correlation IDs, Prometheus
metrics, optional Langfuse LLM tracing (§16), and `gateway-tempo` already running
in the homelab as an OTLP backend. See [ADR-0004](adr/ADR-0004-observability.md).

### Standalone (without homelab-gateway)

If you run Niles **without** the homelab stack, a self-contained Prometheus is
available behind the `monitoring` Compose profile:

```bash
# Requires NILES_API_KEY set in .env (same key the app uses)
docker compose -f docker/docker-compose.yml --profile monitoring up -d
```

This starts two extra containers:

- `niles_metrics_proxy` — a tiny Caddy sidecar that injects the `X-API-Key`
  header (Prometheus can't send custom headers) and proxies `/metrics` to
  `niles_core`. Config: [`docker/monitoring/metrics-proxy.Caddyfile`](../docker/monitoring/metrics-proxy.Caddyfile).
- `niles_prometheus` — Prometheus on `127.0.0.1:9090`, scraping Niles every 30s
  and loading [`docker/monitoring/niles-alerts.yml`](../docker/monitoring/niles-alerts.yml)
  via `rule_files`. Config: [`docker/monitoring/prometheus.yml`](../docker/monitoring/prometheus.yml).

Open `http://127.0.0.1:9090` for metrics and `…/alerts` for rule status. This
lean profile bundles **no** Alertmanager (alerts are visible, not delivered),
Grafana, or Loki, and the `host_saturation` rules stay inactive (no node-exporter).
For the full stack, use the homelab-gateway wiring above.

---

## 18. Reference

### Environment Variables

**Required:**

| Variable | Description |
| -------- | ----------- |
| `EVOLUTION_POSTGRES_PASSWORD` | PostgreSQL password (freely chosen on first start) |
| `EVOLUTION_API_KEY` | Evolution API authentication (freely chosen) |

**General:**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `NILES_API_KEY` | auto-generated | API key for `/chat` endpoint and fallback login |
| `SESSION_SECRET` | auto-generated | Cookie signing (set stable for sessions across restarts) |
| `BASE_URL` | from request | Base URL for OAuth redirects (required behind reverse proxy) |
| `TIMEZONE` | `Europe/Vienna` | Timezone for calendar, briefings, and prompts |
| `LLM_MODEL` | `llama3.1:8b` | Ollama model |
| `LLM_TEMPERATURE_TOOLS` | `0.35` | LLM temperature when tools are active |
| `LLM_TEMPERATURE_CHAT` | `0.3` | LLM temperature for pure chat (no tools) |
| `LLM_MAX_TOKENS` | `4096` | Max completion tokens per LLM call (up to 512 after web results) |
| `LLM_NUM_CTX` | `4096` | Input and output budget. Match the actual model window; check `ollama ps` because the OpenAI-compatible endpoint may ignore overrides. |
| `LOG_LEVEL` | `INFO` | Log level (DEBUG, INFO, WARNING, ERROR) |

**Langfuse LLM Tracing (optional, requires `--profile langfuse`):**

| Variable | Description |
| -------- | ----------- |
| `LANGFUSE_HOST` | Langfuse server URL (e.g. `http://langfuse:3000`) |
| `LANGFUSE_PUBLIC_KEY` | Langfuse API public key (`pk-lf-...`) |
| `LANGFUSE_SECRET_KEY` | Langfuse API secret key (`sk-lf-...`) |
| `LANGFUSE_NEXTAUTH_SECRET` | Auth secret for Langfuse UI (`openssl rand -hex 32`) |
| `LANGFUSE_SALT` | Salt for Langfuse UI (`openssl rand -hex 16`) |
| `LANGFUSE_URL` | Public URL of Langfuse UI (default: `http://localhost:3000`) |

**Google OAuth (optional):**

| Variable | Description |
| -------- | ----------- |
| `GOOGLE_CLIENT_ID` | OAuth Client ID (from Google Cloud Console) |
| `GOOGLE_CLIENT_SECRET` | OAuth Client Secret |
| `GOOGLE_ALLOWED_EMAILS` | Comma-separated email whitelist (empty = all allowed) |

**Vikunja (optional):**

| Variable | Description |
| -------- | ----------- |
| `VIKUNJA_API_URL` | API endpoint (`http://vikunja:3456/api/v1`) |
| `VIKUNJA_PUBLIC_URL` | External URL for nav link + web UI (`https://vikunja.example.local`) |
| `VIKUNJA_JWT_SECRET` | JWT secret for the Vikunja container |

**Signal (optional, configured via Settings UI):**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `SIGNAL_API_URL` | `http://signal_api:8080` | signal-cli-rest-api endpoint (override only) |
| `SIGNAL_PHONE_NUMBER` | -- | Signal phone number (e.g. `+435000000000`; usually auto-discovered) |
| `FEATURE_SIGNAL_SEND_OTHERS` | `false` | May Niles send Signal to other people? |
| `BRIEFING_CHANNEL` | `whatsapp` | Briefing delivery: whatsapp, signal, or both |

**Briefing (optional):**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `FEATURE_BRIEFING_DAILY` | `false` | Daily briefing Mon-Fri via WhatsApp |
| `FEATURE_BRIEFING_WEEKLY` | `false` | Weekly overview Mon via WhatsApp |
| `BRIEFING_DAILY_TIME` | `07:30` | Time for daily briefing (HH:MM) |
| `BRIEFING_WEEKLY_TIME` | `07:15` | Time for weekly overview (HH:MM) |

**Web Search (optional):**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `FEATURE_SEARCH` | `false` | Enable Brave web search |
| `BRAVE_SEARCH_API_KEY` | empty | Required when search is enabled |

**Notion (optional):**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `FEATURE_NOTION` | `false` | Enable Notion knowledge base (RAG) |
| `NOTION_TOKEN` | -- | Notion Internal Integration Token (`ntn_...`) |
| `NOTION_SYNC_INTERVAL` | `30` | Minutes between auto-syncs (0 = disabled, manual only) |
| `NOTION_EMBEDDING_MODEL` | `nomic-embed-text-v2-moe` | Ollama embedding model |
| `NOTION_SUMMARY_MODEL` | *(llm_model)* | Ollama model for page summaries (Level-0 chunks) |

**Advanced / Infrastructure (optional):**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `WEBHOOK_BASE_URL` | `http://niles_core:8000` | Internal base URL for Evolution API webhooks (Docker-internal) |
| `TRUSTED_PROXY` | -- (disabled) | Trusted reverse-proxy CIDR for `X-Forwarded-For` (e.g. `172.18.0.0/16`); empty = rate limiter uses direct connection IP |
| `PHONE_COUNTRY_CODE` | `43` | Default country code (without `+`) for normalizing local phone numbers |
| `POSTGRES_HOST_PORT` | `0` (random) | Loopback host port for PostgreSQL (debugging only; set e.g. `5432`) |
| `CREDENTIAL_ENCRYPTION_OPTIONAL` | `false` | Allow start without `CREDENTIAL_ENCRYPTION_KEY` (development only) |
| `SENTRY_DSN` | -- | Sentry error-tracking DSN (opt-in) |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.1` | Sentry performance trace sample rate |

**Feature Flags:**

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `FEATURE_WHATSAPP_SEND_OTHERS` | `true` | May Niles send to other people? |
| `FEATURE_SIGNAL_SEND_OTHERS` | `false` | May Niles send Signal to other people? |
| `FEATURE_SEARCH` | `false` | Enable Brave web search |
| `FEATURE_NOTION` | `false` | Enable Notion knowledge base (requires `NOTION_TOKEN` + `ollama pull nomic-embed-text-v2-moe`) |

Contacts (CardDAV) and calendars (CalDAV) are configured via the **web UI** (Settings > Contacts / Calendar Sources). Google Calendar is connected per-user via OAuth (Settings > Calendar Sources > Connect Google Calendar). The complete list of all variables including internal defaults is in the [Technical Specification #6.1](Niles-Core-Spec.md#61-settings).

### Ports

| Port | Service | Protocol |
| ---- | ------- | -------- |
| 11434 | Ollama API | HTTP (local only) |
| 8000 | Niles Core (internal) | HTTP (proxy network) |
| 8080 | Evolution API (internal) | HTTP (proxy network) |
| 8080 | signal-cli-rest-api (internal) | HTTP (not directly accessible) |

External HTTPS access is provided by homelab-gateway via subdomains (niles.example.local, whatsapp.example.local, vikunja.example.local).

### Scripts

| Script | Description |
| ------ | ----------- |
| `./scripts/start.sh` | Start all containers (build + up) |
| `./scripts/stop.sh` | Stop all containers |
| `./scripts/status.sh` | Check status of all services |
| `./scripts/build.sh` | Build Docker images (`--clean` for no cache) |
| `./scripts/backup.sh` | Create full backup |
| `./scripts/cleanup.sh` | Delete all containers and volumes (reset) |
| `./scripts/dev.sh` | Local dev server without Docker |
| `./scripts/test.sh` | Run tests |
| `./scripts/test-integration.sh` | Run integration tests (needs live DB) |
| `./scripts/test-e2e.sh` | Run end-to-end tests |
| `./scripts/benchmark-llm.sh` | Benchmark LLM performance |
| `./scripts/notion-status.sh` | Show Notion sync/embedding status |
| `./scripts/check-pii.sh` | Scan code for PII leaks |

### Further Documentation

- [Development Guide](Development.md) -- Architecture, tests, development
- [Technical Specification](Niles-Core-Spec.md) -- Components, configuration
- [API Reference](API.md) -- Endpoints, payloads, examples
