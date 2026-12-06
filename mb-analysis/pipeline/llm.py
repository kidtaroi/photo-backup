"""NVIDIA NIM client (free tier), the same model Hermes uses.

Fails fast: on GitHub Actions a long retry burns minutes, so a failed call returns None and
the item stays queued for the next scheduled run.
"""
import json
import os
import re
import time
from pathlib import Path

import requests

MODEL = os.environ.get("NIM_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
URL = "https://integrate.api.nvidia.com/v1/chat/completions"


def api_key() -> str | None:
    key = os.environ.get("NVIDIA_API_KEY")
    if not key:
        env = Path.home() / ".hermes" / ".env"
        if env.exists():
            for line in env.read_text().splitlines():
                if line.startswith("NVIDIA_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
    return key or None


def chat(system: str, user: str, max_tokens: int = 3000, attempts: int = 2,
         timeout: int = 240, think: bool = False) -> str | None:
    """Reasoning is off by default: extraction needs JSON, and thinking costs 30-90 s per call."""
    key = api_key()
    if not key:
        return None
    body = {"model": MODEL, "max_tokens": max_tokens, "temperature": 0.2,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "chat_template_kwargs": {"enable_thinking": think}}
    for attempt in range(attempts):
        try:
            r = requests.post(URL, json=body, headers={"Authorization": f"Bearer {key}"},
                              timeout=timeout)
            if r.status_code == 200:
                text = r.json()["choices"][0]["message"].get("content") or ""
                return re.sub(r"<think>.*?</think>", "", text, flags=re.S)
        except requests.RequestException:
            pass
        if attempt + 1 < attempts:
            time.sleep(10)
    return None


def first_json(text: str | None):
    """The last JSON object in a reply. Objects only: prose like "[0] Reuters" must never be
    mistaken for an answer, and when a model reasons first, its final answer comes last."""
    if not text:
        return None
    text = re.sub(r"```(?:json)?", "", text)
    dec, found, i = json.JSONDecoder(), None, 0
    while i < len(text):
        if text[i] == "{":
            try:
                obj, end = dec.raw_decode(text[i:])
                if isinstance(obj, dict):
                    found = obj
                i += end
                continue
            except json.JSONDecodeError:
                pass
        i += 1
    return found
