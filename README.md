# MrBuzz

MrBuzz is a self-hosted retrieval-augmented generation service for Ebee, built around:

- `llama.cpp` serving **Qwen3-0.6B Q4_K_M**
- FastAPI `rag-api`
- PostgreSQL 16 + `pgvector`
- `BAAI/bge-small-en-v1.5` embeddings, 384 dimensions
- Bearer API keys, per-key rate limits, one concurrent LLM request

The API is designed to stay internal to the Ebee Docker network. Do not publish
`llama` or `rag-api` directly to the internet.

## Layout

```text
MrBuzz/
├── db/Dockerfile                 # postgres:16-alpine + pgvector 0.8.7
├── llm/start.sh                  # verifies the model SHA-256, then starts llama.cpp
├── rag-api/                      # FastAPI service and key CLI
├── scripts/smoke_test.py         # end-to-end API smoke test
├── docker-compose.yml
└── .env.sample
```

## Requirements

- Docker with Compose
- PostgreSQL 16 for the Ebee database
- 2 GB RAM minimum; 2 GB swap recommended for the LLM plus embeddings
- About 400 MB for the Q4_K_M model

## Setup

### 1. Environment

```bash
cp .env.sample .env
chmod 600 .env
```

Set `RAG_DB_PASSWORD` and keep `MODEL_SHA256` set to the SHA-256 of the model
file.

### 2. Secrets

```bash
openssl rand -hex 32 > secrets/llm_key
openssl rand -hex 32 > secrets/key_pepper
chmod 440 secrets/llm_key secrets/key_pepper
chown 1000:1000 secrets/llm_key secrets/key_pepper
```

`llm_key` authenticates `rag-api` to the internal llama.cpp server.
`key_pepper` is mixed into every API-key hash.

### 3. Model

```bash
mkdir -p llm/models
curl -L \
  -o llm/models/Qwen3-0.6B-Q4_K_M.gguf \
  https://huggingface.co/unsloth/Qwen3-0.6B-GGUF/resolve/50968a4468ef4233ed78cd7c3de230dd1d61a56b/Qwen3-0.6B-Q4_K_M.gguf
sha256sum llm/models/Qwen3-0.6B-Q4_K_M.gguf
```

The hash must match `MODEL_SHA256`.

### 4. PostgreSQL with pgvector

Build the matching Alpine image:

```bash
docker build -t ebee-postgres-pgvector:16-alpine ./db
```

Use that image for the Ebee Postgres service, then create the RAG database once:

```sql
CREATE ROLE rag_user LOGIN PASSWORD '...';
CREATE DATABASE ebee_rag OWNER rag_user;
\c ebee_rag
CREATE EXTENSION IF NOT EXISTS vector;
GRANT CONNECT ON DATABASE ebee_rag TO rag_user;
```

The application creates its own tables and HNSW index on startup.

### 5. Network

`rag-api` must reach the Ebee database as `db:5432`. Attach the Ebee app and
database, plus `rag-api`, to a dedicated internal network:

```bash
docker network create --internal rag_link
```

`docker-compose.yml` expects `rag_link` to exist. `llama` stays on the separate
internal `rag_llm` network.

### 6. Start

```bash
docker compose up -d --build
docker compose ps
```

First embedding use downloads `bge-small-en-v1.5` into `models-cache/`. Warm it
with a `/v1/rag` or `/v1/ingest` call after startup.

### 7. Create a key

```bash
docker compose exec -T rag-api python create_key.py create ebee-backend chat,retrieve 8760
```

The final argument is **hours**. The key is printed once. Store it in the Ebee
app environment:

```dotenv
RAG_API_URL=http://rag-api:8080
RAG_API_KEY=ebee_...
```

For ingestion, create a narrower temporary key with `chat,retrieve,ingest` and
revoke it when finished.

```bash
docker compose exec -T rag-api python create_key.py list
docker compose exec -T rag-api python create_key.py revoke ebee_XXXXXXXX
```

`revoke` takes the key **prefix**, not the key name.

## API

All endpoints except `/health` require:

```http
Authorization: Bearer ebee_...
```

### OpenAI-compatible

```http
GET  /v1/models
POST /v1/chat/completions
```

Example:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $RAG_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "qwen3-0.6b",
    "messages": [{"role": "user", "content": "Reply with OK"}],
    "max_tokens": 32
  }'
```

Streaming is supported with `"stream": true` and returns standard SSE
`chat.completion.chunk` events followed by `data: [DONE]`.

OpenAI SDK:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="ebee_...",
)
response = client.chat.completions.create(
    model="qwen3-0.6b",
    messages=[{"role": "user", "content": "Hello"}],
)
print(response.choices[0].message.content)
```

### MrBuzz RAG

```http
POST /v1/rag
POST /v1/ingest
GET  /v1/stats
POST /v1/chat
```

`/v1/rag` retrieves the closest indexed chunks and answers with citations:

```bash
curl http://127.0.0.1:8080/v1/rag \
  -H "Authorization: Bearer $RAG_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"question": "What database does Ebee use?", "top_k": 3}'
```

`/v1/ingest` takes:

```json
{
  "documents": [
    {
      "source": "unique-document-name",
      "text": "Document text...",
      "metadata": {"type": "manual"}
    }
  ]
}
```

Re-ingesting the same `source` replaces its chunks.

## Local testing from a laptop

Keep the service closed to the internet and use an SSH tunnel. Temporarily add a
loopback-only port to `rag-api`:

```yaml
    ports:
      - "127.0.0.1:18080:8080"
```

Then:

```bash
docker compose up -d --no-deps --force-recreate rag-api
ssh -N -L 18080:127.0.0.1:18080 root@your-server
```

Use `http://127.0.0.1:18080` from the laptop. Remove the `ports:` entry and
recreate `rag-api` when finished.

## Smoke test

Use a temporary key with `chat,retrieve,ingest` for this test; the production
service key intentionally has no `ingest` scope.

```bash
RAG_URL=http://127.0.0.1:18080 \
KEY=ebee_... \
python3 scripts/smoke_test.py
```

## Security notes

- Never commit `.env`, `secrets/*`, `llm/models/*`, or `models-cache/`.
- Keep the model and `rag-api` off the public internet.
- Prefer a 365-day service key with `chat,retrieve` only.
- Use short-lived, `ingest`-scoped keys for document loading.
- The production nginx configuration should not contain an `/llm/` proxy route.
