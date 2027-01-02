import asyncio
import logging

import aiohttp
from aiohttp import web

from .bot import Bot
from .config import from_env
from .spotify import Spotify
from .store import Store
from .telegram import Telegram
from .updater import Updater
from .web import Web


async def run(cfg):
    async with aiohttp.ClientSession() as session:
        store = Store(cfg.db_path, cfg.encryption_key)
        tg = Telegram(session, cfg.bot_token, cfg.telegram_api)
        spotify = Spotify(session, cfg, store)
        updater = Updater(cfg, store, tg, spotify)
        bot = Bot(cfg, store, tg, updater)
        runner = web.AppRunner(Web(cfg, store, spotify, updater, bot).app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", cfg.port).start()
        try:
            await asyncio.gather(bot.run(), updater.run())
        finally:
            await runner.cleanup()
            store.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    asyncio.run(run(from_env()))
