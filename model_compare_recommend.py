"""Rule-based model recommendation & cost estimation ported from ModelCompare."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from model_compare_catalog import (
    ModelCatalogService,
    non_negative,
    now_iso,
    parse_iso_timestamp,
    rates_for,
    write_json_atomic,
)

CRITERIA_VERSION = "rules-2026-10-08.1"
DEFAULT_PREFERENCES = {"cost": 0.5, "context": 0.25, "quality": 0.25}
SUPPORTED_TASK_TYPES = {"chat", "vision", "voice", "retrieval", "reasoning", "code"}
SUPPORTED_LANGUAGES = {"zh", "en", "ja", "ko", "multilingual"}
MAX_RECOMMENDATION_HISTORY = 50


def _normalize(value: float, low: float, high: float, *, inverse: bool = False) -> float:
    if low == high:
        return 1.0
    ratio = (value - low) / (high - low)
    return 1.0 - ratio if inverse else ratio


def convert_money(amount: float | None, from_currency: str, to_currency: str, fx: dict[str, Any] | None) -> float | None:
    if amount is None:
        return None
    if from_currency == to_currency:
        return amount
    if not isinstance(fx, dict):
        return None
    source_url = str(fx.get("sourceUrl") or "")
    rate = non_negative(fx.get("rate"))
    if not source_url.startswith("https://") or parse_iso_timestamp(fx.get("verifiedAt")) is None or not rate or rate <= 0:
        return None
    if fx.get("from") == from_currency and fx.get("to") == to_currency:
        return amount * rate
    if fx.get("to") == from_currency and fx.get("from") == to_currency:
        return amount / rate
    return None


def estimate_cost(
    model: dict[str, Any],
    workload: dict[str, Any],
    target_currency: str = "USD",
    fx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rates = rates_for(model)
    output_modes = model.get("outputModes") or []
    image_model = ("图像" in output_modes) or any(r.get("metric") == "image" and r.get("amount") is not None for r in rates)
    billing = "per_image" if image_model else "per_token"

    def find_metric(name: str, unit: str) -> dict[str, Any] | None:
        return next((r for r in rates if r.get("metric") == name and r.get("unit") == unit), None)

    inp = find_metric("input_tokens", "per_million_tokens")
    out = find_metric("output_tokens", "per_million_tokens")
    img = find_metric("image", "per_image")
    cache = find_metric("cache_read_tokens", "per_million_tokens")

    currency = (
        (img.get("currency") if image_model and img else (inp.get("currency") if inp else None))
        or (model.get("pricing") or {}).get("currency")
        or "USD"
    )

    per_request: float | None = None
    cache_assumption: str | None = None
    if image_model and img and img.get("amount") is not None:
        per_request = float(img["amount"])
    elif (
        not image_model
        and inp is not None
        and inp.get("amount") is not None
        and out is not None
        and out.get("amount") is not None
        and out.get("currency") == currency
    ):
        input_amount = float(inp["amount"])
        output_amount = float(out["amount"])
        cache_amount = (
            float(cache["amount"])
            if cache is not None and cache.get("amount") is not None and cache.get("currency") == currency
            else input_amount
        )
        cache_ratio = float(workload.get("cacheRatio", 0))
        if cache_ratio > 0 and cache_amount == input_amount:
            cache_assumption = "未核验缓存折扣，缓存输入按标准输入价估算"
        per_request = (
            float(workload["inputTokens"]) * (input_amount * (1.0 - cache_ratio / 100.0) + cache_amount * (cache_ratio / 100.0))
            + float(workload["outputTokens"]) * output_amount
        ) / 1_000_000.0

    monthly = (
        None
        if per_request is None
        else per_request * float(workload["dailyRequests"]) * float(workload["daysPerMonth"])
    )
    comparable_monthly = convert_money(monthly, currency, target_currency, fx)
    status = (
        "unknown_price"
        if monthly is None
        else ("unverified_currency" if comparable_monthly is None else "verified")
    )
    return {
        "billing": billing,
        "currency": currency,
        "perRequest": per_request,
        "monthly": monthly,
        "comparableMonthly": comparable_monthly,
        "comparisonCurrency": target_currency,
        "rates": rates,
        "workload": workload,
        "cacheAssumption": cache_assumption,
        "status": status,
        "fxSnapshot": None if (currency == target_currency or comparable_monthly is None) else fx,
    }


def constraint_failures(model: dict[str, Any], req_input: dict[str, Any], cost: dict[str, Any]) -> list[str]:
    r = req_input["requirements"]
    facts = model.get("recommendation") or {}
    failures: list[str] = []

    min_ctx = r.get("minContextSize")
    context_size = int(model.get("contextSize") or 0)
    if min_ctx and context_size < min_ctx:
        failures.append(f"上下文 {context_size} 低于 {min_ctx}")
    if r.get("modality") != "either" and model.get("category") != r.get("modality"):
        failures.append(f"不满足{r['modality']}偏好")
    if r.get("openSource") == "open" and model.get("openSource") != "开源":
        failures.append("不满足仅开源偏好")
    if r.get("openSource") == "closed" and model.get("openSource") != "闭源":
        failures.append("不满足仅闭源偏好")
    if r.get("requiresReasoning") and not model.get("supportsReasoning"):
        failures.append("不支持推理")
    if cost.get("billing") != r.get("billing"):
        failures.append("计费类型与任务不一致")

    deployments = facts.get("deployments") or []
    evidence = facts.get("deploymentEvidence") or {}
    if r.get("deployment") == "self_hosted":
        valid_self_hosted = (
            "self_hosted" in deployments
            and str(evidence.get("weightsUrl") or "").startswith("https://")
            and str(evidence.get("licenseUrl") or "").startswith("https://")
            and parse_iso_timestamp(evidence.get("verifiedAt")) is not None
        )
        if not valid_self_hosted:
            failures.append("私有部署权重或许可证据不足")
    if r.get("deployment") == "api" and "api" not in deployments:
        failures.append("没有 API 部署证据")

    for task in r.get("taskTypes") or []:
        if task not in (facts.get("taskTypes") or []):
            failures.append(f"缺少 {task} 任务能力证据")
    for lang in r.get("languages") or []:
        if lang not in (facts.get("languages") or []):
            failures.append(f"缺少 {lang} 语言能力证据")

    if "maxMonthlyBudget" in r and r["maxMonthlyBudget"] is not None:
        if cost["comparableMonthly"] is None:
            failures.append("预算不可核验：缺少价格或有来源的汇率")
        elif cost["comparableMonthly"] > r["maxMonthlyBudget"]:
            failures.append(f"月成本 {cost['comparableMonthly']:.2f} {r['budgetCurrency']} 超出预算")

    if req_input["preferences"].get("cost", 0) > 0 and cost["monthly"] is not None and cost["comparableMonthly"] is None:
        failures.append("币种不可换算，无法进入当前成本比较组")

    return failures


def _comparable_quality(candidates: list[dict[str, Any]], req_input: dict[str, Any]) -> list[float] | None:
    if not candidates:
        return None
    scene = req_input["requirements"].get("scene")
    values = [(c["model"].get("recommendation") or {}).get("qualityEvidence") for c in candidates]
    first = values[0]
    if not first or not scene or first.get("task") != scene or not first.get("scale") or not first.get("version"):
        return None
    for item in values:
        if (
            not isinstance(item, dict)
            or item.get("task") != first["task"]
            or item.get("scale") != first["scale"]
            or item.get("version") != first["version"]
            or not isinstance(item.get("value"), (int, float))
            or not math.isfinite(item["value"])
        ):
            return None
    return [float(item["value"]) for item in values]


def _normalize_model_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def match_local_model(catalog_model: dict[str, Any], providers: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Match a catalog model against locally configured providers in .webapp/models.json."""
    cat_id = str(catalog_model.get("id") or "")
    slug = cat_id.split("/", 1)[-1]
    stripped_slug = re.sub(r"-\d{4,8}$", "", slug)
    candidates = {
        _normalize_model_key(cat_id),
        _normalize_model_key(slug),
        _normalize_model_key(stripped_slug),
        _normalize_model_key(catalog_model.get("displayName") or ""),
    }
    candidates.discard("")

    for provider in providers:
        if not provider.get("api_key"):
            continue
        for model_name in provider.get("models") or []:
            norm = _normalize_model_key(model_name)
            if not norm:
                continue
            if norm in candidates or any(len(c) >= 6 and (c in norm or norm in c) for c in candidates):
                return {
                    "configured": True,
                    "provider_id": provider["id"],
                    "provider_name": provider.get("name") or provider["id"],
                    "model": model_name,
                }
    return None


