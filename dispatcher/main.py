import os
import time
import redis
import psycopg2
import requests

REDIS_HOST = os.getenv("REDIS_HOST", "my-redis-master")
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:suasenhaforte@my-postgres-postgresql:5432/postgres",
)
BUFFER_WAIT_SECONDS = int(os.getenv("BUFFER_WAIT_SECONDS", "8"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_API_URL = os.getenv(
    "LLM_API_URL", "https://api.groq.com/openai/v1/chat/completions"
).strip()
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-20b").strip()

TELEGRAM_MAX_LEN = 4000

redis_client = redis.Redis(host=REDIS_HOST, port=6379, decode_responses=True)
pending_state = {}


def get_db_connection():
    return psycopg2.connect(DATABASE_URL)


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT,
                role VARCHAR(20) DEFAULT 'user',
                text TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cur.execute(
            """
            ALTER TABLE messages
            ADD COLUMN IF NOT EXISTS role VARCHAR(20) DEFAULT 'user';
            """
        )
    conn.commit()


def save_message(conn, chat_id: int, text: str, role: str = "user") -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO messages (chat_id, role, text) VALUES (%s, %s, %s);",
            (chat_id, role, text),
        )
    conn.commit()


def get_chat_stats(conn, chat_id: int) -> tuple[int, int]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE COALESCE(role, 'user') = 'user'),
                COUNT(*) FILTER (WHERE role = 'assistant')
            FROM messages
            WHERE chat_id = %s;
            """,
            (chat_id,),
        )
        row = cur.fetchone()
        return (int(row[0] or 0), int(row[1] or 0)) if row else (0, 0)


def get_recent_messages(
    conn, chat_id: int, limit: int = 8, exclude_latest: bool = False
) -> list[dict[str, str]]:
    fetch_limit = limit + 1 if exclude_latest else limit
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(role, 'user'), text
            FROM messages
            WHERE chat_id = %s
            ORDER BY id DESC
            LIMIT %s;
            """,
            (chat_id, fetch_limit),
        )
        rows = cur.fetchall()

    if exclude_latest and rows:
        rows = rows[1:]

    rows.reverse()
    return [{"role": r[0], "content": r[1]} for r in rows]


def clear_chat_history(conn, chat_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM messages WHERE chat_id = %s;", (chat_id,))
        deleted = cur.rowcount
    conn.commit()
    return deleted


def send_typing_action(chat_id: int) -> None:
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendChatAction"
        requests.post(
            url,
            json={"chat_id": chat_id, "action": "typing"},
            timeout=3,
        )
    except Exception:
        pass


def ask_llm(user_text: str, recent_history: list[dict[str, str]]) -> str | None:
    if not LLM_API_KEY:
        return None

    system_prompt = (
        "Você é um assistente pessoal no Telegram, comunicando-se em português do Brasil "
        "de forma natural, direta e objetiva — como em uma conversa real de chat.\n\n"
        "Regras de comportamento:\n"
        "1. Mensagens agrupadas: o texto do usuário pode ser a junção de várias mensagens curtas "
        "enviadas em sequência, às vezes sem pontuação. Interprete o conjunto como uma única intenção "
        "e vá direto ao ponto principal (não precisa responder saudações como 'oi' ou 'tudo bem' se já houver uma pergunta).\n"
        "2. Foco no assunto atual: responda sempre à mensagem mais recente. Use o histórico apenas se houver "
        "continuidade clara (como pronomes 'ele', 'isso', 'explique melhor'); se o tema mudou, ignore o histórico.\n"
        "3. Estilo Telegram: escreva em texto simples e limpo, sem Markdown (não use **, ## ou tabelas). "
        "Use quebras de linha curtas ou traços (-) apenas quando listar itens ajudar na leitura. "
        "Evite introduções robóticas ('Com certeza!', 'Ótima pergunta!') e encerramentos padrão ('Posso ajudar em algo mais?').\n"
        "4. Honestidade: se a pergunta exigir dados em tempo real (clima, notícias de hoje, cotações) ou algo que você não saiba, "
        "diga de forma breve que não tem acesso a informações em tempo real em vez de tentar adivinhar."
    )

    messages_payload = [{"role": "system", "content": system_prompt}]
    for item in recent_history:
        role = item["role"] if item["role"] in ("user", "assistant") else "user"
        messages_payload.append({"role": role, "content": item["content"]})
    messages_payload.append({"role": "user", "content": user_text})

    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": LLM_MODEL,
        "messages": messages_payload,
        "temperature": 0.4,
    }

    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        response = requests.post(
            LLM_API_URL, headers=headers, json=payload, timeout=20
        )
        if response.status_code in (429, 502, 503) and attempt < max_attempts:
            print(
                f"[LLM] HTTP {response.status_code}, aguardando 3s para retry...",
                flush=True,
            )
            time.sleep(3)
            continue

        response.raise_for_status()
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            return None
        content = ((choices[0].get("message") or {}).get("content") or "").strip()
        return content or None

    return None


