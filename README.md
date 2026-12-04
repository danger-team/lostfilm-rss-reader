# LostFilm.tv RSS Reader

A Python CLI application for monitoring LostFilm.tv RSS feeds, accessing user-specific favorite lists, and resolving direct download links for `.torrent` files.

## Features

- 🔐 **Session-based Authentication** - Uses LostFilm.tv session tokens (`uid` and `usess`)
- 📡 **RSS Feed Monitoring** - Fetch global and favorites-only feeds
- 🔗 **Download Link Resolution** - Generate direct download URLs for torrent files
- ⏱️ **Rate Limiting** - Built-in 15-minute rate limiting to prevent IP blocking
- 🎨 **Beautiful CLI** - Rich formatted tables or JSON output
- 🔒 **Secure Credential Storage** - Environment variable support

## Requirements

- Python 3.12 or higher
- LostFilm.tv account credentials (`uid` and `usess` tokens)

## Installation

1. Clone or download this repository:

```bash
cd lostfilm-rss-reader
```

2. Install dependencies using `uv`:

```bash
uv sync --locked
```

## Configuration

### Getting Your Credentials

1. Log in to [LostFilm.tv](http://lostfilm.tv) in your web browser
2. Open browser developer tools (F12)
3. Go to the Application/Storage tab → Cookies
4. Find the `uid` and `usess` cookies
5. Copy their values

### Setting Up Credentials

You can provide credentials in two ways:

#### Option 1: Environment Variables (Recommended)

Create a `.env` file in the project root:

```bash
cp .env.example .env
```

Edit `.env` and add your credentials:

```
LOSTFILM_UID=your_user_id_here
LOSTFILM_USESS=your_session_token_here
```

#### Option 2: Command Line Arguments

Pass credentials directly via CLI flags (less secure):

```bash
uv run python -m lostfilm --uid YOUR_UID --usess YOUR_USESS list-favorites
```

## Usage

### List Favorite Episodes

Display the 10 latest episodes from your favorites list:

```bash
uv run python -m lostfilm list-favorites
```

Output in JSON format:

```bash
uv run python -m lostfilm list-favorites --json
```

Limit the number of results:

```bash
uv run python -m lostfilm list-favorites --limit 5
```

### Get Download URL

Get the direct download URL for a specific episode:

```bash
uv run python -m lostfilm get-download-url 12345
```

This will output:
```
http://tracktor.in/rssdownloader.php?id=12345
```

### Favourite Shows (Telegram bot)

When the `scheduler` runs with `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` set, the bot also manages favourite shows:

- **Mark as favourite** — every new-episode notification has a **☆ Add show to favourites** button (tap again to remove).
- **Automatic download** — new episodes of favourite shows are added to Deluge automatically (requires `DELUGE_URL`). The quality is chosen by `AUTO_DOWNLOAD_QUALITIES` (default `1080p,720p,SD,MP4`), and the result is shown in the notification.
- **List / remove** — send `/favourites` (or `/favorites`) to see your favourite shows; tap ❌ next to a show to remove it.

The bot only responds to the configured `TELEGRAM_CHAT_ID`. Favourites are stored in the SQLite database (`shows` table).

## Error Handling

The application handles various error conditions:

- **AuthenticationError**: Session tokens expired (HTTP 403)
- **ServerError**: Server temporarily unavailable (HTTP 503)
- **RateLimitError**: Requests made too frequently
- **ParseError**: RSS feed parsing failed

## Security Notes

- Never share your `usess` token - it provides full access to your account
- The `usess` token is never logged or printed to stdout
- Store credentials in `.env` file (which is gitignored) rather than hardcoding

## Rate Limiting

The application enforces a 15-minute minimum interval between requests to the same endpoint to prevent IP blocking. If you exceed this limit, you'll receive a `RateLimitError` with instructions on how long to wait.

## License

This project is provided as-is for personal use.
