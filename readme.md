# Card Wars Kingdom Reversed-Engineered Server

This is a reversed-engineered server for Card Wars Kingdom, designed for version 1.0.17 but it should also work with 1.19.1 available here: https://github.com/shishkabob27/CardWarsKingdom.

**Disclaimer**: This server is intended for use only by individuals you trust, as it lacks essential security measures in this version.

Blueprints are sourced from the original CWK and may require changes.

## Setup

1. **Server Configuration**: Navigate to `CardWarsKingdom/Card Wars Kingdom_data/StreamingAssets/server_settings.json` and replace the `server_url` with the web address of the server you want to connect to. You should also replace `photon_chat_app_id` and `photon_pun_app_id` if you intend to use PVP and Chat.

2. **VPN Usage**: It is recommended to use a VPN when connecting to someone else's server as your IP address will be logged.

## Running the Server

Make sure to install the required packages using `pip install -r requirements.txt`.

To run the server locally: `python app.py` (listens on `0.0.0.0:5000` by default, or set `PORT` / `--port <port>`).

For production/online hosting on Linux/Docker, use [Gunicorn](https://gunicorn.org/):
`gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 8 --timeout 120 app:app`

## Starter Currencies (New Players)

New players automatically receive a valid starter save on first login (`GET /persist/game`) with configurable currencies (defaults: **999,999** Gems, Wishbones, Gold, and Craft/Customization Currency):

- Configure live via the Admin Panel at `/admin/starter` (or edit any individual player at `/admin/players/<player_id>`).
- Or edit `data/persist/starter_config.json`.
- Or set environment variables (`STARTER_ENABLED`, `STARTER_GEMS`, `STARTER_WISHBONES`, `STARTER_GOLD`, `STARTER_CRAFT_COINS`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `DATABASE_URL`) — see `.env.example`.

## Deploying Online

- **Render**: Push this repo to GitHub -> New Blueprint -> uses `render.yaml` automatically (attach a Postgres DB via `DATABASE_URL` or a persistent disk so player saves persist across restarts).
- **Railway / Koyeb / Heroku**: Push to GitHub -> deploy directly using `Procfile` or `Dockerfile`.
- **Docker / VPS**: Copy `.env.example` to `.env`, set `ADMIN_PASSWORD` and `FLASK_SECRET_KEY`, and run `docker compose up -d --build`.

## Additional Setup

It is recommended to set up Chat and PUN servers with [Photon](https://www.photonengine.com/) if you want to play PVP and use chat exclusively with users of your server.