def split_text_chunks(text: str, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
    if len(text) <= max_len:
        return [text]

    chunks = []
    remaining = text
    while len(remaining) > max_len:
        split_idx = remaining.rfind("\n", 0, max_len)
        if split_idx <= 0:
            split_idx = remaining.rfind(" ", 0, max_len)
        if split_idx <= 0:
            split_idx = max_len

        chunks.append(remaining[:split_idx].strip())
        remaining = remaining[split_idx:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks


def send_telegram_reply(chat_id: int, text: str) -> None:
    if not TELEGRAM_BOT_TOKEN:
        print(
            f"[Telegram] TELEGRAM_BOT_TOKEN nao configurado; envio para chat {chat_id} ignorado.",
            flush=True,
        )
        return

    clean_text = text.replace("**", "")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    chunks = split_text_chunks(clean_text)

    for chunk in chunks:
        response = requests.post(
            url,
            json={"chat_id": chat_id, "text": chunk},
            timeout=8,
        )
        response.raise_for_status()

    print(
        f"[Telegram] Resposta enviada para chat {chat_id} ({len(chunks)} parte(s)).",
        flush=True,
    )


def process_chat_message(
    conn, chat_id: int, full_text: str
) -> tuple[str, bool]:
    normalized = full_text.strip()
    cmd = normalized.split()[0].lower() if normalized else ""

    if cmd in ("/ajuda", "/help"):
        return (
            "Comandos disponíveis:\n"
            "/status - mostra estatísticas do chat e modelo ativo\n"
            "/historico - mostra as últimas interações salvas\n"
            "/limpar - apaga o histórico deste chat\n"
            "Qualquer outra mensagem é respondida pela IA com contexto.",
            False,
        )

    if cmd == "/status":
        user_msgs, bot_msgs = get_chat_stats(conn, chat_id)
        return (
            f"Status do chat {chat_id}:\n"
            f"- Mensagens enviadas por você: {user_msgs}\n"
            f"- Respostas da IA salvas: {bot_msgs}\n"
            f"- Janela de debounce: {BUFFER_WAIT_SECONDS}s\n"
            f"- LLM configurada: {'sim (' + LLM_MODEL + ')' if LLM_API_KEY else 'não'}",
            False,
        )

    if cmd == "/historico":
        items = get_recent_messages(conn, chat_id, limit=6)
        if not items:
            return "Nenhuma mensagem encontrada no histórico deste chat.", False
        formatted = []
        for idx, item in enumerate(items, start=1):
            label = "Você" if item["role"] == "user" else "Bot"
            preview = item["content"].replace("\n", " ")
            if len(preview) > 90:
                preview = preview[:87] + "..."
            formatted.append(f"{idx}. [{label}] {preview}")
        return "Últimas interações:\n" + "\n".join(formatted), False

    if cmd == "/limpar":
        deleted = clear_chat_history(conn, chat_id)
        return f"Histórico limpo ({deleted} registro(s) removido(s)).", False

    save_message(conn, chat_id, normalized, role="user")
    send_typing_action(chat_id)

    if LLM_API_KEY:
        try:
            recent = get_recent_messages(
                conn, chat_id, limit=6, exclude_latest=True
            )
            llm_reply = ask_llm(normalized, recent)
            if llm_reply:
                save_message(conn, chat_id, llm_reply, role="assistant")
                return llm_reply, True
        except Exception as llm_err:
            print(
                f"[LLM] Falha ao consultar modelo para chat {chat_id}: {llm_err}",
                flush=True,
            )

    return (
        "Desculpe, não consegui gerar uma resposta no momento. Tente novamente em instantes.",
        False,
    )


print("Dispatcher iniciado e aguardando mensagens no buffer...", flush=True)

while True:
    try:
        keys = redis_client.keys("buffer:chat:*")
        active_keys = set(keys)

        for tracked_key in list(pending_state.keys()):
            if tracked_key not in active_keys:
                del pending_state[tracked_key]

        now = time.monotonic()

        for key in keys:
            chat_id = int(key.split(":")[-1])
            messages = redis_client.lrange(key, 0, -1)
            msg_count = len(messages)

            if msg_count == 0:
                redis_client.delete(key)
                pending_state.pop(key, None)
                continue

            if key not in pending_state:
                pending_state[key] = {"since": now, "count": msg_count}
                print(
                    f"[Debounce iniciado {BUFFER_WAIT_SECONDS}s] Chat {chat_id} com {msg_count} msg(ns).",
                    flush=True,
                )
                continue

            state = pending_state[key]
            if msg_count > state["count"]:
                state["since"] = now
                state["count"] = msg_count
                print(
                    f"[Debounce resetado {BUFFER_WAIT_SECONDS}s] Chat {chat_id} agora tem {msg_count} msg(ns).",
                    flush=True,
                )
                continue

            elapsed = now - state["since"]
            if elapsed >= BUFFER_WAIT_SECONDS:
                full_text = " ".join(messages)
                print(
                    f"[Processando Chat {chat_id}] {msg_count} msg(ns) reunidas: {full_text}",
                    flush=True,
                )

                conn = get_db_connection()
                try:
                    ensure_schema(conn)
                    reply_text, _ = process_chat_message(
                        conn, chat_id, full_text
                    )
                finally:
                    conn.close()

                redis_client.delete(key)
                pending_state.pop(key, None)
                print(
                    f"[Salvo no Postgres] Chat {chat_id} processado com sucesso!",
                    flush=True,
                )

                try:
                    send_telegram_reply(chat_id, reply_text)
                except Exception as send_err:
                    print(
                        f"[Telegram] Falha ao enviar para chat {chat_id}: {send_err}",
                        flush=True,
                    )

    except Exception as e:
        print(f"Erro no loop do dispatcher: {e}", flush=True)

    time.sleep(1)