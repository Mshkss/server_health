# server-health telegram bot

Sends to Telegram:
- average CPU/RAM usage for each 15-minute window
- alerts when CPU or RAM is above threshold (default 50%)
- on-demand report by command `/check` (or `/status`) in the same chat

## Quick start

1. Copy env:
   cp .env.example .env
2. Fill `TG_BOT_TOKEN` and `TG_CHAT_ID` in `.env`
3. Start:
   docker compose up -d --build
4. Logs:
   docker compose logs -f

## Notes

- Metrics are read from host `/proc` via read-only mount (`/proc:/host/proc:ro`), so values represent host server, not only container.
- Proxy is taken from `ALL_PROXY` env.
- For `/check`, `TG_CHAT_ID` must be numeric (`123...` or `-100...`).
