import asyncio

import uvicorn
from aiogram import Bot, Dispatcher

import handlers as bot_module
import config
import db
import games
import server


async def main():
    if not config.BOT_TOKEN or not config.WEBAPP_URL:
        raise SystemExit("Задайте BOT_TOKEN и WEBAPP_URL в .env")
    db.init()
    games.load_settings()   # шансы/RTP, сохранённые из админки
    bot = Bot(config.BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(bot_module.admin)
    dp.include_router(bot_module.router)
    server.app.state.bot = bot
    server.app.state.bot_username = (await bot.get_me()).username
    web = uvicorn.Server(uvicorn.Config(server.app, host="0.0.0.0", port=config.PORT, log_level="warning"))
    await asyncio.gather(web.serve(), dp.start_polling(bot))


if __name__ == "__main__":
    asyncio.run(main())
