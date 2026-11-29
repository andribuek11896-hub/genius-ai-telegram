
import os
import re
import threading
import requests

from datetime import datetime, timezone
from collections import defaultdict
from flask import Flask, request, jsonify
from openai import OpenAI

# ==========================================
# CONFIGURATION
# ==========================================

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
OPENAI_KEY = os.environ["OPENAI_API_KEY"]

SERPAPI_KEY = os.getenv("SERPAPI_KEY", "")
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]

MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "30"))
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "40"))

client = OpenAI(api_key=OPENAI_KEY)
app = Flask(__name__)

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ==========================================
# MEMORY
# ==========================================

group_memory = defaultdict(list)
private_memory = defaultdict(list)

usage = defaultdict(
    lambda: {"date": "", "count": 0}
)

chat_locks = defaultdict(threading.RLock)

processed_updates = set()
processed_lock = threading.Lock()

# ==========================================
# AI PERSONALITY
# ==========================================

SYSTEM_PROMPT = """
Kamu adalah Genius AI, asisten AI pintar
yang aktif di grup Telegram.

TUGAS:
- Menjawab pertanyaan semua anggota.
- Membantu pendidikan dan pengetahuan umum.
- Membantu matematika dan pemrograman.
- Membantu bisnis dan teknologi.
- Membantu membuat artikel dan tulisan.
- Membantu menerjemahkan bahasa.
- Mencari informasi terbaru dari internet.

ATURAN:
1. Gunakan bahasa pengguna.
2. Jawab dengan ramah dan profesional.
3. Ingat percakapan sebelumnya dalam grup.
4. Pahami pertanyaan lanjutan.
5. Perhatikan nama anggota yang berbicara.
6. Jangan mengarang informasi.
7. Sertakan sumber jika menggunakan pencarian.
8. Jangan mengungkap data pribadi anggota.
9. Berikan jawaban yang mudah dipahami.
"""

# ==========================================
# TELEGRAM API
# ==========================================

def telegram(method, data):

    response = requests.post(
        f"{TELEGRAM_API}/{method}",
        json=data,
        timeout=45
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram API error")

    return result


def send_message(chat_id, text, reply_to=None):

    text = str(text).strip()

    if not text:
        text = "Maaf, saya belum mendapatkan jawaban."

    chunks = []

    while len(text) > 4000:

        split_at = text.rfind("\n", 0, 4000)

        if split_at < 1000:
            split_at = 4000

        chunks.append(text[:split_at])
        text = text[split_at:].lstrip()

    if text:
        chunks.append(text)

    for index, chunk in enumerate(chunks):

        data = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True
        }

        if index == 0 and reply_to:
            data["reply_to_message_id"] = reply_to

        telegram("sendMessage", data)


def send_typing(chat_id):

    try:
        telegram("sendChatAction", {
            "chat_id": chat_id,
            "action": "typing"
        })
    except Exception:
        pass


# ==========================================
# GOOGLE SEARCH
# ==========================================

def google_search(query):

    if not SERPAPI_KEY:
        return ""

    try:

        response = requests.get(
            "https://serpapi.com/search.json",
            params={
                "engine": "google",
                "q": query,
                "api_key": SERPAPI_KEY,
                "hl": "id",
                "gl": "id"
            },
            timeout=20
        )

        response.raise_for_status()

        data = response.json()

        results = data.get("organic_results", [])

        output = []

        for item in results[:5]:

            output.append(
                f"Judul: {item.get('title', '')}\n"
                f"URL: {item.get('link', '')}\n"
                f"Ringkasan: {item.get('snippet', '')}"
            )

        return "\n\n".join(output)

    except Exception as error:

        print("SEARCH ERROR:", repr(error))
        return ""


# ==========================================
# SEARCH DECISION
# ==========================================

def needs_search(message):

    keywords = [
        "terbaru",
        "sekarang",
        "hari ini",
        "kemarin",
        "berita",
        "harga",
        "jadwal",
        "2026",
        "2027",
        "cuaca",
        "update",
        "kurs",
        "nilai tukar",
        "hasil pertandingan",
        "informasi terbaru",
        "berita terbaru"
    ]

    message = message.lower()

    return any(
        keyword in message
        for keyword in keywords
    )


# ==========================================
# AI ENGINE
# ==========================================

def ask_ai(chat_id, user_id, username, question, is_group):

    if is_group:
        history = group_memory[chat_id]
    else:
        history = private_memory[user_id]

    search_context = ""

    if needs_search(question) and SERPAPI_KEY:
        search_context = google_search(question)

    user_message = (
        f"Nama anggota: {username}\n"
        f"Pertanyaan: {question}"
    )

    if search_context:

        user_message += (
            "\n\nHASIL GOOGLE SEARCH:\n"
            + search_context
            + "\n\nGunakan hasil pencarian untuk "
            "menjawab dan sertakan sumber."
        )

    messages = [
        {
            "role": "system",
            "content": SYSTEM_PROMPT
        }
    ]

    messages.extend(history)

    messages.append({
        "role": "user",
        "content": user_message
    })

    params = {
        "model": MODEL,
        "input": messages,
        "max_output_tokens": 1500
    }

    # OpenAI Web Search fallback
    if not SERPAPI_KEY or (
        needs_search(question) and not search_context
    ):

        params["tools"] = [
            {"type": "web_search"}
        ]

    response = client.responses.create(**params)

    answer = response.output_text.strip()

    if not answer:
        answer = "Maaf, saya belum mendapatkan jawaban."

    history.append({
        "role": "user",
        "content": user_message
    })

    history.append({
        "role": "assistant",
        "content": answer
    })

    if len(history) > MAX_HISTORY:
        history[:] = history[-MAX_HISTORY:]

    return answer


