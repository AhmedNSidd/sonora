<p align="center"><img src="docs/icon.png" width="96" alt=""></p>

<h1 align="center">Sonora</h1>
<p align="center">Your music within earshot.</p>

Sonora is a self-hosted Telegram bot that shows what you're playing on Spotify as your profile photo. While music plays, the song, the artist and the album art sit on a small glass panel over your photo. When you stop, your own photo comes back.

You run your own copy, with your own Telegram bot and Spotify app, for yourself and up to five friends. [Set it up](#run-your-own).

<p align="center"><img src="docs/example-photo.jpg" width="280" alt="The song on a small glass panel over someone's own photo"> <img src="docs/example.jpg" width="280" alt="The album cover with the song and artist"></p>

To use it, you or a friend message your bot, connect Spotify in the browser, and let the bot change your profile photo under **Chat Automation** in Telegram (in Settings, on the page where you edit your profile). `/style` switches to a card with just the album art, and back.

For a card with rain running down it, put a short looping video of rain on black at `data/rain.mp4`. `/style` then offers **Rain** to people with Telegram Premium, which is what makes photos move in chats.

## How it treats your photos

Telegram lets a bot remove only "the current photo", so Sonora checks first:

- It removes a photo only right after a fresh look shows the exact card it put up.
- It makes one attempt per card. If the reply is lost, it looks again and never retries that card.
- If it can't see your photo, or something doesn't add up, it leaves everything alone and tells you.

One gap remains: if you change your photo in the instant between that look and the removal, the new photo can be removed. The rules are written out at the top of [updater.py](sonora_bot/updater.py).

## Who can use your copy

Spotify's Personal tier allows the app's owner plus five people, each added by email under **User Management** in the Spotify dashboard. The bot asks for that email and sends it to the owner, who adds it and taps a button. If Spotify grants the app Business access, set `ACCESS=open` and that step disappears.

## Run your own

You need a machine that runs Docker, an address with HTTPS that reaches it, and Spotify Premium.

1. **Telegram:** make a bot with [@BotFather](https://t.me/BotFather) and turn on **Secretary Mode** in its settings.
2. **Spotify:** make an app in the [dashboard](https://developer.spotify.com/dashboard) with the **Web API** and the redirect URI `https://<your address>/spotify/callback`.
3. **Files:**

   ```bash
   mkdir -p sonora/data && cd sonora
   curl -fsSLO https://raw.githubusercontent.com/AhmedNSidd/sonora/main/compose.yaml
   curl -fsSL https://raw.githubusercontent.com/AhmedNSidd/sonora/main/.env.example -o .env
   ```

   Fill in `.env`. Each setting is explained there.
4. **Start:** run `docker compose up -d`, and point your HTTPS proxy at port 8080.
5. Message your bot `/start` and set yourself up first.

Run only one copy per bot. A second one using the same data refuses to start.

## Tests

```bash
docker build -t sonora . && docker run --rm -v "$PWD:/src:ro" -w /src sonora \
  sh -c "pip install -q -r requirements-dev.txt && python -m pytest -q -p no:cacheprovider tests"
```

They run the whole program against stand-in Telegram and Spotify servers, including random songs, photo changes, faults and crashes. Set `CHAOS=50` for more of those.

## Privacy

Sonora talks only to Telegram and Spotify. It stores each person's Telegram ID and name, their encrypted Spotify login, and what it needs to put their photo back. `/disconnect` deletes all of it. The bot's `/privacy` page has the details.

## Credits and license

Sonora started from [tgbiofy](https://github.com/elpideus/tgbiofy) by elpideus, and has since been rewritten. Like tgbiofy, it is free software under the [GNU General Public License v3](LICENSE).

The Montserrat font is by the Montserrat Project Authors, under the [SIL Open Font License](fonts/OFL.txt).

The Spotify logo belongs to Spotify and isn't covered by this project's license.

Sonora is not made by or affiliated with Spotify or Telegram.
