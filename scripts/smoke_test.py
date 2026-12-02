import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("RAG_URL", "http://127.0.0.1:8080").rstrip("/")
KEY = os.environ["KEY"]


def call(path, payload=None, key=KEY):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(
        BASE + path,
        data=data,
        method="POST" if data is not None else "GET",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=240) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


print("health:", call("/health", key=""))
print("models:", call("/v1/models"))
print("invalid key:", call("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}, key="bad"))
print(
    "ingest:",
    call(
        "/v1/ingest",
        {
            "documents": [
                {
                    "source": "ebee-intro",
                    "text": (
                        "Ebee is a Sri Lankan point-of-sale, commission, inventory and "
                        "order-management system built with Spring Boot and PostgreSQL. "
                        "The admin application is served at https://ebee.lk. "
                        "Driver location updates use WebSocket and Redis. "
                        "Product stock is tracked per location using FIFO cost layers."
                    ),
                    "metadata": {"type": "test"},
                }
            ]
        },
    ),
)
print("stats:", call("/v1/stats"))
print(
    "rag:",
    call(
        "/v1/rag",
        {
            "question": "What is Ebee and what database does it use?",
            "top_k": 3,
            "max_tokens": 160,
        },
    ),
)
print(
    "openai chat:",
    call(
        "/v1/chat/completions",
        {
            "model": "qwen3-0.6b",
            "messages": [{"role": "user", "content": "Reply with exactly: OPENAI-OK"}],
            "max_tokens": 16,
        },
    ),
)
print(
    "custom chat:",
    call(
        "/v1/chat",
        {
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "max_tokens": 16,
        },
    ),
)
