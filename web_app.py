#!/usr/bin/env python3
"""Local web workbench for Nexus."""

from __future__ import annotations

import json
import io
import base64
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from anthropic import Anthropic, AuthenticationError, PermissionDeniedError, NotFoundError, BadRequestError, RateLimitError, APIConnectionError, APITimeoutError
from dotenv import load_dotenv
from product_teardown import RUN_ID_PATTERN, TeardownService, project_draft, project_title
from teardown_upload import MAX_LEGACY_REQUEST_BYTES, TeardownError, parse_upload
from model_compare_catalog import ModelCatalogService
from model_compare_recommend import RecommendationService
from model_compare_eval import EvaluationError, ModelEvaluationService
from eval_workbook import EvalWorkbookError, EvalWorkbookService, RUN_ID_PATTERN as EVAL_RUN_ID_PATTERN

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
STATE_DIR = ROOT / ".webapp"
OUTPUT_DIR = STATE_DIR / "generated"
STATE_PATH = STATE_DIR / "sessions.json"
ENV_PATH = ROOT / ".env"
MODELS_PATH = STATE_DIR / "models.json"
HOST = "127.0.0.1"
PORT = int(os.getenv("WEB_PORT", "8765"))
load_dotenv(ENV_PATH, override=True)

PHASES = ["brief", "components", "architecture", "development", "ui_design", "frontend", "backend", "verification"]
PHASE_LABELS = {
    "brief": "需求访谈", "components": "组件确认", "architecture": "架构方案",
    "development": "开发任务", "ui_design": "页面设计确认", "frontend": "前端开发", "backend": "后端开发",
    "verification": "联调验收",
}
COMPONENTS = [
    ("tools", "工具系统", "需要接入外部系统、文件、API 或数据源"),
    ("permissions", "权限系统", "执行写入、命令或其他敏感操作前需要审批"),
    ("hooks", "钩子系统", "需要在工具调用前后拦截、记录或审计"),
    ("planning", "任务规划", "工作包含多个需要跟踪的步骤"),
    ("subagents", "子 Agent", "存在可并行任务或需要隔离上下文的工作"),
    ("skills", "技能加载", "领域知识较多，需要按需加载"),
    ("compaction", "上下文压缩", "对话或工具结果可能超过模型上下文"),
    ("memory", "记忆系统", "需要跨会话保留用户偏好或产品决策"),
    ("tasks", "持久化任务", "需要断点续跑、任务依赖或持久状态"),
    ("background", "后台任务", "存在较慢的操作，不能阻塞主交互"),
    ("scheduler", "定时调度", "需要按计划自动触发任务"),
    ("teams", "Agent 团队", "需要多个 Agent 并行开发或隔离工作区"),
    ("mcp", "MCP 插件", "需要接入 MCP 工具生态"),
    ("workflow", "工作流运行时", "编排步骤固定、需要稳定恢复和阶段进度"),
]

DISCOVERY_FIELDS = {
    "target_users": "目标用户",
    "problem": "要解决的问题",
    "workflow": "核心使用流程",
    "mvp_scope": "首版范围",
    "success_criteria": "成功标准",
}
DISCOVERY_STAGES = ["direction", "value", "workflow", "scope", "constraints"]

PROMPT = """你是 Nexus 的产品与开发助手。根据用户的产品想法，按需协助完成需求梳理、Agent 组件选型、架构方案与代码开发。
严格遵循：未知信息明确标注待确认；先交付方案，用户确认后才进入开发；组件只选解决实际需求的最小集合；区分产品所需的 Agent 能力组件和工作台界面的 UI 组件。
回复使用中文，直接清晰。不要声称已执行实际没有执行的操作。当前工作阶段由上下文给出，只处理该阶段目标。
对于代码生成任务，将可运行文件保存在要求的输出目录，以文件列表形式返回，并同时报告文件用途、运行命令和验证建议。"""
DISCOVERY_SYSTEM = """你是耐心的产品访谈助手。当前目标是帮助用户逐步澄清自己的产品需求，而不是替用户设计产品或一次性写出 PRD。
每轮先简短复述，再问一个主要问题；可以提供通俗的示例或选项，但必须把建议与用户已确认的信息分开。用户说“不知道”时降低问题难度、给出启发，不擅自代答。
只收集用户真实表达；不要推荐组件、架构、技术栈或开发计划。达到需求条件后，告知用户可以整理 PRD 草稿，等待用户主动点击整理。"""

_lock = threading.RLock()
_operations: dict[str, dict] = {}
_feishu_auth_flows: dict[str, dict] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_state() -> dict:
    if not STATE_PATH.exists():
        return {"sessions": []}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data.get("sessions"), list) else {"sessions": []}
    except (OSError, json.JSONDecodeError):
        return {"sessions": []}


def _save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_PATH)


def _recover_interrupted_sessions() -> None:
    with _lock:
        state = _read_state()
        changed = False
        for session in state["sessions"]:
            if session.get("status") == "running":
                session["status"] = "ready"
                session["error"] = "工作台曾重启，当前任务已中断。请重新运行该阶段。"
                session["updated_at"] = _now()
                changed = True
        if changed:
            _save_state(state)


def _public_session(session: dict) -> dict:
    return {k: v for k, v in session.items() if k != "messages"}


def _find_session(state: dict, session_id: str) -> dict | None:
    return next((s for s in state["sessions"] if s["id"] == session_id), None)


class FeishuCliError(Exception):
    def __init__(self, message: str, status: int = 502, auth_required: bool = False):
        super().__init__(message)
        self.status = status
        self.auth_required = auth_required


