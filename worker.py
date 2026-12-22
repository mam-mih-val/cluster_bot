"""Laptop worker. Python 3.12 standard library only."""
import json
import os
import threading
import time
import urllib.request

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(url, data, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, json.dumps(data).encode(), headers)
    with opener.open(req, timeout=15 if token else 360) as response:
        return json.load(response)


def relay(path, data):
    return post(os.environ["RELAY_URL"].rstrip("/") + path, data, os.environ["WORKER_TOKEN"])


def answer(prompt):
    url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
    data = post(url.rstrip("/") + "/api/chat", {
        "model": os.getenv("MODEL", "ornith:9b"), "stream": False,
        "messages": [
            {"role": "system", "content": "You are a chat-only assistant. You cannot access files, submit jobs or perform actions. Keep answers under 3500 characters."},
            {"role": "user", "content": prompt}],
        "options": {"num_ctx": 8192, "num_predict": 768, "temperature": 0.1}})
    text = data["message"]["content"].strip() or "Model returned no text."
    return text if len(text) <= 3900 else text[:3880] + "\n[truncated]"


def process(job):
    try:
        reply = answer(job["prompt"])
    except Exception as exc:
        print("Inference error", type(exc).__name__, flush=True)
        reply = "Ollama failed. Check the laptop container, model and port, then resend."
    for _ in range(10):
        try:
            relay("/result", {"id": job["id"], "lease": job["lease"], "reply": reply})
            return
        except Exception:
            time.sleep(5)


def main():
    active = None
    while True:
        try:
            if active is None or not active.is_alive():
                job = relay("/poll", {})
                if job:
                    active = threading.Thread(target=process, args=(job,))
                    active.start()
            else:
                relay("/heartbeat", {})
        except Exception as exc:
            print("Relay retry", type(exc).__name__, flush=True)
        time.sleep(5)


if __name__ == "__main__":
    main()
