import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
import psycopg
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastembed import TextEmbedding
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

DB_DSN = os.environ["DB_DSN"]
LLM_URL = os.environ.get("LLM_URL", "http://llama:8080").rstrip("/")
MODEL_NAME = os.environ.get("MODEL_NAME", "qwen3-0.6b")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
EMBED_DIM = int(os.environ.get("EMBED_DIM", "384"))
CACHE_PATH = os.environ.get("FASTEMBED_CACHE_PATH", "/models/fastembed")
RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "10"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "1"))
CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "1200"))
CHUNK_OVERLAP = int(os.environ.get("CHUNK_OVERLAP", "200"))


def read_secret(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read().strip()


KEY_PEPPER = read_secret(os.environ.get("KEY_PEPPER_FILE", "/run/secrets/key_pepper"))
LLM_KEY = read_secret(os.environ.get("LLM_API_KEY_FILE", "/run/secrets/llm_key")).decode()

_model: TextEmbedding | None = None
_model_lock = threading.Lock()
_sem = asyncio.Semaphore(MAX_CONCURRENT)
_usage: dict[str, deque[float]] = defaultdict(deque)
_usage_lock = asyncio.Lock()


def db_conn():
    return psycopg.connect(DB_DSN, row_factory=dict_row)


def init_db() -> None:
    with db_conn() as conn:
        extension = conn.execute(
            "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
        ).fetchone()
        if not extension:
            raise RuntimeError("pgvector extension is not installed in ebee_rag")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id UUID PRIMARY KEY,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                scopes TEXT[] NOT NULL DEFAULT ARRAY['chat','retrieve']::TEXT[],
                expires_at TIMESTAMPTZ,
                revoked_at TIMESTAMPTZ,
                last_used_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS rag_documents (
                id BIGSERIAL PRIMARY KEY,
                source TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                embedding vector({EMBED_DIM}) NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (source, chunk_index)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS rag_documents_embedding_idx
            ON rag_documents USING hnsw (embedding vector_cosine_ops)
            """
        )


def get_model() -> TextEmbedding:
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                _model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=CACHE_PATH)
    return _model


def embed(texts: list[str]) -> list[list[float]]:
    return [vector.tolist() for vector in get_model().embed(texts)]


def vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{value:.7f}" for value in vector) + "]"


def hash_key(key: str) -> str:
    return hashlib.sha256(KEY_PEPPER + key.encode()).hexdigest()


def authenticate(authorization: str | None, required_scope: str) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer key")

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer key")

    with db_conn() as conn:
        row = conn.execute(
            """
            SELECT id, name, scopes, expires_at, revoked_at
            FROM api_keys
            WHERE key_hash = %s
            """,
            (hash_key(token),),
        ).fetchone()

        if row is None:
            raise HTTPException(status_code=401, detail="Invalid key")
        if row["revoked_at"] is not None:
            raise HTTPException(status_code=401, detail="Key revoked")
        if row["expires_at"] is not None and row["expires_at"] <= datetime.now(timezone.utc):
            raise HTTPException(status_code=401, detail="Key expired")
        if required_scope not in row["scopes"]:
            raise HTTPException(status_code=403, detail=f"Key lacks scope: {required_scope}")

        conn.execute(
            "UPDATE api_keys SET last_used_at = now() WHERE id = %s",
            (row["id"],),
        )
        return row


async def check_rate(key_id: Any) -> None:
    async with _usage_lock:
        now = time.monotonic()
        window = _usage[str(key_id)]
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= RATE_LIMIT:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        window.append(now)


def llm_payload(
    messages: list[dict[str, str]],
    max_tokens: int,
    temperature: float,
    *,
    top_p: float | None = None,
    stop: str | list[str] | None = None,
    presence_penalty: float | None = None,
    frequency_penalty: float | None = None,
    stream: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": MODEL_NAME,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": stream,
    }
    if top_p is not None:
        payload["top_p"] = top_p
    if stop is not None:
        payload["stop"] = stop
    if presence_penalty is not None:
        payload["presence_penalty"] = presence_penalty
    if frequency_penalty is not None:
        payload["frequency_penalty"] = frequency_penalty
    return payload


async def llm_chat_payload(payload: dict[str, Any]) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {LLM_KEY}"}
    timeout = httpx.Timeout(120.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{LLM_URL}/v1/chat/completions",
            json=payload,
            headers=headers,
        )
    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"LLM error {response.status_code}: {response.text[:300]}",
        )
    return response.json()


async def llm_chat(messages: list[dict[str, str]], max_tokens: int, temperature: float) -> dict[str, Any]:
    return await llm_chat_payload(llm_payload(messages, max_tokens, temperature))


async def llm_stream(payload: dict[str, Any]):
    headers = {"Authorization": f"Bearer {LLM_KEY}"}
    timeout = httpx.Timeout(120.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST",
            f"{LLM_URL}/v1/chat/completions",
            json=payload,
            headers=headers,
        ) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode(errors="replace")
                raise HTTPException(
                    status_code=502,
                    detail=f"LLM error {response.status_code}: {body[:300]}",
                )
            async for chunk in response.aiter_raw():
                yield chunk


def prepare_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    if any(message["role"] == "system" for message in messages):
        for message in messages:
            if message["role"] == "system" and "/no_think" not in message["content"]:
                message["content"] = message["content"] + "\n/no_think"
    else:
        messages.insert(0, {"role": "system", "content": "Be concise. /no_think"})
    return messages


def chunk_text(text: str) -> list[str]:
    text = " ".join(text.split())
    if not text:
        return []
    if len(text) <= CHUNK_SIZE:
        return [text]

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        if end < len(text):
            cut = text.rfind(". ", start, end)
            if cut == -1:
                cut = text.rfind(" ", start, end)
            if cut > start + CHUNK_SIZE // 2:
                end = cut + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(start + 1, end - CHUNK_OVERLAP)
    return chunks


class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[Message]
    max_tokens: int = Field(default=256, ge=1, le=512)
    temperature: float = Field(default=0.1, ge=0.0, le=1.0)


class OpenAIChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    messages: list[Message]
    model: str | None = None
    max_tokens: int | None = Field(default=None, ge=1, le=512)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=512)
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    top_p: float = Field(default=1.0, ge=0.0, le=1.0)
    stop: str | list[str] | None = None
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    stream: bool = False
    n: int = Field(default=1, ge=1, le=1)


class RagRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    top_k: int = Field(default=4, ge=1, le=10)
    max_tokens: int = Field(default=256, ge=32, le=512)


class IngestDocument(BaseModel):
    source: str = Field(min_length=1, max_length=300)
    text: str = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)


class IngestRequest(BaseModel):
    documents: list[IngestDocument] = Field(min_length=1, max_length=100)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await run_in_threadpool(init_db)
    yield


app = FastAPI(
    title="Ebee RAG",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "message": str(exc.detail),
                    "type": "invalid_request_error",
                    "code": None,
                }
            },
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/v1/models")
async def models(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    await run_in_threadpool(authenticate, authorization, "chat")
    return {
        "object": "list",
        "data": [
            {
                "id": MODEL_NAME,
                "object": "model",
                "created": 0,
                "owned_by": "ebee",
            }
        ],
    }


@app.post("/v1/chat/completions")
async def openai_chat_completions(
    request: OpenAIChatRequest,
    authorization: str | None = Header(default=None),
):
    key = await run_in_threadpool(authenticate, authorization, "chat")
    await check_rate(key["id"])

    max_tokens = request.max_completion_tokens or request.max_tokens or 256
    messages = prepare_messages([message.model_dump() for message in request.messages])
    payload = llm_payload(
        messages,
        max_tokens,
        request.temperature,
        top_p=request.top_p,
        stop=request.stop,
        presence_penalty=request.presence_penalty,
        frequency_penalty=request.frequency_penalty,
        stream=request.stream,
    )

    if request.stream:

        async def events():
            async with _sem:
                try:
                    async for chunk in llm_stream(payload):
                        yield chunk
                except HTTPException as exc:
                    error = {"error": {"message": str(exc.detail), "type": "upstream_error"}}
                    yield f"data: {json.dumps(error)}\n\n".encode()
                    yield b"data: [DONE]\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async with _sem:
        data = await llm_chat_payload(payload)

    choice = data["choices"][0]
    message = choice.get("message") or {}
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": request.model or MODEL_NAME,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": message.get("content", "").strip(),
                },
                "finish_reason": choice.get("finish_reason") or "stop",
            }
        ],
        "usage": data.get("usage", {}),
    }


@app.post("/v1/chat")
async def chat(
    request: ChatRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    key = await run_in_threadpool(authenticate, authorization, "chat")
    await check_rate(key["id"])

    messages = prepare_messages([message.model_dump() for message in request.messages])

    async with _sem:
        data = await llm_chat(messages, request.max_tokens, request.temperature)

    return {
        "answer": data["choices"][0]["message"]["content"].strip(),
        "usage": data.get("usage", {}),
    }


@app.post("/v1/rag")
async def rag(
    request: RagRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    key = await run_in_threadpool(authenticate, authorization, "retrieve")
    await check_rate(key["id"])

    query_vector = (await run_in_threadpool(embed, [request.question]))[0]
    literal = vector_literal(query_vector)

    def fetch() -> list[dict[str, Any]]:
        with db_conn() as conn:
            return conn.execute(
                """
                SELECT source, chunk_index, content, metadata,
                       1 - (embedding <=> %s::vector) AS score
                FROM rag_documents
                ORDER BY embedding <=> %s::vector
                LIMIT %s
                """,
                (literal, literal, request.top_k),
            ).fetchall()

    rows = await run_in_threadpool(fetch)
    if not rows:
        return {
            "answer": "No documents are indexed yet.",
            "citations": [],
            "usage": {},
        }

    context = "\n\n".join(
        f"[{index + 1}] {row['source']}#{row['chunk_index']}: {row['content']}"
        for index, row in enumerate(rows)
    )
    system = (
        "You are a retrieval-augmented assistant. Answer only from the provided "
        "context. If the context is insufficient, say so plainly. Be concise and "
        "cite sources as [n]. /no_think"
    )
    user = f"Context:\n{context}\n\nQuestion: {request.question}"

    async with _sem:
        data = await llm_chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            request.max_tokens,
            0.1,
        )

    return {
        "answer": data["choices"][0]["message"]["content"].strip(),
        "citations": [
            {
                "source": row["source"],
                "chunk": row["chunk_index"],
                "score": round(float(row["score"]), 4),
            }
            for row in rows
        ],
        "usage": data.get("usage", {}),
    }


@app.post("/v1/ingest")
async def ingest(
    request: IngestRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, int]:
    key = await run_in_threadpool(authenticate, authorization, "ingest")
    await check_rate(key["id"])

    items: list[tuple[str, int, str, dict[str, Any]]] = []
    for document in request.documents:
        for index, chunk in enumerate(chunk_text(document.text)):
            items.append((document.source, index, chunk, document.metadata))

    if not items:
        return {"sources": 0, "chunks": 0}

    vectors = await run_in_threadpool(embed, [item[2] for item in items])
    sources = sorted({item[0] for item in items})

    def write() -> tuple[int, int]:
        with db_conn() as conn:
            conn.execute(
                "DELETE FROM rag_documents WHERE source = ANY(%s)",
                (sources,),
            )
            for (source, index, content, metadata), vector in zip(items, vectors):
                conn.execute(
                    """
                    INSERT INTO rag_documents
                        (source, chunk_index, content, metadata, embedding)
                    VALUES (%s, %s, %s, %s::jsonb, %s::vector)
                    """,
                    (
                        source,
                        index,
                        content,
                        json.dumps(metadata),
                        vector_literal(vector),
                    ),
                )
        return len(sources), len(items)

    source_count, chunk_count = await run_in_threadpool(write)
    return {"sources": source_count, "chunks": chunk_count}


@app.get("/v1/stats")
async def stats(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    key = await run_in_threadpool(authenticate, authorization, "retrieve")
    await check_rate(key["id"])
    with db_conn() as conn:
        row = conn.execute(
            """
            SELECT count(*) AS chunks, count(DISTINCT source) AS sources
            FROM rag_documents
            """
        ).fetchone()
    return {"chunks": row["chunks"], "sources": row["sources"]}
