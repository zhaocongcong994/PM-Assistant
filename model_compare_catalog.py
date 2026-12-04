"""Three-tier model catalog service ported from ModelCompare's catalog.js."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OPENROUTER_MODELS_URL = os.getenv("MODEL_CATALOG_URL", "https://openrouter.ai/api/v1/models")
CATALOG_TTL_SECONDS = int(os.getenv("CATALOG_TTL_SECONDS", str(6 * 60 * 60)))
MAX_MODELS_PER_VENDOR = int(os.getenv("MAX_MODELS_PER_VENDOR", "8"))

DEFAULT_VENDORS = [
    "openai", "anthropic", "google", "deepseek", "moonshotai", "qwen", "meta-llama", "x-ai",
    "bytedance", "tencent", "minimax", "xiaomi", "z-ai", "perplexity", "nvidia", "typesafe",
]

VENDOR_NAMES = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google",
    "deepseek": "DeepSeek",
    "moonshotai": "Moonshot AI",
    "qwen": "Qwen",
    "mistralai": "Mistral AI",
    "meta-llama": "Meta Llama",
    "x-ai": "xAI",
    "baidu": "百度千帆 / 文心",
    "bytedance": "火山方舟 / 豆包",
    "tencent": "腾讯混元",
    "minimax": "MiniMax",
    "stepfun": "阶跃星辰",
    "xiaomi": "小米 MiMo",
    "z-ai": "智谱 AI",
    "meituan": "美团 LongCat",
    "perplexity": "Perplexity",
    "nvidia": "NVIDIA",
    "iflytek": "讯飞星火",
    "typesafe": "TypeSafe AI",
}

OPEN_WEIGHT_VENDORS = {"deepseek", "qwen", "meta-llama"}
CLOSED_VENDORS = {
    "openai", "anthropic", "google", "x-ai", "moonshotai", "baidu", "bytedance",
    "bytedance-seed", "tencent", "minimax", "stepfun", "xiaomi", "meituan",
    "perplexity", "nvidia", "typesafe",
}

MODE_LABELS = {
    "text": "文本",
    "image": "图像",
    "audio": "音频",
    "video": "视频",
    "file": "文件",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso_timestamp(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return None


def non_negative(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed == float("inf") or parsed == float("-inf") or parsed < 0:
        return None
    return parsed


def rates_for(model: dict[str, Any]) -> list[dict[str, Any]]:
    facts = model.get("recommendation") or {}
    pricing = model.get("pricing") or {}
    currency = pricing.get("currency") or facts.get("imagePriceCurrency") or "USD"
    source_url = model.get("sourceUrl") or ""
    channel = pricing.get("channel") or ("aggregator" if "openrouter.ai" in source_url else "direct")
    verified_at = pricing.get("verifiedAt") or model.get("sourceUpdatedAt")
    if isinstance(pricing.get("rates"), list):
        return [
            {
                "currency": currency,
                "channel": channel,
                "verifiedAt": verified_at,
                **rate,
                "amount": non_negative(rate.get("amount")),
            }
            for rate in pricing["rates"]
            if isinstance(rate, dict)
        ]
    rows = [
        ("input_tokens", "per_million_tokens", facts.get("inputPricePerMillionUsd")),
        ("output_tokens", "per_million_tokens", facts.get("outputPricePerMillionUsd")),
        ("cache_read_tokens", "per_million_tokens", facts.get("cacheReadPricePerMillionUsd")),
        ("image", "per_image", facts.get("imagePricePerImage")),
    ]
    return [
        {
            "metric": metric,
            "unit": unit,
            "amount": non_negative(amount),
            "currency": (facts.get("imagePriceCurrency") or currency) if metric == "image" else currency,
            "channel": channel,
            "verifiedAt": verified_at,
        }
        for metric, unit, amount in rows
    ]


def canonical_vendor_id(vendor_id: str) -> str:
    return "bytedance" if vendor_id in {"bytedance-seed", "volcengine"} else vendor_id


def clean_display_name(value: str) -> str:
    cleaned = re.sub(r"^[^:]+:\s*", "", str(value or ""))
    cleaned = re.sub(r"(?:\s|[-_])(20\d{6}|\d{4})$", "", cleaned)
    return cleaned.strip()


def open_source_for(vendor_id: str) -> str:
    if vendor_id in OPEN_WEIGHT_VENDORS:
        return "开源"
    if vendor_id in CLOSED_VENDORS:
        return "闭源"
    return "未披露"


def _format_usd(value: float | None) -> str:
    if value is None:
        return "—"
    if value == 0:
        return "$0"
    if value < 0.01:
        return f"${value:.4f}"
    if value < 1:
        return f"${value:.3f}"
    return f"${value:.2f}"


def _price_per_million(value: Any) -> float | None:
    parsed = non_negative(value)
    return None if parsed is None else parsed * 1_000_000


def _category_for(raw: dict[str, Any]) -> str:
    arch = raw.get("architecture") or {}
    modalities = set(arch.get("input_modalities") or []) | set(arch.get("output_modalities") or [])
    return "多模态" if any(m in modalities for m in ("image", "audio", "video", "file")) else "单模态"


def _display_modes(modes: list[str] | None) -> list[str]:
    seen: list[str] = []
    for mode in modes or []:
        label = MODE_LABELS.get(mode, mode)
        if label not in seen:
            seen.append(label)
    return seen


def _capabilities_for(raw: dict[str, Any]) -> dict[str, Any]:
    source_text = f"{raw.get('name') or ''} {raw.get('description') or ''}".lower()
    arch = raw.get("architecture") or {}
    inputs = set(arch.get("input_modalities") or [])
    outputs = set(arch.get("output_modalities") or [])
    params = set(raw.get("supported_parameters") or [])
    pricing = raw.get("pricing") or {}

    task_types: list[str] = []
    if "text" in inputs and "text" in outputs:
        task_types.append("chat")
    if inputs & {"image", "video", "file"}:
        task_types.append("vision")
    if "audio" in inputs or "audio" in outputs:
        task_types.append("voice")
    if "tools" in params or "web_search_options" in params:
        task_types.append("retrieval")
    if "reasoning" in params or re.search(r"\breasoning\b|推理", source_text):
        task_types.append("reasoning")
    if re.search(r"\bcod(?:e|ing)\b|software engineering|programming", source_text):
        task_types.append("code")

    return {
        "taskTypes": task_types,
        "languages": [],
        "deployments": ["api"],
        "quality": None,
        "inputPricePerMillionUsd": _price_per_million(pricing.get("prompt")),
        "outputPricePerMillionUsd": _price_per_million(pricing.get("completion")),
        "cacheReadPricePerMillionUsd": _price_per_million(pricing.get("input_cache_read")),
    }


def _official_only_models(timestamp: str) -> list[dict[str, Any]]:
    spark_specs = [
        ("iflytek/spark-x1", "讯飞星火 X1", "单模态", 128000, True),
        ("iflytek/spark-x1-turbo", "讯飞星火 X1 Turbo", "单模态", 128000, True),
        ("iflytek/spark-4-ultra", "讯飞星火 4.0 Ultra", "多模态", 128000, False),
        ("iflytek/spark-4-pro", "讯飞星火 4.0 Pro", "多模态", 128000, False),
        ("iflytek/spark-max", "讯飞星火 Max", "单模态", 128000, False),
        ("iflytek/spark-lite", "讯飞星火 Lite", "单模态", 128000, False),
    ]
    models: list[dict[str, Any]] = []
    for model_id, display_name, category, context_size, reasoning in spark_specs:
        models.append({
            "id": model_id,
            "vendorId": "iflytek",
            "displayName": display_name,
            "category": category,
            "inputModes": ["文本"],
            "outputModes": ["文本"],
            "supportsReasoning": reasoning,
            "primaryFeatures": "通过讯飞开放平台 API 提供服务。",
            "contextSize": context_size,
            "openSource": "闭源",
            "releaseDate": None,
            "pricing": {
                "summary": "定价未提供",
                "currency": "CNY",
                "items": [],
                "notes": ["型号来自讯飞星火官方文档；实际计费请以控制台为准。"],
            },
            "sourceUrl": "https://www.xfyun.cn/doc/spark/BillingDescription.html",
            "recommendation": {"taskTypes": ["chat"], "languages": [], "deployments": ["api"]},
            "sourceUpdatedAt": timestamp,
        })
    return models


def _to_catalog_model(raw: dict[str, Any], timestamp: str) -> dict[str, Any]:
    raw_id = str(raw["id"])
    raw_vendor = raw_id.split("/", 1)[0]
    vendor_id = canonical_vendor_id(raw_vendor)
    pricing = raw.get("pricing") or {}
    input_price = _price_per_million(pricing.get("prompt"))
    output_price = _price_per_million(pricing.get("completion"))
    cache_price = _price_per_million(pricing.get("input_cache_read"))

    release_date = None
    created = raw.get("created")
    if isinstance(created, (int, float)) and created > 0:
        release_date = datetime.fromtimestamp(created, tz=timezone.utc).strftime("%Y-%m-%d")

    display_name = clean_display_name(raw.get("name") or raw_id)
    desc = str(raw.get("description") or "")
    desc = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", desc)
    desc = re.sub(r"[*_`]", "", desc)
    desc = re.sub(r"\s+", " ", desc).strip()

    pricing_items = []
    if input_price is not None:
        pricing_items.append({"label": "输入", "value": f"{_format_usd(input_price)} / 1M tokens"})
    if output_price is not None:
        pricing_items.append({"label": "输出", "value": f"{_format_usd(output_price)} / 1M tokens"})
    if cache_price is not None:
        pricing_items.append({"label": "缓存读取", "value": f"{_format_usd(cache_price)} / 1M tokens"})

    arch = raw.get("architecture") or {}
    params = raw.get("supported_parameters") or []
    supports_reasoning = (
        "reasoning" in params
        or bool(re.search(r"\breasoning\b|推理", f"{raw.get('name') or ''} {raw.get('description') or ''}", re.I))
    )

    model = {
        "id": raw_id,
        "vendorId": vendor_id,
        "displayName": display_name,
        "category": _category_for(raw),
        "inputModes": _display_modes(arch.get("input_modalities")),
        "outputModes": _display_modes(arch.get("output_modalities")),
        "supportsReasoning": supports_reasoning,
        "primaryFeatures": desc or "来源未提供模型摘要。",
        "contextSize": int(raw.get("context_length") or 0),
        "openSource": open_source_for(vendor_id),
        "releaseDate": release_date,
        "pricing": {
            "summary": f"输入 {_format_usd(input_price)} / 1M tokens" if input_price is not None else "定价未提供",
            "currency": "USD",
            "items": pricing_items,
            "notes": ["价格与可用性由 OpenRouter 公开模型目录同步；实际计费以所选路由与厂商账单为准。"],
        },
        "sourceUrl": f"https://openrouter.ai/models/{raw_id}",
        "recommendation": {**_capabilities_for(raw), "deployments": ["api"]},
        "sourceUpdatedAt": timestamp,
    }
    model["pricing"]["rates"] = rates_for(model)
    return model


def build_catalog(raw_models: list[dict[str, Any]], source: str = OPENROUTER_MODELS_URL) -> dict[str, Any]:
    timestamp = now_iso()
    permitted = set(
        v.strip()
        for v in os.getenv("CATALOG_VENDORS", ",".join(DEFAULT_VENDORS)).split(",")
        if v.strip()
    )
    per_vendor: dict[str, list[dict[str, Any]]] = {}
    for raw in raw_models:
        raw_id = raw.get("id") if isinstance(raw, dict) else None
        if not raw_id or ":" in raw_id or raw.get("expiration_date"):
            continue
        vendor_id = canonical_vendor_id(raw_id.split("/", 1)[0])
        if vendor_id not in permitted:
            continue
        per_vendor.setdefault(vendor_id, []).append(raw)

    models: list[dict[str, Any]] = []
    for entries in per_vendor.values():
        seen: set[str] = set()
        entries_sorted = sorted(entries, key=lambda item: float(item.get("created") or 0), reverse=True)
        kept = 0
        for raw in entries_sorted:
            model = _to_catalog_model(raw, timestamp)
            identity = f"{model['vendorId']}:{model['displayName'].strip().lower()}"
            if identity in seen:
                continue
            seen.add(identity)
            models.append(model)
            kept += 1
            if kept >= MAX_MODELS_PER_VENDOR:
                break

    for official in _official_only_models(timestamp):
        official["pricing"]["rates"] = rates_for(official)
        models.append(official)

    models.sort(
        key=lambda m: (
            -(parse_iso_timestamp(m.get("releaseDate")) or 0),
            m.get("displayName", ""),
        )
    )
    vendor_ids = list(dict.fromkeys(m["vendorId"] for m in models))
    vendors = [{"id": vid, "name": VENDOR_NAMES.get(vid, vid)} for vid in vendor_ids]
    return {
        "source": source,
        "fetchedAt": timestamp,
        "vendors": vendors,
        "models": models,
    }


def write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _fetch_openrouter(url: str = OPENROUTER_MODELS_URL, timeout: float = 15.0) -> list[dict[str, Any]]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Nexus-ModelCompare/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"模型目录源返回 HTTP {resp.status}")
        payload = json.loads(resp.read().decode("utf-8"))
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise RuntimeError("模型目录源返回格式无效")
    return data


class ModelCatalogService:
    """Manages three-tier local catalog caching: memory -> .webapp cache -> bundled snapshot."""

    def __init__(
        self,
        state_dir: Path,
        snapshot_path: Path,
        *,
        ttl_seconds: int = CATALOG_TTL_SECONDS,
        fetcher=_fetch_openrouter,
    ) -> None:
        self.state_dir = state_dir
        self.cache_path = state_dir / "catalog_cache.json"
        self.snapshot_path = snapshot_path
        self.ttl_seconds = ttl_seconds
        self._fetcher = fetcher
        self._lock = threading.RLock()
        self._memory: dict[str, Any] | None = None

    def _is_fresh(self, catalog: dict[str, Any] | None) -> bool:
        if not catalog:
            return False
        fetched_ts = parse_iso_timestamp(catalog.get("fetchedAt"))
        if fetched_ts is None:
            return False
        return (time.time() - fetched_ts) < self.ttl_seconds

    def _read_json_catalog(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            return None
        for model in data["models"]:
            if isinstance(model, dict):
                pricing = model.setdefault("pricing", {})
                if "rates" not in pricing:
                    pricing["rates"] = rates_for(model)
        return data

    def get_catalog(self, *, force_refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            if not force_refresh and self._is_fresh(self._memory):
                return self._memory  # type: ignore[return-value]

            cached = self._read_json_catalog(self.cache_path)
            if not force_refresh and self._is_fresh(cached):
                cached["cacheOrigin"] = "local_cache"
                self._memory = cached
                return cached

            try:
                raw_models = self._fetcher()
                fresh = build_catalog(raw_models, source=OPENROUTER_MODELS_URL)
                fresh["cacheOrigin"] = "live_refresh"
                write_json_atomic(self.cache_path, fresh)
                self._memory = fresh
                return fresh
            except Exception as exc:
                fallback = cached or self._read_json_catalog(self.snapshot_path)
                if fallback is not None:
                    result = {
                        **fallback,
                        "cacheOrigin": "stale_cache" if cached else "bundled_snapshot",
                        "refreshError": str(exc),
                    }
                    self._memory = result
                    return result
                raise RuntimeError(f"模型目录暂时不可用：{exc}") from exc

    def status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        catalog = self.get_catalog(force_refresh=force_refresh)
        return {
            "source": catalog.get("source"),
            "fetchedAt": catalog.get("fetchedAt"),
            "cacheOrigin": catalog.get("cacheOrigin", "bundled_snapshot"),
            "refreshError": catalog.get("refreshError"),
            "modelCount": len(catalog.get("models") or []),
            "vendorCount": len(catalog.get("vendors") or []),
            "cacheTtlSeconds": self.ttl_seconds,
        }
