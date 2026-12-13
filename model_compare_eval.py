"""Concurrent dual-model text evaluation service for Nexus."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from model_compare_catalog import now_iso, write_json_atomic

JUDGMENT_CHOICES = {"a_better", "both_good", "both_bad", "b_better"}
MAX_EVALUATION_HISTORY = 100
MAX_CUSTOM_PROMPT_CHARS = 4000
MAX_OUTPUT_CHARS = 2500
EVAL_MAX_TOKENS = 8192
EVAL_TIMEOUT_SECONDS = 120.0

SYSTEM_PROMPT = "你是专业、克制、严格遵守用户要求的中文生成助手。请直接输出最终结果，不附多余寒暄。"


def _redact_error(message: str) -> str:
    text = str(message or "模型调用失败")
    text = re.sub(r"(bearer\s+)[^\s]+", r"\1[REDACTED]", text, flags=re.I)
    text = re.sub(r"(sk-|api[_-]?key[=:]?)[A-Za-z0-9_\-]{8,}", r"\1[REDACTED]", text, flags=re.I)
    return text[:300]


def _extract_text(response: Any) -> str:
    blocks = getattr(response, "content", None) or []
    parts: list[str] = []
    has_thinking = False
    for block in blocks:
        block_type = getattr(block, "type", None)
        if block_type == "text" and isinstance(getattr(block, "text", None), str):
            parts.append(block.text)
        elif block_type == "thinking":
            has_thinking = True
    text = "".join(parts).strip()
    if not text:
        if getattr(response, "stop_reason", None) == "max_tokens" and has_thinking:
            raise RuntimeError("模型在深度思考阶段耗尽了输出上限，未生成正文（stop_reason=max_tokens）")
        raise RuntimeError("模型未返回有效文本")
    return text[:MAX_OUTPUT_CHARS]


class EvaluationError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "EVALUATION_ERROR") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class ModelEvaluationService:
    """Runs side-by-side text evaluations using models configured in Nexus."""

    def __init__(
        self,
        state_dir: Path,
        presets_path: Path,
        resolve_model,
        client_factory,
        read_models,
    ) -> None:
        self.state_dir = state_dir
        self.history_path = state_dir / "evaluations.json"
        self.presets_path = presets_path
        self._resolve_model = resolve_model
        self._client_factory = client_factory
        self._read_models = read_models
        self._lock = threading.RLock()

    def load_presets(self) -> list[dict[str, Any]]:
        if not self.presets_path.is_file():
            return []
        try:
            data = json.loads(self.presets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        prompts = data.get("prompts") if isinstance(data, dict) else None
        if not isinstance(prompts, list):
            return []
        return [p for p in prompts if isinstance(p, dict) and p.get("type") == "text"]

    def configured_models(self) -> list[dict[str, Any]]:
        data = self._read_models() or {}
        items: list[dict[str, Any]] = []
        for provider in data.get("providers") or []:
            if not provider.get("api_key"):
                continue
            for model in provider.get("models") or []:
                items.append({
                    "provider_id": provider["id"],
                    "provider_name": provider.get("name") or provider["id"],
                    "model": model,
                    "label": f"{provider.get('name') or provider['id']} / {model}",
                })
        return items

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
        write_json_atomic(self.history_path, {"runs": runs[:MAX_EVALUATION_HISTORY]})

    def _selection_key(self, selection: Any) -> tuple[str, str]:
        if not isinstance(selection, dict):
            raise EvaluationError("请选择有效的模型 A 与模型 B。", 422, "INVALID_MODEL_SELECTION")
        provider_id = str(selection.get("provider_id") or "").strip()
        model = str(selection.get("model") or "").strip()
        if not provider_id or not model:
            raise EvaluationError("请选择有效的模型 A 与模型 B。", 422, "INVALID_MODEL_SELECTION")
        return provider_id, model

    def _run_one(self, side: str, selection: dict[str, Any], snapshot: dict[str, Any], prompt_text: str) -> dict[str, Any]:
        started = time.monotonic()
        try:
            client = self._client_factory(snapshot)
            response = client.messages.create(
                model=snapshot["model"],
                max_tokens=EVAL_MAX_TOKENS,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt_text}],
                timeout=EVAL_TIMEOUT_SECONDS,
            )
            content = _extract_text(response)
            duration_ms = int((time.monotonic() - started) * 1000)
            return {
                "side": side,
                "provider_id": selection["provider_id"],
                "provider_name": selection["provider_name"],
                "model": selection["model"],
                "content": content,
                "error": None,
                "durationMs": duration_ms,
            }
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            return {
                "side": side,
                "provider_id": selection["provider_id"],
                "provider_name": selection["provider_name"],
                "model": selection["model"],
                "content": "",
                "error": _redact_error(str(exc)),
                "durationMs": duration_ms,
            }

    def create(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise EvaluationError("请求体必须是 JSON 对象。", 400, "INVALID_REQUEST")

        key_a = self._selection_key(body.get("modelA"))
        key_b = self._selection_key(body.get("modelB"))
        if key_a == key_b:
            raise EvaluationError("模型 A 与模型 B 不能相同，请选择两款不同模型进行对比。", 422, "DUPLICATE_MODEL")

        models_data = self._read_models()
        providers_by_id = {p["id"]: p for p in (models_data or {}).get("providers") or []}
        try:
            snap_a = self._resolve_model({"provider_id": key_a[0], "model": key_a[1]}, models_data)
            snap_b = self._resolve_model({"provider_id": key_b[0], "model": key_b[1]}, models_data)
        except ValueError as exc:
            raise EvaluationError(str(exc), 422, "MODEL_UNAVAILABLE") from exc

        sel_a = {
            "provider_id": key_a[0],
            "provider_name": (providers_by_id.get(key_a[0]) or {}).get("name") or key_a[0],
            "model": key_a[1],
        }
        sel_b = {
            "provider_id": key_b[0],
            "provider_name": (providers_by_id.get(key_b[0]) or {}).get("name") or key_b[0],
            "model": key_b[1],
        }

        prompt_mode = str(body.get("promptMode") or "preset").strip()
        if prompt_mode == "custom":
            prompt_text = str(body.get("customPrompt") or "").strip()
            if not prompt_text or len(prompt_text) > MAX_CUSTOM_PROMPT_CHARS:
                raise EvaluationError(f"自定义提示词长度须为 1–{MAX_CUSTOM_PROMPT_CHARS} 个字符。", 422, "INVALID_EVALUATION_PROMPT")
            prompt_title = str(body.get("customTitle") or "自定义提示词").strip()[:80] or "自定义提示词"
            prompt_id = "custom"
        else:
            prompt_id = str(body.get("promptId") or "").strip()
            preset = next((p for p in self.load_presets() if p.get("id") == prompt_id), None)
            if not preset:
                raise EvaluationError("请选择有效的评测场景。", 422, "INVALID_EVALUATION_PROMPT")
            prompt_title = preset["title"]
            prompt_text = preset["content"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(self._run_one, "A", sel_a, snap_a, prompt_text)
            fut_b = pool.submit(self._run_one, "B", sel_b, snap_b, prompt_text)
            res_a = fut_a.result()
            res_b = fut_b.result()

        run = {
            "id": f"eval_{uuid.uuid4()}",
            "type": "text",
            "promptMode": "custom" if prompt_mode == "custom" else "preset",
            "promptId": prompt_id,
            "promptTitle": prompt_title,
            "promptText": prompt_text,
            "modelA": sel_a,
            "modelB": sel_b,
            "results": [res_a, res_b],
            "judgment": None,
            "createdAt": now_iso(),
        }

        with self._lock:
            runs = self._load_history()
            runs.insert(0, run)
            self._save_history(runs)

        return run

    def submit_judgment(self, run_id: str, choice: Any) -> dict[str, Any]:
        choice_str = str(choice or "").strip()
        if choice_str not in JUDGMENT_CHOICES:
            raise EvaluationError("请选择有效的评测结论。", 422, "INVALID_EVALUATION_JUDGMENT")
        with self._lock:
            runs = self._load_history()
            target = next((r for r in runs if r.get("id") == run_id), None)
            if not target:
                raise EvaluationError("评测记录不存在。", 404, "EVALUATION_NOT_FOUND")
            if target.get("judgment"):
                raise EvaluationError("该评测已确认结论。", 409, "EVALUATION_ALREADY_JUDGED")
            target["judgment"] = {"choice": choice_str, "judgedAt": now_iso()}
            self._save_history(runs)
            return target

    def list_history(self, *, prompt_id: str = "", limit: int = 20) -> dict[str, Any]:
        with self._lock:
            runs = self._load_history()
        if prompt_id:
            runs = [r for r in runs if r.get("promptId") == prompt_id]
        return {"runs": runs[: max(1, min(limit, 50))], "total": len(runs)}
