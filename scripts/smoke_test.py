import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("MYLLM_URL", "http://127.0.0.1:8080").rstrip("/")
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


def stream_chat():
    payload = {
        "model": "qwen3-0.6b",
        "messages": [{"role": "user", "content": "Reply with exactly: STREAM-OK"}],
        "max_tokens": 16,
        "stream": True,
    }
    request = urllib.request.Request(
        BASE + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {KEY}",
        },
    )
    lines = []
    with urllib.request.urlopen(request, timeout=240) as response:
        for line in response:
            line = line.decode().strip()
            if line:
                lines.append(line)
    return response.status, lines


print("health:", call("/health", key=""))
print("models:", call("/v1/models"))
print("invalid key:", call("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}, key="bad"))
print(
    "chat:",
    call(
        "/v1/chat/completions",
        {
            "model": "qwen3-0.6b",
            "messages": [{"role": "user", "content": "Reply with exactly: OPENAI-OK"}],
            "max_tokens": 16,
        },
    ),
)
status, lines = stream_chat()
print("stream:", status, "events:", len(lines), "last:", lines[-1] if lines else "")
