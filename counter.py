"""
Count total messages and messages from a specific user in the Telegram channel.
"""

import asyncio
import os
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()

API_ID   = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
CHANNEL  = os.environ["TELEGRAM_CHANNEL"]
SESSION  = os.environ.get("TG_SESSION_NAME", "craftorium_session")

USER = "@olesukr"
PORT = 8765

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="uk">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Craftorium — статистика</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 60px;
      min-height: 100vh;
      background: #0f0f0f;
      color: #fff;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }}
    .block {{
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
    }}
    .label {{
      font-size: 1rem;
      color: #666;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }}
    .count {{
      font-size: 7rem;
      font-weight: 700;
      line-height: 1;
    }}
    .count.user {{ color: #4fa3e0; }}
    .sub {{
      font-size: 0.9rem;
      color: #444;
    }}
    .divider {{
      width: 1px;
      height: 60px;
      background: #222;
    }}
  </style>
</head>
<body>
  <div class="block">
    <div class="label">всього повідомлень</div>
    <div class="count">{total}</div>
    <div class="sub">{channel}</div>
  </div>
  <div class="divider"></div>
  <div class="block">
    <div class="label">повідомлень від користувача</div>
    <div class="count user">{user_count}</div>
    <div class="sub">{user}</div>
  </div>
</body>
</html>"""


def fmt(n: int) -> str:
    return f"{n:,}".replace(",", "\u00a0")


def make_handler(total: int, user_count: int, channel: str):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = HTML_TEMPLATE.format(
                total=fmt(total),
                user_count=fmt(user_count),
                channel=channel,
                user=USER,
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


async def count_messages():
    client = TelegramClient(SESSION, API_ID, API_HASH)
    await client.start()
    entity = await client.get_entity(CHANNEL)
    title = getattr(entity, "title", CHANNEL)

    total = (await client.get_messages(entity, limit=0)).total

    user_entity = await client.get_entity(USER)
    user_id = user_entity.id

    user_count = 0
    scanned = 0
    async for msg in client.iter_messages(entity):
        scanned += 1
        if scanned % 1000 == 0:
            print(f"  проскановано {scanned}, знайдено: {user_count}")
        if msg.sender_id == user_id:
            user_count += 1

    await client.disconnect()
    return total, user_count, title


def main():
    print("Підключення до Telegram...")
    total, user_count, title = asyncio.run(count_messages())
    print(f"Канал: {title}")
    print(f"  Всього повідомлень: {total:,}")
    print(f"  Від {USER}: {user_count:,}")

    server = HTTPServer(("127.0.0.1", PORT), make_handler(total, user_count, title))
    url = f"http://127.0.0.1:{PORT}"
    print(f"Сервер: {url}  (Ctrl+C щоб зупинити)")

    threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