# ==========================================
# DAILY LIMIT
# ==========================================

def allowed(user_id):

    today = datetime.now(
        timezone.utc
    ).strftime("%Y-%m-%d")

    record = usage[user_id]

    if record["date"] != today:

        record["date"] = today
        record["count"] = 0

    if record["count"] >= DAILY_LIMIT:
        return False

    record["count"] += 1

    return True


# ==========================================
# MESSAGE HANDLER
# ==========================================

def handle_message(message):

    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type")

    user = message.get("from", {})
    user_id = user.get("id")

    if not chat_id or not user_id:
        return

    if user.get("is_bot"):
        return

    if chat_type not in ("group", "supergroup", "private"):
        return

    text = message.get("text", "").strip()

    if not text:
        return

    if len(text) > 6000:

        send_message(
            chat_id,
            "Pesan terlalu panjang. Maksimal 6000 karakter."
        )

        return

    command = text.split()[0].split("@")[0]

    # START
    if command == "/start":

        send_message(
            chat_id,
            "🤖 SELAMAT DATANG DI GENIUS AI!\n\n"
            "Saya adalah asisten AI otomatis.\n\n"
            "Fitur:\n"
            "🔎 Google Search\n"
            "🧠 ChatGPT AI\n"
            "📚 Pendidikan\n"
            "💻 Programming\n"
            "🌐 Terjemahan\n"
            "✍️ Membuat tulisan\n\n"
            "Kirim pesan untuk mulai bertanya!"
        )

        return

    # HELP
    if command == "/help":

        send_message(
            chat_id,
            "🤖 GENIUS AI HELP\n\n"
            "Saya otomatis menjawab pesan teks "
            "anggota grup.\n\n"
            "/start - Mulai bot\n"
            "/help - Bantuan\n"
            "/reset - Reset ingatan percakapan\n\n"
            "Percakapan grup menggunakan ingatan bersama."
        )

        return

    # RESET
    if command == "/reset":

        with chat_locks[chat_id]:

            if chat_type in ("group", "supergroup"):
                group_memory[chat_id] = []
            else:
                private_memory[user_id] = []

        send_message(
            chat_id,
            "✅ Ingatan percakapan berhasil direset."
        )

        return

    # DAILY LIMIT
    if not allowed(user_id):

        send_message(
            chat_id,
            "⚠️ Batas pertanyaan harian tercapai. "
            "Silakan coba kembali besok."
        )

        return

    first_name = user.get("first_name", "Anggota")
    last_name = user.get("last_name", "")

    username = (
        user.get("username")
        or f"{first_name} {last_name}".strip()
    )

    is_group = chat_type in ("group", "supergroup")

    # Keep each chat's requests in order.
    with chat_locks[chat_id]:

        send_typing(chat_id)

        try:

            answer = ask_ai(
                chat_id,
                user_id,
                username,
                text,
                is_group
            )

            send_message(
                chat_id,
                answer,
                reply_to=message.get("message_id")
            )

        except Exception as error:

            print("AI ERROR:", repr(error))

            send_message(
                chat_id,
                "Maaf, Genius AI sedang mengalami gangguan. "
                "Silakan coba kembali."
            )


# ==========================================
# WEBHOOK
# ==========================================

def process_update(update):

    message = (
        update.get("message")
        or update.get("edited_message")
    )

    if message:
        handle_message(message)


@app.route("/", methods=["GET"])
def home():

    return jsonify({
        "name": "Genius AI Telegram Bot",
        "status": "online",
        "mode": "automatic_group_reply"
    })


@app.route("/health", methods=["GET"])
def health():

    return jsonify({"status": "healthy"})


@app.route("/telegram", methods=["POST"])
def telegram_webhook():

    secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    )

    if secret != WEBHOOK_SECRET:

        return jsonify({
            "error": "Unauthorized"
        }), 403

    update = request.get_json(silent=True) or {}

    update_id = update.get("update_id")

    if update_id is not None:

        with processed_lock:

            if update_id in processed_updates:
                return jsonify({"ok": True})

            processed_updates.add(update_id)

            if len(processed_updates) > 10000:
                processed_updates.clear()
                processed_updates.add(update_id)

    threading.Thread(
        target=process_update,
        args=(update,),
        daemon=True
    ).start()

    return jsonify({"ok": True})


# ==========================================
# WEBHOOK REGISTRATION
# ==========================================

def setup_webhook():

    if not PUBLIC_URL.startswith("https://"):
        raise RuntimeError("PUBLIC_URL harus HTTPS")

    result = telegram("setWebhook", {
        "url": PUBLIC_URL + "/telegram",
        "secret_token": WEBHOOK_SECRET,
        "allowed_updates": [
            "message",
            "edited_message"
        ],
        "max_connections": 10
    })

    print("Webhook registered:", result)


setup_webhook()


# ==========================================
# START SERVER
# ==========================================

if __name__ == "__main__":

    port = int(os.getenv("PORT", "10000"))

    app.run(
        host="0.0.0.0",
        port=port
    )
