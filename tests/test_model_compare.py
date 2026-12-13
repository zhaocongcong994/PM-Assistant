"""Tests for ModelCompare catalog, recommendation, and dual-model evaluation integration."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from model_compare_catalog import ModelCatalogService
from model_compare_eval import EvaluationError, ModelEvaluationService
from model_compare_recommend import (
    RecommendationService,
    build_rule_recommendation,
    estimate_cost,
    validate_recommendation_request,
)
import web_app


ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_PATH = ROOT / "data" / "model_compare_catalog_snapshot.json"
PRESETS_PATH = ROOT / "data" / "model_compare_presets.json"


def _sample_catalog() -> dict:
    return {
        "source": "test://catalog",
        "fetchedAt": "2026-12-04T00:00:00Z",
        "cacheOrigin": "bundled_snapshot",
        "vendors": [
            {"id": "deepseek", "name": "DeepSeek"},
            {"id": "minimax", "name": "MiniMax"},
            {"id": "openai", "name": "OpenAI"},
        ],
        "models": [
            {
                "id": "deepseek/deepseek-v4-flash",
                "vendorId": "deepseek",
                "displayName": "DeepSeek V4 Flash",
                "category": "单模态",
                "inputModes": ["文本"],
                "outputModes": ["文本"],
                "supportsReasoning": True,
                "contextSize": 128000,
                "openSource": "开源",
                "pricing": {
                    "currency": "USD",
                    "rates": [
                        {"metric": "input_tokens", "unit": "per_million_tokens", "amount": 0.2, "currency": "USD"},
                        {"metric": "output_tokens", "unit": "per_million_tokens", "amount": 0.8, "currency": "USD"},
                    ],
                },
                "sourceUrl": "https://openrouter.ai/models/deepseek/deepseek-v4-flash",
                "recommendation": {"taskTypes": ["chat", "reasoning"], "languages": [], "deployments": ["api"]},
            },
            {
                "id": "minimax/minimax-m2.7",
                "vendorId": "minimax",
                "displayName": "MiniMax M2.7",
                "category": "多模态",
                "inputModes": ["文本", "图像"],
                "outputModes": ["文本"],
                "supportsReasoning": False,
                "contextSize": 200000,
                "openSource": "闭源",
                "pricing": {
                    "currency": "USD",
                    "rates": [
                        {"metric": "input_tokens", "unit": "per_million_tokens", "amount": 1.0, "currency": "USD"},
                        {"metric": "output_tokens", "unit": "per_million_tokens", "amount": 3.0, "currency": "USD"},
                    ],
                },
                "sourceUrl": "https://openrouter.ai/models/minimax/minimax-m2.7",
                "recommendation": {"taskTypes": ["chat", "vision"], "languages": [], "deployments": ["api"]},
            },
        ],
    }


def test_catalog_three_tier_cache_and_offline_fallback(tmp_path):
    assert SNAPSHOT_PATH.is_file()

    def failing_fetcher():
        raise OSError("network offline")

    service = ModelCatalogService(tmp_path / "mc", SNAPSHOT_PATH, ttl_seconds=3600, fetcher=failing_fetcher)
    catalog = service.get_catalog()
    assert catalog["cacheOrigin"] == "bundled_snapshot"
    assert len(catalog["models"]) > 10
    assert "network offline" in catalog.get("refreshError", "")

    calls = {"count": 0}

    def live_fetcher():
        calls["count"] += 1
        return [
            {
                "id": "deepseek/deepseek-v4-flash",
                "name": "DeepSeek: DeepSeek V4 Flash",
                "description": "Fast reasoning model",
                "context_length": 128000,
                "created": 1750000000,
                "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                "supported_parameters": ["reasoning"],
                "pricing": {"prompt": "0.0000002", "completion": "0.0000008"},
            }
        ]

    live_service = ModelCatalogService(tmp_path / "mc-live", SNAPSHOT_PATH, ttl_seconds=3600, fetcher=live_fetcher)
    first = live_service.get_catalog()
    assert first["cacheOrigin"] == "live_refresh"
    assert calls["count"] == 1
    assert (tmp_path / "mc-live" / "catalog_cache.json").is_file()

    # Second call hits memory/cache without calling fetcher again.
    second = live_service.get_catalog()
    assert calls["count"] == 1
    assert second["models"]

    # New instance reads persisted local cache without calling fetcher.
    reloaded = ModelCatalogService(tmp_path / "mc-live", SNAPSHOT_PATH, ttl_seconds=3600, fetcher=failing_fetcher)
    third = reloaded.get_catalog()
    assert third["cacheOrigin"] == "local_cache"


def test_cost_estimation_and_rule_recommendation():
    catalog = _sample_catalog()
    workload = {"inputTokens": 1000, "outputTokens": 500, "cacheRatio": 0, "dailyRequests": 100, "daysPerMonth": 30}
    cost = estimate_cost(catalog["models"][0], workload, "USD")
    # (1000 * 0.2 + 500 * 0.8) / 1e6 * 3000 = 0.0006 * 3000 = 1.8 USD
    assert cost["status"] == "verified"
    assert pytest.approx(cost["comparableMonthly"], rel=1e-6) == 1.8

    req = validate_recommendation_request({
        "query": "产品功能说明",
        "requirements": {
            "deployment": "api",
            "modality": "either",
            "openSource": "either",
            "requiresReasoning": False,
            "workload": workload,
        },
        "preferences": {"cost": 0.7, "context": 0.3, "quality": 0.0},
    })
    providers = [
        {"id": "p1", "name": "MiniMax", "api_key": "sk-secret-key-123456", "models": ["MiniMax-M2.7"]},
    ]
    result = build_rule_recommendation(req, catalog, local_providers=providers)
    assert len(result["items"]) == 2
    assert result["items"][0]["model"]["id"] == "deepseek/deepseek-v4-flash"
    assert result["items"][1]["localMatch"] == {
        "configured": True,
        "provider_id": "p1",
        "provider_name": "MiniMax",
        "model": "MiniMax-M2.7",
    }
    # Ensure secret key never leaks into recommendation payload.
    assert "sk-secret-key-123456" not in json.dumps(result, ensure_ascii=False)

    # Impossible constraint returns empty items + relaxations.
    impossible = validate_recommendation_request({
        "query": "超大上下文",
        "requirements": {"minContextSize": 5_000_000, "workload": workload},
        "preferences": {"cost": 1.0, "context": 0.0, "quality": 0.0},
    })
    empty_res = build_rule_recommendation(impossible, catalog)
    assert empty_res["items"] == []
    assert "降低最小上下文" in empty_res["relaxations"]


def test_evaluation_concurrent_run_judgment_and_error_isolation(tmp_path):
    assert PRESETS_PATH.is_file()
    models_data = {
        "providers": [
            {"id": "p1", "name": "MiniMax", "api_key": "sk-minimax-secret-99999", "base_url": "", "models": ["MiniMax-M2.7"]},
            {"id": "p2", "name": "DeepSeek", "api_key": "sk-deepseek-secret-88888", "base_url": "", "models": ["deepseek-chat"]},
        ]
    }

    def resolve_model(selection, data=None):
        provider = next(p for p in models_data["providers"] if p["id"] == selection["provider_id"])
        return {"api_key": provider["api_key"], "base_url": provider["base_url"], "model": selection["model"]}

    class FakeClient:
        def __init__(self, snapshot):
            self.snapshot = snapshot
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kwargs):
            if self.snapshot["model"] == "deepseek-chat" and "FAIL_B" in kwargs["messages"][0]["content"]:
                raise RuntimeError("Upstream error with bearer sk-deepseek-secret-88888")
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=f"Answer from {self.snapshot['model']}")])

    service = ModelEvaluationService(
        tmp_path / "mc",
        PRESETS_PATH,
        resolve_model,
        lambda snap: FakeClient(snap),
        lambda: models_data,
    )
    presets = service.load_presets()
    assert len(presets) == 5

    # Duplicate model rejected
    with pytest.raises(EvaluationError) as exc_info:
        service.create({
            "modelA": {"provider_id": "p1", "model": "MiniMax-M2.7"},
            "modelB": {"provider_id": "p1", "model": "MiniMax-M2.7"},
            "promptMode": "preset",
            "promptId": presets[0]["id"],
        })
    assert exc_info.value.status == 422

    # Valid run with preset
    run = service.create({
        "modelA": {"provider_id": "p1", "model": "MiniMax-M2.7"},
        "modelB": {"provider_id": "p2", "model": "deepseek-chat"},
        "promptMode": "preset",
        "promptId": presets[0]["id"],
    })
    assert len(run["results"]) == 2
    assert run["results"][0]["content"] == "Answer from MiniMax-M2.7"
    assert run["results"][1]["content"] == "Answer from deepseek-chat"

    # Judgment succeeds once, second attempt rejected with 409
    judged = service.submit_judgment(run["id"], "a_better")
    assert judged["judgment"]["choice"] == "a_better"
    with pytest.raises(EvaluationError) as dup_exc:
        service.submit_judgment(run["id"], "b_better")
    assert dup_exc.value.status == 409

    # Custom prompt with one side failing preserves other side and redacts secret
    partial = service.create({
        "modelA": {"provider_id": "p1", "model": "MiniMax-M2.7"},
        "modelB": {"provider_id": "p2", "model": "deepseek-chat"},
        "promptMode": "custom",
        "customTitle": "容错测试",
        "customPrompt": "Please trigger FAIL_B on B",
    })
    assert partial["results"][0]["content"] == "Answer from MiniMax-M2.7"
    assert partial["results"][0]["error"] is None
    assert partial["results"][1]["error"] is not None
    assert "sk-deepseek-secret-88888" not in partial["results"][1]["error"]
    persisted_text = (tmp_path / "mc" / "evaluations.json").read_text(encoding="utf-8")
    assert "sk-minimax-secret-99999" not in persisted_text
    assert "sk-deepseek-secret-88888" not in persisted_text


def test_http_routes_end_to_end(tmp_path, monkeypatch):
    mc_dir = tmp_path / "model_compare"
    models_data = {
        "providers": [
            {"id": "p1", "name": "MiniMax", "api_key": "sk-test-minimax-1234", "base_url": "", "models": ["MiniMax-M2.7"]},
            {"id": "p2", "name": "DeepSeek", "api_key": "sk-test-deepseek-5678", "base_url": "", "models": ["deepseek-chat"]},
        ]
    }

    catalog_svc = ModelCatalogService(mc_dir, SNAPSHOT_PATH, fetcher=lambda: (_ for _ in ()).throw(OSError("offline")))
    rec_svc = RecommendationService(mc_dir, catalog_svc, lambda: models_data)

    class FakeClient:
        def __init__(self, snapshot):
            self.model = snapshot["model"]
            self.messages = SimpleNamespace(
                create=lambda **kwargs: SimpleNamespace(content=[SimpleNamespace(type="text", text=f"Output:{self.model}")])
            )

    eval_svc = ModelEvaluationService(
        mc_dir,
        PRESETS_PATH,
        lambda sel, data=None: {"api_key": "sk-test", "base_url": "", "model": sel["model"]},
        lambda snap: FakeClient(snap),
        lambda: models_data,
    )

    monkeypatch.setattr(web_app, "mc_catalog", catalog_svc)
    monkeypatch.setattr(web_app, "mc_recommendations", rec_svc)
    monkeypatch.setattr(web_app, "mc_evaluations", eval_svc)

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_app.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def call(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    try:
        status, cat = call("GET", "/api/model-compare/catalog")
        assert status == 200
        assert cat["data"]["cacheOrigin"] == "bundled_snapshot"
        assert cat["data"]["modelCount"] > 10

        status, rec = call("POST", "/api/model-compare/recommendations", {
            "query": "产品功能说明",
            "requirements": {
                "deployment": "either",
                "modality": "either",
                "workload": {"inputTokens": 1000, "outputTokens": 500, "cacheRatio": 0, "dailyRequests": 100, "daysPerMonth": 30},
            },
            "preferences": {"cost": 0.5, "context": 0.25, "quality": 0.25},
        })
        assert status == 201
        rec_id = rec["data"]["recommendationId"]
        assert len(rec["data"]["items"]) == 2

        status, rec_list = call("GET", "/api/model-compare/recommendations")
        assert status == 200
        assert rec_list["data"]["total"] == 1

        status, snap = call("GET", f"/api/model-compare/recommendations/{rec_id}")
        assert status == 200
        assert snap["data"]["recommendationId"] == rec_id

        status, prompts = call("GET", "/api/model-compare/evaluations/prompts")
        assert status == 200
        assert len(prompts["data"]["prompts"]) == 5
        assert len(prompts["data"]["models"]) == 2

        status, ev = call("POST", "/api/model-compare/evaluations", {
            "modelA": {"provider_id": "p1", "model": "MiniMax-M2.7"},
            "modelB": {"provider_id": "p2", "model": "deepseek-chat"},
            "promptMode": "preset",
            "promptId": prompts["data"]["prompts"][0]["id"],
        })
        assert status == 201
        eval_id = ev["data"]["id"]

        status, judged = call("POST", f"/api/model-compare/evaluations/{eval_id}/judgment", {"choice": "both_good"})
        assert status == 201
        assert judged["data"]["judgment"]["choice"] == "both_good"

        status, hist = call("GET", "/api/model-compare/evaluations/history")
        assert status == 200
        assert hist["data"]["total"] == 1
        assert hist["data"]["runs"][0]["judgment"]["choice"] == "both_good"
    finally:
        server.shutdown()
        server.server_close()


def test_thinking_model_extraction_and_token_budget():
    from model_compare_eval import EVAL_MAX_TOKENS, EVAL_TIMEOUT_SECONDS, _extract_text

    assert EVAL_MAX_TOKENS >= 8192
    assert EVAL_TIMEOUT_SECONDS >= 120.0

    # Thinking + text blocks should return only the text block
    resp_ok = SimpleNamespace(
        stop_reason="end_turn",
        content=[
            SimpleNamespace(type="thinking", thinking="internal reasoning..."),
            SimpleNamespace(type="text", text="最终中文回复内容"),
        ],
    )
    assert _extract_text(resp_ok) == "最终中文回复内容"

    # Thinking-only truncated by max_tokens should surface a clear diagnostic
    resp_truncated = SimpleNamespace(
        stop_reason="max_tokens",
        content=[
            SimpleNamespace(type="thinking", thinking="long reasoning..."),
        ],
    )
    with pytest.raises(RuntimeError, match="stop_reason=max_tokens"):
        _extract_text(resp_truncated)