def _run_feishu_cli(args: list[str], timeout: int = 60) -> dict:
    cli = os.getenv("LARK_CLI_PATH") or shutil.which("lark-cli")
    if not cli:
        raise FeishuCliError("本机未找到 lark-cli。请先安装，或设置 LARK_CLI_PATH 后重启工作台。", 503)
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    try:
        result = subprocess.run([cli, *args], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise FeishuCliError("无法运行 lark-cli，请检查安装路径。", 503)
    except subprocess.TimeoutExpired:
        raise FeishuCliError("飞书操作超时，请稍后重试。", 504)
    except OSError:
        raise FeishuCliError("无法运行 lark-cli，请检查安装路径。", 503)
    try:
        payload = json.loads(result.stdout if result.returncode == 0 else result.stderr)
    except (ValueError, TypeError):
        raise FeishuCliError("飞书返回了无法识别的响应。")
    if not isinstance(payload, dict):
        raise FeishuCliError("飞书返回了无法识别的响应。")
    if result.returncode != 0 or not payload.get("ok"):
        error = payload.get("error") or {}
        message = str(error.get("message", "")) if isinstance(error, dict) else ""
        subtype = str(error.get("subtype", "")) if isinstance(error, dict) else ""
        error_type = str(error.get("type", "")) if isinstance(error, dict) else ""
        if "keychain" in message.lower():
            raise FeishuCliError("当前服务无法访问 macOS 钥匙串。请从普通终端启动 ./run-local.command 后重试。", 503)
        if error_type in ("authorization", "authentication") or subtype in (
                "missing_scope", "unauthorized", "not_authenticated", "not_logged_in") or any(
                term in message.lower() for term in ("not logged", "login required", "token expired", "unauthorized")):
            raise FeishuCliError("飞书账号需要登录或补充授权。", 401, True)
        if "permission" in message.lower() or "forbidden" in message.lower():
            raise FeishuCliError("当前飞书账号没有权限读取该文件。", 403)
        raise FeishuCliError("读取飞书资源失败，请检查链接和当前账号的访问权限。")
    return payload


def _valid_feishu_doc_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url or len(url) > 2048 or any(ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        allowed_hosts = ("feishu.cn", "larksuite.com", "larkoffice.com", "doubao.com")
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port
                or not any(host == base or host.endswith("." + base) for base in allowed_hosts)
                or not re.fullmatch(r"/(?:docx|wiki|file|drive/file)/[A-Za-z0-9_-]+/?", parsed.path)):
            return None
    except ValueError:
        return None
    return url


def _new_discovery(entry_mode: str) -> dict:
    return {"entry_mode": entry_mode, "status": "interviewing", "stage": "direction",
            "facts": {}, "open_questions": [], "can_draft": False, "draft_version": 0, "started": False}


def _new_project_session(brief: str, entry_mode: str, selection: dict | None, *, title: str = "",
                         reference_only: bool = False) -> dict:
    now = _now()
    return {
        "id": str(uuid.uuid4()), "title": title or brief[:38] or "新建产品项目", "brief": brief,
        "model_selection": {"provider_id": selection["provider_id"], "model": selection["model"]} if selection else None,
        "phase": "brief", "status": "ready", "generation_scope": "fullstack",
        "entry_mode": entry_mode, "discovery": _new_discovery(entry_mode),
        "selected_components": [], "approvals": {}, "phase_results": {},
        "messages": [{"role": "user", "content": brief, "created_at": now}] if brief and not reference_only else [],
        "error": "", "created_at": now, "updated_at": now,
    }


def _discovery_context(session: dict) -> str:
    discovery = session.get("discovery") or _new_discovery(session.get("entry_mode", "idea"))
    facts = discovery.get("facts", {})
    fact_lines = [f"- {DISCOVERY_FIELDS.get(key, key)}：{value.get('value', '')}（用户原话依据：{value.get('evidence', '')}）"
                  for key, value in facts.items()]
    missing = [label for key, label in DISCOVERY_FIELDS.items() if key not in facts]
    mode = discovery.get("entry_mode", "idea")
    mode_instruction = ("用户选择了已有 PRD 场景：先提取文档已明确的信息，只针对缺失或矛盾处追问。"
                        if mode == "prd" else "用户只有模糊想法：通过对话逐步明确需求，绝不能把场景选择文字当成产品需求。")
    transcript = "\n".join(f"{m.get('role', 'user')}: {m.get('content', '')}"
                            for m in session.get("messages", [])[-30:])
    imported = session.get("teardown_import")
    if imported:
        mode_instruction = "用户导入了产品拆解参考资料：先问用户希望把哪些发现用于本项目。"
    reference = (f'产品拆解参考资料，须经用户确认后才可作为本项目需求：\n{imported["draft"]}\n'
                 if imported else "")
    return (f"当前阶段：需求访谈；入口模式：{mode}（{mode_instruction}）\n"
            f"当前访谈环节：{discovery.get('stage', 'direction')}\n"
            f"已从用户表达中整理的信息：\n" + ("\n".join(fact_lines) or "（尚无已确认信息）") + "\n"
            f"仍缺少的核心信息：{'、'.join(missing) or '无'}\n"
            f"当前待确认问题：{'；'.join(discovery.get('open_questions', [])) or '无'}\n"
            "你正在做产品访谈，不是在设计方案或编写 PRD。每轮先简短复述理解，再问 1 个主要问题，最多附 1 个相关追问。按方向、价值、流程、范围、约束逐步推进；用户答不上来时给通俗例子或选择建议，并保留待确认。不得假装用户已决定，不得生成完整需求文档，不得建议 Agent 组件、架构或技术方案。\n"
            "必须调用 discovery_update 工具返回本轮内容。facts 只填写从用户消息逐字引用得到的事实，每项提供可在用户原消息中找到的 evidence 原文；不能把你的建议写成事实。核心字段为 target_users、problem、workflow、mvp_scope、success_criteria。信息不足时 ready_for_draft 必须为 false。\n"
            f"{reference}完整访谈记录：\n{transcript}")


def _discovery_tool() -> dict:
    return {"name": "discovery_update", "description": "返回需求访谈的下一步问题和有用户原话依据的事实。",
            "input_schema": {"type": "object", "properties": {
                "assistant_message": {"type": "string"},
                "stage": {"type": "string", "enum": DISCOVERY_STAGES},
                "facts": {"type": "array", "items": {"type": "object", "properties": {
                    "key": {"type": "string", "enum": list(DISCOVERY_FIELDS)},
                    "value": {"type": "string"}, "evidence": {"type": "string"}},
                    "required": ["key", "value", "evidence"], "additionalProperties": False}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
                "ready_for_draft": {"type": "boolean"}},
                "required": ["assistant_message", "stage", "facts", "open_questions", "ready_for_draft"],
                "additionalProperties": False}}


def _apply_discovery_update(session: dict, update: dict) -> dict:
    discovery = session.setdefault("discovery", _new_discovery(session.get("entry_mode", "idea")))
    facts = dict(discovery.get("facts", {}))
    user_messages = [m.get("content", "") for m in session.get("messages", []) if m.get("role") == "user"]
    for item in update.get("facts", []):
        if not isinstance(item, dict):
            continue
        key, value, evidence = item.get("key"), item.get("value"), item.get("evidence")
        if key not in DISCOVERY_FIELDS or not isinstance(value, str) or not value.strip():
            continue
        if not isinstance(evidence, str) or not evidence.strip() or not any(evidence in message for message in user_messages):
            continue
        facts[key] = {"value": value.strip(), "evidence": evidence.strip()}
    questions = update.get("open_questions", [])
    if not isinstance(questions, list):
        questions = []
    questions = list(dict.fromkeys(q.strip() for q in questions if isinstance(q, str) and q.strip()))[:12]
    stage = update.get("stage")
    if stage not in DISCOVERY_STAGES:
        stage = discovery.get("stage", "direction")
    can_draft = all(key in facts for key in DISCOVERY_FIELDS)
    discovery.update({"facts": facts, "open_questions": questions, "stage": stage,
                      "can_draft": can_draft, "status": "interviewing", "started": True})
    return discovery


def _build_prd(discovery: dict) -> str:
    facts = discovery.get("facts", {})
    lines = ["# 产品需求文档（PRD 草稿）", "", "| 维度 | 已明确内容 |", "|---|---|"]
    for key, label in DISCOVERY_FIELDS.items():
        lines.append(f"| {label} | {facts.get(key, {}).get('value', '待确认')} |")
    lines.extend(["", "## 其他待确认事项"])
    lines.extend(f"- {question}" for question in discovery.get("open_questions", []))
    if not discovery.get("open_questions"):
        lines.append("- 无")
    lines.extend(["", "> 本文由用户访谈整理。确认前仍是草稿；没有依据的信息不会自动补全。"])
    return "\n".join(lines)


def _invalidate_downstream(session: dict, phase: str) -> None:
    descendants = {
        "brief": ["brief", "components", "architecture", "development", "ui_design", "frontend", "backend", "verification"],
        "components": ["components", "architecture", "development", "ui_design", "frontend", "backend", "verification"],
        "architecture": ["architecture", "development", "ui_design", "frontend", "backend", "verification"],
        "development": ["development", "ui_design", "frontend", "backend", "verification"],
        "ui_design": ["ui_design", "frontend", "verification"],
        "frontend": ["frontend", "verification"],
        "backend": ["backend", "verification"],
        "verification": ["verification"],
    }.get(phase, [])
    for descendant in descendants:
        session["phase_results"].pop(descendant, None)
        session["approvals"].pop(descendant, None)


def _save_models(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".models-", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(name, MODELS_PATH)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _read_models() -> dict:
    with _lock:
        if MODELS_PATH.exists():
            data = json.loads(MODELS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("providers"), list):
                raise ValueError("模型配置文件格式无效。")
            return data
        load_dotenv(ENV_PATH, override=True)
        key = os.getenv("ANTHROPIC_API_KEY", "")
        model = os.getenv("MODEL_ID", "claude-sonnet-4-6")
        providers = []
        if key and "xxx" not in key.lower():
            providers = [{"id": str(uuid.uuid4()), "name": "已有连接", "api_key": key,
                          "base_url": os.getenv("ANTHROPIC_BASE_URL", ""), "models": [model]}]
        data = {"providers": providers}
        _save_models(data)
        if providers:
            state = _read_state()
            changed = False
            for session in state["sessions"]:
                if "model_selection" not in session:
                    session["model_selection"] = {"provider_id": providers[0]["id"], "model": model}
                    changed = True
            if changed:
                _save_state(state)
        return data


def _public_models(data: dict) -> list:
    return [{"id": p["id"], "name": p["name"], "base_url": p["base_url"],
             "models": p["models"], "model_profiles": p.get("model_profiles", {}), "has_key": bool(p.get("api_key"))} for p in data["providers"]]


def _resolve_model(selection: object, data: dict | None = None) -> dict:
    if not isinstance(selection, dict):
        raise ValueError("请先为项目选择已绑定的模型。")
    provider = next((p for p in (data or _read_models())["providers"] if p["id"] == selection.get("provider_id")), None)
    model = selection.get("model")
    if not provider or model not in provider["models"] or not provider.get("api_key"):
        raise ValueError("项目所选模型已不可用，请重新选择模型。")
    snapshot = {"api_key": provider["api_key"], "base_url": provider["base_url"], "model": model}
    if model in provider.get("model_profiles", {}):
        snapshot["profile"] = provider["model_profiles"][model]
    return snapshot


def _resolve_default_model(data: dict | None = None) -> dict:
    models_data = data or _read_models()
    for provider in models_data.get("providers", []):
        if provider.get("api_key") and provider.get("models"):
            return _resolve_model({"provider_id": provider["id"], "model": provider["models"][0]}, models_data)
    raise ValueError("请先在左下角「模型设置」中配置至少一个可用的模型。")


def _client(snapshot: dict | None = None) -> Anthropic:
    if snapshot is None:
        raise ValueError("请先选择模型。")
    kwargs = {"api_key": snapshot["api_key"]}
    if snapshot["base_url"]:
        kwargs["base_url"] = snapshot["base_url"]
    return Anthropic(**kwargs)


_EVAL_TEXT_EXTS = {
    ".md", ".txt", ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".html", ".css", ".json", ".yaml", ".yml", ".toml", ".sql", ".sh", ".env.example",
}
_EVAL_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "screenshots"}


def _load_eval_project_context(session_id: str) -> dict | None:
    if not session_id:
        return None
    with _lock:
        project = _find_session(_read_state(), session_id)
    if not project:
        return None

    sections: list[str] = [f"# 关联项目：{project.get('title') or '未命名项目'}"]
    doc_phases: list[str] = []

    if project.get("brief"):
        sections.append(f"## 需求背景 / PRD 摘要\n{str(project['brief'])[:6000]}")
        doc_phases.append("需求背景")

    facts = (project.get("discovery") or {}).get("facts") or {}
    if isinstance(facts, dict) and facts:
        fact_lines = [f"- {k}：{v}" for k, v in facts.items() if str(v).strip()]
        if fact_lines:
            sections.append("## 需求访谈硬事实\n" + "\n".join(fact_lines))

    phase_results = project.get("phase_results") or {}
    phase_order = [
        ("brief", "需求文档"),
        ("components", "组件选型"),
        ("architecture", "架构方案"),
        ("development", "开发任务"),
        ("ui_design", "页面设计"),
        ("frontend", "前端开发"),
        ("backend", "后端开发"),
        ("verification", "联调验收"),
    ]
    for key, label in phase_order:
        val = phase_results.get(key)
        text = val.get("text", "") if isinstance(val, dict) else (val if isinstance(val, str) else "")
        text = str(text or "").strip()
        if text:
            sections.append(f"## {label}\n{text[:4500]}")
            doc_phases.append(label)

    code_files: list[str] = []
    gen_dir = OUTPUT_DIR / session_id
    total_file_chars = 0
    max_file_chars = 18000
    if gen_dir.is_dir():
        for path in sorted(gen_dir.rglob("*")):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(gen_dir).parts
            if any(part in _EVAL_SKIP_DIRS for part in rel_parts):
                continue
            if path.suffix.lower() not in _EVAL_TEXT_EXTS:
                continue
            rel = str(path.relative_to(gen_dir))
            code_files.append(rel)
            if total_file_chars >= max_file_chars:
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            if not content:
                continue
            chunk = content[: min(3000, max_file_chars - total_file_chars)]
            sections.append(f"### 项目文件：{rel}\n```\n{chunk}\n```")
            total_file_chars += len(chunk)

    full_text = "\n\n".join(sections)[:36000]
    return {
        "session_id": session_id,
        "title": project.get("title") or "未命名项目",
        "phases": list(dict.fromkeys(doc_phases)),
        "file_count": len(code_files),
        "files": code_files[:30],
        "context_text": full_text,
    }


teardowns = TeardownService(
    STATE_DIR / "teardowns", ROOT / "skills" / "product-teardown", _resolve_model, _client,
)
mc_catalog = ModelCatalogService(
    STATE_DIR / "model_compare", ROOT / "data" / "model_compare_catalog_snapshot.json",
)
mc_recommendations = RecommendationService(
    STATE_DIR / "model_compare", mc_catalog, _read_models,
)
mc_evaluations = ModelEvaluationService(
    STATE_DIR / "model_compare",
    ROOT / "data" / "model_compare_presets.json",
    _resolve_model,
    _client,
    _read_models,
)
eval_workbooks = EvalWorkbookService(
    STATE_DIR / "evals", ROOT / "skills" / "eval-workbook", _resolve_default_model, _client,
    project_context_loader=_load_eval_project_context,
)


def _create_teardown_project(run_id: str, request_id: object) -> tuple[int, dict]:
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", request_id):
        raise TeardownError("导入请求无效，请重新打开确认弹框。")

    def existing_project(state):
        for item in state["sessions"]:
            imported = item.get("teardown_import") or {}
            if imported.get("request_id") == request_id:
                if imported["run_id"] != run_id:
                    raise TeardownError("导入请求已用于另一份拆解。", 409)
                return item
        return None

    with _lock:
        existing = existing_project(_read_state())
        if existing:
            return 200, existing

    run = teardowns.project_source(run_id)
    draft = project_draft(run)
    selection = run["model_selection"]
    try:
        _resolve_model(selection)
    except ValueError:
        selection = None
    project = _new_project_session(draft, "prd", selection, title=project_title(run), reference_only=True)
    destination = OUTPUT_DIR / project["id"]
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".teardown-import-", dir=OUTPUT_DIR) as temporary:
            staged = Path(temporary) / "project"
            manifest = teardowns.copy_project_reports(run, staged / "teardown")
            project["teardown_import"] = {**manifest, "run_id": run_id, "request_id": request_id, "draft": draft}
            with _lock:
                state = _read_state()
                existing = existing_project(state)
                if existing:
                    return 200, existing
                staged.rename(destination)
                try:
                    state["sessions"].insert(0, project)
                    _save_state(state)
                except OSError:
                    shutil.rmtree(destination, ignore_errors=True)
                    raise
    except OSError as exc:
        raise TeardownError("无法保存拆解资料，请检查本地存储后重试。", 500) from exc
    return 201, project


def _model(snapshot: dict | None = None) -> str:
    return snapshot["model"]


def _write_files(session_id: str, files: list) -> list[str]:
    destination = (OUTPUT_DIR / session_id).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    created = []
    for item in files:
        if not isinstance(item, dict):
            continue
        relative = item.get("path", "")
        content = item.get("content", "")
        if not isinstance(relative, str) or not isinstance(content, str):
            continue
        relative_path = Path(relative)
        if relative_path.is_absolute() or not relative_path.parts or any(part in ("..", ".") for part in relative_path.parts):
            continue
        target = (destination / relative_path).resolve()
        if not target.is_relative_to(destination):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        created.append(relative_path.as_posix())
    return created


def _phase_context(session: dict, phase: str) -> str:
    scope = session.get("generation_scope", "fullstack")
    detail = {
        "components": "审核产品需求，给出最小 Agent 组件建议。说明选择理由、需求依据、引入影响、放弃项。明确 UI 组件不是 Agent 组件。",
        "architecture": "基于需求和已确认的 Agent 组件输出架构方案，包括 7 层、数据流、安全边界、模型与部署建议，并标注待确认项。",
        "development": f"根据需求和已确认方案拆解开发任务。生成范围={scope}。任务分为前端、后端、联调，标出依赖、验收条件和推荐顺序。",
        "ui_design": "基于已确认需求和架构，先提出前端页面的具体设计供用户评审。详细描述三栏布局、各阶段卡片内容、组件层级、关键状态、窄屏布局和交互。列出页面清单与验收标准。当前只产出页面设计说明，严禁生成代码。",
        "frontend": "为已确认的需求与方案生成前端代码。实现三栏中文工作台，含项目、对话、阶段导航、成果区域、需求/组件/架构确认卡、范围选择、前后端任务进度及状态。生成真实文件。",
        "backend": "为已确认的需求与方案生成后端代码。实现会话持久化、Agent API、前端/后端任务状态、审批事件、配置接口和前端静态资源服务。生成真实文件。",
        "verification": "基于下方提供的实际文件内容作静态审阅。列出文件、检查点、通过项和问题，给出用户可运行的命令和验收步骤。严禁声称运行过未实际执行的命令。明确区分静态检查与运行验收。",
    }.get(phase, "梳理用户需求，列出目标、用户、核心闭环、交付物、边界、约束与待确认项。")
    generated = ""
    if phase == "verification":
        folder = OUTPUT_DIR / session["id"]
        parts, used = [], 0
        code_files = sorted({name for part in ("frontend", "backend")
                             for name in session.get("phase_results", {}).get(part, {}).get("artifacts", [])
                             if Path(name).suffix != ".md"})
        for name in code_files:
            path = (folder / name).resolve()
            if path.is_relative_to(folder.resolve()) and path.is_file():
                remaining = 30000 - used
                if remaining <= 0:
                    parts.append("（其余文件省略，达到静态审阅上下文上限）")
                    break
                body = path.read_text(encoding="utf-8", errors="replace")[:min(10000, remaining)]
                parts.append(f"\n--- {name} ---\n{body}")
                used += len(body)
        generated = "\n\n待静态审阅的实际生成文件：\n" + ("".join(parts) if parts else "（暂无代码文件）")
    names = {key: label for key, label, _description in COMPONENTS}
    selected = "、".join(names.get(key, key) for key in session.get("selected_components", [])) or "尚未确认"
    selection_state = "已确认" if session.get("approvals", {}).get("components") else "当前选择（待确认）"
    return f"工作阶段：{PHASE_LABELS.get(phase, phase)}\n项目需求：{session.get('brief', '')}\n{selection_state} Agent 组件：{selected}\n生成范围：{scope}\n阶段指引：{detail}{generated}"


def _call_messages(client: Anthropic, request_args: dict):
    """Send a model request with thinking disabled, effort=high, and streaming when supported."""
    base = {k: v for k, v in request_args.items() if k not in ("thinking", "output_config")}
    thinking = request_args.get("thinking", {"type": "disabled"})
    output_config = request_args.get("output_config", {"effort": "high"})
    optional_sets = (
        {"thinking": thinking, "output_config": output_config},
        {"output_config": output_config},
        {"thinking": thinking},
        {},
    )
    use_stream = callable(getattr(client.messages, "stream", None))
    last_exc = None
    for idx, extra in enumerate(optional_sets):
        kwargs = {**base, **extra}
        try:
            if use_stream:
                with client.messages.stream(**kwargs) as stream:
                    return stream.get_final_message()
            return client.messages.create(**kwargs)
        except BadRequestError as exc:
            last_exc = exc
            if idx == len(optional_sets) - 1:
                raise
    raise last_exc


def _complete_text_response(client: Anthropic, request_args: dict, response) -> str:
    """Continue a plain-text answer until the model finishes its turn."""
    chunks = []
    messages = list(request_args["messages"])
    for continuation in range(6):
        chunk = "\n".join(block.text for block in response.content if getattr(block, "type", "") == "text")
        if chunk:
            chunks.append(chunk)
        if response.stop_reason != "max_tokens":
            return "".join(chunks)
        if not chunk or continuation == 5:
            raise ValueError("模型输出达到长度上限，内容尚未完整。请缩小本轮范围后重试。")
        messages.extend([
            {"role": "assistant", "content": chunk},
            {"role": "user", "content": "上一段因长度限制中断。请从断点继续，只输出尚未输出的内容，不重复前文，直到本轮回答完整结束。"},
        ])
        response = _call_messages(client, {**request_args, "messages": messages})
    raise ValueError("模型输出未能完成，请重试。")


MODEL_PROFILES = {"auto", "forced", "automatic", "deepseek"}


def _apply_tool_compatibility(snapshot: dict | None, request_args: dict) -> None:
    """Select tool behavior for the specific model without changing other requests."""
    if request_args.get("tool_choice", {}).get("type") != "tool":
        return
    snapshot = snapshot or {}
    profile = snapshot.get("profile", "auto")
    if profile not in MODEL_PROFILES:
        raise ValueError("模型兼容方式无效，请在模型设置中重新选择。")
    host = (urlparse(snapshot.get("base_url", "")).hostname or "").lower()
    if profile == "automatic":
        request_args["tool_choice"] = {"type": "auto"}
    elif profile == "deepseek" or (profile == "auto" and host == "api.deepseek.com"):
        request_args["thinking"] = {"type": "disabled"}


def _valid_discovery_response(response) -> bool:
    blocks = [b for b in response.content if getattr(b, "type", "") == "tool_use" and getattr(b, "name", "") == "discovery_update"]
    if len(blocks) != 1 or not isinstance(getattr(blocks[0], "input", None), dict):
        return False
    data = blocks[0].input
    return (isinstance(data.get("assistant_message"), str) and bool(data["assistant_message"].strip())
            and data.get("stage") in DISCOVERY_STAGES and isinstance(data.get("ready_for_draft"), bool)
            and isinstance(data.get("open_questions"), list) and all(isinstance(q, str) for q in data["open_questions"])
            and isinstance(data.get("facts"), list) and all(isinstance(f, dict) and f.get("key") in DISCOVERY_FIELDS
                and isinstance(f.get("value"), str) and isinstance(f.get("evidence"), str) for f in data["facts"]))


def _validate_generated_files(session_id: str, response) -> list:
    blocks = [b for b in response.content if getattr(b, "type", "") == "tool_use" and getattr(b, "name", "") == "save_files"]
    if len(blocks) != 1 or not isinstance(getattr(blocks[0], "input", None), dict):
        raise ValueError("模型未返回所需的文件结果，请检查模型工具调用兼容性后重试。")
    files = blocks[0].input.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("模型没有生成文件，请重试或更换支持工具调用的模型。")
    destination = (OUTPUT_DIR / session_id).resolve()
    with _lock:
        session = _find_session(_read_state(), session_id)
        has_import = bool(session and session.get("teardown_import"))
    reference_folder = destination / "teardown"
    seen = set()
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str):
            raise ValueError("模型返回的文件格式无效，请重试。")
        path = Path(item["path"])
        target = (destination / path).resolve()
        if path.is_absolute() or not path.parts or any(x in ("..", ".") for x in path.parts) or not target.is_relative_to(destination) or target in seen:
            raise ValueError("模型返回了无效或重复的文件路径，请重试。")
        if has_import and target.is_relative_to(reference_folder):
            raise ValueError("teardown/ 保存着导入的拆解资料，请将生成文件写到其他目录。")
        seen.add(target)
    return files


