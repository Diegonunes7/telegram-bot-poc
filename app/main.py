import os
import redis
import httpx
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="Telegram Bot Middleware PoC")

REDIS_HOST = os.getenv("REDIS_HOST", "my-redis-master")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
BUFFER_TTL_SECONDS = int(os.getenv("BUFFER_TTL_SECONDS", "60"))
DEDUP_TTL_SECONDS = int(os.getenv("DEDUP_TTL_SECONDS", "86400"))

redis_client = redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)


class TelegramUpdate(BaseModel):
    update_id: int
    message: dict | None = None


async def send_telegram_message(chat_id: int, text: str) -> None:
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=5.0) as client:
        await client.post(url, json={"chat_id": chat_id, "text": text})


@app.get("/")
def health_check():
    return {"status": "online", "service": "telegram-bot-middleware"}


@app.post("/webhook")
async def telegram_webhook(update: TelegramUpdate):
    dedup_key = f"seen:update:{update.update_id}"
    is_new = redis_client.set(dedup_key, "1", nx=True, ex=DEDUP_TTL_SECONDS)
    if not is_new:
        print(f"[Idempotencia] update_id {update.update_id} duplicado ignorado.", flush=True)
        return {"status": "duplicate", "update_id": update.update_id}

    if not update.message:
        return {"status": "no_message"}

    chat = update.message.get("chat") or {}
    chat_id = chat.get("id")
    text = (update.message.get("text") or "").strip()
    from_user = update.message.get("from") or {}
    user_name = from_user.get("first_name", "Usuário")

    if not chat_id or not text:
        return {"status": "ignored"}

    buffer_key = f"buffer:chat:{chat_id}"
    redis_client.rpush(buffer_key, text)

    if redis_client.ttl(buffer_key) == -1:
        redis_client.expire(buffer_key, BUFFER_TTL_SECONDS)

    messages_in_buffer = redis_client.lrange(buffer_key, 0, -1)
    concatenated_text = " ".join(messages_in_buffer)

    print(f"[{user_name}] Mensagens acumuladas no buffer: {concatenated_text}", flush=True)

    return {
        "status": "buffered",
        "chat_id": chat_id,
        "current_buffer": concatenated_text,
    }