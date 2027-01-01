"""Image-model backends for paper artwork (hardware and scene pictures only).

Every backend takes the server-built prompt and returns the raw image bytes the
service sent (PNG, JPEG or WebP).  Cutout, grey copy, storage and placement are
the same for all of them (``artwork_polish``), so changing the image model never
changes how a picture enters a drawing.

Which backend runs is chosen by the person running the program, never by the
calling model: ``CIRCUIT_DRAWER_IMAGE_PROVIDER`` (``gemini`` or ``openai``),
``CIRCUIT_DRAWER_IMAGE_MODEL``, ``CIRCUIT_DRAWER_IMAGE_BASE_URL`` and
``CIRCUIT_DRAWER_IMAGE_API_KEY`` (else ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` or
``OPENAI_API_KEY``).  The key always travels in a request header, the configured
origin is never left (redirects are refused) and replies are size-capped.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
import re
from typing import Protocol
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from .figure_images import MAX_BYTES

PROVIDERS = ("gemini", "openai")
# Nano Banana 3 is the newest Gemini image model listed by the API on 2026-12-12
# (models/gemini-nano-banana-3); gemini-2.5-flash-image and gemini-3.1-flash-image also work.
DEFAULT_MODELS = {"gemini": "gemini-nano-banana-3", "openai": "gpt-image-1"}
DEFAULT_BASE_URLS = {"gemini": "https://generativelanguage.googleapis.com/v1beta",
                     "openai": "https://api.openai.com/v1"}
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
# Base64 of the 16 MiB image limit plus room for the JSON wrapper.
MAX_REPLY_BYTES = 4 * ((MAX_BYTES + 2) // 3) + 256 * 1024
TIMEOUT_S = 180.0
IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))


class ImageBackendError(ValueError):
    """The image service refused the request or returned no usable picture."""


class ImageBackend(Protocol):
    """One image model.  ``generate`` returns raw image bytes for the prompt."""

    name: str
    model: str

    def generate(self, prompt: str, *, reference: bytes | None = None) -> bytes: ...


def image_mime(data: bytes) -> str | None:
    """MIME type of a PNG/JPEG/WebP byte string, else None."""
    for magic, mime in IMAGE_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def check_model_name(model: str) -> str:
    if not isinstance(model, str) or not MODEL_NAME.fullmatch(model.strip()):
        raise ImageBackendError("图像模型名只能含字母、数字、点、下划线和短横，最长 80 字")
    return model.strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_json(url: str, payload: dict, headers: dict, timeout: float, secret: str, service: str) -> dict:
    request = urllib.request.Request(url, json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json", **headers}, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)

    def scrub(text: str) -> str:
        return text.replace(secret, "***") if secret else text

    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_REPLY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        detail = scrub(exc.read(2000).decode("utf-8", errors="replace"))
        raise ImageBackendError(f"{service} 图像接口返回 HTTP {exc.code}：{detail[:500]}") from None
    except urllib.error.URLError as exc:
        raise ImageBackendError(f"无法连接 {service} 图像接口：{scrub(str(exc.reason))}") from None
    if len(raw) > MAX_REPLY_BYTES:
        raise ImageBackendError(f"{service} 图像接口返回的数据超过大小限制")
    try:
        return json.loads(raw)
    except ValueError:
        raise ImageBackendError(f"{service} 图像接口返回的不是 JSON") from None


def _decoded_image(encoded: str, service: str) -> bytes:
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise ImageBackendError(f"{service} 图像接口返回的图片编码无效") from None
    if len(data) > MAX_BYTES or image_mime(data) is None:
        raise ImageBackendError(f"{service} 图像接口未返回 PNG/JPEG/WebP 图片或图片超过 16 MiB")
    return data


@dataclass
class GeminiImageBackend:
    """Gemini ``generateContent`` with image output (Nano Banana models)."""

    api_key: str
    model: str = DEFAULT_MODELS["gemini"]
    base_url: str = DEFAULT_BASE_URLS["gemini"]
    timeout_s: float = TIMEOUT_S
    name: str = "gemini"

    def generate(self, prompt: str, *, reference: bytes | None = None) -> bytes:
        model = check_model_name(self.model)
        parts: list[dict] = [{"text": prompt}]
        if reference is not None:
            parts.append({"inlineData": {"mimeType": image_mime(reference),
                                         "data": base64.b64encode(reference).decode("ascii")}})
        body = _post_json(f"{self.base_url.rstrip('/')}/models/{model}:generateContent",
                          {"contents": [{"parts": parts}], "generationConfig": {"responseModalities": ["IMAGE"]}},
                          {"x-goog-api-key": self.api_key}, self.timeout_s, self.api_key, "Gemini")
        texts = []
        for cand in body.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict) and inline.get("data"):
                    return _decoded_image(inline["data"], "Gemini")
                if isinstance(part.get("text"), str):
                    texts.append(part["text"])
        reason = (body.get("promptFeedback") or {}).get("blockReason") or " ".join(texts)[:300]
        raise ImageBackendError(f"Gemini 未返回图片（{reason or '无说明'}），请换个描述或确认 {model} 支持图像输出")


@dataclass
class OpenAIImageBackend:
    """OpenAI-compatible ``/images/generations`` (or ``/images/edits`` with a reference)."""

    api_key: str
    model: str = DEFAULT_MODELS["openai"]
    base_url: str = DEFAULT_BASE_URLS["openai"]
    timeout_s: float = TIMEOUT_S
    name: str = "openai"

    def generate(self, prompt: str, *, reference: bytes | None = None) -> bytes:
        payload = {"model": check_model_name(self.model), "prompt": prompt, "size": "1024x1024", "n": 1}
        route = "/images/generations"
        if reference is not None:
            route = "/images/edits"
            encoded = base64.b64encode(reference).decode("ascii")
            payload["images"] = [{"image_url": f"data:{image_mime(reference)};base64,{encoded}"}]
        body = _post_json(self.base_url.rstrip("/") + route, payload,
                          {"Authorization": "Bearer " + self.api_key}, self.timeout_s, self.api_key, "OpenAI 兼容")
        try:
            encoded = body["data"][0]["b64_json"]
        except (KeyError, IndexError, TypeError):
            raise ImageBackendError("OpenAI 兼容图像接口未返回 b64_json 图片") from None
        return _decoded_image(encoded, "OpenAI 兼容")


def backend_from_env(model: str | None = None, env: dict | None = None) -> ImageBackend:
    """The backend the person configured; ``model`` may override the model name only."""
    env = os.environ if env is None else env
    provider = (env.get("CIRCUIT_DRAWER_IMAGE_PROVIDER") or "gemini").strip().lower()
    if provider not in PROVIDERS:
        raise ImageBackendError(f"CIRCUIT_DRAWER_IMAGE_PROVIDER 只能是 {' 或 '.join(PROVIDERS)}，收到 {provider!r}")
    name = check_model_name(model or env.get("CIRCUIT_DRAWER_IMAGE_MODEL") or DEFAULT_MODELS[provider])
    base_url = (env.get("CIRCUIT_DRAWER_IMAGE_BASE_URL") or DEFAULT_BASE_URLS[provider]).strip()
    try:
        url = urlsplit(base_url)
        local = url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}
        valid = (url.scheme == "https" or local) and url.hostname and url.username is None and (
            url.port is None or url.port > 0) and not (url.query or url.fragment or "\\" in base_url)
    except ValueError:
        valid = False
    if not valid:
        raise ImageBackendError("CIRCUIT_DRAWER_IMAGE_BASE_URL 需要 https 地址（本机测试可用 http://127.0.0.1）")
    fallbacks = ("GEMINI_API_KEY", "GOOGLE_API_KEY") if provider == "gemini" else ("OPENAI_API_KEY",)
    key = next((env.get(k, "").strip() for k in ("CIRCUIT_DRAWER_IMAGE_API_KEY", *fallbacks) if env.get(k, "").strip()), "")
    if not key:
        raise ImageBackendError(
            f"没有找到 {provider} 图像接口的密钥（CIRCUIT_DRAWER_IMAGE_API_KEY 或 {' / '.join(fallbacks)}）；"
            "也可以用 source_image_path 导入已经生成好的图片")
    cls = GeminiImageBackend if provider == "gemini" else OpenAIImageBackend
    return cls(api_key=key, model=name, base_url=base_url)
