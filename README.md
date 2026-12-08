<p align="center">
  <img src="docs/images/banner.svg" alt="Telegram Archive banner" width="900"/>
</p>

<p align="center">
  <img src="assets/Telegram-Archive.png" alt="Telegram Archive Logo" width="150"/>
</p>

<h1 align="center">Telegram Archive</h1>

<p align="center">
  <a href="https://hub.docker.com/r/drumsergio/telegram-archive"><img src="https://img.shields.io/docker/pulls/drumsergio/telegram-archive?style=flat-square&logo=docker" alt="Docker Pulls"></a>
  <a href="https://github.com/GeiserX/Telegram-Archive/stargazers"><img src="https://img.shields.io/github/stars/GeiserX/Telegram-Archive?style=flat-square&logo=github" alt="GitHub Stars"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/GeiserX/Telegram-Archive?style=flat-square" alt="License"></a>
  <a href="https://github.com/GeiserX/Telegram-Archive/releases"><img src="https://img.shields.io/github/v/release/GeiserX/Telegram-Archive?style=flat-square" alt="Release"></a>
  <a href="https://codecov.io/gh/GeiserX/Telegram-Archive"><img src="https://codecov.io/gh/GeiserX/Telegram-Archive/graph/badge.svg" alt="codecov"></a>
</p>

<p align="center">
  <strong>Automated Telegram backup with Docker. Performs incremental backups of messages and media on a configurable schedule.</strong>
</p>

<p align="center"><em>This project is developed with AI assistance (Claude Code).</em></p>

## Features

### 📦 Backup Engine
- **Incremental backups** — Only downloads new messages since last backup
- **Scheduled execution** — Configurable cron schedule (default: every 6 hours)
- **Real-time listener** — Catch edits, deletions, and new messages instantly between backups
- **Album support** — Groups photos/videos sent together as albums
- **Service messages** — Tracks group photo changes, title changes, user joins/leaves
- **Forwarded message info** — Shows original sender name for forwarded messages
- **Channel signatures** — Displays post author when channels have signatures enabled
- **Media deduplication** — Symlinks identical files to save disk space
- **Avatars always fresh** — Profile photos updated on every backup run

### 🎬 Media Support
- Photos, videos, documents, stickers, GIFs
- Voice messages and audio files with in-browser player
- Polls with vote counts and results
- Configurable size limits and selective download

