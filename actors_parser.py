from playwright.sync_api import sync_playwright
import time
import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
import threading
import traceback
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

# ==========================================
# НАСТРОЙКИ
# ==========================================
TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID')

if not TOKEN or not CHAT_ID:
    print("⚠️ ОШИБКА: Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID")
    sys.exit(1)

bot = telebot.TeleBot(TOKEN)

# ==========================================
# ПАРСИНГ САЙТА
# ==========================================
def get_current_actors(max_retries=3):
    for attempt in range(max_retries):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                context = browser.new_context(user_agent=user_agent)
                page = context.new_page()
                
                page.goto("https://www.kino-teatr.ru/mourn/y2026/m14/", timeout=60000, wait_until="domcontentloaded")
                
                try:
                    page.wait_for_selector("div.list_item", timeout=10000)
                except:
                    print(f"  Попытка {attempt + 1}: элементы не найдены. Повтор...")
                    browser.close()
                    time.sleep(3)
                    continue

                items = page.query_selector_all("div.list_item")
                current_data = {}

                for item in items:
                    details = item.query_selector("div.list_item_details")
                    if not details:
                        continue
                    link_tag = details.query_selector("a")
                    if not link_tag:
                        continue
                    name = link_tag.inner_text().strip()
                    href = link_tag.get_attribute("href")
                    if href:
                        if href.startswith("/"):
                            href = "https://www.kino-teatr.ru" + href
                        current_data[href] = name

                browser.close()
                
                if current_data:
                    return current_data
                else:
                    print(f"  Попытка {attempt + 1}: список пуст. Повтор...")
                    time.sleep(3)

        except Exception as e:
            print(f"  Ошибка при попытке {attempt + 1}: {e}")
            time.sleep(3)

    print("❌ Не удалось собрать данные после всех попыток.")
    return {}

# ==========================================
# ОБРАБОТЧИКИ КОМАНД
# ==========================================
@bot.message_handler(commands=['start'])
def start_message(message):
    markup = types.InlineKeyboardMarkup()
    btn_ping = types.InlineKeyboardButton("📡 Ping (Показать текущие анкеты)", callback_data='ping')
    markup.add(btn_ping)
    bot.send_message(message.chat.id, "Привет! Я слежу за новыми анкетами.\nНажми на кнопку ниже для проверки.", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == 'ping')
def handle_ping(call):
    bot.answer_callback_query(call.id, "Запрашиваю данные...")
    msg = bot.send_message(call.message.chat.id, "⏳ Собираю список...")
    
    try:
        current_data = get_current_actors()
        if not current_data:
            bot.edit_message_text("❌ Не удалось собрать данные с сайта. Попробуйте позже.", chat_id=call.message.chat.id, message_id=msg.message_id)
            return
            
        text = f"📋 <b>Текущие анкеты ({len(current_data)} чел.):</b>\n\n"
        for link, name in current_data.items():
            text += f"• <a href='{link}'>{name}</a>\n"
        bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=msg.message_id, parse_mode='HTML', disable_web_page_preview=True)
        
    except Exception as e:
        print(f"[ОШИБКА PING] {e}")
        traceback.print_exc()
        bot.edit_message_text("❌ Ошибка при сборе данных.", chat_id=call.message.chat.id, message_id=msg.message_id)

# ==========================================
# ФОНОВАЯ ПРОВЕРКА
# ==========================================
def background_checker():
    print("Фоновая проверка запущена.")
    known_links = set()
    first_run = True

    while True:
        try:
            print(f"[{time.strftime('%H:%M:%S')}] Проверяем...")
            current_data = get_current_actors()
            
            if not current_data:
                print("  Данные не получены, пропускаем цикл.")
                time.sleep(300)
                continue

            if first_run:
                print(f"Первый запуск: {len(current_data)} анкет.")
                try:
                    bot.send_message(CHAT_ID, f"✅ Бот запущен. Начинаю слежку.")
                except Exception as e:
                    print(f"Не удалось отправить приветствие: {e}")
                known_links.update(current_data.keys())
                first_run = False
            else:
                new_links = set(current_data.keys()) - known_links
                if new_links:
                    print(f"Новые анкеты: {len(new_links)}")
                    for link in new_links:
                        name = current_data[link]
                        print(f"  • {name}")
                        msg = f"🆕 <b>Новая анкета!</b>\n\n👤 <a href='{link}'>{name}</a>"
                        try:
                            bot.send_message(CHAT_ID, msg, parse_mode='HTML', disable_web_page_preview=True)
                        except Exception as e:
                            print(f"Ошибка отправки уведомления: {e}")
                        known_links.add(link)
                else:
                    print("Новых нет.")
                    
        except Exception as e:
            print(f"[ОШИБКА ФОНА] {e}")
            traceback.print_exc()
        time.sleep(300)

# ==========================================
# ВЕБ-СЕРВЕР ДЛЯ RENDER
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write("OK".encode())
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.environ.get('PORT', 10000))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    server.serve_forever()

# ==========================================
# ЗАПУСК С ОБРАБОТКОЙ 409
# ==========================================
def start_bot_polling():
    # Даем старому контейнеру время завершиться
    print("Ожидание 10 секунд перед запуском polling...")
    time.sleep(10)
    
    # Очищаем возможный вебхук
    try:
        bot.remove_webhook()
        time.sleep(1)
    except Exception as e:
        print(f"Не удалось удалить вебхук: {e}")

    print("🤖 Бот готов. Начинаю polling...")
    
    while True:
        try:
            # infinity_polling сам обрабатывает переподключения
            bot.infinity_polling(
                timeout=60,
                long_polling_timeout=60,
                logger_level=None  # Отключаем лишние логи
            )
        except ApiTelegramException as e:
            if e.error_code == 409:
                print("⚠️ Конфликт 409 (другой экземпляр). Ждем 15 секунд...")
                time.sleep(15)
            else:
                print(f"Ошибка Telegram API: {e}")
                time.sleep(5)
        except Exception as e:
            print(f"Критическая ошибка polling: {e}")
            traceback.print_exc()
            time.sleep(10)

if __name__ == "__main__":
    print("Сервис 'Актеры' запускается...")
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=background_checker, daemon=True).start()
    start_bot_polling()
