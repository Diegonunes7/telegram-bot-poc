# Telegram Bot PoC (Minikube + Redis + PostgreSQL + Groq)

Prova de conceito de um bot conversacional para Telegram rodando em cluster local Kubernetes (**Minikube**), com arquitetura desacoplada entre recepção de webhook, agrupamento de mensagens com *debounce* no **Redis**, persistência de histórico no **PostgreSQL** e geração de respostas via **Groq API**.

## Visão geral e arquitetura

Em vez de responder cada mensagem isoladamente de forma síncrona, o projeto separa a entrada do webhook do processamento assíncrono:

1. **Webhook (`app/`)**: recebe atualizações do Telegram via `POST /webhook` (exposto pelo serviço `telegram-bot-service` em `NodePort` na porta `30080`), aplica controle de idempotência para evitar processamento duplicado do mesmo `update_id` e insere a mensagem na fila/buffer do chat no Redis (`buffer:chat:<chat_id>`).
2. **Buffer e debounce (`Redis`)**: acumula mensagens enviadas em sequência rápida para o mesmo `chat_id`. A cada nova mensagem recebida, o cronômetro da janela (`BUFFER_WAIT_SECONDS`, padrão `8s`) é reiniciado para juntar frases picadas em uma única intenção.
3. **Dispatcher (`dispatcher/`)**: monitora as chaves ativas no Redis, consolida as mensagens quando o tempo de *debounce* expira, salva o turno no PostgreSQL com papel (`user` ou `assistant`), envia o indicador `typing` no Telegram, consulta a LLM (com *retry* automático em `429`, `502` e `503`), remove `**` residuais e divide mensagens longas que ultrapassam o limite do Telegram.
4. **Histórico persistente (`PostgreSQL`)**: armazena as mensagens por `chat_id` para manter continuidade de contexto e sobreviver a restarts dos pods.

## Estrutura do repositório

```text
telegram-bot-poc/
├── .gitignore
├── README.md
├── app/
│   ├── dockerfile
│   ├── main.py
│   └── requirements.txt
├── dispatcher/
│   ├── dockerfile
│   ├── main.py
│   └── requirements.txt
└── k8s/
    ├── app-deployment.yml
    └── dispatcher-deployment.yml
```

## Comandos disponíveis no Telegram

- `/ajuda` ou `/help`: exibe os comandos suportados pelo bot.
- `/status`: mostra a contagem de mensagens de usuário e respostas salvas no chat, a janela de *debounce* ativa e o modelo de LLM configurado.
- `/historico`: exibe as últimas interações salvas no chat (`[Você]` e `[Bot]`) sem poluir o histórico com os próprios comandos `/`.
- `/limpar`: remove todo o histórico armazenado daquele `chat_id` no PostgreSQL.

## Variáveis de ambiente e secrets

### `dispatcher` (`k8s/dispatcher-deployment.yml`)

| Variável | Descrição | Padrão / Origem |
| :--- | :--- | :--- |
| `REDIS_HOST` | Host do serviço Redis no cluster | `my-redis-master` |
| `DATABASE_URL` | String de conexão do PostgreSQL | `postgresql://postgres:suasenhaforte@my-postgres-postgresql:5432/postgres` |
| `BUFFER_WAIT_SECONDS` | Janela de *debounce* em segundos | `8` |
| `LLM_MODEL` | Modelo utilizado na API da Groq | `openai/gpt-oss-20b` |
| `LLM_API_URL` | Endpoint de chat completions | `https://api.groq.com/openai/v1/chat/completions` |
| `TELEGRAM_BOT_TOKEN` | Token do bot criado no `@BotFather` | `Secret: telegram-bot-secret` |
| `LLM_API_KEY` | Chave de API da Groq | `Secret: telegram-bot-secret` |

### `app` (`k8s/app-deployment.yml`)