def _run_job(operation_id: str, session_id: str, phase: str, prompt: str,
             save_result: bool = True, task_mode: str = "phase", snapshot: dict | None = None) -> None:
    try:
        client = _client(snapshot)
        messages = [{"role": "user", "content": prompt}]
        artifacts = []
        request_args = dict(
            model=_model(snapshot), max_tokens=12000,
            system=DISCOVERY_SYSTEM if task_mode == "discovery" else PROMPT,
            messages=messages,
        )
        if task_mode == "discovery":
            request_args.update({"tools": [_discovery_tool()],
                                 "tool_choice": {"type": "tool", "name": "discovery_update"}})
        elif save_result and phase in ("frontend", "backend"):
            with _lock:
                project = _find_session(_read_state(), session_id)
            if project and project.get("teardown_import"):
                request_args["system"] += "\n项目目录下的 teardown/ 保存产品拆解报告，请将生成文件写到其他目录。"
            request_args.update({
                "tools": [{"name": "save_files", "description": "将生成的源代码保存为项目文件。",
                           "input_schema": {"type": "object", "properties": {
                               "files": {"type": "array", "items": {"type": "object", "properties": {
                                   "path": {"type": "string"}, "content": {"type": "string"}},
                                   "required": ["path", "content"], "additionalProperties": False}}},
                               "required": ["files"], "additionalProperties": False}}],
                "tool_choice": {"type": "tool", "name": "save_files"},
            })
        _apply_tool_compatibility(snapshot, request_args)
        response = _call_messages(client, request_args)
        structured = task_mode == "discovery" or (save_result and phase in ("frontend", "backend"))
        if task_mode == "discovery" and response.stop_reason != "max_tokens" and not _valid_discovery_response(response):
            response = _call_messages(client, request_args)
        elif save_result and phase in ("frontend", "backend") and response.stop_reason != "max_tokens":
            try:
                _validate_generated_files(session_id, response)
            except ValueError:
                response = _call_messages(client, request_args)
        if response.stop_reason == "max_tokens" and (task_mode == "discovery" or phase in ("frontend", "backend")):
            raise ValueError("模型输出达到长度上限，结构化结果尚未完整。请缩小本轮范围后重试。")
        if structured and response.stop_reason not in ("tool_use", "end_turn"):
            raise ValueError("模型未完整返回结构化结果，请重试。")
        if task_mode == "discovery" and not _valid_discovery_response(response):
            raise ValueError("模型返回的访谈结果不完整，请检查工具调用兼容性后重试；本轮回答已保留。")
        files = _validate_generated_files(session_id, response) if save_result and phase in ("frontend", "backend") else None
        text = _complete_text_response(client, request_args, response)
        discovery_update = None
        for block in response.content:
            if task_mode == "discovery" and getattr(block, "type", "") == "tool_use" and block.name == "discovery_update":
                discovery_update = block.input
        if files is not None:
            artifacts.extend(_write_files(session_id, files))
        if task_mode == "discovery":
            if not isinstance(discovery_update, dict):
                raise ValueError("访谈结果格式无效，请重试；本轮回答已保留。")
            text = str(discovery_update.get("assistant_message", "")).strip()
            if not text:
                raise ValueError("访谈没有生成下一步问题，请重试；本轮回答已保留。")
        if not text:
            if artifacts:
                text = "已生成以下文件：\n" + "\n".join(f"- {name}" for name in artifacts)
            else:
                raise ValueError("模型没有返回有效内容，请重试。")
        all_artifacts = []
        if save_result:
            filename = f"{_now()[:10]}-{phase}-{uuid.uuid4().hex[:6]}.md"
            artifact_dir = OUTPUT_DIR / session_id
            artifact_dir.mkdir(parents=True, exist_ok=True)
            (artifact_dir / filename).write_text(text, encoding="utf-8")
            all_artifacts = [filename] + artifacts
        result = {"text": text, "artifacts": all_artifacts, "phase": phase}
        with _lock:
            state = _read_state()
            session = _find_session(state, session_id)
            if session:
                if task_mode == "discovery":
                    _apply_discovery_update(session, discovery_update)
                session.setdefault("messages", []).append({"role": "assistant", "content": text, "created_at": _now()})
                session["updated_at"] = _now()
                if save_result:
                    session["phase_results"][phase] = result
                session["status"] = "ready"
                _save_state(state)
            _operations[operation_id].update({"status": "completed", "result": result})
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        with _lock:
            if operation_id in _operations:
                _operations[operation_id].update({"status": "failed", "error": error})
            state = _read_state()
            session = _find_session(state, session_id)
            if session:
                session["status"] = "ready"
                session["error"] = error
                _save_state(state)