### 🌐 Web Viewer
- **Telegram-like dark UI** — Feels like the real app
- **Mobile-friendly** — Responsive design with iOS/Android optimizations; on phones, **system / browser back** leaves an open (non-forum) chat and returns to the chat list via the History API
- **Sidebar (desktop)** — Drag-to-resize between 220px and 600px; default width scales with viewport when no saved preference; chat titles truncate on one line without covering dates
- **Sidebar controls** — Role icon in the header (crown for super admin), with Settings/Logout consolidated into the same header row
- **Folder filtering** — Full-width `All Chats` dropdown with multi-folder selection (union filter); `All Chats` is exclusive and clears folder selections
- **Integrated lightbox** — View photos and videos without leaving the page
- **Keyboard navigation** — Arrow keys to browse media, Esc to close
- **Real-time updates** — WebSocket sync shows new messages instantly (the client connects only after login when viewer authentication is enabled, so the login screen does not open a failing socket)
- **Push notifications** — Get notified even when browser is closed
- **Full-text search** — SQLite FTS5 search across all messages with fallback to pattern matching
- **7 themes** — Midnight, Telegram Classic, AMOLED Black, Nord, Monokai, Solarized Dark, and Light Default with auto-detect support
- **Keyboard shortcuts** — j/k navigation, arrow keys, Space/PageDown scrolling, Esc to close lightbox
- **Context menus** — Right-click on messages for copy, permalink, delete actions
- **Message permalinks** — Shareable deep links (`#/chat/{id}/msg/{id}`) to specific messages
- **HTML (offline) export** — Download a chat as a ZIP of HTML pages that open in any browser without a server, with the photos, voice notes and videos you pick playable inside; `telegram-archive export-chat` writes the same ZIP (or the viewer's JSON) from the command line
- **JSON / CSV export** — Download chat history with date range filters. Every message says whether it was deleted (`is_deleted`, `deleted_at`) or edited (`edit_date`), lists its media (`media`) and every earlier text and media the archive kept (`versions`); `changed_since` exports only the messages that changed since a time, old ones included
- **What changed** — One feed of the deletions, edits, replaced media and (opt-in) reactions taken back the archive kept, for every chat or just the open one; paged losslessly with `next_cursor`

### 🔒 Security & Privacy
- **Multi-user access control** — Master account + DB-backed viewer accounts with per-user chat whitelists
- **Admin panel** — Create, edit, delete viewer accounts with fine-grained chat permissions
- **Audit logging** — Track all login attempts, admin actions, and API access
- **Authenticated media** — Media files require login and respect per-user permissions
- **Mass deletion protection** — Rate limiting prevents accidental data loss
- **Runs as non-root** — Docker best practices

### 🗄️ Database
- **SQLite** (default) — Zero config, single file
- **PostgreSQL** — For larger deployments with real-time LISTEN/NOTIFY

## 🗺️ Roadmap

See **[docs/CHANGELOG.md](docs/CHANGELOG.md)** for complete version history.

Have a feature request? [Open an issue](https://github.com/GeiserX/Telegram-Archive/issues)!

## 📸 Screenshots

<details>
<summary>Click to view Desktop and Mobile screenshots</summary>

### Desktop
![Desktop View](assets/Telegram-Archive-1.png)

### Mobile
<img src="assets/Telegram-Archive-2.png" width="300" alt="Mobile View">

</details>

## Docker Images

Two separate Docker images are available (v4.0+):

| Image | Purpose | Size |
|-------|---------|------|
| `drumsergio/telegram-archive` | Backup scheduler (requires Telegram credentials) | ~300MB |
| `drumsergio/telegram-archive-viewer` | Web viewer only (no Telegram client) | ~150MB |

> 📦 **Upgrading from v3.x?** See [Upgrading from v3.x to v4.0](#upgrading-from-v3x-to-v40) for migration instructions.

## Quick Start

### 1. Get Telegram API Credentials

1. Go to https://my.telegram.org/apps
2. Log in with your phone number
3. Create a new application (any name/platform)
4. Note your **API ID** (numbers) and **API Hash** (letters+numbers)

### 2. Deploy with Docker

```bash
# Clone the repository
git clone https://github.com/GeiserX/Telegram-Archive
cd Telegram-Archive

# Create data directories
mkdir -p data/session data/backups
chmod -R 755 data/

# Configure environment
cp .env.example .env
```

**Edit `.env`** with your credentials:
```bash
TELEGRAM_API_ID=12345678          # Your API ID
TELEGRAM_API_HASH=abcdef123456    # Your API Hash  
TELEGRAM_PHONE=+1234567890        # Your phone (with country code)
VIEWER_USERNAME=admin             # Required for web access
VIEWER_PASSWORD=change-this       # Required for web access
```

**Optional: enable a SOCKS5 proxy for all Telegram connections** (useful in regions where Telegram is blocked or behind corporate firewalls)
```bash
TELEGRAM_PROXY_TYPE=socks5
TELEGRAM_PROXY_ADDR=127.0.0.1
TELEGRAM_PROXY_PORT=1080
TELEGRAM_PROXY_USERNAME=
TELEGRAM_PROXY_PASSWORD=
TELEGRAM_PROXY_RDNS=false
```

### 3. Authenticate with Telegram

**Option A: Using the provided scripts (recommended for fresh installs)**

```bash
# Run authentication
./init_auth.sh    # Linux/Mac
# init_auth.bat   # Windows
```

**Option B: Direct Docker command (for existing deployments or re-authentication)**

If your session expires or you need to re-authenticate an existing container:

```bash
# Generic command - adjust volume paths and credentials
docker run -it --rm \
  -e TELEGRAM_API_ID=YOUR_API_ID \
  -e TELEGRAM_API_HASH=YOUR_API_HASH \
  -e TELEGRAM_PHONE=+YOUR_PHONE_NUMBER \
  -e SESSION_NAME=telegram_backup \
  -v /path/to/your/session:/data/session \
  drumsergio/telegram-archive:7.7.0 \
  python -m src auth
```

**Example for docker compose deployment:**

```bash
# If using docker compose with a session volume
docker run -it --rm \
  --env-file .env \
  -v ./data:/data \
  drumsergio/telegram-archive:7.7.0 \
  python -m src auth

# Then restart the backup container
docker compose restart telegram-backup
```

**What happens during authentication:**
1. The script connects to Telegram's servers
2. Telegram sends a verification code to your Telegram app (check "Telegram" chat)
3. Enter the code when prompted
4. If you have 2FA enabled, enter your password when prompted
5. Session is saved to the mounted volume for future use

### 4. Start Services

```bash
docker compose up -d
```

**View your backup** at http://localhost:8000

The default compose binds the viewer to `127.0.0.1`. Put it behind a reverse proxy only after setting `VIEWER_USERNAME` and `VIEWER_PASSWORD`. To deliberately run without auth for a local-only viewer, set `ALLOW_ANONYMOUS_VIEWER=true`.

### Common Issues

| Problem | Solution |
|---------|----------|
| `Permission denied` | Run `chmod -R 755 data/` |
| `init_auth.sh: command not found` | Run `chmod +x init_auth.sh` first |
| Viewer shows no data | Both containers need same database path - see [Database Configuration](#database-configuration) |
| `Failed to authorize` | Re-run `./init_auth.sh` |

## Web Viewer

The standalone viewer image (`drumsergio/telegram-archive-viewer`) lets you browse backups without running the backup scheduler.

```yaml
# Example: Viewer-only deployment
services:
  telegram-viewer:
    image: drumsergio/telegram-archive-viewer:7.7.0
    ports:
      - "127.0.0.1:8000:8000"
    environment:
      BACKUP_PATH: /data/backups
      DATABASE_DIR: /data/db
      VIEWER_USERNAME: admin
      VIEWER_PASSWORD: your-secure-password
      VIEWER_TIMEZONE: Europe/Madrid
    volumes:
      # SQLite needs write access for WAL files, sessions, audit logs, and thumbnails.
      # Use :ro only when the database is PostgreSQL and media is mounted separately.
      - /path/to/data:/data
```

Browse your backups at **http://localhost:8000**

## Configuration

All settings are configured via environment variables. Set them in your `.env` file or as `environment:` entries in `docker-compose.yml`. See [`.env.example`](.env.example) for a ready-to-use template.

> **`ENABLE_LISTENER` is a master switch.** When set to `false` (the default), all `LISTEN_*` and `MASS_OPERATION_*` variables have no effect. You only need to configure those when you set `ENABLE_LISTENER=true`.

### Environment Variables

The **Scope** column shows whether each variable applies to the backup scheduler (**B**), the web viewer (**V**), or both (**B/V**).

| Variable | Default | Scope | Description |
|----------|---------|:-----:|-------------|
| **Telegram Credentials** | | | |
| `TELEGRAM_API_ID` | *required* | B | API ID from [my.telegram.org](https://my.telegram.org/apps) |
| `TELEGRAM_API_HASH` | *required* | B | API Hash from [my.telegram.org](https://my.telegram.org/apps) |
| `TELEGRAM_PHONE` | *required* | B | Phone number with country code (e.g., `+1234567890`) |
| `TELEGRAM_PROXY_TYPE` | - | B | Optional proxy type for all Telegram clients. Currently supports `socks5` |
| `TELEGRAM_PROXY_ADDR` | - | B | SOCKS5 proxy host or IP address |
| `TELEGRAM_PROXY_PORT` | - | B | SOCKS5 proxy port |
| `TELEGRAM_PROXY_USERNAME` | - | B | Optional SOCKS5 username |
| `TELEGRAM_PROXY_PASSWORD` | - | B | Optional SOCKS5 password |
| `TELEGRAM_PROXY_RDNS` | `false` | B | Use remote DNS resolution through the SOCKS5 proxy |
| **Backup Schedule & Storage** | | | |
| `SCHEDULE` | `0 */6 * * *` | B | Cron expression for backup frequency |
| `BACKUP_PATH` | `/data/backups` | B/V | Base path for backup data and media |
| `DOWNLOAD_MEDIA` | `true` | B | Download media files (photos, videos, documents) |
| `MAX_MEDIA_SIZE_MB` | `100` | B | Skip media files larger than this (MB) |
| `BATCH_SIZE` | `100` | B | Messages processed per database batch |
| `CHECKPOINT_INTERVAL` | `1` | B | Save backup progress every N batch inserts (lower = safer resume after crash) |
| `DATABASE_TIMEOUT` | `60.0` | B/V | Database operation timeout in seconds |
| `SESSION_NAME` | `telegram_backup` | B | Telethon session file name |
| `DEDUPLICATE_MEDIA` | `true` | B | Symlink identical media files across chats to save disk space |
| `SYNC_DELETIONS_EDITS` | `false` | B | Batch-check ALL messages for edits/deletions each run (expensive!) |
| `SYNC_DELETIONS_EDITS_DAYS` | `0` | B | Limit `SYNC_DELETIONS_EDITS` to messages posted in the last N days, newest first. `0` re-checks every message. Floored at 0; a non-number stops startup. Changes to older messages wait for a run with `0`, or for the rotation below |
| `SYNC_DELETIONS_EDITS_OLDER_PER_RUN` | `0` | B | With `SYNC_DELETIONS_EDITS=true` and `SYNC_DELETIONS_EDITS_DAYS` above 0, also re-check up to N messages older than the window per run, rotating over the chats (never finished first, then partway, then the oldest finished pass), so every stored message is re-checked over several runs. Each request to Telegram counts as 100. `0` is off; ignored unless both other settings are on. Floored at 0; a non-integer stops startup |
| `DELETION_MODE` | `soft` | B | What a deletion Telegram reports does: `soft` keeps the message and marks it deleted (files untouched); `hard` removes the message, its media rows and their files, keeping any file another row still names and any `_shared` file still in use |
| `VERIFY_MEDIA` | `false` | B | Re-download missing or corrupted media files |
| `STATS_CALCULATION_HOUR` | `3` | B | Hour (0-23) to recalculate backup statistics daily |
| `PRIORITY_CHAT_IDS` | - | B | Comma-separated chat IDs to process first in all operations |
| `SKIP_MEDIA_CHAT_IDS` | - | B | Skip media downloads for specific chats (messages still backed up with text) |
| `SKIP_MEDIA_DELETE_EXISTING` | `true` | B | Delete existing media files and DB records for chats in skip list to reclaim storage |
| `SKIP_TOPIC_IDS` | - | B | Skip specific topics in forum supergroups (format: `chat_id:topic_id,...`) |
| `LOG_LEVEL` | `INFO` | B/V | Logging verbosity: `DEBUG`, `INFO`, `WARNING`/`WARN`, `ERROR` |
| **Chat Filtering** | | | See [Chat Filtering](#chat-filtering) below |
| `CHAT_IDS` | - | B | **Whitelist mode**: backup ONLY these chats (ignores all other filters) |
| `CHAT_TYPES` | `private,groups,channels` | B | **Type-based mode**: comma-separated chat types to backup |
| `GLOBAL_EXCLUDE_CHAT_IDS` | - | B | Exclude specific chats (any type) |
| `GLOBAL_INCLUDE_CHAT_IDS` | - | B | Force-include specific chats (any type) |
| `PRIVATE_EXCLUDE_CHAT_IDS` | - | B | Exclude specific private chats |
| `PRIVATE_INCLUDE_CHAT_IDS` | - | B | Force-include specific private chats |
| `GROUPS_EXCLUDE_CHAT_IDS` | - | B | Exclude specific groups |
| `GROUPS_INCLUDE_CHAT_IDS` | - | B | Force-include specific groups |
| `CHANNELS_EXCLUDE_CHAT_IDS` | - | B | Exclude specific channels |
| `CHANNELS_INCLUDE_CHAT_IDS` | - | B | Force-include specific channels |
| **Real-time Listener** | | | See [Real-time Listener](#real-time-listener) below |
| `ENABLE_LISTENER` | `false` | B | **Master switch** — enables all `LISTEN_*` features below |
| `LISTEN_EDITS` | `true` | B | Apply text edits in real-time |
| `LISTEN_DELETIONS` | `false` | B | Mirror deletions from Telegram. Opt-in only; enabling this can delete archived messages |
| `LISTEN_NEW_MESSAGES` | `true` | B | Save new messages in real-time between scheduled backups |
| `LISTEN_NEW_MESSAGES_MEDIA` | `false` | B | Also download media immediately (vs. next scheduled backup) |
| `LISTEN_CHAT_ACTIONS` | `true` | B | Track chat photo, title, and member changes |
| `MASS_OPERATION_THRESHOLD` | `10` | B | Max operations per chat before rate limiting triggers |
| `MASS_OPERATION_WINDOW_SECONDS` | `30` | B | Sliding window for counting operations (seconds) |
| `MASS_OPERATION_BUFFER_DELAY` | `2.0` | B | Deprecated compatibility setting; operations are rate-limited, not buffered |
| **Database** | | | See [Database Configuration](#database-configuration) below |
| `DATABASE_URL` | - | B/V | Full database URL (highest priority, overrides all below) |
| `DB_TYPE` | `sqlite` | B/V | Database engine: `sqlite` or `postgresql` |
| `DB_PATH` | `$BACKUP_PATH/telegram_backup.db` | B/V | Path to SQLite database file |
| `DATABASE_PATH` | - | B/V | Full path to SQLite file (v2 compatible alias for `DB_PATH`) |
| `DATABASE_DIR` | - | B/V | Directory containing `telegram_backup.db` (v2 compatible) |
| `POSTGRES_HOST` | `localhost` | B/V | PostgreSQL host |
| `POSTGRES_PORT` | `5432` | B/V | PostgreSQL port |
| `POSTGRES_USER` | `telegram` | B/V | PostgreSQL username |
| `POSTGRES_PASSWORD` | - | B/V | PostgreSQL password (required when using PostgreSQL) |
| `POSTGRES_DB` | `telegram_backup` | B/V | PostgreSQL database name |
| **Viewer & Authentication** | | | |
| `VIEWER_USERNAME` | - | V | Master web viewer username |
| `VIEWER_PASSWORD` | - | V | Master web viewer password |
| `ALLOW_ANONYMOUS_VIEWER` | `false` | V | Explicitly allow unauthenticated local viewer mode |
| `AUTH_SESSION_DAYS` | `30` | V | Days before re-authentication is required |
| `OIDC_ISSUER` / `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` / `OIDC_REDIRECT_URI` | - | V | Single sign-on with an OpenID Connect provider (authorization code + PKCE). Off unless all four are set and a password login is configured; the redirect URI is `https://<viewer>/api/oidc/callback` |
| `OIDC_SCOPES` | `openid email profile` | V | Scopes requested from the provider |
| `OIDC_USERNAME_CLAIM` | `email` | V | ID-token claim that names the user; lowercased except `sub` and `oid`. With `email`, the token must carry `email_verified: true` |
| `OIDC_ALLOW_UNVERIFIED_EMAIL` | `false` | V | Accept an email identity whose token omits `email_verified` (for Cloudflare Access, which never sends it); an explicit `false` is always refused |
| `OIDC_ADMIN_USERS` | - | V | Comma-separated claim values that get the master role; removing one ends their master sessions |
| `OIDC_ADMIN_GROUPS` | - | V | Comma-separated provider group names whose members get the master role, alongside `OIDC_ADMIN_USERS` (Authentik's admin group: `authentik Admins`). Compared exactly, case-sensitive |
| `OIDC_GROUPS_CLAIM` | `groups` | V | ID-token claim that lists the user's groups (Authentik sends `groups` with the `profile` scope) |
| `OIDC_GROUP_SESSION_HOURS` | `12` | V | Hours a master session granted by a group lasts before the person must sign in again |
| `OIDC_USER_MAP` | - | V | `claim=account` pairs attaching a person to an existing viewer account (pointing at the env login name gives master) |
| `OIDC_DEFAULT_ACCESS` | `none` | V | Chat access of auto-created SSO viewers: `none` or `all` |
| `OIDC_PROVIDER_NAME` | `single sign-on` | V | Login button label: "Sign in with <name>" |
| `DISPLAY_CHAT_IDS` | - | V | Restrict viewer to specific chats (comma-separated IDs) |
| `TRUST_PROXY_HEADERS` | `false` | V | Trust `X-Forwarded-For` / `X-Real-IP` only when your reverse proxy overwrites them |
| `INTERNAL_PUSH_SECRET` | - | B/V | Shared secret for SQLite backup-to-viewer realtime push over Docker/private networks |
| `VIEWER_HOST` | `localhost` | B | Viewer host for SQLite realtime push from backup/listener |
| `VIEWER_PORT` | `8080` | B | Viewer port for SQLite realtime push from backup/listener |
| `VIEWER_TIMEZONE` | `Europe/Madrid` | V | Timezone for displayed timestamps ([tz database names](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones)) |
| `SHOW_STATS` | `true` | V | Show **Admin → Stats** tab and backup statistics panel in the viewer (when `false`, the tab is hidden) |
| **Security** | | | |
| `CORS_ORIGINS` | `*` | V | Allowed CORS origins, comma-separated (e.g., `https://my.domain.com`). Credentials auto-disabled when `*` |
| `SECURE_COOKIES` | `auto` | V | `Secure` flag on auth cookies. Auto-detects from request protocol (`X-Forwarded-Proto` / scheme). Override with `true` or `false` |
| **Notifications** | | | |
| `PUSH_NOTIFICATIONS` | `basic` | V | `off` = disabled, `basic` = in-browser only, `full` = Web Push (works with browser closed) |
| `VAPID_PRIVATE_KEY` | *auto-generated* | V | Custom VAPID private key for Web Push |
| `VAPID_PUBLIC_KEY` | *auto-generated* | V | Custom VAPID public key for Web Push |
| `VAPID_CONTACT` | `mailto:admin@example.com` | V | Contact email included in Web Push requests |

> **Single sign-on with several archives behind the account router:** an account hand-off carries the master role to the other archive, which keeps it only while its own config backs that name. Give every archive the same `OIDC_ADMIN_USERS`, `OIDC_ADMIN_GROUPS` and `AUTH_PROXY_ADMIN_USERS`. Removing an identity from `OIDC_ADMIN_USERS` ends its master sessions on their next request; removing an `OIDC_USER_MAP` entry that points at the env login name does not, so end those sessions in **Admin → Sessions**.

> **Master from a provider group:** with `OIDC_ADMIN_GROUPS=authentik Admins`, anyone the ID token lists in that group signs in as master. The viewer cannot ask the provider again, so removing a person from the group in Authentik takes effect at their next sign-in, or when their session ends: a group-granted master session lasts at most `OIDC_GROUP_SESSION_HOURS` (12 by default), so a removed admin loses master within that time. Removing the group from `OIDC_ADMIN_GROUPS` ends such sessions on their next request. Which group granted a session is kept in the viewer's memory only, so after a viewer restart a group-granted admin signs in with single sign-on again. An account hand-off carries the granting groups and the original sign-in time to the other archive. A group-granted admin stays signed in there only when that archive's own `OIDC_ADMIN_GROUPS` lists one of those groups, and its `OIDC_GROUP_SESSION_HOURS` still counts from the original sign-in, so switching archives never extends the session. Where the other archive does not list the group, the admin signs in with single sign-on there.

### Chat Filtering

There are **two modes** for selecting which chats to backup:

**Mode 1 — Whitelist** (simple): set `CHAT_IDS` to backup **only** those specific chats. All other filtering variables are ignored.

```bash
CHAT_IDS=-1001234567890,-1009876543210    # Only these 2 chats, nothing else
```

**Mode 2 — Type-based** (default): use `CHAT_TYPES` to backup all chats of certain types, then fine-tune with include/exclude lists:

```bash
# Backup all private chats and groups (no channels)
CHAT_TYPES=private,groups

# Backup all channels except one
CHAT_TYPES=channels
CHANNELS_EXCLUDE_CHAT_IDS=-1001234567890

# Backup groups plus one specific channel
CHAT_TYPES=groups,channels
CHANNELS_INCLUDE_CHAT_IDS=-1001234567890
```

> Include variables are **allow-lists**, not additive overrides. `GLOBAL_INCLUDE_CHAT_IDS` limits all selected types to those IDs; type-specific include variables limit only that type. For the simplest exclusive selection, use `CHAT_IDS`.

**Chat ID format** — Telegram uses "marked" IDs:
- **Users**: positive numbers (`123456789`)
- **Basic groups**: negative (`-123456789`)
- **Supergroups/Channels**: negative with `-100` prefix (`-1001234567890`)

Find a chat's ID by forwarding a message to [@userinfobot](https://t.me/userinfobot).

**Topic filtering** — For forum-enabled supergroups, you can exclude specific topics without excluding the entire chat using `SKIP_TOPIC_IDS`:

```bash
# Skip topics 42 and 1337 in one chat, and topic 7 in another
SKIP_TOPIC_IDS=-1001234567890:42,-1001234567890:1337,-1009876543210:7
```

> Note: The topic-creating service message (1 per topic) may still be backed up since it lacks `reply_to` metadata. This does not affect user-generated content.

### Real-time Listener

The scheduled backup only captures new messages. To also track edits and deletions between backups, enable the real-time listener:

```yaml
ENABLE_LISTENER: "true"        # Master switch — required
LISTEN_EDITS: "true"           # Track text edits (safe, default: true)
LISTEN_DELETIONS: "false"      # Keep archive entries when Telegram messages are deleted
LISTEN_NEW_MESSAGES: "true"    # Save new messages instantly (default: true)
```

**How it works:** stays connected to Telegram between scheduled backups, captures changes as they happen, and automatically reconnects if disconnected.

**Backup protection:** `LISTEN_DELETIONS=false` is the safe default. Set `LISTEN_DELETIONS=true` only if you explicitly want mirror behavior where Telegram deletions also remove archived messages.

**Restart replay:** on its first start the listener loads the update state Telethon saved in the session file and asks Telegram for what it missed, after its handlers are attached, so edits and deletions made while the container was down are replayed like live updates (deletions still need `LISTEN_DELETIONS=true` and count against the rate limiter below). The startup log shows `Catch-up: resuming from update state dated ...`, or `No saved update state, nothing to replay`. When Telegram answers that too much was missed (roughly 100+ updates in one channel), the replay of that chat is dropped with a `replay as too long (pts A→B)` warning; `SYNC_DELETIONS_EDITS` then recovers the edits and deletions. A one-shot command run with the same session in between saves the current state, so nothing is left to replay. Reactions are not replayed.

**Alternative — batch sync:** set `SYNC_DELETIONS_EDITS=true` to check ALL backed-up messages on each scheduled run. Telegram answers about 300 ids per 30 seconds, so on a large archive one sweep can take more than a day. `SYNC_DELETIONS_EDITS_DAYS=N` re-checks only messages posted in the last N days; edits and deletions of older posts are then seen only on a run with `SYNC_DELETIONS_EDITS_DAYS=0`, unless `SYNC_DELETIONS_EDITS_OLDER_PER_RUN=M` is set: each run then also re-checks up to M older messages, one budget shared by all chats. Chats that never finished a check go first, then one partway through, then the one whose last finished check is oldest. Each chat resumes below a cursor saved after every request, so the full check spreads over many runs. A request that keeps failing is skipped and asked again on the chat's next pass; a FloodWait or a lost connection stops the rotation until the next run.

**Monitoring:** a running listener writes `listener_heartbeat` to the metadata table every 30 seconds, together with `listener_last_update` (when it last handled any Telegram update), `listener_deletions_blocked` (deletions the rate limiter refused since it started) and `listener_last_rate_limit` (UTC). `telegram-archive status` reads them; see [CLI Commands](#cli-commands). Each blocked deletion event logs one warning with the message ids and how to record them.

### Mass Operation Protection

When the listener is enabled and `LISTEN_DELETIONS=true`, a sliding-window rate limiter limits mass deletion damage:

1. Operations under the threshold are applied immediately
2. A sliding window tracks operations per chat over `MASS_OPERATION_WINDOW_SECONDS`
3. When `MASS_OPERATION_THRESHOLD` is exceeded, remaining operations are blocked for that window

**Example:** someone deletes 50 messages in 10 seconds with default settings (threshold=10, window=30s) — the first 10 are applied, remaining 40 are blocked. For **zero** deletions from your backup, set `LISTEN_DELETIONS=false`.

### Database Configuration

Telegram Archive supports **SQLite** (default, zero-config) and **PostgreSQL** (better for large deployments with real-time LISTEN/NOTIFY).

> **Viewer shows no data?** Both backup and viewer containers must access the **same database**. Ensure `DB_TYPE` and `DB_PATH` (or `DATABASE_URL`) match in both services.

**SQLite path resolution** (highest priority first): `DATABASE_URL` → `DATABASE_PATH` → `DATABASE_DIR` → `DB_PATH` → `$BACKUP_PATH/telegram_backup.db`

**Using PostgreSQL:**

1. Uncomment the `postgres` service in `docker-compose.yml`
2. Set `DB_TYPE=postgresql` and `POSTGRES_PASSWORD` in your `.env`, or use a full `DATABASE_URL`
3. Uncomment `depends_on` in both backup and viewer services
4. Run `docker compose up -d`

## Updating to Latest Version

### Using Pre-built Images (Recommended)

If you're using the default `docker-compose.yml` with images from Docker Hub:

```bash
# Pull latest images and recreate containers
docker compose pull
docker compose up -d
```

Or in one command:
```bash
docker compose up -d --pull always
```

> **Note:** Running `git pull` only updates source code, not Docker images. You must use `docker compose pull` to get new container versions.

### Building from Source

If you've modified the code or prefer building locally:

```bash
git pull
docker build -t drumsergio/telegram-archive:latest .
docker build -t drumsergio/telegram-archive-viewer:latest -f Dockerfile.viewer .
docker compose up -d
```

### Pinning Versions

For production stability, pin to specific versions instead of `latest`:

```yaml
services:
  telegram-backup:
    image: drumsergio/telegram-archive:7.7.0  # Pin to a reviewed release
```

Check [Releases](https://github.com/GeiserX/Telegram-Archive/releases) for available versions.

## ⚠️ Upgrading (Breaking Changes)

For major version upgrades with breaking changes and migration scripts, see **[docs/CHANGELOG.md](docs/CHANGELOG.md)**.

## CLI Commands

### Local Development

#### Option 1: Install with pip (Recommended)

Install the package in editable mode to get the `telegram-archive` command:

```bash
# Install in editable mode
pip install -e .

# Now telegram-archive is available system-wide
telegram-archive --help
telegram-archive --data-dir ./data list-chats
telegram-archive --data-dir ./data stats
telegram-archive --data-dir ./data backup

# Export to JSON
telegram-archive --data-dir ./data export -o backup.json -s 2024-01-01 -e 2024-12-31

# Export only what changed since the last run (edits, deletions, reactions on old messages too)
telegram-archive --data-dir ./data export -o changes.json --changed-since 2026-06-01T03:59:55Z

# One chat, as the viewer's Export downloads it: JSON, or the offline HTML ZIP with media
telegram-archive --data-dir ./data export-chat --chat=-1001234567890
telegram-archive --data-dir ./data export-chat --chat @channel --format html --media photo,voice,video --max-file-mb 100
```

#### Option 2: Run directly without installation

For development without installing, use the `telegram-archive` executable script:

```bash
# Show all available commands
./telegram-archive --help

# Use custom data directory (instead of /data)
./telegram-archive --data-dir ./data list-chats
./telegram-archive --data-dir ./data stats
./telegram-archive --data-dir ./data backup

# Or symlink to PATH for easier access
sudo ln -s $(pwd)/telegram-archive /usr/local/bin/telegram-archive
telegram-archive --data-dir ./data list-chats
```

### Docker Usage

All commands use the unified `python -m src` interface inside containers:

```bash
# Show all available commands
docker compose exec telegram-backup python -m src --help

# View statistics
docker compose exec telegram-backup python -m src stats

# Archive health for cron/monitoring (exit 0 healthy, 1 unhealthy or unreadable)
docker compose exec telegram-backup python -m src status
docker compose exec telegram-backup python -m src status --json

# List chats
docker compose exec telegram-backup python -m src list-chats

# Export to JSON
docker compose exec telegram-backup python -m src export -o backup.json

# Export date range
docker compose exec telegram-backup python -m src export -o backup.json -s 2024-01-01 -e 2024-12-31

# Export only the messages whose archive record changed since a time (ISO 8601; no offset = UTC)
docker compose exec telegram-backup python -m src export -o changes.json --changed-since 2026-06-01T03:59:55Z

# Manual backup run (one-time)
docker compose exec telegram-backup python -m src backup

# Re-authenticate (if session expires)
docker compose exec -it telegram-backup python -m src auth
```

### status

`status` reads the database only (no Telegram login, the viewer need not run) and reports the last backup run, the listener, the cached archive counts and the database size. It prints counts and times only, never chat ids, titles or text. It **exits 1** when:

- no backup run has ever started;
- the last run did not finish: it is not running, and the statistics a run writes after its message sweep are older than its start;
- the schedule has fired twice since the last run started (one missed tick is allowed, because a tick that arrives while a run is still going is skipped). The schedule is the viewer's override (`backup.schedule` setting) when set, else `SCHEDULE`, read in the command's local time, so run it with the backup's `TZ` (inside the backup container this is already the case);
- `ENABLE_LISTENER=true` and the listener has stamped no heartbeat in the last 3 minutes;
- or the configuration is invalid, the database cannot be read, or the schedule is not a valid cron string. Then it prints `Status failed: <error>` on stderr.

Otherwise it exits 0. `--json` prints the payload with `healthy`, `problems` and `schedule` added; log lines go to stderr, so stdout holds only the JSON. The statistics are also recalculated by the viewer (daily and on demand), so a recalculation after a failed run hides that failure until the next run starts.

### Export format

Both exports, the viewer's `GET /api/chats/{chat_id}/export` and `export -o FILE`, read every message with its media and kept history from one snapshot of the archive. Every key they wrote before keeps its meaning; these are added:

- Each message has `media`, its current media as a list of `media_id`, `type`, `file_name`, `file_size`, `mime_type`, `width`, `height` and `duration` (no file path), and `versions`, every earlier version the archive kept, oldest first, whatever its date: `text`, `date`, `captured_at`, `source`, `entities`, `rich_message` and `media`, the earlier media an edit replaced. Earlier media with no text version of its moment is its own entry, with `text` null and `media_only` true.
- The viewer's JSON gains `is_deleted`, `deleted_at` and `edit_date` on each message (the CLI file already had them). The flat `message_versions` list stays in both files for existing readers; each message's `versions` is the complete one.
- The CLI's `statistics` gain `total_kept_versions`, `total_media` and `total_deleted_messages`; `total_message_versions` still counts the flat list.
- The CSV keeps its first six columns (`id`, `date`, `sender_name`, `text`, `media_type`, `media_file`, one row per current media of a message) and appends `media_id`, `is_deleted`, `deleted_at`, `edit_date` and `earlier_versions` (how many versions were kept). Earlier media is in the JSON only.

`--changed-since TIMESTAMP` (CLI) and `changed_since` (viewer) keep only the messages whose archive record changed at or after that time: first stored, deleted, an earlier text or media kept, a later poll or preview state, or a new reaction state. Each kept message carries its whole history. ISO 8601: `Z` or an offset converts to UTC, a time with neither is UTC, a bare date is its midnight. It narrows the chat and date filters, never widens them, and is recorded under `filters.changed_since`. Changes written into the message row itself (a pin, a late media download) do not select a message, so run a full export now and then. For a schedule, start each run from the previous run's start time minus a few seconds and keep the newest copy of a message by (`chat_id`, `id`).

### HTML (offline) export

`GET /api/chats/{chat_id}/export?format=html` streams a ZIP laid out like a Telegram Desktop HTML export (`messages.html`, `messages2.html`…, `css/style.css`, media in tdesktop's folders, all under `ChatExport_<chat name>/`), so `telegram-archive import` reads it back. The pages carry no script and no remote resource. `index.html` says when and with what options the export was made, whether it is windowed (`date_from`, `date_to`, `changed_since` work as for JSON) and how many media were left out and why.

- `media` — the kinds to copy, comma separated: `photo`, `video`, `voice`, `video_note`, `gif`, `sticker`, `file` (documents and audio). None when absent: a text-only export, every media drawn as a card.
- `max_file_mb` — leave out any file larger than this (1 to 3900, default 50); it is drawn as a card naming the limit.
- `players` — `true` (default) plays audio and video inside the page (at most 40 players per page), `false` shows link cards as Telegram Desktop does.

The ZIP is written while it downloads, so memory stays bounded however many GB of media a chat holds; the messages are read first, so the database is never held open for the download. Media files come from the archive's media folder: a `_shared` dedup link is followed to the real file and its bytes are copied (never the link), a link that leads out of the media folder is never followed, and a file the archive never downloaded is said to be one. The same per-user rules as JSON and CSV apply: a restricted viewer exports only its chats, and a login without downloads gets 403. `media`, `max_file_mb` and `players` with `format=json` or `csv` are a 400.

`export-chat` writes the same file without the viewer: `--chat` takes the chat id (`--chat=-100…` for a negative id) or `@username`; `--format json|html`, `--media`, `--max-file-mb`, `--no-players`, `--from`/`--to` (inclusive, a bare `--to` date covers that whole day) and `--changed-since` mirror the viewer's options. The file goes to the current directory under the viewer's download name unless `-o PATH` is given (`-o -` writes JSON to stdout); it is written beside its target and moved into place only when complete, and an existing file is never replaced without `--force`. Exit code 2 for a refused argument, 1 when the chat is not found or the export fails. `export` is unchanged.

`GET /api/changes` lists `deleted`, `edited` and `media_replaced` rows newest first, and `reaction` rows (reactions taken back) with `reactions=true`; `chat_id` narrows it to one chat (403 outside the viewer's chats). Pass `next_cursor` back as `cursor` until it is null to walk every row exactly once, however many share a timestamp; `before`/`next_before` still work but skip rows that share the boundary date.

## Data Storage

```
data/
├── session/
│   └── telegram_backup.session
└── backups/
    ├── telegram_backup.db
    └── media/
        └── {chat_id}/
            └── {files}
```

## Troubleshooting

| Problem | Solution |
|---------|----------|
| "Failed to authorize" | Run `./init_auth.sh` again |
| "Permission denied" | `chmod -R 755 data/` |
| Media files missing/corrupted | Set `VERIFY_MEDIA=true` to re-download them |
| Backup interrupted | Set `VERIFY_MEDIA=true` once to recover missing files |
| Re-run touches every media file in a git-annex / DataLad backup | See [git-annex / DataLad layouts](#git-annex--datalad-layouts) below |
| "duplicate key value violates unique constraint reactions_pkey" | See [Reactions Sequence Fix](#reactions-sequence-fix-postgresql) below |

### git-annex / DataLad layouts

When the media tree is committed to git-annex (or DataLad), files appear
as symlinks pointing into the repository's annex object store. The
backup process treats an existing symlink as authoritative and never
overwrites it on re-run -- but content-hash deduplication only
recognizes existing `_shared/` blobs when their symlink targets are
reachable from the running process. If you mount only the working tree
into a container, the annex object store sits outside the mount and is
invisible to the backup.

For fully idempotent re-runs against an annex-managed archive, ensure
the annex object store is reachable -- typically by mounting the
repository root (not just the per-session subdirectory) and pointing
the data path at the session subdirectory inside it.

### Reactions Sequence Fix (PostgreSQL)

If you see this error during backup:
```
duplicate key value violates unique constraint "reactions_pkey"
DETAIL: Key (id)=(XXXX) already exists
```

**Cause:** The PostgreSQL sequence for `reactions.id` got out of sync with the actual data. This commonly occurs after database restores or migrations.

**Solutions:**

1. **Upgrade to v4.1.2+** (recommended) - The code automatically detects and recovers from this issue.

2. **Manual fix** - Run this SQL command:
   ```bash
   docker exec -i <postgres-container> psql -U telegram -d telegram_backup -c \
     "SELECT setval('reactions_id_seq', COALESCE((SELECT MAX(id) FROM reactions), 0) + 1, false);"
   ```

   Or use the provided script:
   ```bash
   curl -O https://raw.githubusercontent.com/GeiserX/Telegram-Archive/main/scripts/fix_reactions_sequence.sql
   docker exec -i <postgres-container> psql -U telegram -d telegram_backup < fix_reactions_sequence.sql
   ```

## Limitations

- Secret chats not supported (API limitation)
- Edit history not tracked (only latest version stored; enable `ENABLE_LISTENER=true` to track edits in real-time)
- Deleted messages before first backup cannot be recovered

## Ecosystem

| Project | Type | Description |
|---------|------|-------------|
| [telegram-archive-mcp](https://github.com/GeiserX/telegram-archive-mcp) | MCP Server | Query archived messages from AI assistants |
| [n8n-nodes-telegram-archive](https://github.com/GeiserX/n8n-nodes-telegram-archive) | n8n Node | Workflow automation for Telegram Archive |

## Other Telegram Projects by GeiserX

- [paperless-telegram-bot](https://github.com/GeiserX/paperless-telegram-bot) — Manage Paperless-NGX documents through Telegram
- [AskePub](https://github.com/GeiserX/AskePub) — Telegram bot for ePub annotation with GPT-4
- [telegram-delay-channel-cloner](https://github.com/GeiserX/telegram-delay-channel-cloner) — Relay messages between channels with configurable delay
- [jellyfin-telegram-channel-sync](https://github.com/GeiserX/jellyfin-telegram-channel-sync) — Sync Jellyfin access with Telegram channel membership
- [telegram-slskd-local-bot](https://github.com/GeiserX/telegram-slskd-local-bot) — Automated music discovery and download via Telegram

## Supporters

> This project is made possible by generous supporters:
> **Calvin**

## License

GPL-3.0. See [LICENSE](LICENSE) for details.

Built with [Telethon](https://github.com/LonamiWebs/Telethon).
