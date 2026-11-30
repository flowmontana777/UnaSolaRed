# UnaRed Mini App

The Mini App is served by the existing `aiohttp` server used by the bot and WolvPay webhook. It does not start a second web process.

## Deployment configuration

The confirmed Railway domain is `https://telegram-bot-production-e2c78a29.up.railway.app`. The bot now uses this Mini App URL by default. You can still override it in Railway with `MINIAPP_URL` if the public domain changes:

```text
MINIAPP_URL=https://telegram-bot-production-e2c78a29.up.railway.app/miniapp
```

Keep the existing `TELEGRAM_BOT_TOKEN`, `DATABASE_PATH`, and `PORT` variables unchanged. No bot token or payment secret belongs in the HTML or browser code. The `aiohttp` dependency is already present in `requirements.txt`.

When `MINIAPP_URL` is a valid HTTPS URL, the main bot configures its Telegram menu button to open the Mini App. If the variable is absent or invalid, the existing Telegram menu button is left unchanged.

## Routes

- `GET /miniapp` serves the interface.
- `POST /api/miniapp/auth` validates Telegram `initData` server-side and returns the authenticated user's profile and wallet balance.

The API rejects invalid, duplicated, or expired initData fields. It reads `unared_customers` and `unared_wallets` using a read-only SQLite connection. This first integration does not create invoices, update balances, send notifications, or execute payments.

## Current scope

Profile and wallet balance are connected in read-only mode. Service modules, transaction history, notifications, payment flows, and admin tools remain unchanged and are not yet wired to the Mini App.