def _continue_job(operation_id: str, session_id: str, phase: str, partial: str, last_user: str, snapshot: dict | None = None) -> None:
    try:
        client = _client(snapshot)
        request_args = {
            "model": _model(snapshot), "max_tokens": 12000, "system": PROMPT,
            "messages": [
                {"role": "user", "content": _phase_context_for_id(session_id, phase) + "\n用户补充：" + last_user},
                {"role": "assistant", "content": partial},
                {"role": "user", "content": "上一条回答意外中断。请从最后一个字继续，只输出剩余内容，不重复前文，直到完整结束。"},
            ],
        }
        response = _call_messages(client, request_args)
        addition = _complete_text_response(client, request_args, response)
        if not addition.strip():
            raise ValueError("模型没有返回续写内容，请重试。")
        with _lock:
            state = _read_state()
            session = _find_session(state, session_id)
            if not session or not session.get("messages") or session["messages"][-1].get("content") != partial:
                raise ValueError("会话内容已变化，请刷新后重试。")
            completed = partial + addition
            session["messages"][-1]["content"] = completed
            for result in session.get("phase_results", {}).values():
                if result.get("text") == partial:
                    result["text"] = completed
                    for filename in result.get("artifacts", []):
                        path = (OUTPUT_DIR / session_id / filename).resolve()
                        if path.suffix == ".md" and path.is_relative_to((OUTPUT_DIR / session_id).resolve()) and path.is_file() and path.read_text(encoding="utf-8") == partial:
                            path.write_text(completed, encoding="utf-8")
            session["updated_at"] = _now()
            session["status"] = "ready"
            _save_state(state)
            _operations[operation_id].update({"status": "completed"})
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        with _lock:
            _operations[operation_id].update({"status": "failed", "error": error})
            state = _read_state()
            session = _find_session(state, session_id)
            if session:
                session["status"] = "ready"
                session["error"] = error
                _save_state(state)


def _phase_context_for_id(session_id: str, phase: str) -> str:
    with _lock:
        session = _find_session(_read_state(), session_id)
        if not session:
            raise ValueError("项目不存在。")
        return _phase_context(session, phase)


