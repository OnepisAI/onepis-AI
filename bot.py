"""onepis AI в Telegram. Запуск: BOT.bat (токен в файле token.txt или в TELEGRAM_BOT_TOKEN)."""
import html
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("SECRET_KEY", "bot-does-not-use-sessions")
from main import BASE_PROMPT, RUDE_PROMPT, AI_MODEL, ai, detect_style, extract_video_frames

APP_DIR = Path(__file__).parent
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN and (APP_DIR / "token.txt").exists():
    TOKEN = (APP_DIR / "token.txt").read_text(encoding="utf-8-sig").strip()
API = os.getenv("TELEGRAM_API", "https://api.telegram.org")
MAX_BYTES = 15 * 1024 * 1024

# В Telegram нет кнопок сайта, поэтому раздел о функциях заменяем.
TG_FEATURES = """## Функции (ты работаешь в Telegram-боте)
- /new — удалить историю переписки (необратимо).
- /rude — грубый режим, /polite — снова вежливо.
- Можно присылать фото и короткие видео (до 15 МБ).
Если пользователь жалуется на ошибку, вежливо признай проблему, уточни детали и не спорь."""


def system_prompt(rude: bool) -> str:
    text = RUDE_PROMPT if rude else BASE_PROMPT
    return re.sub(r"## Функции платформы.*?(?=\n## Грубый режим|\Z)", TG_FEATURES + "\n", text, flags=re.S)


