import os
import sys
import time
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
PORT = int(os.getenv("PORT", "10000"))
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "300"))
TARGET_URL = os.getenv("ACTORS_URL", "https://www.kino-teatr.ru/mourn/y2026/m14/")

if not TOKEN or not CHAT_ID:
    raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in Render environment.")

bot = telebot.TeleBot(TOKEN, parse_mode=None)
state_lock = threading.Lock()
last_success = 0
last_error = None
polling_started = False


def get_current_actors(max_retries=3):
    global last_success, last_error
    for attempt in range(1, max_retries + 1):
        try:
            result = {}
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    context = browser.new_context(
                        user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"))
                    page = context.new_page()
                    page.goto(TARGET_URL, timeout=45000, wait_until="domcontentloaded")
                    page.wait_for_selector("div.list_item", timeout=15000)
                    for item in page.locator("div.list_item").all():
                        link = item.locator("div.list_item_details a").first
                        if link.count() == 0:
                            continue
                        name = link.inner_text().strip()
                        href = link.get_attribute("href")
                        if href:
                            if href.startswith("/"):
                                href = "https://www.kino-teatr.ru" + href
                            result[href] = name
                finally:
                    browser.close()

            if result:
                with state_lock:
                    last_success = int(time.time())
                    last_error = None
                return result
            raise RuntimeError("Страница открылась, но список не найден/пуст.")
        except Exception as exc:
            with state_lock:
                last_error = str(exc)[:500]
            print(f"[parser] Попытка {attempt}/{max_retries}: {exc}", flush=True)
            if attempt < max_retries:
                time.sleep(3 * attempt)
    return {}


def safe_send(chat_id, text, **kwargs):
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception:
        print("[telegram] Ошибка отправки:", flush=True)
        traceback.print_exc()
        return None


def format_actor_list(data):
    lines = [f"📋 Текущие анкеты ({len(data)}):", ""]
    for url, name in list(data.items())[:80]:
        # Avoid HTML parse errors from names/URLs; Telegram link uses URL-encoded href.
        lines.append(f"• {name}\n{url}")
    text = "\n".join(lines)
    return text[:3900]


@bot.message_handler(commands=["start"])
def start_message(message):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("📡 Проверить сейчас", callback_data="ping"))
    safe_send(message.chat.id, "Привет! Я слежу за обновлениями. Нажми кнопку для ручной проверки.", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "ping")
def handle_ping(call):
    try:
        bot.answer_callback_query(call.id, "Проверяю сайт…")
    except Exception:
        pass
    safe_send(call.message.chat.id, "⏳ Проверяю…")
    data = get_current_actors()
    if data:
        safe_send(call.message.chat.id, format_actor_list(data), disable_web_page_preview=True)
    else:
        safe_send(call.message.chat.id, "❌ Не удалось получить список. Попробую снова при следующем цикле.")


def background_checker():
    print("[monitor] Фоновая проверка запущена", flush=True)
    known_links = set()
    first_run = True
    while True:
        try:
            print(f"[monitor] Проверка {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
            data = get_current_actors()
            if not data:
                print("[monitor] Нет данных; не обновляю known_links.", flush=True)
            elif first_run:
                known_links.update(data)
                first_run = False
                safe_send(CHAT_ID, f"✅ Мониторинг запущен. Сейчас найдено анкет: {len(data)}.")
            else:
                new_links = set(data) - known_links
                for url in sorted(new_links):
                    name = data[url]
                    safe_send(CHAT_ID, f"🆕 Новая анкета!\n{name}\n{url}", disable_web_page_preview=True)
                known_links.update(data)
                print(f"[monitor] Новых анкет: {len(new_links)}", flush=True)
        except Exception:
            traceback.print_exc()
        time.sleep(max(60, CHECK_INTERVAL))


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/", "/health", "/healthz"):
            self.send_response(404)
            self.end_headers()
            return
        with state_lock:
            ok = last_success > 0
            details = f"last_success={last_success};last_error={last_error or 'none'}"
        body = ("OK " if ok else "STARTING ") + details
        self.send_response(200 if ok else 503)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, fmt, *args):
        print("[health] " + (fmt % args), flush=True)


def run_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"[health] HTTP server listening on {PORT}", flush=True)
    server.serve_forever()


def start_polling():
    global polling_started
    # Ensure only this process uses Telegram long polling; remove webhook first.
    try:
        bot.delete_webhook(drop_pending_updates=False)
    except Exception as exc:
        print(f"[telegram] Не удалось удалить webhook: {exc}", flush=True)
    polling_started = True
    while True:
        try:
            print("[telegram] Запуск polling", flush=True)
            bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=False)
        except ApiTelegramException as exc:
            print(f"[telegram] API error: {exc}", flush=True)
            time.sleep(10)
        except Exception:
            traceback.print_exc()
            time.sleep(10)


if __name__ == "__main__":
    print("[startup] Actors monitor starting", flush=True)
    threading.Thread(target=run_health_server, daemon=True, name="health").start()
    threading.Thread(target=background_checker, daemon=True, name="monitor").start()
    start_polling()