class Handler(BaseHTTPRequestHandler):
    server_version = "Nexus/1.0"

    def log_message(self, fmt, *args):
        print(f"[web] {self.address_string()} {fmt % args}")

    def _json(self, status: int, value: dict) -> None:
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _body(self, max_length: int = 2_000_000) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0:
            raise ValueError("请求大小无效。")
        if length > max_length:
            raise ValueError("请求内容超过 2 MB。" if max_length == 2_000_000 else "截图请求超出大小限制。")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("请求必须是 JSON 对象。")
        return data

    def _file(self, path: Path) -> None:
        if not path.is_file() or not path.resolve().is_relative_to(WEB.resolve()):
            self._json(404, {"error": "页面不存在。"})
            return
        data = path.read_bytes()
        mime = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml"}.get(path.suffix, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; base-uri 'self'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _get_teardown(self, path: str) -> None:
        if path == "/api/teardown/runs":
            return self._json(200, {"runs": teardowns.summaries()})
        match = re.fullmatch(rf"/api/teardown/runs/({RUN_ID_PATTERN})(?:/(download\.zip|source\.zip|screenshots/S\d{{2,3}}|reports/[a-z]+))?", path)
        if not match:
            return self._json(404, {"error": "拆解接口不存在。"})
        run_id, resource = match.groups()
        if resource is None:
            return self._json(200, {"run": teardowns.public_run(teardowns.read(run_id))})
        if resource.startswith("reports/"):
            data = teardowns.report_html(run_id, resource.rsplit("/", 1)[-1]).encode()
            return self._send_teardown_file(io.BytesIO(data), len(data), "text/html; charset=utf-8", embed=True)
        if resource == "download.zip":
            with tempfile.TemporaryFile() as archive:
                teardowns.write_archive(run_id, archive)
                size = archive.tell()
                archive.seek(0)
                return self._send_teardown_file(archive, size, "application/zip", f"nexus-teardown-{run_id[:8]}.zip")
        if resource == "source.zip":
            archive_path, name = teardowns.source_archive(run_id)
            with archive_path.open("rb") as archive:
                return self._send_teardown_file(archive, archive_path.stat().st_size, "application/zip", name)
        data, mime = teardowns.screenshot(run_id, resource.rsplit("/", 1)[-1])
        return self._send_teardown_file(io.BytesIO(data), len(data), mime)

    def _send_teardown_file(self, stream, size: int, mime: str, name: str | None = None, *, embed: bool = False) -> None:
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if mime.startswith("text/html"):
            ancestors = "'self'" if embed else "'none'"
            self.send_header("Content-Security-Policy", f"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors {ancestors}; base-uri 'none'")
        if name:
            ascii_name = f'filename="{name}"; ' if re.fullmatch(r"[A-Za-z0-9._-]+", name) else ""
            self.send_header("Content-Disposition", f"attachment; {ascii_name}filename*=UTF-8''{quote(name, safe='')}")
        self.end_headers()
        shutil.copyfileobj(stream, self.wfile)

    def _get_project_teardown_file(self, project_id: str, relative: str) -> None:
        with _lock:
            project = _find_session(_read_state(), project_id)
            imported = project.get("teardown_import") if project else None
        if not imported or relative not in imported["files"]:
            return self._json(404, {"error": "项目拆解资料不存在。"})
        folder = (OUTPUT_DIR / project_id / "teardown").resolve()
        candidate = (folder / relative).resolve()
        if not candidate.is_relative_to(folder) or not candidate.is_file():
            return self._json(404, {"error": "项目拆解资料不存在。"})
        mime = {
            ".html": "text/html; charset=utf-8", ".csv": "text/csv; charset=utf-8",
            ".png": "image/png", ".jpg": "image/jpeg", ".zip": "application/zip",
        }.get(candidate.suffix, "application/octet-stream")
        name = imported["archive_name"] if relative == "source.zip" else None
        if candidate.suffix == ".csv":
            name = candidate.name
        with candidate.open("rb") as entry:
            return self._send_teardown_file(entry, candidate.stat().st_size, mime, name, embed=candidate.suffix == ".html")

    def _get_eval(self, path: str) -> None:
        if path == "/api/evals/runs":
            return self._json(200, {"runs": eval_workbooks.summaries()})
        match = re.fullmatch(rf"/api/evals/runs/({EVAL_RUN_ID_PATTERN})(?:/(download\.xlsx|cases\.csv|config\.json|previews/[^/]+))?", path)
        if not match:
            return self._json(404, {"error": "评测工作簿接口不存在。"})
        run_id, resource = match.groups()
        if resource is None:
            return self._json(200, {"run": eval_workbooks.public_run(eval_workbooks.read(run_id))})
        if resource.startswith("previews/"):
            data, mime = eval_workbooks.preview_image(run_id, resource.split("/", 1)[1])
            return self._send_teardown_file(io.BytesIO(data), len(data), mime)
        file_path, mime, name = eval_workbooks.artifact_path(run_id, resource)
        with file_path.open("rb") as entry:
            return self._send_teardown_file(entry, file_path.stat().st_size, mime, name)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/" or parsed.path == "/index.html":
            return self._file(WEB / "index.html")
        if parsed.path.startswith("/assets/"):
            return self._file(WEB / Path(unquote(parsed.path)).name)
        if parsed.path.startswith("/api/teardown/"):
            try:
                return self._get_teardown(parsed.path)
            except TeardownError as exc:
                return self._json(exc.status, {"error": str(exc)})
        if parsed.path.startswith("/api/model-compare/"):
            return self._get_model_compare(parsed)
        if parsed.path.startswith("/api/evals/"):
            try:
                return self._get_eval(unquote(parsed.path))
            except EvalWorkbookError as exc:
                return self._json(exc.status, {"error": str(exc)})
        match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/teardown/(.+)", unquote(parsed.path))
        if match:
            return self._get_project_teardown_file(*match.groups())
        match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/download\.zip", parsed.path)
        if match:
            project_id = match.group(1)
            folder = (OUTPUT_DIR / project_id).resolve()
            if not folder.is_dir():
                return self._json(404, {"error": "还没有可下载的项目成果。"})
            with _lock:
                project = _find_session(_read_state(), project_id)
                imported = project.get("teardown_import") if project else None
            with tempfile.TemporaryFile() as archive:
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                    for path in sorted(folder.rglob("*")):
                        if path.is_file() and path.resolve().is_relative_to(folder):
                            compression = zipfile.ZIP_STORED if path.suffix == ".zip" else None
                            bundle.write(path, path.relative_to(folder).as_posix(), compress_type=compression)
                    if imported:
                        bundle.writestr("teardown/需求草稿.md", imported["draft"].encode())
                size = archive.tell()
                archive.seek(0)
                return self._send_teardown_file(archive, size, "application/zip", f"nexus-{project_id[:8]}.zip")
        if parsed.path in ("/api/health", "/api/models"):
            providers = _public_models(_read_models())
            return self._json(200, {"configured": any(p["models"] and p["has_key"] for p in providers), "providers": providers})
        if parsed.path == "/api/sessions":
            with _lock:
                return self._json(200, {"sessions": [_public_session(s) for s in _read_state()["sessions"]]})
        match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)", parsed.path)
        if match:
            with _lock:
                session = _find_session(_read_state(), match.group(1))
                return self._json(200, {"session": session}) if session else self._json(404, {"error": "项目不存在。"})
        match = re.fullmatch(r"/api/jobs/([a-f0-9-]+)", parsed.path)
        if match:
            with _lock:
                job = _operations.get(match.group(1))
                return self._json(200, job) if job else self._json(404, {"error": "任务不存在。"})
        match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/files", parsed.path)
        if match:
            folder = OUTPUT_DIR / match.group(1)
            files = []
            if folder.is_dir():
                files = [{"path": p.relative_to(folder).as_posix(), "size": p.stat().st_size} for p in folder.rglob("*") if p.is_file()]
            return self._json(200, {"files": files})
        match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/file", parsed.path)
        if match:
            relative = parse_qs(parsed.query).get("path", [""])[0]
            folder = (OUTPUT_DIR / match.group(1)).resolve()
            candidate = (folder / relative).resolve()
            if not candidate.is_relative_to(folder) or not candidate.is_file():
                return self._json(404, {"error": "成果文件不存在。"})
            data = candidate.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="{candidate.name}"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return self.wfile.write(data)
        self._json(404, {"error": "接口不存在。"})

    def _get_model_compare(self, parsed):
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path == "/api/model-compare/catalog":
            force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            try:
                return self._json(200, {"data": mc_catalog.status(force_refresh=force_refresh)})
            except RuntimeError as exc:
                return self._json(503, {"error": str(exc)})
        if path == "/api/model-compare/recommendations":
            limit = int(qs.get("limit", ["20"])[0] or 20)
            offset = int(qs.get("offset", ["0"])[0] or 0)
            return self._json(200, {"data": mc_recommendations.list_history(limit=max(1, min(limit, 50)), offset=max(0, offset))})
        match = re.fullmatch(r"/api/model-compare/recommendations/([A-Za-z0-9_-]+)", path)
        if match:
            snapshot = mc_recommendations.get_snapshot(match.group(1))
            if not snapshot:
                return self._json(404, {"error": "推荐记录不存在。"})
            return self._json(200, {"data": snapshot})
        if path == "/api/model-compare/evaluations/prompts":
            return self._json(200, {
                "data": {
                    "prompts": mc_evaluations.load_presets(),
                    "models": mc_evaluations.configured_models(),
                }
            })
        if path == "/api/model-compare/evaluations/history":
            prompt_id = qs.get("promptId", [""])[0]
            limit = int(qs.get("limit", ["20"])[0] or 20)
            return self._json(200, {"data": mc_evaluations.list_history(prompt_id=prompt_id, limit=limit)})
        return self._json(404, {"error": "接口不存在。"})

    def _post_model_compare(self, body: dict):
        path = urlparse(self.path).path
        if path == "/api/model-compare/recommendations":
            try:
                result = mc_recommendations.create(body)
                return self._json(201, {"data": result})
            except ValueError as exc:
                return self._json(422, {"error": str(exc)})
            except RuntimeError as exc:
                return self._json(503, {"error": str(exc)})
        if path == "/api/model-compare/evaluations":
            run = mc_evaluations.create(body)
            return self._json(201, {"data": run})
        match = re.fullmatch(r"/api/model-compare/evaluations/([A-Za-z0-9_-]+)/judgment", path)
        if match:
            updated = mc_evaluations.submit_judgment(match.group(1), body.get("choice"))
            return self._json(201, {"data": updated})
        return self._json(404, {"error": "接口不存在。"})

    def do_POST(self):
        try:
            origin = self.headers.get("Origin")
            if origin:
                origin_url = urlparse(origin)
                if origin_url.scheme != "http" or origin_url.hostname not in ("127.0.0.1", "localhost") or origin_url.port != PORT:
                    return self._json(403, {"error": "仅接受本地工作台的请求。"})
            if self.path == "/api/teardown/runs":
                if self.headers.get_content_type() == "multipart/form-data":
                    with tempfile.TemporaryDirectory(prefix="nexus-upload-") as temp:
                        body, uploads = parse_upload(
                            self.rfile, self.headers["Content-Type"], int(self.headers.get("Content-Length", "0")), Path(temp),
                        )
                        run = teardowns.create(body, uploads=uploads)
                else:
                    run = teardowns.create(self._body(MAX_LEGACY_REQUEST_BYTES))
                return self._json(202, {"run": teardowns.public_run(run)})
            teardown_action = re.fullmatch(rf"/api/teardown/runs/({RUN_ID_PATTERN})/(confirm|retry)", self.path)
            if teardown_action:
                run_id, action = teardown_action.groups()
                run = teardowns.advance(run_id, action, self._body().get("model_selection"))
                return self._json(202, {"run": teardowns.public_run(run)})
            teardown_import = re.fullmatch(rf"/api/teardown/runs/({RUN_ID_PATTERN})/project", self.path)
            if teardown_import:
                status, project = _create_teardown_project(teardown_import.group(1), self._body().get("request_id"))
                return self._json(status, {"session": project})
            if self.path == "/api/evals/runs":
                run = eval_workbooks.create(self._body(MAX_LEGACY_REQUEST_BYTES))
                return self._json(202, {"run": eval_workbooks.public_run(run)})
            eval_msg = re.fullmatch(rf"/api/evals/runs/({EVAL_RUN_ID_PATTERN})/message", self.path)
            if eval_msg:
                run = eval_workbooks.add_message(eval_msg.group(1), self._body().get("text", ""))
                return self._json(202, {"run": eval_workbooks.public_run(run)})
            eval_build = re.fullmatch(rf"/api/evals/runs/({EVAL_RUN_ID_PATTERN})/build", self.path)
            if eval_build:
                run = eval_workbooks.start_build(eval_build.group(1), self._body())
                return self._json(202, {"run": eval_workbooks.public_run(run)})
            eval_cases = re.fullmatch(rf"/api/evals/runs/({EVAL_RUN_ID_PATTERN})/cases", self.path)
            if eval_cases:
                run = eval_workbooks.update_cases(eval_cases.group(1), self._body(12_000_000).get("cases"))
                return self._json(202, {"run": eval_workbooks.public_run(run)})
            eval_retry = re.fullmatch(rf"/api/evals/runs/({EVAL_RUN_ID_PATTERN})/retry", self.path)
            if eval_retry:
                run = eval_workbooks.retry(eval_retry.group(1))
                return self._json(202, {"run": eval_workbooks.public_run(run)})
            body = self._body()
            if self.path.startswith("/api/model-compare/"):
                return self._post_model_compare(body)
            if self.path == "/api/models":
                with _lock:
                    data = _read_models()
                    provider_id = body.get("id", "")
                    old = next((p for p in data["providers"] if p["id"] == provider_id), None)
                    if provider_id and old is None:
                        raise ValueError("连接不存在，请刷新后重试。")
                    name, base_url, key, models = body.get("name"), body.get("base_url", ""), body.get("api_key", ""), body.get("models")
                    if not all(isinstance(x, str) for x in (name, base_url, key)) or not isinstance(models, list) or not all(isinstance(x, str) for x in models):
                        raise ValueError("连接配置格式无效。")
                    name, base_url, key = name.strip(), base_url.strip(), key.strip()
                    models = list(dict.fromkeys(x.strip() for x in models if x.strip()))
                    if not name or len(name) > 80 or not models or any(len(x) > 128 or any(ord(c) < 32 for c in x) for x in models):
                        raise ValueError("请输入连接名称和至少一个有效的模型 ID。")
                    if base_url:
                        parsed_url = urlparse(base_url)
                        if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname or parsed_url.username or parsed_url.password or any(ord(c) < 32 for c in base_url):
                            raise ValueError("兼容 API 地址格式无效。")
                    key = key or (old.get("api_key", "") if old else "")
                    if len(key) < 8 or any(ord(c) < 32 for c in key) or "xxx" in key.lower():
                        raise ValueError("请填写有效的 API Key。")
                    profiles = body.get("model_profiles", old.get("model_profiles", {}) if old else {})
                    if not isinstance(profiles, dict) or any(not isinstance(k, str) or not isinstance(v, str) or v not in MODEL_PROFILES for k, v in profiles.items()):
                        raise ValueError("模型兼容方式无效。")
                    profiles = {k: v for k, v in profiles.items() if k in models and v != "auto"}
                    item = {"id": provider_id or str(uuid.uuid4()), "name": name, "base_url": base_url, "api_key": key, "models": models, "model_profiles": profiles}
                    if old:
                        data["providers"][data["providers"].index(old)] = item
                    else:
                        data["providers"].append(item)
                    _save_models(data)
                    return self._json(200, {"providers": _public_models(data)})
            match = re.fullmatch(r"/api/models/([a-f0-9-]+)/delete", self.path)
            if match:
                with _lock:
                    data = _read_models()
                    if not any(p["id"] == match.group(1) for p in data["providers"]):
                        raise ValueError("连接不存在。")
                    data["providers"] = [p for p in data["providers"] if p["id"] != match.group(1)]
                    _save_models(data)
                return self._json(200, {"providers": _public_models(data)})
            if self.path == "/api/models/test":
                provider_id, key, base_url, model = (body.get("id", ""), body.get("api_key", ""),
                                                     body.get("base_url", ""), body.get("model", ""))
                if not all(isinstance(v, str) for v in (provider_id, key, base_url, model)):
                    raise ValueError("测试配置格式无效。")
                key, base_url, model = key.strip(), base_url.strip(), model.strip()
                if provider_id:
                    with _lock:
                        old = next((p for p in _read_models()["providers"] if p["id"] == provider_id), None)
                        if not old:
                            raise ValueError("连接不存在，请刷新后重试。")
                        key = key or old.get("api_key", "")
                if len(key) < 8 or any(ord(c) < 32 for c in key) or "xxx" in key.lower():
                    raise ValueError("请填写有效的 API Key。")
                if not model or len(model) > 128 or any(ord(c) < 32 for c in model):
                    raise ValueError("请选择要测试的模型 ID。")
                if base_url:
                    parsed_url = urlparse(base_url)
                    if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname or parsed_url.username or parsed_url.password or any(ord(c) < 32 for c in base_url):
                        raise ValueError("兼容 API 地址格式无效。")
                profile = body.get("profile", "auto")
                if not isinstance(profile, str) or profile not in MODEL_PROFILES:
                    raise ValueError("模型兼容方式无效。")
                snapshot = {"api_key": key, "base_url": base_url, "model": model, "profile": profile}
                client = _client(snapshot).with_options(timeout=30, max_retries=0)
                def describe_error(exc: Exception) -> str:
                    if isinstance(exc, (AuthenticationError, PermissionDeniedError)):
                        return "认证失败或账号无权使用此模型，请检查密钥和账号权限。"
                    if isinstance(exc, (NotFoundError, BadRequestError)):
                        return "服务未接受请求，请检查 API 地址、模型 ID 和兼容方式。"
                    if isinstance(exc, RateLimitError):
                        return "请求受到限制，请检查额度或稍后重试。"
                    if isinstance(exc, (APIConnectionError, APITimeoutError)):
                        return "无法连接模型服务或请求超时，请检查地址和网络。"
                    return "请求失败，请检查连接配置后重试。"
                try:
                    client.messages.create(model=model, max_tokens=64, messages=[{"role": "user", "content": "Reply OK."}])
                except Exception as exc:
                    return self._json(200, {"connection": {"ok": False, "message": describe_error(exc)},
                                            "tool_call": {"ok": None, "message": "基础连接未通过，未测试工具调用。"}})
                probe = {"model": model, "max_tokens": 1024,
                         "messages": [{"role": "user", "content": "Call the compatibility_check tool with result set to ok."}],
                         "tools": [{"name": "compatibility_check", "description": "Return a test result.",
                                    "input_schema": {"type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"]}}],
                         "tool_choice": {"type": "tool", "name": "compatibility_check"}}
                _apply_tool_compatibility(snapshot, probe)
                try:
                    result = client.messages.create(**probe)
                    valid = result.stop_reason != "max_tokens" and any(
                        getattr(b, "type", "") == "tool_use" and getattr(b, "name", "") == "compatibility_check"
                        and isinstance(getattr(b, "input", None), dict) and isinstance(b.input.get("result"), str)
                        and b.input["result"].strip().lower() == "ok" for b in result.content)
                    tool_result = {"ok": valid, "message": "工具调用通过。" if valid else "模型未返回完整的工具结果，请检查兼容方式。"}
                except Exception as exc:
                    tool_result = {"ok": False, "message": describe_error(exc)}
                return self._json(200, {"connection": {"ok": True, "message": "基础连接通过。"}, "tool_call": tool_result})
            match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/model", self.path)
            if match:
                with _lock:
                    selection = body.get("selection")
                    _resolve_model(selection)
                    state = _read_state()
                    session = _find_session(state, match.group(1))
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    session["model_selection"] = {"provider_id": selection["provider_id"], "model": selection["model"]}
                    _save_state(state)
                    return self._json(200, {"session": session})
            if self.path == "/api/import/feishu":
                url = _valid_feishu_doc_url(body.get("url"))
                if not url:
                    return self._json(400, {"error": "请粘贴有效的飞书 docx、wiki 或 Markdown 文件链接。"})
                path_parts = urlparse(url).path.strip("/").split("/")
                file_link = "file" in path_parts[:-1]
                try:
                    if file_link:
                        fetched = _run_feishu_cli(["markdown", "+fetch", "--file-token", path_parts[-1], "--as", "user"])
                        document = fetched.get("data", {})
                        content = document.get("content", "")
                        title = document.get("file_name", "飞书 Markdown 文件")
                    else:
                        fetched = _run_feishu_cli(["docs", "+fetch", "--as", "user", "--doc", url,
                                                   "--doc-format", "markdown"])
                        document = fetched.get("data", {}).get("document", {})
                        content = document.get("content", "")
                        title = document.get("title", "飞书文档")
                except FeishuCliError as exc:
                    return self._json(exc.status, {"error": str(exc), "auth_required": exc.auth_required})
                except (AttributeError, TypeError):
                    return self._json(502, {"error": "飞书文档返回格式无法识别。"})
                if not isinstance(content, str) or not content.strip():
                    return self._json(422, {"error": "文档没有可读取的正文，请检查内容或改用粘贴 PRD。"})
                if len(content) > 200_000:
                    return self._json(413, {"error": "文档内容超过 20 万字符，请先精简 PRD 再导入。"})
                return self._json(200, {"content": content.strip(), "title": title})
            if self.path == "/api/feishu/auth/start":
                try:
                    started = _run_feishu_cli(["auth", "login", "--domain", "docs", "--domain", "drive",
                                               "--domain", "markdown", "--no-wait", "--json"], timeout=30)
                    data = started.get("data", {})
                    verification_url = data.get("verification_uri_complete") or data.get("verification_url")
                    device_code = data.get("device_code")
                    user_code = data.get("user_code")
                    parsed_auth = urlparse(verification_url or "")
                    if (not device_code or parsed_auth.scheme != "https" or not parsed_auth.hostname
                            or parsed_auth.username or parsed_auth.password):
                        return self._json(502, {"error": "飞书未返回有效的登录地址。"})
                    cli = os.getenv("LARK_CLI_PATH") or shutil.which("lark-cli")
                    with tempfile.TemporaryDirectory(prefix="feishu-auth-") as temp_dir:
                        qr_result = subprocess.run([cli, "auth", "qrcode", verification_url,
                                                    "--output", "./auth.png"],
                                                   cwd=temp_dir, capture_output=True, text=True, timeout=15)
                        if qr_result.returncode != 0:
                            return self._json(502, {"error": "无法生成飞书登录二维码，请重试。"})
                        qr_image = base64.b64encode((Path(temp_dir) / "auth.png").read_bytes()).decode("ascii")
                    flow_id = str(uuid.uuid4())
                    with _lock:
                        _feishu_auth_flows[flow_id] = {"device_code": device_code, "created_at": time.monotonic()}
                    return self._json(200, {"flow_id": flow_id, "verification_url": verification_url,
                                            "qr_data_url": "data:image/png;base64," + qr_image,
                                            "user_code": user_code if isinstance(user_code, str) else ""})
                except FeishuCliError as exc:
                    return self._json(exc.status, {"error": str(exc)})
                except (AttributeError, TypeError, OSError, subprocess.TimeoutExpired):
                    return self._json(502, {"error": "飞书登录流程启动失败，请重试。"})
            if self.path == "/api/feishu/auth/complete":
                flow_id = body.get("flow_id")
                with _lock:
                    flow = _feishu_auth_flows.get(flow_id) if isinstance(flow_id, str) else None
                    if flow and time.monotonic() - flow["created_at"] > 600:
                        _feishu_auth_flows.pop(flow_id, None)
                        flow = None
                if not flow:
                    return self._json(410, {"error": "登录确认已过期，请重新连接飞书。"})
                try:
                    _run_feishu_cli(["auth", "login", "--device-code", flow["device_code"], "--json"], timeout=30)
                except FeishuCliError as exc:
                    return self._json(exc.status, {"error": str(exc)})
                with _lock:
                    _feishu_auth_flows.pop(flow_id, None)
                return self._json(200, {"connected": True})
            if self.path == "/api/sessions":
                brief = str(body.get("brief", "")).strip()
                entry_mode = body.get("entry_mode", "idea")
                if entry_mode not in ("idea", "prd"):
                    return self._json(400, {"error": "需求入口类型无效。"})
                selection = body.get("model_selection")
                _resolve_model(selection)
                session = _new_project_session(brief, entry_mode, selection)
                with _lock:
                    state = _read_state()
                    state["sessions"].insert(0, session)
                    _save_state(state)
                return self._json(201, {"session": session})
            match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/teardown/draft", self.path)
            if match:
                draft = body.get("draft")
                if not isinstance(draft, str) or not draft.strip() or len(draft) > 30000:
                    return self._json(400, {"error": "需求草稿不能为空，最多支持 30,000 字。"})
                with _lock:
                    state = _read_state()
                    session = _find_session(state, match.group(1))
                    imported = session.get("teardown_import") if session else None
                    if not imported:
                        return self._json(404, {"error": "项目拆解资料不存在。"})
                    if (session["phase"] != "brief" or session["status"] != "ready"
                            or session.get("discovery", {}).get("started")):
                        return self._json(409, {"error": "需求访谈已开始，请在访谈中调整需求。"})
                    imported["draft"] = session["brief"] = draft.strip()
                    session["updated_at"] = _now()
                    _save_state(state)
                return self._json(200, {"session": session})
            match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/rename", self.path)
            if match:
                title = body.get("title")
                if not isinstance(title, str):
                    return self._json(400, {"error": "项目名称格式无效。"})
                title = title.strip()
                if not title or len(title) > 80 or any(ord(char) < 32 for char in title):
                    return self._json(400, {"error": "项目名称需为 1 至 80 个字符。"})
                with _lock:
                    state = _read_state()
                    session = _find_session(state, match.group(1))
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    session["title"] = title
                    session["updated_at"] = _now()
                    _save_state(state)
                    return self._json(200, {"session": _public_session(session)})
            match = re.fullmatch(r"/api/sessions/([a-f0-9-]+)/delete", self.path)
            if match:
                session_id = match.group(1)
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    if session.get("status") == "running":
                        return self._json(409, {"error": "项目任务仍在运行，请等待完成后再删除。"})
                    output_path = OUTPUT_DIR / session_id
                    if output_path.is_symlink():
                        return self._json(400, {"error": "项目成果路径无效。"})
                    output_folder = output_path.resolve()
                    if output_folder.parent != OUTPUT_DIR.resolve():
                        return self._json(400, {"error": "项目成果路径无效。"})
                    if output_folder.exists():
                        shutil.rmtree(output_folder)
                    state["sessions"] = [item for item in state["sessions"] if item.get("id") != session_id]
                    _save_state(state)
                return self._json(200, {"deleted": True})
            if self.path == "/api/discovery/start":
                session_id = str(body.get("session_id", ""))
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    snapshot = _resolve_model(session.get("model_selection"))
                    discovery = session.setdefault("discovery", _new_discovery(session.get("entry_mode", "idea")))
                    if session["status"] == "running":
                        return self._json(409, {"error": "当前任务仍在运行。"})
                    if discovery.get("status") == "draft":
                        return self._json(409, {"error": "PRD 草稿已生成，可继续修改或确认。"})
                    _invalidate_downstream(session, "brief")
                    session["phase"], session["status"], session["error"] = "brief", "running", ""
                    session["updated_at"] = _now()
                    _save_state(state)
                    prompt = _discovery_context(session)
                operation_id = str(uuid.uuid4())
                with _lock:
                    _operations[operation_id] = {"id": operation_id, "status": "running"}
                threading.Thread(target=_run_job, args=(operation_id, session_id, "brief", prompt, False, "discovery", snapshot), daemon=True).start()
                return self._json(202, {"job_id": operation_id})
            if self.path == "/api/discovery/draft":
                session_id = str(body.get("session_id", ""))
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    discovery = session.get("discovery") or _new_discovery(session.get("entry_mode", "idea"))
                    if session["status"] == "running":
                        return self._json(409, {"error": "访谈回复尚未完成，请稍后整理。"})
                    if not all(key in discovery.get("facts", {}) for key in DISCOVERY_FIELDS):
                        return self._json(409, {"error": "核心需求还未明确，请继续访谈后再整理 PRD。"})
                    text = _build_prd(discovery)
                    discovery["status"] = "draft"
                    discovery["can_draft"] = True
                    discovery["draft_version"] = int(discovery.get("draft_version", 0)) + 1
                    filename = f"prd-draft-v{discovery['draft_version']}.md"
                    artifact_dir = OUTPUT_DIR / session_id
                    artifact_dir.mkdir(parents=True, exist_ok=True)
                    (artifact_dir / filename).write_text(text, encoding="utf-8")
                    result = {"text": text, "artifacts": [filename], "phase": "brief"}
                    session["discovery"] = discovery
                    session["brief"] = text
                    session["phase_results"]["brief"] = result
                    session["phase"], session["status"], session["updated_at"] = "brief", "ready", _now()
                    _save_state(state)
                    return self._json(200, {"session": session})
            if self.path == "/api/discovery/reopen":
                session_id = str(body.get("session_id", ""))
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    if session["status"] == "running":
                        return self._json(409, {"error": "当前任务仍在运行，请完成后再修改需求。"})
                    _invalidate_downstream(session, "brief")
                    discovery = session.setdefault("discovery", _new_discovery(session.get("entry_mode", "idea")))
                    discovery["status"] = "interviewing"
                    discovery["started"] = True
                    discovery["can_draft"] = all(key in discovery.get("facts", {}) for key in DISCOVERY_FIELDS)
                    session["phase"], session["status"], session["error"] = "brief", "ready", ""
                    session["updated_at"] = _now()
                    _save_state(state)
                    return self._json(200, {"session": session})
            if self.path == "/api/chat":
                session_id = str(body.get("session_id", ""))
                message = str(body.get("message", "")).strip()
                if not message:
                    return self._json(400, {"error": "请输入消息。"})
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    if session["status"] == "running":
                        return self._json(409, {"error": "当前任务仍在运行，请等待完成。"})
                    snapshot = _resolve_model(session.get("model_selection"))
                    is_discovery = session.get("phase") == "brief"
                    if is_discovery:
                        _invalidate_downstream(session, "brief")
                        discovery = session.setdefault("discovery", _new_discovery(session.get("entry_mode", "idea")))
                        discovery["status"] = "interviewing"
                        session["phase"] = "brief"
                    session["messages"].append({"role": "user", "content": message, "created_at": _now()})
                    if not is_discovery:
                        session["brief"] = (session.get("brief", "") + "\n" + message).strip()
                    session["status"] = "running"
                    session["error"] = ""
                    session["updated_at"] = _now()
                    _save_state(state)
                    phase = session["phase"]
                    task_mode = "discovery" if is_discovery else "phase"
                    prompt = _discovery_context(session) if is_discovery else (
                        _phase_context(session, phase) + "\n\n" +
                        "\n".join(f"{m['role']}: {m['content']}" for m in session["messages"][-30:]))
                operation_id = str(uuid.uuid4())
                with _lock:
                    _operations[operation_id] = {"id": operation_id, "status": "running"}
                threading.Thread(target=_run_job, args=(operation_id, session_id, phase, prompt, False, task_mode, snapshot), daemon=True).start()
                return self._json(202, {"job_id": operation_id})
            if self.path == "/api/continue":
                session_id = str(body.get("session_id", ""))
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    if session["status"] == "running":
                        return self._json(409, {"error": "当前已有任务运行中。"})
                    snapshot = _resolve_model(session.get("model_selection"))
                    messages = session.get("messages", [])
                    if session["phase"] == "brief" or not messages or messages[-1].get("role") != "assistant":
                        return self._json(409, {"error": "当前没有可续写的阶段回复。"})
                    partial = messages[-1].get("content", "")
                    last_user = next((m.get("content", "") for m in reversed(messages[:-1]) if m.get("role") == "user"), "")
                    phase = session["phase"]
                    session["status"], session["error"] = "running", ""
                    _save_state(state)
                operation_id = str(uuid.uuid4())
                with _lock:
                    _operations[operation_id] = {"id": operation_id, "status": "running"}
                threading.Thread(target=_continue_job, args=(operation_id, session_id, phase, partial, last_user, snapshot), daemon=True).start()
                return self._json(202, {"job_id": operation_id})
            if self.path == "/api/run":
                session_id, phase = str(body.get("session_id", "")), str(body.get("phase", ""))
                if phase not in PHASES:
                    return self._json(400, {"error": "未知的工作阶段。"})
                if phase == "brief":
                    return self._json(409, {"error": "需求阶段请通过访谈收集信息，再整理 PRD 草稿。"})
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    snapshot = _resolve_model(session.get("model_selection"))
                    gates = {"components": "brief", "architecture": "components", "development": "architecture", "ui_design": "development", "frontend": "ui_design", "backend": "development", "verification": "development"}
                    gate = gates.get(phase)
                    if gate and not session["approvals"].get(gate):
                        return self._json(409, {"error": f"请先确认「{PHASE_LABELS[gate]}」阶段。"})
                    if phase == "verification":
                        required = (["frontend", "backend"] if session["generation_scope"] == "fullstack"
                                    else [session["generation_scope"]])
                        missing = [part for part in required if not session["phase_results"].get(part)]
                        if missing:
                            names = "、".join("前端" if p == "frontend" else "后端" for p in missing)
                            return self._json(409, {"error": f"请先完成并验证{names}开发。"})
                    if phase in ("frontend", "backend") and session["generation_scope"] not in ("fullstack", phase):
                        return self._json(409, {"error": "当前生成范围不包含该部分。"})
                    if session["status"] == "running":
                        return self._json(409, {"error": "当前已有任务运行中。"})
                    _invalidate_downstream(session, phase)
                    session["phase"], session["status"], session["error"] = phase, "running", ""
                    session["updated_at"] = _now()
                    _save_state(state)
                    context = _phase_context(session, phase) + "\n请直接完成本阶段并给出可审阅产物。"
                operation_id = str(uuid.uuid4())
                with _lock:
                    _operations[operation_id] = {"id": operation_id, "status": "running"}
                threading.Thread(target=_run_job, args=(operation_id, session_id, phase, context, True, "phase", snapshot), daemon=True).start()
                return self._json(202, {"job_id": operation_id})
            if self.path == "/api/review":
                session_id, phase = str(body.get("session_id", "")), str(body.get("phase", ""))
                if phase not in ("brief", "components", "architecture", "development", "ui_design"):
                    return self._json(400, {"error": "该阶段不支持确认。"})
                with _lock:
                    state = _read_state()
                    session = _find_session(state, session_id)
                    if not session:
                        return self._json(404, {"error": "项目不存在。"})
                    if session["status"] == "running":
                        return self._json(409, {"error": "当前阶段正在运行，完成后再确认。"})
                    prerequisites = {"components": "brief", "architecture": "components", "development": "architecture", "ui_design": "development"}
                    prerequisite = prerequisites.get(phase)
                    if prerequisite and not session["approvals"].get(prerequisite):
                        return self._json(409, {"error": f"请先确认「{PHASE_LABELS[prerequisite]}」阶段。"})
                    if not session["phase_results"].get(phase):
                        return self._json(409, {"error": "请先生成并查看当前阶段成果，再确认。"})
                    if phase == "brief":
                        discovery = session.get("discovery", {})
                        if discovery.get("status") != "draft" or not all(
                                key in discovery.get("facts", {}) for key in DISCOVERY_FIELDS):
                            return self._json(409, {"error": "请完成需求访谈并整理 PRD 草稿后再确认。"})
                        discovery["status"] = "confirmed"
                    if phase == "components":
                        available = {key for key, _label, _description in COMPONENTS}
                        requested = body.get("selected_components", [])
                        if not isinstance(requested, list):
                            return self._json(400, {"error": "组件选择格式无效。"})
                        selected = [x for x in requested if isinstance(x, str) and x in available]
                        if selected != session.get("selected_components", []):
                            current_result = session["phase_results"].get(phase)
                            _invalidate_downstream(session, phase)
                            session["phase_results"][phase] = current_result
                        session["selected_components"] = selected
                    if phase == "development":
                        scope = body.get("generation_scope", "fullstack")
                        if scope not in ("frontend", "backend", "fullstack"):
                            return self._json(400, {"error": "生成范围无效。"})
                        if scope != session.get("generation_scope", "fullstack"):
                            current_result = session["phase_results"].get(phase)
                            _invalidate_downstream(session, phase)
                            session["phase_results"][phase] = current_result
                        session["generation_scope"] = scope
                    session["approvals"][phase] = True
                    next_phase = {"brief": "components", "components": "architecture", "architecture": "development", "development": ("backend" if session.get("generation_scope") == "backend" else "ui_design"), "ui_design": "frontend"}[phase]
                    session["phase"], session["updated_at"] = next_phase, _now()
                    _save_state(state)
                    return self._json(200, {"session": session})
        except EvaluationError as exc:
            return self._json(exc.status, {"error": str(exc), "code": exc.code})
        except (TeardownError, EvalWorkbookError) as exc:
            return self._json(exc.status, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            return self._json(400, {"error": str(exc)})
        self._json(404, {"error": "接口不存在。"})


if __name__ == "__main__":
    if HOST != "127.0.0.1":
        raise RuntimeError("本地工作台必须绑定到 127.0.0.1。")
    _recover_interrupted_sessions()
    teardowns.recover()
    eval_workbooks.recover()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Nexus 工作台已启动：http://{HOST}:{PORT}")
    server.serve_forever()
