import asyncio
import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

LLM_URL = os.environ.get("LLM_URL", "http://llama:8080").rstrip("/")
MODEL_NAME = os.environ.get("MODEL_NAME", "qwen3-0.6b")
DB_PATH = os.environ.get("MYLLM_DB", "/data/myllm.db")
RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_MINUTE", "10"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "1"))


def read_secret(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read().strip()


KEY_PEPPER = read_secret(os.environ.get("KEY_PEPPER_FILE", "/run/secrets/key_pepper"))
LLM_KEY = read_secret(os.environ.get("LLM_API_KEY_FILE", "/run/secrets/llm_key")).decode()

_sem = asyncio.Semaphore(MAX_CONCURRENT)
_usage: dict[str, deque[float]] = defaultdict(deque)
_usage_lock = asyncio.Lock()


def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    directory = os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with db_conn() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                scopes TEXT NOT NULL DEFAULT 'chat',
                expires_at TEXT,
                revoked_at TEXT,
                last_used_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS api_keys_hash_idx ON api_keys (key_hash)"
        )


def hash_key(key: str) -> str:
    return hashlib.sha256(KEY_PEPPER + key.encode()).hexdigest()


def authenticate(authorization: str | None, required_scope: str) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer key")

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer key")

    now = datetime.now(timezone.utc)
    with db_conn() as conn:
        row = conn.execute(
            """
            SELECT id, name, scopes, expires_at, revoked_at
            FROM api_keys
            WHERE key_hash = ?
            """,
            (hash_key(token),),
        ).fetchone()

        if row is None:
            raise HTTPException(status_code=401, detail="Invalid key")
        if row["revoked_at"] is not None:
            raise HTTPException(status_code=401, detail="Key revoked")
        if row["expires_at"] is not None:
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at <= now:
                raise HTTPException(status_code=401, detail="Key expired")
        scopes = {scope.strip() for scope in (row["scopes"] or "").split(",") if scope.strip()}
        if required_scope not in scopes:
            raise HTTPException(status_code=403, detail=f"Key lacks scope: {required_scope}")

        conn.execute(
            "UPDATE api_keys SET last_used_at = ? WHERE id = ?",
            (now.isoformat(), row["id"]),
        )
        conn.commit()
        return dict(row)


async def check_rate(key_id: str) -> None:
    async with _usage_lock:
        now = time.monotonic()
        window = _usage[key_id]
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


class Message(BaseModel):
    role: str
    content: str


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


@asynccontextmanager
async def lifespan(_: FastAPI):
    await run_in_threadpool(init_db)
    yield


app = FastAPI(
    title="MyLLM",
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


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    if request.url.path.startswith("/v1/"):
        message = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": message or "Invalid request",
                    "type": "invalid_request_error",
                    "code": None,
                }
            },
        )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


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
                "owned_by": "myllm",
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