# ---------------------------------------------------------------- история
db = sqlite3.connect(os.getenv("BOT_DB", str(APP_DIR / "bot.db")), check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY, chat INTEGER, role TEXT, content TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS style (chat INTEGER PRIMARY KEY, rude INTEGER)")
db_lock = threading.Lock()


def query(sql: str, *args):
    with db_lock:
        rows = db.execute(sql, args).fetchall()
        db.commit()
        return rows


def is_rude(chat: int) -> bool:
    rows = query("SELECT rude FROM style WHERE chat=?", chat)
    return bool(rows and rows[0][0])


def set_rude(chat: int, value: bool):
    query("INSERT OR REPLACE INTO style VALUES (?, ?)", chat, int(value))


# ---------------------------------------------------------------- Telegram
def call(method: str, timeout: int = 30, **params):
    request = urllib.request.Request(f"{API}/bot{TOKEN}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)["result"]


def poll(offset: int):
    # второй timeout — сколько секунд Telegram держит запрос открытым в ожидании сообщений
    request = urllib.request.Request(
        f"{API}/bot{TOKEN}/getUpdates?offset={offset}&timeout=30&allowed_updates=%5B%22message%22%5D")
    with urllib.request.urlopen(request, timeout=40) as response:
        return json.load(response)["result"]


def to_html(text: str) -> str:
    parts = re.split(r"```[\w+-]*\n?(.*?)```", text, flags=re.S)
    for i, part in enumerate(parts):
        part = html.escape(part, quote=False)
        if i % 2:
            parts[i] = f"<pre>{part}</pre>"
        else:
            part = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", part)
            part = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", part)
            parts[i] = re.sub(r"(?m)^#{1,6} +(.+)$", r"<b>\1</b>", part)
    return "".join(parts)


def send(chat: int, text: str):
    while text:  # лимит Telegram — 4096 символов
        cut = len(text)
        if cut > 3500:
            cut = text.rfind("\n", 1000, 3500)
            cut = cut if cut > 0 else 3500
        piece, text = text[:cut], text[cut:].lstrip("\n")
        try:
            call("sendMessage", chat_id=chat, text=to_html(piece), parse_mode="HTML")
        except urllib.error.HTTPError:
            call("sendMessage", chat_id=chat, text=piece)


def download(file_id: str, target: Path):
    info = call("getFile", file_id=file_id)
    with urllib.request.urlopen(f"{API}/file/bot{TOKEN}/{info['file_path']}", timeout=60) as response:
        target.write_bytes(response.read(MAX_BYTES + 1))


# ---------------------------------------------------------------- ответ
def typing(chat: int, done: threading.Event):
    while not done.is_set():
        try:
            call("sendChatAction", chat_id=chat, action="typing")
        except Exception:
            pass
        done.wait(4)


def answer(message: dict):
    chat = message["chat"]["id"]
    text = (message.get("text") or message.get("caption") or "").strip()
    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if command == "/start":
        return send(chat, "Здравствуйте! Я onepis-AI. Напишите вопрос или пришлите фото.\n\n"
                          "/new — очистить историю\n/rude — грубый режим\n/polite — вежливый режим")
    if command == "/new":
        query("DELETE FROM history WHERE chat=?", chat)
        set_rude(chat, False)
        return send(chat, "История удалена. Начинаем заново.")
    if command in ("/rude", "/polite"):
        set_rude(chat, command == "/rude")
        return send(chat, "Сам напросился 😏" if command == "/rude" else "Хорошо, снова вежливо.")

    photo, video = message.get("photo"), message.get("video") or message.get("video_note")
    media = photo[-1] if photo else video
    if not text and not media:
        return send(chat, "Я понимаю текст, фото и видео.")
    if media and media.get("file_size", 0) > MAX_BYTES:
        return send(chat, "Файл больше 15 МБ. Пришлите поменьше.")
    change = detect_style(text)
    if change is not None:
        set_rude(chat, change)

    done = threading.Event()
    threading.Thread(target=typing, args=(chat, done), daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as folder:
            images = []
            if photo:
                images = [str(Path(folder) / "photo.jpg")]
                download(media["file_id"], Path(images[0]))
            elif video:
                download(media["file_id"], Path(folder) / "video.mp4")
                images = extract_video_frames(str(Path(folder) / "video.mp4"), folder, "frame")
            question = (text or "Проанализируйте вложение.")[:6000]
            rows = query("SELECT role, content FROM history WHERE chat=? ORDER BY id DESC LIMIT 12", chat)
            messages = [{"role": "system", "content": system_prompt(is_rude(chat))}]
            messages += [{"role": r, "content": c} for r, c in reversed(rows)]
            messages.append({"role": "user", "content": question})
            options = {"images": images, "model": "vision"} if images else (
                {"model": AI_MODEL, "fallback": True} if AI_MODEL else {})
            reply = "".join(str(p) for p in ai.stream(messages, **options)).strip()
        if not reply:
            raise RuntimeError("empty answer")
    except Exception as exc:
        print("AI error:", str(exc)[:500])
        return send(chat, "Сейчас не получилось ответить. Отправьте сообщение ещё раз чуть позже.")
    finally:
        done.set()
    for role, content in (("user", question), ("assistant", reply[:6000])):
        query("INSERT INTO history (chat, role, content) VALUES (?, ?, ?)", chat, role, content)
    send(chat, reply)


# ---------------------------------------------------------------- главный цикл
chat_locks: dict = {}
waiting: dict = {}
state_lock = threading.Lock()


def handle(message: dict):
    chat = message["chat"]["id"]
    try:
        with chat_locks[chat]:  # сообщения одного человека — по очереди
            answer(message)
    except Exception as exc:
        print("error:", str(exc).replace(TOKEN, "***")[:300])
    finally:
        with state_lock:
            waiting[chat] -= 1


def main():
    if not TOKEN:
        raise SystemExit("Нет токена. Создайте файл token.txt и вставьте в него токен от @BotFather.")
    try:
        me = call("getMe")
    except urllib.error.HTTPError:
        raise SystemExit("Telegram не принял токен. Проверьте token.txt.")
    except Exception:
        raise SystemExit("Нет связи с api.telegram.org. Проверьте интернет и доступ к Telegram.")
    print(f"Бот @{me['username']} запущен. Не закрывайте окно.")
    offset = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        while True:
            try:
                updates = poll(offset)
            except Exception as exc:
                print("нет связи, повтор:", str(exc).replace(TOKEN, "***")[:200])
                time.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message")
                if not message or message["chat"]["type"] != "private":
                    continue
                chat = message["chat"]["id"]
                with state_lock:
                    if waiting.get(chat, 0) >= 5:  # защита от спама
                        continue
                    waiting[chat] = waiting.get(chat, 0) + 1
                    chat_locks.setdefault(chat, threading.Lock())
                pool.submit(handle, message)


if __name__ == "__main__":
    main()