def validate_recommendation_request(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象")

    requirements = body.get("requirements") if body.get("requirements") is not None else {}
    preferences = body.get("preferences") if body.get("preferences") is not None else {}
    if not isinstance(requirements, dict):
        raise ValueError("requirements 必须是对象")
    if not isinstance(preferences, dict):
        raise ValueError("preferences 必须是对象")

    query = body.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ValueError("任务说明为必填项，且不能超过 2000 字符")

    min_context = requirements.get("minContextSize")
    max_budget = requirements.get("maxMonthlyBudget")
    if max_budget is None:
        max_budget = requirements.get("maxMonthlyBudgetUsd")

    budget_currency = requirements.get("budgetCurrency") or "USD"
    billing = requirements.get("billing") or "per_token"
    if budget_currency not in {"USD", "CNY"} or billing not in {"per_token", "per_image"}:
        raise ValueError("币种或计费类型不合法")

    scene = requirements.get("scene")
    if scene is not None and scene not in {"product", "support", "marketing"}:
        raise ValueError("评分场景不合法")

    deployment = requirements.get("deployment") or "either"
    modality = requirements.get("modality") or "either"
    open_source = requirements.get("openSource") or "either"
    requires_reasoning = requirements.get("requiresReasoning", False)
    if not isinstance(requires_reasoning, bool):
        raise ValueError("requiresReasoning 必须为布尔值")

    if min_context is not None:
        if isinstance(min_context, bool) or not isinstance(min_context, int) or min_context < 1:
            raise ValueError("minContextSize 必须是正整数")

    if max_budget is not None:
        if isinstance(max_budget, bool) or not isinstance(max_budget, (int, float)) or not math.isfinite(max_budget) or max_budget < 0:
            raise ValueError("maxMonthlyBudget 必须是非负数字")

    if deployment not in {"api", "self_hosted", "either"}:
        raise ValueError("deployment 必须为 api、self_hosted 或 either")
    if modality not in {"either", "单模态", "多模态"} or open_source not in {"either", "open", "closed"}:
        raise ValueError("筛选偏好不合法")

    workload = requirements.get("workload")
    if not isinstance(workload, dict):
        workload = {"inputTokens": 1000, "outputTokens": 500, "cacheRatio": 0, "dailyRequests": 100, "daysPerMonth": 30}

    cleaned_workload: dict[str, Any] = {}
    for key in ("inputTokens", "outputTokens", "dailyRequests", "daysPerMonth"):
        val = workload.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"workload.{key} 必须为非负整数")
        cleaned_workload[key] = val
    cache_ratio = workload.get("cacheRatio", 0)
    if (
        cleaned_workload["daysPerMonth"] < 1
        or cleaned_workload["daysPerMonth"] > 31
        or isinstance(cache_ratio, bool)
        or not isinstance(cache_ratio, (int, float))
        or not math.isfinite(cache_ratio)
        or cache_ratio < 0
        or cache_ratio > 100
    ):
        raise ValueError("工作负载参数不合法")
    cleaned_workload["cacheRatio"] = float(cache_ratio)

    def _validate_list(val: Any, allowed: set[str], label: str) -> list[str]:
        if val is None:
            return []
        if not isinstance(val, list) or any(not isinstance(item, str) or item not in allowed for item in val):
            raise ValueError(f"{label} 包含不支持的值")
        return list(dict.fromkeys(val))

    norm_prefs: dict[str, float] = {}
    for key, val in preferences.items():
        if key not in {"cost", "context", "quality"} or isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0 or val > 1:
            raise ValueError("preferences 仅支持 0–1 之间的 cost、context、quality")
        norm_prefs[key] = float(val)
    resolved_prefs = norm_prefs if norm_prefs else dict(DEFAULT_PREFERENCES)
    if all(v == 0 for v in resolved_prefs.values()):
        raise ValueError("至少需要一项大于 0 的排序偏好")

    cleaned_req: dict[str, Any] = {
        "taskTypes": _validate_list(requirements.get("taskTypes"), SUPPORTED_TASK_TYPES, "taskTypes"),
        "languages": _validate_list(requirements.get("languages"), SUPPORTED_LANGUAGES, "languages"),
        "budgetCurrency": budget_currency,
        "billing": billing,
        "deployment": deployment,
        "modality": modality,
        "openSource": "open" if deployment == "self_hosted" else open_source,
        "requiresReasoning": requires_reasoning,
        "workload": cleaned_workload,
    }
    if min_context is not None:
        cleaned_req["minContextSize"] = min_context
    if max_budget is not None:
        cleaned_req["maxMonthlyBudget"] = float(max_budget)
    if scene is not None:
        cleaned_req["scene"] = scene

    return {
        "query": query.strip(),
        "requirements": cleaned_req,
        "preferences": resolved_prefs,
        "limit": 2,
    }


