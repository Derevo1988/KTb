from playwright.sync_api import sync_playwright
import time
import telebot
from telebot import types
import threading
import traceback
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

# ==========================================
# НАСТРОЙКИ (Берутся из переменных окружения Render)
# ==========================================
TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID')

# Проверка, что секреты заданы (защита от запуска с пустыми ключами)
if not TOKEN or not CHAT_ID:
    print("⚠️ ОШИБКА: Не заданы переменные окружения TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID")
    print("Убедитесь, что вы добавили их в настройках Render (вкладка Environment).")
    exit(1)

bot = telebot.TeleBot(TOKEN)

# ==========================================
# ПАРСИНГ САЙТА
# ==========================================
def get_current_actors():
    """Функция для сбора актеров с сайта (используется и в Ping, и в фоне)"""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # Маскировка под обычный браузер
        user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        context = browser.new_context(user_agent=user_agent)
        page = context.new_page()
        
        page.goto("https://www.kino-teatr.ru/mourn/y2026/m14/", timeout=60000, wait_until="domcontentloaded")
        time.sleep(2) # Даем странице прогрузиться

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
        return current_data

# ==========================================
# ОБРАБОТЧИКИ КОМАНД БОТА
# ==========================================
@bot.message_handler(commands=['start'])
def start_message(message):
    markup = types.InlineKeyboardMarkup()
    btn_ping = types.InlineKeyboardButton("📡 Ping (Показать текущие анкеты)", callback_data='ping')
    markup.add(btn_ping)
    
    bot.send_message(message.chat.id, 
                     "Привет! Я слежу за новыми анкетами на Кино-Театр.ру.\n"
                     "Как только кто-то появится, я пришлю уведомление.\n\n"
                     "Нажми на кнопку ниже, чтобы проверить мою работу.", 
                     reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data == 'ping')
def handle_ping(call):
    bot.answer_callback_query(call.id, "Запрашиваю данные с сайта...")
    msg = bot.send_message(call.message.chat.id, "⏳ Собираю список текущих анкет, подождите пару секунд...")
    
    try:
        current_data = get_current_actors()
        
        if not current_data:
            bot.edit_message_text("❌ На странице не найдено ни одной анкеты.", 
                                  chat_id=call.message.chat.id, message_id=msg.message_id)
            return
            
        text = f"📋 <b>Текущие анкеты на странице ({len(current_data)} чел.):</b>\n\n"
        
        # Выводим красиво: сначала имя, потом ссылка (скрытая под именем)
        for link, name in current_data.items():
            text += f"• <a href='{link}'>{name}</a>\n"
            
        bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=msg.message_id, parse_mode='HTML', disable_web_page_preview=True)
        
    except Exception as e:
        print(f"[ОШИБКА PING] {e}")
        traceback.print_exc()
        bot.edit_message_text(f"❌ Ошибка при сборе данных. Проверьте консоль.", 
                              chat_id=call.message.chat.id, message_id=msg.message_id)

# ==========================================
# ФОНОВАЯ ПРОВЕРКА (КАЖДЫЕ 5 МИНУТ)
# ==========================================
def background_checker():
    print("Фоновая проверка запущена (каждые 5 минут).")
    known_links = set()
    first_run = True

    while True:
        try:
            print(f"[{time.strftime('%H:%M:%S')}] Проверяем страницу...")
            current_data = get_current_actors()

            if first_run:
                print(f"Первый запуск: найдено {len(current_data)} анкет. Запоминаем.")
                bot.send_message(CHAT_ID, f"✅ Бот 'Актеры' запущен на сервере. Начинаю слежку.")
                known_links.update(current_data.keys())
                first_run = False
            else:
                new_links = set(current_data.keys()) - known_links
                if new_links:
                    print(f"--- Обнаружены новые анкеты ({len(new_links)}) ---")
                    for link in new_links:
                        name = current_data[link]
                        print(f"  • {name} — {link}")
                        # Отправляем уведомление
                        msg = f"🆕 <b>Новая анкета!</b>\n\n👤 <a href='{link}'>{name}</a>"
                        bot.send_message(CHAT_ID, msg, parse_mode='HTML', disable_web_page_preview=True)
                        known_links.add(link)
                else:
                    print("Новых анкет нет.")
                    
        except Exception as e:
            print(f"[ОШИБКА ФОНОВОЙ ПРОВЕРКИ] {e}")
            traceback.print_exc()

        time.sleep(300) # Ждем 5 минут перед следующей проверкой

# ==========================================
# ВЕБ-СЕРВЕР ДЛЯ RENDER (Health Check)
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Отвечаем 200 OK на любой запрос, чтобы Render видел, что мы живы
        self.send_response(200)
        self.send_header('Content-type', 'text/plain; charset=utf-8')
        self.end_headers()
        self.wfile.write("Bot is alive!".encode('utf-8'))
        
    def log_message(self, format, *args):
        pass # Отключаем спам в логах от входящих пингов

def run_health_server():
    # Render автоматически задает переменную PORT, локально используем 10000
    port = int(os.environ.get('PORT', 10000))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    print(f"🌐 Health-check сервер запущен на порту {port} (нужен для Render)")
    server.serve_forever()

# ==========================================
# ЗАПУСК
# ==========================================
if __name__ == "__main__":
    print("Сервис 'Актеры' запускается...")
    
    # 1. Запускаем веб-сервер для Render
    server_thread = threading.Thread(target=run_health_server, daemon=True)
    server_thread.start()

    # 2. Запускаем фоновую проверку сайта
    checker_thread = threading.Thread(target=background_checker, daemon=True)
    checker_thread.start()

    # 3. Запускаем слушатель команд Telegram (в главном потоке)
    print("🤖 Бот готов принимать команды в Telegram.")
    try:
        bot.polling(none_stop=True)
    except Exception as e:
        print(f"Критическая ошибка бота: {e}")