# MyLLM

MyLLM is a small, self-hosted, OpenAI-compatible LLM API. It serves
**Qwen3-0.6B Q4_K_M** through `llama.cpp` and exposes `/v1/models` and
`/v1/chat/completions` with bearer API keys.

It is intentionally **LLM only**. Retrieval, embeddings, document ingestion and
pgvector belong in a separate RAG project.

## Layout

```text
MyLLM/
├── api/                        # FastAPI OpenAI-compatible gateway
│   ├── app.py
│   ├── create_key.py
│   ├── Dockerfile
│   └── requirements.txt
├── llm/start.sh                # verifies the model SHA-256, then starts llama.cpp
├── scripts/smoke_test.py
├── data/                       # SQLite API-key database; not committed
├── secrets/                    # llm_key and key_pepper; not committed
├── docker-compose.yml
└── .env.sample
```

## Requirements

- Docker with Compose
- 2 GB RAM minimum; 2 GB swap recommended
- About 400 MB for the Q4_K_M model
- An existing Docker network shared with the reverse proxy (`ebee-core_default`
  by default)

## Setup

### 1. Environment

```bash
cp .env.sample .env
chmod 600 .env
```

Keep `MODEL_SHA256` set to the SHA-256 of the model file.

### 2. Secrets

```bash
openssl rand -hex 32 > secrets/llm_key
openssl rand -hex 32 > secrets/key_pepper
chmod 440 secrets/llm_key secrets/key_pepper
chown 1000:1000 secrets/llm_key secrets/key_pepper
```

`llm_key` authenticates the API gateway to the internal `llama.cpp` server.
`key_pepper` is mixed into every public API-key hash, so the SQLite database
never stores a usable key.

### 3. Model

```bash
mkdir -p llm/models
curl -L \
  -o llm/models/Qwen3-0.6B-Q4_K_M.gguf \
  https://huggingface.co/unsloth/Qwen3-0.6B-GGUF/resolve/50968a4468ef4233ed78cd7c3de230dd1d61a56b/Qwen3-0.6B-Q4_K_M.gguf
sha256sum llm/models/Qwen3-0.6B-Q4_K_M.gguf
```

The hash must match `MODEL_SHA256`.

### 4. Data directory

```bash
mkdir -p data
chown 1000:1000 data
```

API keys are stored in `data/myllm.db`. Back that file up; it contains only
key hashes, not plaintext keys.

### 5. Start

```bash
docker compose up -d --build
docker compose ps
```

The gateway joins `ebee-core_default` so the existing nginx container can reach
it as `myllm-api:8080`. The model server is only on the internal `myllm_llm`
network.

### 6. Create an API key

```bash
docker compose exec -T api python create_key.py create my-assistant chat 8760
```

The final argument is **hours**. The key is printed once. Store it in your
assistant configuration.

```bash
docker compose exec -T api python create_key.py list
docker compose exec -T api python create_key.py revoke myllm_XXXXXXXX
```

`revoke` takes the key **prefix**, not the key name.

## Public API

The intended public base URL is:

```text
https://ebee.lk/llm/v1
```

This requires an nginx route in the Ebee reverse proxy:

```nginx
limit_req_zone $binary_remote_addr zone=llm_ip:10m rate=20r/m;

location /llm/ {
    limit_req zone=llm_ip burst=5 nodelay;
    proxy_pass http://myllm-api:8080/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    client_max_body_size 2m;
}
```

`proxy_buffering off` is required for streaming responses. The nginx container
must share `ebee-core_default` with `myllm-api`.

### OpenAI client

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://ebee.lk/llm/v1",
    api_key="myllm_...",
)
response = client.chat.completions.create(
    model="qwen3-0.6b",
    messages=[{"role": "user", "content": "Hello"}],
)
print(response.choices[0].message.content)
```

### curl

```bash
curl https://ebee.lk/llm/v1/chat/completions \
  -H "Authorization: Bearer $MYLLM_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "qwen3-0.6b",
    "messages": [{"role": "user", "content": "Reply with OK"}],
    "max_tokens": 32
  }'
```

### Endpoints

```text
GET  /health
GET  /v1/models
POST /v1/chat/completions
```

`POST /v1/chat/completions` supports streaming with `"stream": true`. Streaming
returns standard SSE `chat.completion.chunk` events followed by `data: [DONE]`.

Limits: one concurrent generation, `max_tokens` up to 512, and
`RATE_LIMIT_PER_MINUTE` per key.

## Internal use

If an assistant runs in another container on the same VPS, attach it to
`ebee-core_default` and use:

```text
http://myllm-api:8080/v1
```

### Local testing from a laptop

Temporarily add a loopback-only port to the `api` service:

```yaml
    ports:
      - "127.0.0.1:18080:8080"
```

Then:

```bash
docker compose up -d --no-deps --force-recreate api
ssh -N -L 18080:127.0.0.1:18080 root@your-server
```

Use `http://127.0.0.1:18080/v1` from the laptop. Remove the port and recreate
`api` when finished.

## Smoke test

```bash
MYLLM_URL=https://ebee.lk/llm \
KEY=myllm_... \
python3 scripts/smoke_test.py
```

## Security notes

- Never commit `.env`, `secrets/*`, `data/*`, or `llm/models/*`.
- Keep `llama` off the public internet; only `myllm-api` is proxied.
- Use one key per assistant and revoke it when no longer needed.
- Keep `MAX_CONCURRENT=1` on a small VPS.
- Back up `data/myllm.db` if keys must survive a rebuild.
