# -*- coding: utf-8 -*-
"""LLM 封装（DeepSeek，OpenAI 兼容 chat/completions）。

环境变量：DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL / DEEPSEEK_MODEL
未配置 key 时 available()=False，调用方降级（不编造结果）。
"""
import json, os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    """极简 .env 加载（KEY=VALUE），已存在的环境变量不覆盖。"""
    p = ROOT / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


load_env()


class LLMNotConfigured(RuntimeError):
    pass


def available():
    return bool((os.environ.get("DEEPSEEK_API_KEY") or "").strip())


def chat(messages, tools=None, temperature=0.2, model=None, timeout=90):
    if not available():
        raise LLMNotConfigured("未配置 DEEPSEEK_API_KEY（在 .env 中填写后重启服务）")
    import httpx
    base = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
    payload = {
        "model": model or (os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat"),
        "messages": messages,
        "temperature": temperature,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    r = httpx.post(base + "/chat/completions", json=payload, timeout=timeout,
                   headers={"Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"]})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]


def chat_json(system, user, timeout=90):
    """要求模型只输出 JSON 的便捷封装。"""
    msg = chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
               temperature=0.1, timeout=timeout)
    text = msg.get("content") or ""
    return parse_json(text)


def parse_json(text):
    """从模型输出中抠出 JSON（容忍 ```json 包裹）。"""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
        t = t.strip()
    i, j = t.find("{"), t.rfind("}")
    if i == -1 or j == -1:
        raise ValueError("模型未返回 JSON：%s" % text[:160])
    return json.loads(t[i:j + 1])
