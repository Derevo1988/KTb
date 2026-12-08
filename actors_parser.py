import os
import time
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin

import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
from playwright.sync_api import sync_playwright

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
last_error = "Проверка ещё не выполнялась"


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
                                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
                        locale="ru-RU"
                    )
                    page = context.new_page()
                    response = page.goto(TARGET_URL, timeout=60000, wait_until="domcontentloaded")
                    page.wait_for_timeout(2500)
                    status = response.status if response else "no-response"
                    title = page.title()
                    final_url = page.url

                    # First try the known site markup; do not fail just because
                    # this selector is absent—capture useful diagnostics instead.
                    cards = page.locator("div.list_item")
                    count = cards.count()
                    if count:
                        for item in cards.all():
                            links = item.locator("a")
                            for j in range(links.count()):
                                link = links.nth(j)
                                href = link.get_attribute("href")
                                name = link.inner_text().strip()
                                if href and name:
                                    absolute = urljoin(final_url, href)
                                    if "kino-teatr.ru" in absolute:
                                        result[absolute] = name
                                    break

                    # Fallback: links in the memorial section, excluding navigation.
                    if not result:
                        anchors = page.locator("a[href]")
                        for j in range(min(anchors.count(), 1500)):
                            link = anchors.nth(j)
                            href = link.get_attribute("href") or ""
                            name = link.inner_text().strip()
                            absolute = urljoin(final_url, href)
                            if (name and len(name) < 160 and
                                    ("mourn" in absolute.lower() or "person" in absolute.lower()) and
                                    "kino-teatr.ru" in absolute):
                                result[absolute] = name

                    if not result:
                        body_text = (page.locator("body").inner_text() or "")[:700].replace("\n", " | ")
                        diagnostic = (f"HTTP={status}; title={title!r}; final_url={final_url}; "
                                      f"body={body_text!r}; html_len={len(page.content())}")
                        raise RuntimeError("Не извлечены карточки. " + diagnostic)
                finally:
                    browser.close()

            with state_lock:
                last_success = int(time.time())
                last_error = None
            print(f"[parser] Успешно: найдено {len(result)}; URL={TARGET_URL}", flush=True)
            return result
        except Exception as exc:
            with state_lock:
                last_error = str(exc)[:900]
            print(f"[parser] Попытка {attempt}/{max_retries}: {last_error}", flush=True)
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
        lines.append(f"• {name}\n{url}")
    return "\n".join(lines)[:3900]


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
    safe_send(call.message.chat.id, format_actor_list(data) if data else
              "❌ Не удалось получить список. Подробности записаны в лог Render.",
              disable_web_page_preview=True)


def background_checker():
    print("[monitor] Фоновая проверка запущена", flush=True)
    known_links = set()
    first_run = True
    while True:
        try:
            print(f"[monitor] Проверка {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
            data = get_current_actors()
            if not data:
                print("[monitor] Нет данных; known_links не изменён.", flush=True)
            elif first_run:
                known_links.update(data)
                first_run = False
                safe_send(CHAT_ID, f"✅ Мониторинг запущен. Сейчас найдено анкет: {len(data)}.")
            else:
                new_links = set(data) - known_links
                for url in sorted(new_links):
                    safe_send(CHAT_ID, f"🆕 Новая анкета!\n{data[url]}\n{url}", disable_web_page_preview=True)
                known_links.update(data)
                print(f"[monitor] Новых анкет: {len(new_links)}", flush=True)
        except Exception:
            traceback.print_exc()
        time.sleep(max(60, CHECK_INTERVAL))


class HealthHandler(BaseHTTPRequestHandler):
    def _respond(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/", "/health", "/healthz"):
            body = b"Not found"
            self.send_response(404)
        else:
            # Render's HTTP health probe checks process availability.
            # Parser/site health is reported in the body/log, not as 503,
            # otherwise Render may repeatedly restart a healthy bot.
            with state_lock:
                details = f"process=alive;last_success={last_success};last_error={last_error or 'none'}"
            body = details.encode("utf-8")
            self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._respond()

    def do_HEAD(self):
        self._respond()

    def log_message(self, fmt, *args):
        print("[health] " + (fmt % args), flush=True)


def run_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    print(f"[health] HTTP server listening on {PORT}", flush=True)
    server.serve_forever()


def start_polling():
    try:
        bot.delete_webhook(drop_pending_updates=False)
    except Exception as exc:
        print(f"[telegram] Не удалось удалить webhook: {exc}", flush=True)

    while True:
        try:
            print("[telegram] Запуск единственного polling-потока", flush=True)
            bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=False)
        except ApiTelegramException as exc:
            message = str(exc)
            print(f"[telegram] API error: {message}", flush=True)
            if "409" in message or "Conflict" in message:
                print("[telegram] 409 означает другой активный getUpdates с этим токеном. "
                      "Проверь другие сервисы/хосты; автоматические быстрые перезапуски не помогут.", flush=True)
                time.sleep(60)
            else:
                time.sleep(15)
        except Exception:
            traceback.print_exc()
            time.sleep(15)


if __name__ == "__main__":
    print("[startup] Actors monitor starting", flush=True)
    threading.Thread(target=run_health_server, daemon=True, name="health").start()
    threading.Thread(target=background_checker, daemon=True, name="monitor").start()
    start_polling()