def build_rule_recommendation(
    req_input: dict[str, Any],
    catalog: dict[str, Any],
    *,
    local_providers: list[dict[str, Any]] | None = None,
    fx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    vendor_by_id = {v["id"]: v for v in (catalog.get("vendors") or [])}
    providers = local_providers or []

    excluded: list[dict[str, Any]] = []
    seen: set[str] = set()
    candidates: list[dict[str, Any]] = []

    for model in catalog.get("models") or []:
        cost = estimate_cost(model, req_input["requirements"]["workload"], req_input["requirements"]["budgetCurrency"], fx)
        failures = constraint_failures(model, req_input, cost)
        if failures:
            excluded.append({"modelId": model["id"], "reasons": failures, "reason": "；".join(failures)})
            continue
        identity = f"{model.get('vendorId')}:{str(model.get('displayName') or '').strip().lower()}"
        if identity in seen:
            excluded.append({"modelId": model["id"], "reason": "同厂商同名型号已保留一个目录记录"})
            continue
        seen.add(identity)
        candidates.append({"model": model, "cost": cost})

    qualities = _comparable_quality(candidates, req_input)
    costs = [c["cost"]["comparableMonthly"] for c in candidates]
    contexts = [int(c["model"].get("contextSize") or 0) for c in candidates]

    usable = {
        "cost": bool(costs) and all(v is not None and math.isfinite(v) for v in costs),
        "context": bool(contexts) and all(v > 0 for v in contexts),
        "quality": bool(qualities),
    }

    omitted_reasons = {
        "cost": "候选组缺少完整可比价格",
        "context": "候选组缺少已知上下文长度",
        "quality": "缺少相同场景、量表及版本的共同质量证据",
    }
    omitted_dimensions = [
        {"dimension": dim, "reason": omitted_reasons[dim]}
        for dim, ok in usable.items()
        if not ok and req_input["preferences"].get(dim, 0) > 0
    ]

    effective_weights = {k: (w if usable.get(k) else 0.0) for k, w in req_input["preferences"].items()}
    denominator = sum(effective_weights.values())

    min_cost = min(costs) if usable["cost"] else 0.0
    max_cost = max(costs) if usable["cost"] else 0.0
    min_ctx = min(contexts) if usable["context"] else 0
    max_ctx = max(contexts) if usable["context"] else 0
    min_q = min(qualities) if qualities else 0.0
    max_q = max(qualities) if qualities else 0.0

    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(candidates):
        model = entry["model"]
        cost = entry["cost"]
        features = {
            "cost": _normalize(cost["comparableMonthly"], min_cost, max_cost, inverse=True) if usable["cost"] else None,
            "context": _normalize(int(model.get("contextSize") or 0), min_ctx, max_ctx) if usable["context"] else None,
            "quality": _normalize(qualities[idx], min_q, max_q) if qualities else None,
        }
        raw_score = (
            100.0 * sum(w * (features[k] or 0.0) for k, w in effective_weights.items()) / denominator
            if denominator > 0
            else None
        )
        local_match = match_local_model(model, providers)
        evaluation_eligible = local_match is not None

        reasons: list[str] = []
        tradeoffs: list[str] = []
        if effective_weights.get("cost", 0) > 0 and cost["comparableMonthly"] is not None:
            reasons.append(f"相同工作负载下月成本 {cost['comparableMonthly']:.4f} {cost['comparisonCurrency']}")
        if effective_weights.get("context", 0) > 0:
            reasons.append(f"已知上下文长度 {int(model.get('contextSize') or 0):,}")
        if effective_weights.get("quality", 0) > 0:
            reasons.append("质量来自相同场景、量表及版本的证据")
        if evaluation_eligible:
            reasons.append(f"本机已配置（{local_match['provider_name']} / {local_match['model']}），可直接填入评测")
        if not reasons:
            reasons.append("满足已声明的筛选条件；暂无共同可用评分维度")

        tradeoffs.extend(d["reason"] for d in omitted_dimensions)
        if cost["status"] != "verified":
            tradeoffs.append("价格未知，不视为免费" if cost["status"] == "unknown_price" else "币种尚不可核验")
        if cost.get("cacheAssumption"):
            tradeoffs.append(cost["cacheAssumption"])

        vendor_info = vendor_by_id.get(model.get("vendorId"), {"id": model.get("vendorId"), "name": model.get("vendorId")})
        public_model = {
            "id": model["id"],
            "vendorId": model.get("vendorId"),
            "vendorName": vendor_info.get("name") or model.get("vendorId"),
            "displayName": model.get("displayName"),
            "category": model.get("category"),
            "contextSize": model.get("contextSize"),
            "openSource": model.get("openSource"),
            "supportsReasoning": bool(model.get("supportsReasoning")),
            "releaseDate": model.get("releaseDate"),
            "pricing": model.get("pricing"),
            "sourceUrl": model.get("sourceUrl"),
            "sourceUpdatedAt": model.get("sourceUpdatedAt"),
        }
        items.append({
            "model": public_model,
            "rawScore": raw_score,
            "score": None if raw_score is None else round(raw_score),
            "evaluationEligible": evaluation_eligible,
            "localMatch": local_match,
            "costEstimate": cost,
            "scoreBreakdown": features,
            "qualityStatus": "comparable_evidence" if qualities else "unscored",
            "reasons": reasons,
            "tradeoffs": list(dict.fromkeys(tradeoffs)),
        })

    items.sort(
        key=lambda item: (
            -(item["rawScore"] if item["rawScore"] is not None else -1.0),
            -int(bool(item["evaluationEligible"])),
            item["model"]["id"],
        )
    )
    for idx, item in enumerate(items, start=1):
        item["rank"] = idx

    r = req_input["requirements"]
    relaxations: list[str] = []
    if r.get("minContextSize"):
        relaxations.append("降低最小上下文")
    if "maxMonthlyBudget" in r:
        relaxations.append("提高月度预算或补充可核验定价")
    if r.get("deployment") != "either":
        relaxations.append("调整部署方式")
    if r.get("taskTypes"):
        relaxations.append("减少任务能力限制")
    if r.get("languages"):
        relaxations.append("调整语言要求")
    if r.get("modality") != "either":
        relaxations.append("调整模态偏好")
    if r.get("openSource") != "either":
        relaxations.append("调整开源偏好")
    if r.get("requiresReasoning"):
        relaxations.append("取消推理硬性要求")

    result: dict[str, Any] = {
        "recommendationId": f"rec_{uuid.uuid4()}",
        "generatedAt": now_iso(),
        "schemaVersion": 2,
        "criteriaVersion": CRITERIA_VERSION,
        "inputSnapshot": copy.deepcopy(req_input),
        "interpretedRequirements": r,
        "requestedWeights": req_input["preferences"],
        "effectiveWeights": {k: (w / denominator if denominator else 0.0) for k, w in effective_weights.items()},
        "weightNormalizationTotal": denominator,
        "omittedDimensions": omitted_dimensions,
        "catalogSnapshot": {
            "source": catalog.get("source"),
            "fetchedAt": catalog.get("fetchedAt"),
            "cacheOrigin": catalog.get("cacheOrigin"),
        },
        "comparisonGroup": {"billing": r["billing"], "currency": r["budgetCurrency"]},
        "totalCandidates": len(items),
        "items": items[: req_input["limit"]],
        "excludedCount": len(excluded),
    }
    if not items:
        result["relaxations"] = relaxations or ["修改筛选条件或补充缺少的证据"]
    return result


class RecommendationService:
    """Executes rule-based recommendations and persists local selection history."""

    def __init__(self, state_dir: Path, catalog_service: ModelCatalogService, read_models) -> None:
        self.state_dir = state_dir
        self.history_path = state_dir / "recommendations.json"
        self.catalog_service = catalog_service
        self._read_models = read_models
        self._lock = threading.RLock()

    def _load_history(self) -> list[dict[str, Any]]:
        if not self.history_path.is_file():
            return []
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        runs = data.get("runs") if isinstance(data, dict) else None
        return runs if isinstance(runs, list) else []

    def _save_history(self, runs: list[dict[str, Any]]) -> None:
        write_json_atomic(self.history_path, {"runs": runs[:MAX_RECOMMENDATION_HISTORY]})

    def create(self, body: Any) -> dict[str, Any]:
        req_input = validate_recommendation_request(body)
        catalog = self.catalog_service.get_catalog()
        providers = (self._read_models() or {}).get("providers") or []
        fx = None
        raw_fx = os.getenv("RECOMMENDATION_FX_SNAPSHOT")
        if raw_fx:
            try:
                fx = json.loads(raw_fx)
            except json.JSONDecodeError:
                fx = None
        result = build_rule_recommendation(req_input, catalog, local_providers=providers, fx=fx)
        with self._lock:
            runs = self._load_history()
            runs.insert(0, result)
            self._save_history(runs)
        return result

    def list_history(self, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        with self._lock:
            runs = self._load_history()
        total = len(runs)
        sliced = runs[offset : offset + limit]
        summaries = [
            {
                "recommendationId": run.get("recommendationId"),
                "createdAt": run.get("generatedAt"),
                "query": (run.get("inputSnapshot") or {}).get("query"),
                "items": [
                    {
                        "id": (item.get("model") or {}).get("id"),
                        "name": (item.get("model") or {}).get("displayName"),
                        "score": item.get("score"),
                        "configured": bool(item.get("evaluationEligible")),
                    }
                    for item in (run.get("items") or [])
                ],
            }
            for run in sliced
        ]
        return {"runs": summaries, "total": total, "limit": limit, "offset": offset}

    def get_snapshot(self, recommendation_id: str) -> dict[str, Any] | None:
        with self._lock:
            for run in self._load_history():
                if run.get("recommendationId") == recommendation_id:
                    return run
        return None
