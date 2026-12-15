<p align="center"><img src="docs/icon.png" width="96" alt=""></p>

<h1 align="center">Sonora</h1>
<p align="center">Your music within earshot.</p>

Sonora shows what you're playing on Spotify on your Telegram profile. While music plays, your profile photo becomes a card with the song, the artist and the album art, and your bio can carry the song's link. When you stop, your normal photo and bio come back.

<p align="center"><img src="docs/example.jpg" width="320" alt="Example now-playing card"></p>

## You run your own copy

Sonora signs in to Telegram as you, because only your own account can change your profile photo. So there is no shared Sonora service to sign up for. Each person runs their own copy, with their own Telegram and Spotify keys, on a machine they control. Your login codes and keys never go to anyone else.

## What you need

- An always-on machine that runs Docker: a home server, a Raspberry Pi, a NAS or a small cloud server.
- Spotify Premium. Spotify only lets Premium accounts create the small developer app Sonora uses.
- A Telegram account.

## Setup

About 15 minutes, once.

### 1. Make a Spotify app

1. Go to the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and choose **Create app**.
2. Give it any name and description. Under **Redirect URIs**, add exactly `http://127.0.0.1:8080/callback`. Under the APIs used, tick **Web API**.
3. Open the app's settings and note the **Client ID** and **Client secret**.

You are the only user of this app, so Spotify's limits on developer apps don't get in your way.

### 2. Get Telegram API keys

1. Sign in at [my.telegram.org](https://my.telegram.org) and open **API development tools**.
2. Fill in any app title and short name (for example "Sonora").
3. Note the **api_id** and **api_hash**.

### 3. Set up the folder

```bash
mkdir sonora && cd sonora
curl -fsSLO https://raw.githubusercontent.com/AhmedNSidd/sonora/main/compose.yaml
mkdir data
curl -fsSL https://raw.githubusercontent.com/AhmedNSidd/sonora/main/config.example.ini -o data/config.ini
```

Open `data/config.ini` and fill in the four keys from steps 1 and 2. The other settings are explained in the file. In `compose.yaml`, set `TZ` to your time zone.

### 4. Sign in

```bash
docker compose run --rm sonora login
```

This asks for your Telegram phone number, then the code Telegram sends to your app, then your two-step verification password if you have one. Then it prints a Spotify link. Open it in any browser and approve. Spotify sends you to `127.0.0.1`, and that page usually won't load. That's expected: copy the full address from the address bar and paste it into the terminal.

### 5. Start it

```bash
docker compose up -d
```

Play something on Spotify. Your profile updates within about 30 seconds.

## Settings

All in `data/config.ini`, under `[!SETTINGS!]`. Restart Sonora after changing them (`docker compose restart`).

| Setting | Values | Default |
| --- | --- | --- |
| `bio` | `link` puts the song's Spotify link in your bio, `text` puts "🎵 Song - Artist", `off` leaves your bio alone | `link` |
| `qr` | `True` adds a QR code of the song link in the photo's corner. The round crop hides it in chats; it shows when someone opens your photo. | `False` |
| `apprise_url` | An [Apprise API](https://github.com/caronc/apprise-api) address for reminders (see below) | not set |

## Commands

Send these to yourself in Telegram (in **Saved Messages**):

- `/sonora stop` pauses Sonora and puts your normal profile back.
- `/sonora start` turns it back on.

## Keeping Spotify connected

Spotify ends each login after 6 months. Sonora logs a warning during the last week. To reconnect, without stopping Sonora:

```bash
docker compose exec sonora sonora login spotify
```

To get the warning on your phone instead of only in the log, set `apprise_url`, or fill in the `[!PUSHOVER!]` section with a [Pushover](https://pushover.net) app token and user key.

### Optional: one-tap reconnect from your phone

If you can reach the machine from the internet through a reverse proxy with HTTPS (for example `https://sonora.example.com`), Sonora can take the Spotify login itself:

1. Point the proxy at Sonora's port 8080 and uncomment `ports` in `compose.yaml` (or put both on the same Docker network).
2. In your Spotify app and in `config.ini`, set the redirect to `https://sonora.example.com/callback`.

Reminders then come with a **Reconnect Spotify** link that finishes the login in one tap.

## Privacy

Sonora talks only to Telegram and Spotify, plus your reminder service if you set one. It asks Spotify only for permission to see what's currently playing. Your Telegram login is stored in `data/default.session`, so keep the `data` folder private. You can end Sonora's Telegram login any time from Telegram's **Settings > Devices**.

## Credits and license

Sonora started from [tgbiofy](https://github.com/elpideus/tgbiofy) by elpideus, and has since been largely rewritten. Like tgbiofy, it is free software under the [GNU General Public License v3](LICENSE).

The Montserrat font is by the Montserrat Project Authors, under the [SIL Open Font License](fonts/OFL.txt).

Sonora is not made by or affiliated with Spotify or Telegram.