| Variável | Descrição | Padrão |
| :--- | :--- | :--- |
| `REDIS_HOST` | Host do serviço Redis no cluster | `my-redis-master` |
| `DATABASE_URL` | String de conexão do PostgreSQL | `postgresql://postgres:suasenhaforte@my-postgres-postgresql:5432/postgres` |

### Criando o Secret no Kubernetes

Antes de subir o `dispatcher-deployment`, crie o Secret com o token do Telegram e a chave da Groq (não versione valores reais no Git):

```powershell
kubectl create secret generic telegram-bot-secret `
  --from-literal=TELEGRAM_BOT_TOKEN="SEU_TOKEN_AQUI" `
  --from-literal=LLM_API_KEY="SUA_CHAVE_GROQ_AQUI"
```

## Passo a passo para rodar no Minikube

### 1. Subir o cluster e os serviços de dados (Redis e PostgreSQL)

Garanta que o Minikube esteja rodando e que o Redis (`my-redis-master`) e o PostgreSQL (`my-postgres-postgresql`) estejam ativos e acessíveis no cluster:

```powershell
minikube start
kubectl get pods
```

### 2. Build das imagens e load no Minikube

```powershell
docker build -t telegram-bot-app:v1 ./app
minikube image load telegram-bot-app:v1

docker build -t telegram-bot-dispatcher:v5 ./dispatcher
minikube image load telegram-bot-dispatcher:v5
```

### 3. Aplicar os manifests Kubernetes

```powershell
kubectl apply -f k8s/app-deployment.yml
kubectl apply -f k8s/dispatcher-deployment.yml
kubectl rollout status deployment/telegram-bot-deployment
kubectl rollout status deployment/dispatcher-deployment
```

### 4. Expor o webhook localmente e conectar ao Telegram

Para testes locais com túnel (ex.: `cloudflared`) e encaminhamento de porta:

```powershell
# Terminal 1: port-forward do serviço do webhook
kubectl port-forward service/telegram-bot-service 8000:8000

# Terminal 2: túnel público apontando para a porta local
cloudflared tunnel --url http://localhost:8000
```

Com a URL pública gerada pelo túnel, registre o webhook na API do Telegram:

```powershell
Invoke-RestMethod -Uri "[https://api.telegram.org/bot](https://api.telegram.org/bot)<SEU_TOKEN>/setWebhook?url=https://<SUA_URL_TUNEL>/webhook"
```

## Operação, logs e troubleshooting

### Acompanhar logs em tempo real

```powershell
kubectl logs deploy/dispatcher-deployment -f
kubectl logs deploy/telegram-bot-deployment -f
```

### Problemas comuns e soluções

- **Erro `429 Too Many Requests` na Groq**: acontece quando há rajadas rápidas de mensagens acima do limite do plano gratuito. O `dispatcher` faz um *retry* automático após 3s e, se persistir, envia uma mensagem amigável de fallback sem derrubar o loop. Modelos como `openai/gpt-oss-20b` costumam ter melhor folga para testes.
- **Asteriscos (`**`) aparecendo no texto**: o `send_telegram_reply` remove `**` automaticamente antes do envio e o `system_prompt` instrui respostas em texto limpo para o Telegram.
- **Mensagens não chegam ao pod após algum tempo**: verifique se o `port-forward` e o túnel (`cloudflared`) ainda estão ativos; se a URL do túnel mudar, atualize o `setWebhook`.
- **Mensagens picadas enviadas em duas levas**: aumente `BUFFER_WAIT_SECONDS` (por exemplo, de `8` para `10`) no `k8s/dispatcher-deployment.yml` e reaplique o deployment.

## Boas práticas para o repositório

- Mantenha binários locais (como `cloudflared.exe`), arquivos `.env` e caches (`__pycache__/`) fora do versionamento via `.gitignore`.
- Evite deixar credenciais reais em arquivos YAML versionados; prefira `Secrets` do Kubernetes.
