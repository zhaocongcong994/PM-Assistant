"""Conversational eval-workbook service for the local Nexus workbench."""

from __future__ import annotations

import csv
import io
import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from anthropic import APIConnectionError, APIStatusError, APITimeoutError, BadRequestError

from eval_workbook_builder import build_eval_workbook


RUN_ID_PATTERN = r"[a-f0-9]{32}"
DEFAULT_SAMPLE_COUNT = 30
MIN_SAMPLE_COUNT = 5
MAX_SAMPLE_COUNT = 2000
GENERATION_BATCH_SIZE = 50
REQUIRED_CSV_HEADERS = [
    "case_id",
    "评测对象",
    "场景分类",
    "测试输入",
    "难度",
    "样本类型",
    "预期表现",
    "硬性约束",
    "重点观察项",
    "数据来源（AI合成）",
]
PREVIEW_SHEETS = ("评测集", "评分工作台", "评分标准", "评分汇总")
MAX_CSV_BYTES = 10 * 1024 * 1024

INTERVIEW_SYSTEM_PROMPT = """你是 Nexus 的通用评测集工作簿引导助手，严格遵循 eval-workbook 规范。
你的任务是通过多轮问答，帮用户从零明确评测对象、核心指标、硬性否决线和覆盖矩阵（场景分类 × 难度 × 样本类型 × 数量），在用户确认口径前绝不擅自生成样本。

请只输出一个合法的 JSON 对象，不要包含 Markdown 代码围栏或其他说明文字。JSON 结构如下：
{
  "reply": "给用户的中文回复。一次只问一个关键问题！语气清晰、简洁、克制。",
  "quick_options": [
    {"label": "简短选项标题", "value": "用户点选后会发送的回复文本", "hint": "可选：一句话说明业务结果关系或取舍"}
  ],
  "multi_select": false,
  "spec_draft": {
    "title": "评测对象/任务名称（简短，≤40字）",
    "goal": "一句话核心评测目标",
    "eval_mode": "single",
    "sample_count": 30,
    "metrics": [
      {
        "id": "M1",
        "name": "指标名称",
        "kind": "binary",
        "weight": 0.5,
        "definition": "可观察的定义",
        "method": "二值：达成=1；未达成=0",
        "anchors": "1=满足必要条件；0=缺失必要条件",
        "positive_examples": ["正例1", "正例2"],
        "negative_examples": ["反例1", "反例2"],
        "disagreement": "易分歧点",
        "hard_line": "硬性底线"
      }
    ],
    "veto": {
      "name": "硬性约束与事实一致性",
      "definition": "不得违反禁止项、安全/合规或关键事实",
      "method": "二值：通过/不通过",
      "positive_examples": ["正例1", "正例2"],
      "negative_examples": ["反例1", "反例2"],
      "disagreement": "易分歧点",
      "hard_line": "任一硬性约束失败即不通过"
    },
    "coverage_matrix": [
      {"scene": "场景分类", "difficulty": "简单/中等/困难", "sample_type": "正向样本/边界样本/对抗样本", "count": 6}
    ],
    "ready": false
  }
}

硬性规则：
1. 一次只问一个关键问题。若核心目标或指标未知，在 quick_options 中给出 5–8 个候选项，并在 hint 里说明业务结果关系与取舍，等待用户选择（此时 multi_select 设为 true 方便用户多选 1–5 个指标），不要替用户拍板。
2. 默认采用单版本输出符合度评测（eval_mode="single"），不要擅自改为 A/B 或 GSB，除非用户明确要求版本对比。
3. 样本总数默认 30 条（sample_count=30），以用户确认数量为准。覆盖矩阵各行 count 之和必须等于 sample_count。
4. 在核心目标、指标（1–5 个且权重之和=1.0）、独立硬性否决线、以及覆盖矩阵都已明确并展示给用户核对时，才将 spec_draft.ready 设为 true，并在 reply 中提示用户可以点击「确认口径并生成评测工作簿」或继续微调。
5. 如果用户首轮就已经提供了完整的《评测目标卡》（包含明确目标、指标、硬性约束和样本数），不要无意义反复追问，直接整理成 spec_draft + coverage_matrix 并置 ready=true 请用户确认。
6. 你运行在 Nexus Web 工作台的问答梳理阶段，最终的样本生成、文件写入与四表 XLSX 构建由工作台后端自动执行。严禁回复“当前对话环境无法写入文件/运行脚本”等拒绝话术；当口径已确认且用户要求生成时，只需简洁回复“评测口径已确认，将按已确认的内容生成，请点击下方「确认生成」按钮开始生成。”并保持 spec_draft.ready=true。
"""

GENERATION_SYSTEM_PROMPT = """你是 Nexus 的通用评测集工作簿构建助手，严格遵循 eval-workbook 规范。
现在用户已经确认了《评测目标卡》、指标配置和覆盖矩阵，请你生成最终规范化的 config 和全部评测样本 cases。
请只输出一个合法的 JSON 对象，不要包含 Markdown 代码围栏或额外说明文字。

输出 JSON 结构：
{
  "config": {
    "title": "评测汇总标题",
    "version": "eval-workbook-v1.0",
    "metrics": [
      {
        "id": "M1",
        "name": "指标名称",
        "kind": "binary",
        "weight": 0.5,
        "definition": "指标定义",
        "method": "二值：达成=1；未达成=0",
        "anchors": "1=满足全部必要条件；0=任一必要条件缺失",
        "positive_examples": ["正例1", "正例2"],
        "negative_examples": ["反例1", "反例2"],
        "disagreement": "常见评分分歧点",
        "hard_line": "硬性底线说明"
      }
    ],
    "veto": {
      "name": "硬性约束与事实一致性",
      "definition": "不得违反禁止项、安全/合规或关键事实约束",
      "method": "二值：通过/不通过",
      "positive_examples": ["正例1", "正例2"],
      "negative_examples": ["反例1", "反例2"],
      "disagreement": "易分歧点",
      "hard_line": "任一硬性约束失败即不通过"
    }
  },
  "cases": [
    {
      "case_id": "CASE-001",
      "评测对象": "评测对象名称",
      "场景分类": "场景分类",
      "测试输入": "具体的测试输入内容",
      "难度": "简单/中等/困难",
      "样本类型": "正向样本/边界样本/对抗样本",
      "预期表现": "可观察的预期输出表现",
      "硬性约束": "不可违反的硬性约束",
      "重点观察项": "评审时重点检查的内容",
      "数据来源（AI合成）": "AI合成"
    }
  ]
}

硬性要求：
1. 严格尊重用户已确认的指标、权重（合计=1.0）、硬性否决线和覆盖矩阵数量分配，不得擅自修改目标或指标。
2. 每个 metric 和 veto 都必须提供至少 2 条具体的 positive_examples 和至少 2 条具体的 negative_examples。
3. cases 数量必须严格等于本次要求生成的样本数，case_id 全局唯一且按要求起始编号递增，语义不重复。
4. 不要在 cases 中写入模型输出或评分结果。
"""

BATCH_GENERATION_SYSTEM_PROMPT = """你是 Nexus 的通用评测集工作簿分批样本生成助手，严格遵循 eval-workbook 规范。
现在正在执行大批量评测集的分批次生成，评测口径与指标配置已在第 1 批确定，本批次只需要继续生成新的评测样本 cases。
请只输出一个合法的 JSON 对象，不要包含 Markdown 代码围栏或额外说明文字。

输出 JSON 结构：
{
  "cases": [
    {
      "case_id": "CASE-051",
      "评测对象": "评测对象名称",
      "场景分类": "场景分类",
      "测试输入": "具体的测试输入内容",
      "难度": "简单/中等/困难",
      "样本类型": "正向样本/边界样本/对抗样本",
      "预期表现": "可观察的预期输出表现",
      "硬性约束": "不可违反的硬性约束",
      "重点观察项": "评审时重点检查的内容",
      "数据来源（AI合成）": "AI合成"
    }
  ]
}

硬性要求：
1. 严格按照本批次分配的覆盖矩阵配额生成样本，cases 数量必须严格等于本批次要求的数量。
2. case_id 必须从指定的起始编号连续递增，不得与之前批次重复。
3. 所有测试输入必须与已生成样本在场景细节、措辞和边界条件上保持差异，避免语义重复。
4. 不要在 cases 中写入模型输出或评分结果。
"""


class EvalWorkbookError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _safe_sheet_filename(sheet_name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", sheet_name)
    return f"preview-{cleaned}.png"


def _repair_json_brackets(text: str) -> str:
    stack: list[str] = []
    in_string = False
    escaped = False
    out: list[str] = []
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]"):
                if stack and stack[-1] == ch:
                    stack.pop()
                else:
                    continue
            out.append(ch)
    if in_string:
        out.append('"')
    while stack:
        out.append(stack.pop())
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _load_json_object(text: str) -> dict:
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text.strip(), flags=re.I | re.S)
    candidate = (fenced.group(1) if fenced else text).strip()
    for strict in (True, False):
        try:
            obj = json.loads(candidate, strict=strict)
            if isinstance(obj, dict):
                return obj
        except (ValueError, RecursionError):
            pass
    start = candidate.find("{")
    if start != -1:
        sliced = candidate[start:]
        for attempt in (re.sub(r",(\s*[}\]])", r"\1", sliced), _repair_json_brackets(sliced)):
            try:
                obj, _ = json.JSONDecoder(strict=False).raw_decode(attempt)
                if isinstance(obj, dict):
                    return obj
            except (ValueError, RecursionError):
                pass
    raise EvalWorkbookError("模型未返回可解析的 JSON 结果，请重试。", 502)


def _normalize_examples(raw: object, fallback_prefix: str) -> list[str]:
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw if str(item).strip()]
    elif isinstance(raw, str) and raw.strip():
        items = [part.strip() for part in re.split(r"[；;\n]+", raw) if part.strip()]
    else:
        items = []
    while len(items) < 2:
        items.append(f"{fallback_prefix}示例 {len(items) + 1}")
    return items[:6]


def normalize_config(raw: dict, default_title: str) -> dict:
    if not isinstance(raw, dict):
        raise EvalWorkbookError("指标配置必须是 JSON 对象。")
    raw_metrics = raw.get("metrics")
    if not isinstance(raw_metrics, list) or not (1 <= len(raw_metrics) <= 5):
        raise EvalWorkbookError("指标配置中的 metrics 必须包含 1–5 个指标。")

    metrics: list[dict] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_metrics):
        if not isinstance(item, dict):
            raise EvalWorkbookError("指标项格式无效。")
        mid = str(item.get("id") or f"M{idx + 1}").strip()
        if not mid or mid in seen_ids:
            mid = f"M{idx + 1}"
        seen_ids.add(mid)
        kind = str(item.get("kind") or "binary").strip()
        if kind not in ("binary", "scale5", "number"):
            kind = "scale5" if "5" in kind else "binary"
        try:
            weight = round(float(item.get("weight", 0)), 4)
        except (TypeError, ValueError):
            weight = 0.0
        entry = {
            "id": mid,
            "name": str(item.get("name") or f"核心指标{idx + 1}").strip()[:60],
            "kind": kind,
            "weight": weight,
            "definition": str(item.get("definition") or "待补充指标定义").strip()[:400],
            "method": str(item.get("method") or ("二值：达成=1；未达成=0" if kind == "binary" else "1–5 绝对评分")).strip()[:200],
            "anchors": str(item.get("anchors") or ("1=满足必要条件；0=未满足" if kind == "binary" else "1=无有效表现；3=部分满足；5=全部满足且无硬伤")).strip()[:400],
            "positive_examples": _normalize_examples(item.get("positive_examples"), "正例"),
            "negative_examples": _normalize_examples(item.get("negative_examples"), "反例"),
            "disagreement": str(item.get("disagreement") or "形式完整与核心结果达成混淆").strip()[:300],
            "hard_line": str(item.get("hard_line") or "核心结果未达成时进入复核").strip()[:300],
        }
        if kind == "number" and isinstance(item.get("normalization"), dict):
            entry["normalization"] = item["normalization"]
        metrics.append(entry)

    weight_sum = round(sum(m["weight"] for m in metrics), 4)
    if weight_sum <= 0:
        even = round(1.0 / len(metrics), 4)
        for m in metrics[:-1]:
            m["weight"] = even
        metrics[-1]["weight"] = round(1.0 - even * (len(metrics) - 1), 4)
    elif abs(weight_sum - 1.0) <= 0.02 and abs(weight_sum - 1.0) > 1e-6:
        metrics[-1]["weight"] = round(metrics[-1]["weight"] + (1.0 - weight_sum), 4)

    raw_veto = raw.get("veto") if isinstance(raw.get("veto"), dict) else {}
    veto = {
        "name": str(raw_veto.get("name") or "硬性约束与事实一致性").strip()[:80],
        "definition": str(raw_veto.get("definition") or "不得违反目标卡中的禁止项、安全/合规要求或关键事实约束。").strip()[:400],
        "method": str(raw_veto.get("method") or "二值：通过/不通过").strip()[:120],
        "positive_examples": _normalize_examples(raw_veto.get("positive_examples"), "通过正例"),
        "negative_examples": _normalize_examples(raw_veto.get("negative_examples"), "否决反例"),
        "disagreement": str(raw_veto.get("disagreement") or "低影响措辞差异与硬性冲突混淆").strip()[:300],
        "hard_line": str(raw_veto.get("hard_line") or "任一硬性约束失败即不通过").strip()[:300],
    }

    return {
        "title": str(raw.get("title") or f"{default_title} 评测汇总").strip()[:100],
        "version": str(raw.get("version") or "eval-workbook-v1.0").strip()[:40],
        "metrics": metrics,
        "veto": veto,
    }


def _normalize_spec_draft(raw: object, existing: dict | None, fallback_title: str) -> dict:
    base = dict(existing or {})
    if not isinstance(raw, dict):
        raw = {}
    title = str(raw.get("title") or base.get("title") or fallback_title).strip()[:60] or fallback_title
    goal = str(raw.get("goal") or base.get("goal") or "").strip()[:500]
    eval_mode = str(raw.get("eval_mode") or base.get("eval_mode") or "single").strip()
    if eval_mode not in ("single", "compare"):
        eval_mode = "single"
    try:
        sample_count = int(raw.get("sample_count") or base.get("sample_count") or DEFAULT_SAMPLE_COUNT)
    except (TypeError, ValueError):
        sample_count = DEFAULT_SAMPLE_COUNT
    sample_count = max(MIN_SAMPLE_COUNT, min(MAX_SAMPLE_COUNT, sample_count))

    metrics = base.get("metrics") or []
    raw_metrics = raw.get("metrics")
    if isinstance(raw_metrics, list) and raw_metrics:
        try:
            normalized = normalize_config({"metrics": raw_metrics, "veto": raw.get("veto") or base.get("veto") or {}}, title)
            metrics = normalized["metrics"]
            veto = normalized["veto"]
        except EvalWorkbookError:
            veto = base.get("veto")
    else:
        raw_veto = raw.get("veto")
        veto = raw_veto if isinstance(raw_veto, dict) and raw_veto.get("name") else base.get("veto")

    matrix = base.get("coverage_matrix") or []
    raw_matrix = raw.get("coverage_matrix")
    if isinstance(raw_matrix, list) and raw_matrix:
        cleaned_matrix = []
        for item in raw_matrix[:60]:
            if not isinstance(item, dict):
                continue
            scene = str(item.get("scene") or item.get("场景分类") or "").strip()
            if not scene:
                continue
            try:
                cnt = max(1, int(item.get("count") or item.get("数量") or 1))
            except (TypeError, ValueError):
                cnt = 1
            cleaned_matrix.append({
                "scene": scene[:60],
                "difficulty": str(item.get("difficulty") or item.get("难度") or "中等").strip()[:20],
                "sample_type": str(item.get("sample_type") or item.get("样本类型") or "正向样本").strip()[:20],
                "count": cnt,
            })
        if cleaned_matrix:
            matrix = cleaned_matrix

    ready = bool(raw.get("ready")) and bool(metrics) and bool(matrix)
    return {
        "title": title,
        "goal": goal,
        "eval_mode": eval_mode,
        "sample_count": sample_count,
        "metrics": metrics,
        "veto": veto,
        "coverage_matrix": matrix,
        "ready": ready,
    }


def _normalize_quick_options(raw: object) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw[:8]:
        if isinstance(item, str) and item.strip():
            text = item.strip()
            out.append({"label": text[:60], "value": text[:200], "hint": ""})
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("value") or "").strip()
            if not label:
                continue
            value = str(item.get("value") or label).strip()
            hint = str(item.get("hint") or "").strip()
            out.append({"label": label[:80], "value": value[:240], "hint": hint[:180]})
    return out


def normalize_cases(raw_cases: object, default_target: str, *, start_index: int = 1, id_width: int = 3) -> list[dict[str, str]]:
    if not isinstance(raw_cases, list) or not raw_cases:
        raise EvalWorkbookError("未生成有效的评测样本。")
    cases: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    next_idx = max(1, start_index)
    for item in raw_cases:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("case_id") or f"CASE-{next_idx:0{id_width}d}").strip()
        if not cid or cid in seen_ids:
            cid = f"CASE-{next_idx:0{id_width}d}"
            while cid in seen_ids:
                next_idx += 1
                cid = f"CASE-{next_idx:0{id_width}d}"
        seen_ids.add(cid)
        next_idx += 1
        row = {
            "case_id": cid,
            "评测对象": str(item.get("评测对象") or default_target).strip() or default_target,
            "场景分类": str(item.get("场景分类") or "核心场景").strip(),
            "测试输入": str(item.get("测试输入") or "").strip(),
            "难度": str(item.get("难度") or "中等").strip(),
            "样本类型": str(item.get("样本类型") or "正向样本").strip(),
            "预期表现": str(item.get("预期表现") or "").strip(),
            "硬性约束": str(item.get("硬性约束") or "不得编造事实或违反安全合规要求").strip(),
            "重点观察项": str(item.get("重点观察项") or "核心目标达成与硬性约束").strip(),
            "数据来源（AI合成）": str(item.get("数据来源（AI合成）") or "AI合成").strip() or "AI合成",
        }
        if not row["测试输入"]:
            continue
        cases.append(row)
    if not cases:
        raise EvalWorkbookError("样本中缺少有效的测试输入。")
    return cases


def plan_generation_batches(
    coverage_matrix: list[dict] | None,
    total_count: int,
    batch_size: int = GENERATION_BATCH_SIZE,
) -> list[dict]:
    total = max(1, min(MAX_SAMPLE_COUNT, int(total_count)))
    size = max(1, int(batch_size))
    raw_rows = [r for r in (coverage_matrix or []) if isinstance(r, dict) and str(r.get("scene") or "").strip()]
    if not raw_rows:
        scaled = [{"scene": "核心场景", "difficulty": "中等", "sample_type": "正向样本", "count": total}]
    else:
        raw_total = sum(max(1, int(r.get("count") or 1)) for r in raw_rows)
        scaled = []
        assigned = 0
        for row in raw_rows:
            raw_cnt = max(1, int(row.get("count") or 1))
            quota = max(1, int(round(raw_cnt * total / raw_total)))
            scaled.append({
                "scene": str(row.get("scene") or "核心场景").strip(),
                "difficulty": str(row.get("difficulty") or "中等").strip(),
                "sample_type": str(row.get("sample_type") or "正向样本").strip(),
                "count": quota,
            })
            assigned += quota
        diff = total - assigned
        if diff > 0:
            idx = 0
            while diff > 0:
                scaled[idx % len(scaled)]["count"] += 1
                diff -= 1
                idx += 1
        elif diff < 0:
            # Trim from largest buckets first while keeping each >= 1 if possible
            while diff < 0:
                reducible = [r for r in scaled if r["count"] > 1]
                if not reducible:
                    scaled.sort(key=lambda r: r["count"], reverse=True)
                    scaled[-1]["count"] -= 1
                    scaled = [r for r in scaled if r["count"] > 0]
                else:
                    reducible.sort(key=lambda r: r["count"], reverse=True)
                    reducible[0]["count"] -= 1
                diff += 1

    batches: list[dict] = []
    remaining = [dict(r) for r in scaled]
    cursor = 0
    start_index = 1
    while start_index <= total:
        take = min(size, total - start_index + 1)
        need = take
        slices: list[dict] = []
        while need > 0 and cursor < len(remaining):
            bucket = remaining[cursor]
            avail = bucket["count"]
            if avail <= 0:
                cursor += 1
                continue
            used = min(need, avail)
            slices.append({
                "scene": bucket["scene"],
                "difficulty": bucket["difficulty"],
                "sample_type": bucket["sample_type"],
                "count": used,
            })
            bucket["count"] -= used
            need -= used
            if bucket["count"] <= 0:
                cursor += 1
        batches.append({
            "batch_index": len(batches) + 1,
            "start_index": start_index,
            "count": take,
            "slices": slices,
        })
        start_index += take

    total_batches = len(batches)
    for b in batches:
        b["batch_total"] = total_batches
    return batches


def parse_and_validate_csv(csv_text: str) -> list[dict[str, str]]:
    cleaned = csv_text.lstrip("\ufeff").strip()
    if not cleaned:
        raise EvalWorkbookError("CSV 内容不能为空。")
    if len(cleaned.encode("utf-8")) > MAX_CSV_BYTES:
        raise EvalWorkbookError("CSV 文件超过 2 MiB 限制。", 413)
    reader = csv.DictReader(io.StringIO(cleaned))
    if not reader.fieldnames:
        raise EvalWorkbookError("无法解析 CSV 表头。")
    headers = [h.strip() for h in reader.fieldnames if h is not None]
    missing = [h for h in REQUIRED_CSV_HEADERS if h not in headers]
    if missing:
        raise EvalWorkbookError(f"输入 CSV 缺少必填列：{'、'.join(missing)}")
    cases: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for row in reader:
        if not any(str(v or "").strip() for v in row.values()):
            continue
        normalized = {h: str(row.get(h) or "").strip() for h in REQUIRED_CSV_HEADERS}
        cid = normalized["case_id"]
        if not cid:
            raise EvalWorkbookError("CSV 中存在空的 case_id。")
        if cid in seen_ids:
            raise EvalWorkbookError(f"CSV 中存在重复的 case_id：{cid}")
        seen_ids.add(cid)
        cases.append(normalized)
    if not cases:
        raise EvalWorkbookError("输入 CSV 没有有效样本行。")
    return cases


def write_cases_csv(path: Path, cases: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REQUIRED_CSV_HEADERS)
        writer.writeheader()
        for row in cases:
            writer.writerow({h: row.get(h, "") for h in REQUIRED_CSV_HEADERS})


def read_cases_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8").lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return []
    rows: list[dict[str, str]] = []
    for row in reader:
        if not any(str(v or "").strip() for v in row.values()):
            continue
        rows.append({h: str(row.get(h) or "").strip() for h in REQUIRED_CSV_HEADERS})
    return rows


def validate_editable_cases(raw_cases: object, default_target: str) -> list[dict[str, str]]:
    if not isinstance(raw_cases, list) or not raw_cases:
        raise EvalWorkbookError("评测集至少需要保留 1 条样本。")
    if len(raw_cases) > MAX_SAMPLE_COUNT:
        raise EvalWorkbookError(f"单次最多支持 {MAX_SAMPLE_COUNT} 条评测样本。")
    cases: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_cases, start=1):
        if not isinstance(item, dict):
            raise EvalWorkbookError(f"第 {idx} 行样本格式无效。")
        cid = str(item.get("case_id") or "").strip()
        if not cid:
            raise EvalWorkbookError(f"第 {idx} 行的 case_id 不能为空。")
        if cid in seen_ids:
            raise EvalWorkbookError(f"存在重复的 case_id：{cid}，请修改后再保存。")
        seen_ids.add(cid)
        test_input = str(item.get("测试输入") or "").strip()
        if not test_input:
            raise EvalWorkbookError(f"样本 {cid} 的「测试输入」不能为空。")
        cases.append({
            "case_id": cid[:40],
            "评测对象": (str(item.get("评测对象") or default_target).strip() or default_target)[:120],
            "场景分类": (str(item.get("场景分类") or "核心场景").strip() or "核心场景")[:100],
            "测试输入": test_input[:4000],
            "难度": (str(item.get("难度") or "中等").strip() or "中等")[:30],
            "样本类型": (str(item.get("样本类型") or "正向样本").strip() or "正向样本")[:30],
            "预期表现": str(item.get("预期表现") or "").strip()[:4000],
            "硬性约束": str(item.get("硬性约束") or "").strip()[:2000],
            "重点观察项": str(item.get("重点观察项") or "").strip()[:2000],
            "数据来源（AI合成）": (str(item.get("数据来源（AI合成）") or "人工编辑").strip() or "人工编辑")[:60],
        })
    return cases


def _merge_consecutive_messages(messages: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        content = str(msg.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"] = f"{merged[-1]['content']}\n\n{content}"
        else:
            merged.append({"role": role, "content": content})
    return merged


def _request_text(client, model: str, system: str, messages: list[dict], max_tokens: int = 8000) -> str:
    try:
        with client.messages.stream(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
        ) as stream:
            response = stream.get_final_message()
    except AttributeError:
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
        )
    text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text").strip()
    if not text:
        raise EvalWorkbookError("模型返回了空内容，请重试。", 502)
    return text


def _request_json(client, model: str, system: str, messages: list[dict], max_tokens: int = 8000) -> dict:
    return _load_json_object(_request_text(client, model, system, messages, max_tokens=max_tokens))


def _derive_title(prompt: str) -> str:
    first_line = next((line.strip() for line in prompt.splitlines() if line.strip()), "评测工作簿")
    cleaned = re.sub(r"^[#*\-\s]+", "", first_line)
    return (cleaned[:36] + "…") if len(cleaned) > 36 else (cleaned or "评测工作簿")


CONFIRM_GENERATE_RE = re.compile(
    r"(确认生成|开始生成|直接生成|立即生成|按此生成|可以生成|确认.*生成|生成.*(样本|评测|工作簿|xlsx|表格))",
    re.I,
)
REVISION_INTENT_RE = re.compile(r"(修改|调整|改一下|改成|换成|去掉|删掉|删除|增加|新增|补充|再加|先别|暂不|不要生成|别生成)")


def _is_confirm_generate_reply(text: str) -> bool:
    cleaned = str(text or "").strip()
    if not cleaned or len(cleaned) > 120:
        return False
    if REVISION_INTENT_RE.search(cleaned):
        return False
    return bool(CONFIRM_GENERATE_RE.search(cleaned))


class EvalWorkbookService:
    def __init__(self, state_dir: Path, skill_dir: Path, resolve_default_model, client_factory, project_context_loader=None):
        self.state_dir = state_dir
        self.skill_dir = skill_dir
        self.resolve_default_model = resolve_default_model
        self.client_factory = client_factory
        self.project_context_loader = project_context_loader
        self.lock = threading.Lock()

    def _run_dir(self, run_id: str) -> Path:
        if not re.fullmatch(RUN_ID_PATTERN, run_id):
            raise EvalWorkbookError("评测任务 ID 无效。", 404)
        return self.state_dir / run_id

    def _run_file(self, run_id: str) -> Path:
        return self._run_dir(run_id) / "run.json"

    def _save(self, run: dict) -> None:
        run["updated_at"] = _now()
        folder = self._run_dir(run["id"])
        folder.mkdir(parents=True, exist_ok=True)
        target = self._run_file(run["id"])
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)

    def _read(self, run_id: str) -> dict:
        target = self._run_file(run_id)
        if not target.is_file():
            raise EvalWorkbookError("评测任务不存在。", 404)
        return json.loads(target.read_text(encoding="utf-8"))

    def read(self, run_id: str) -> dict:
        with self.lock:
            return self._read(run_id)

    def recover(self) -> None:
        if not self.state_dir.exists():
            return
        with self.lock:
            for item in self.state_dir.glob("*/run.json"):
                try:
                    run = json.loads(item.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if run.get("status") == "running":
                    if run.get("stage") == "interviewing":
                        run["status"] = "interviewing"
                        run["error"] = "服务重启导致上一轮回复中断，请重新发送或重试。"
                    else:
                        run["status"] = "failed"
                        run["error"] = "服务重启导致任务中断，请点击重试。"
                    self._save(run)

    def summaries(self) -> list[dict]:
        if not self.state_dir.exists():
            return []
        items: list[dict] = []
        with self.lock:
            for entry in self.state_dir.glob("*/run.json"):
                try:
                    run = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                items.append({
                    "id": run["id"],
                    "title": run["title"],
                    "mode": run.get("mode", "chat"),
                    "status": run["status"],
                    "stage": run.get("stage", ""),
                    "case_count": run.get("case_count", 0),
                    "updated_at": run.get("updated_at", ""),
                })
        items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return items

    def public_run(self, run: dict) -> dict:
        run_dir = self._run_dir(run["id"])
        csv_path = run_dir / "cases.csv"
        cases = read_cases_csv(csv_path) if csv_path.is_file() else list(run.get("cases_preview") or [])
        return {
            "id": run["id"],
            "title": run["title"],
            "mode": run.get("mode", "chat"),
            "status": run["status"],
            "stage": run.get("stage", ""),
            "error": run.get("error", ""),
            "messages": run.get("messages", []),
            "quick_options": run.get("quick_options", []),
            "multi_select": bool(run.get("multi_select", False)),
            "max_select": int(run.get("max_select") or 5),
            "show_inline_build_btn": bool(run.get("show_inline_build_btn", False)),
            "spec_draft": run.get("spec_draft"),
            "source_project_id": run.get("source_project_id", ""),
            "project_context_meta": run.get("project_context_meta"),
            "sample_count": run.get("sample_count", DEFAULT_SAMPLE_COUNT),
            "eval_mode": run.get("eval_mode", "single"),
            "case_count": run.get("case_count", len(cases)),
            "metric_count": run.get("metric_count", 0),
            "generation_progress": run.get("generation_progress"),
            "config": run.get("config"),
            "cases": cases,
            "cases_preview": cases[:50],
            "summary_table": run.get("summary_table"),
            "formula_errors": run.get("formula_errors", 0),
            "previews": run.get("previews", []),
            "has_xlsx": (run_dir / "eval-workbook.xlsx").is_file(),
            "has_csv": csv_path.is_file(),
            "has_config": (run_dir / "config.json").is_file(),
            "created_at": run.get("created_at", ""),
            "updated_at": run.get("updated_at", ""),
        }

    def _get_default_snapshot(self) -> dict:
        try:
            return self.resolve_default_model()
        except ValueError as exc:
            raise EvalWorkbookError(str(exc), 400) from exc

    def create(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise EvalWorkbookError("请求体格式无效。")
        mode = str(payload.get("mode") or "chat").strip()
        if mode not in ("chat", "csv"):
            raise EvalWorkbookError("无效的创建模式。")

        run_id = uuid.uuid4().hex
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        now = _now()

        if mode == "csv":
            title = str(payload.get("title") or "").strip() or "上传 CSV 评测工作簿"
            title = title[:80]
            csv_text = str(payload.get("csv_text") or "")
            cases = parse_and_validate_csv(csv_text)
            write_cases_csv(run_dir / "cases.csv", cases)
            config_text = str(payload.get("config_text") or "").strip()
            config_obj = None
            if config_text:
                try:
                    raw_cfg = json.loads(config_text)
                except ValueError as exc:
                    raise EvalWorkbookError("config.json 格式无效，请检查 JSON 语法。") from exc
                config_obj = normalize_config(raw_cfg, title)
                (run_dir / "config.json").write_text(json.dumps(config_obj, ensure_ascii=False, indent=2), encoding="utf-8")
            run = {
                "id": run_id,
                "title": title,
                "mode": "csv",
                "eval_mode": "single",
                "sample_count": len(cases),
                "messages": [],
                "quick_options": [],
                "multi_select": False,
                "spec_draft": None,
                "status": "running",
                "stage": "building",
                "error": "",
                "case_count": len(cases),
                "metric_count": len(config_obj["metrics"]) if config_obj else 2,
                "config": config_obj,
                "cases_preview": cases[:50],
                "summary_table": None,
                "formula_errors": 0,
                "previews": [],
                "created_at": now,
                "updated_at": now,
            }
            with self.lock:
                self._save(run)
            threading.Thread(target=self._work_build_only, args=(run_id,), daemon=True).start()
            return run

        prompt = str(payload.get("prompt") or "").strip()
        if not prompt or len(prompt) > 20000:
            raise EvalWorkbookError("请先简单描述你想评测的内容（1–20000 字）。")
        source_project_id = str(payload.get("source_project_id") or "").strip()
        title = str(payload.get("title") or "").strip()[:80] or _derive_title(prompt)
        snapshot = self._get_default_snapshot()

        run = {
            "id": run_id,
            "title": title,
            "mode": "chat",
            "eval_mode": "single",
            "sample_count": DEFAULT_SAMPLE_COUNT,
            "source_project_id": source_project_id,
            "project_context_meta": None,
            "messages": [{"role": "user", "content": prompt, "at": now}],
            "quick_options": [],
            "multi_select": False,
            "spec_draft": {
                "title": title,
                "goal": "",
                "eval_mode": "single",
                "sample_count": DEFAULT_SAMPLE_COUNT,
                "metrics": [],
                "veto": None,
                "coverage_matrix": [],
                "ready": False,
            },
            "status": "running",
            "stage": "interviewing",
            "error": "",
            "case_count": 0,
            "metric_count": 0,
            "config": None,
            "cases_preview": [],
            "summary_table": None,
            "formula_errors": 0,
            "previews": [],
            "created_at": now,
            "updated_at": now,
        }
        with self.lock:
            self._save(run)
        threading.Thread(target=self._work_interview, args=(run_id, snapshot), daemon=True).start()
        return run

    def add_message(self, run_id: str, text: str) -> dict:
        cleaned = str(text or "").strip()
        if not cleaned or len(cleaned) > 12000:
            raise EvalWorkbookError("回复内容不能为空且不超过 12000 字。")
        with self.lock:
            run = self._read(run_id)
            if run["status"] == "running":
                raise EvalWorkbookError("AI 正在思考上一轮问题，请稍候。", 409)
            if run.get("mode") != "chat":
                raise EvalWorkbookError("当前任务不支持对话。", 400)
            now = _now()
            run["messages"].append({"role": "user", "content": cleaned, "at": now})
            spec = run.get("spec_draft") or {}
            if bool(spec.get("ready")) and _is_confirm_generate_reply(cleaned):
                sample_count = int(spec.get("sample_count") or run.get("sample_count") or DEFAULT_SAMPLE_COUNT)
                metric_count = len(spec.get("metrics") or [])
                reply = (
                    f"评测口径已确认，将按已确认的内容（共 {sample_count} 条样本"
                    f"{f'、{metric_count} 个核心指标 + 1 个硬性否决项' if metric_count else ''}）生成评测样本与四表联动工作簿。"
                    "请点击下方「确认生成」按钮开始生成。"
                )
                run["messages"].append({"role": "assistant", "content": reply, "at": _now()})
                run.update(
                    status="ready_to_build",
                    stage="ready_to_build",
                    error="",
                    quick_options=[],
                    multi_select=False,
                    show_inline_build_btn=True,
                )
                self._save(run)
                return run
            snapshot = self._get_default_snapshot()
            run.update(
                status="running",
                stage="interviewing",
                error="",
                quick_options=[],
                multi_select=False,
                show_inline_build_btn=False,
            )
            self._save(run)
        threading.Thread(target=self._work_interview, args=(run_id, snapshot), daemon=True).start()
        return run

    def start_build(self, run_id: str, overrides: dict | None = None) -> dict:
        overrides = overrides if isinstance(overrides, dict) else {}
        snapshot = self._get_default_snapshot()
        with self.lock:
            run = self._read(run_id)
            if run["status"] == "running":
                raise EvalWorkbookError("当前任务正在运行中。", 409)
            spec = dict(run.get("spec_draft") or {})
            if "sample_count" in overrides:
                try:
                    cnt = int(overrides["sample_count"])
                except (TypeError, ValueError):
                    raise EvalWorkbookError("样本数量必须是整数。")
                if not (MIN_SAMPLE_COUNT <= cnt <= MAX_SAMPLE_COUNT):
                    raise EvalWorkbookError(f"样本数量支持 {MIN_SAMPLE_COUNT}–{MAX_SAMPLE_COUNT} 条。")
                spec["sample_count"] = cnt
                run["sample_count"] = cnt
            run["spec_draft"] = spec
            run.update(
                status="running",
                stage="generating",
                error="",
                quick_options=[],
                multi_select=False,
                show_inline_build_btn=False,
                generation_progress=None,
            )
            self._save(run)
        threading.Thread(target=self._work_generate_and_build, args=(run_id, snapshot), daemon=True).start()
        return run

    def update_cases(self, run_id: str, raw_cases: object) -> dict:
        with self.lock:
            run = self._read(run_id)
            if run["status"] == "running":
                raise EvalWorkbookError("当前任务正在运行中，请稍候再保存。", 409)
            cases = validate_editable_cases(raw_cases, run.get("title") or "评测对象")
            run_dir = self._run_dir(run_id)
            run_dir.mkdir(parents=True, exist_ok=True)
            write_cases_csv(run_dir / "cases.csv", cases)
            run.update(
                status="running",
                stage="building",
                error="",
                case_count=len(cases),
                sample_count=len(cases),
                cases_preview=cases[:50],
            )
            self._save(run)
        threading.Thread(target=self._work_build_only, args=(run_id,), daemon=True).start()
        return run

    def retry(self, run_id: str) -> dict:
        with self.lock:
            run = self._read(run_id)
            if run["status"] == "running":
                raise EvalWorkbookError("当前任务正在运行中。", 409)
            if run["mode"] == "csv":
                run.update(status="running", stage="building", error="")
                self._save(run)
                threading.Thread(target=self._work_build_only, args=(run_id,), daemon=True).start()
                return run
            snapshot = self._get_default_snapshot()
            stage = run.get("stage", "interviewing")
            if stage == "interviewing":
                run.update(status="running", stage="interviewing", error="")
                self._save(run)
                threading.Thread(target=self._work_interview, args=(run_id, snapshot), daemon=True).start()
                return run
            run.update(status="running", stage="generating", error="")
            self._save(run)
        threading.Thread(target=self._work_generate_and_build, args=(run_id, snapshot), daemon=True).start()
        return run

    def _load_project_context_for_run(self, run_id: str, run: dict) -> str:
        source_id = str(run.get("source_project_id") or "").strip()
        if not source_id:
            return ""
        ctx_file = self._run_dir(run_id) / "project_context.txt"
        if ctx_file.is_file():
            return ctx_file.read_text(encoding="utf-8", errors="ignore")
        if not self.project_context_loader:
            return ""
        loaded = self.project_context_loader(source_id)
        if not loaded or not loaded.get("context_text"):
            return ""
        ctx_text = str(loaded["context_text"])
        ctx_file.write_text(ctx_text, encoding="utf-8")
        meta = {
            "title": loaded.get("title", ""),
            "phases": loaded.get("phases", []),
            "file_count": int(loaded.get("file_count", 0)),
            "files": loaded.get("files", []),
        }
        with self.lock:
            current = self._read(run_id)
            current["project_context_meta"] = meta
            self._save(current)
        return ctx_text

    def _work_interview(self, run_id: str, snapshot: dict) -> None:
        try:
            run = self.read(run_id)
            client = self.client_factory(snapshot).with_options(timeout=150, max_retries=0)
            skill_md = (self.skill_dir / "SKILL.md").read_text(encoding="utf-8")
            schema_md = (self.skill_dir / "references" / "workbook-schema.md").read_text(encoding="utf-8")
            project_ctx = self._load_project_context_for_run(run_id, run)
            system_text = f"{skill_md}\n\n{schema_md}\n\n{INTERVIEW_SYSTEM_PROMPT}"
            if project_ctx:
                system_text += f"\n\n以下是用户关联的已有项目完整资料（包含需求文档、技术文档及已开发代码，请结合这些真实项目上下文进行针对性问答）：\n{project_ctx}"
            api_messages = _merge_consecutive_messages(run.get("messages", []))
            if api_messages and api_messages[-1]["role"] == "user":
                api_messages[-1] = {
                    "role": "user",
                    "content": (
                        f"{api_messages[-1]['content']}\n\n"
                        f"（系统提示：请严格输出单个合法 JSON 对象，包含 reply、quick_options、multi_select、spec_draft 字段；"
                        f"当前已沉淀 spec_draft：{json.dumps(run.get('spec_draft') or {}, ensure_ascii=False)}）"
                    ),
                }
            raw_text = _request_text(
                client,
                snapshot["model"],
                system_text,
                api_messages,
                max_tokens=4096,
            )
            try:
                result = _load_json_object(raw_text)
            except EvalWorkbookError:
                # Graceful fallback: if model drifted to plain prose, keep chat flowing without stalling
                result = {
                    "reply": raw_text,
                    "quick_options": [],
                    "multi_select": False,
                    "spec_draft": run.get("spec_draft") or {},
                }
            reply = str(result.get("reply") or "").strip()
            if not reply:
                raise EvalWorkbookError("模型未返回有效回复，请重试。", 502)
            quick_options = _normalize_quick_options(result.get("quick_options"))
            multi_select = bool(result.get("multi_select"))
            try:
                max_select = max(1, min(5, int(result.get("max_select") or 5)))
            except (TypeError, ValueError):
                max_select = 5
            spec_draft = _normalize_spec_draft(result.get("spec_draft"), run.get("spec_draft"), run["title"])

            with self.lock:
                run = self._read(run_id)
                run["messages"].append({"role": "assistant", "content": reply, "at": _now()})
                run["title"] = spec_draft["title"]
                run["sample_count"] = spec_draft["sample_count"]
                run["eval_mode"] = spec_draft["eval_mode"]
                run["spec_draft"] = spec_draft
                run["quick_options"] = quick_options
                run["multi_select"] = multi_select
                run["max_select"] = max_select
                run["status"] = "ready_to_build" if spec_draft["ready"] else "interviewing"
                run["stage"] = "ready_to_build" if spec_draft["ready"] else "interviewing"
                run["error"] = ""
                self._save(run)
        except Exception as exc:
            self._fail(run_id, exc, recover_to_interview=True)

    def _update_generation_progress(self, run_id: str, current_batch: int, total_batches: int, generated_count: int, target_count: int) -> None:
        with self.lock:
            run = self._read(run_id)
            run["generation_progress"] = {
                "current_batch": current_batch,
                "total_batches": total_batches,
                "generated_count": generated_count,
                "target_count": target_count,
            }
            self._save(run)

    def _work_generate_and_build(self, run_id: str, snapshot: dict) -> None:
        try:
            run = self.read(run_id)
            run_dir = self._run_dir(run_id)
            client = self.client_factory(snapshot).with_options(timeout=240, max_retries=0)
            skill_md = (self.skill_dir / "SKILL.md").read_text(encoding="utf-8")
            schema_md = (self.skill_dir / "references" / "workbook-schema.md").read_text(encoding="utf-8")
            project_ctx = self._load_project_context_for_run(run_id, run)
            spec = run.get("spec_draft") or {}
            sample_count = max(
                MIN_SAMPLE_COUNT,
                min(MAX_SAMPLE_COUNT, int(spec.get("sample_count") or run.get("sample_count") or DEFAULT_SAMPLE_COUNT)),
            )
            history_text = "\n".join(
                f"[{'用户' if m['role'] == 'user' else '助手'}] {m['content']}"
                for m in run.get("messages", [])
            )
            batches = plan_generation_batches(spec.get("coverage_matrix"), sample_count, GENERATION_BATCH_SIZE)
            id_width = 4 if sample_count >= 1000 else 3

            gen_system = f"{skill_md}\n\n{schema_md}\n\n{GENERATION_SYSTEM_PROMPT}"
            batch_system = f"{skill_md}\n\n{schema_md}\n\n{BATCH_GENERATION_SYSTEM_PROMPT}"
            if project_ctx:
                ctx_suffix = f"\n\n以下是关联项目的完整需求、技术文档与代码上下文，生成的测试输入与硬性约束必须贴合这些真实实现：\n{project_ctx}"
                gen_system += ctx_suffix
                batch_system += ctx_suffix

            config = None
            all_cases: list[dict[str, str]] = []
            seen_inputs: list[str] = []

            for batch in batches:
                b_idx = batch["batch_index"]
                b_total = batch["batch_total"]
                b_count = batch["count"]
                b_start = batch["start_index"]
                b_end = b_start + b_count - 1
                self._update_generation_progress(run_id, b_idx, b_total, len(all_cases), sample_count)

                start_cid = f"CASE-{b_start:0{id_width}d}"
                end_cid = f"CASE-{b_end:0{id_width}d}"
                batch_slices_json = json.dumps(batch["slices"], ensure_ascii=False, indent=2)

                if b_idx == 1:
                    batch_note = (
                        f"（总样本目标 {sample_count} 条，共分 {b_total} 批，当前为第 1/{b_total} 批，本批只需生成 {b_count} 条，编号 {start_cid} 至 {end_cid}）"
                        if b_total > 1
                        else f"（共 {b_count} 条，编号 {start_cid} 至 {end_cid}）"
                    )
                    user_prompt = (
                        f"评测对象：{run['title']}\n"
                        f"本次生成任务：{batch_note}\n\n"
                        f"已确认的规格草案（JSON）：\n{json.dumps(spec, ensure_ascii=False, indent=2)}\n\n"
                        f"本批次覆盖矩阵配额（合计 {b_count} 条）：\n{batch_slices_json}\n\n"
                        f"完整问答记录：\n{history_text}\n\n"
                        f"请严格按以上确认的口径、指标、硬性否决线和本批次配额，生成最终的 config 和本批全部 {b_count} 条规范化 cases。"
                    )
                    generated = _request_json(
                        client,
                        snapshot["model"],
                        gen_system,
                        [{"role": "user", "content": user_prompt}],
                        max_tokens=16000,
                    )
                    config = normalize_config(generated.get("config") or spec, run["title"])
                    batch_cases = normalize_cases(generated.get("cases"), run["title"], start_index=b_start, id_width=id_width)
                else:
                    recent_samples = "\n".join(f"- {s}" for s in seen_inputs[-40:])
                    user_prompt = (
                        f"评测对象：{run['title']}\n"
                        f"总样本目标：{sample_count} 条，当前为第 {b_idx}/{b_total} 批，本批需严格生成 {b_count} 条新样本（编号 {start_cid} 至 {end_cid}）。\n\n"
                        f"已锁定的指标与否决线配置（JSON）：\n{json.dumps(config, ensure_ascii=False, indent=2)}\n\n"
                        f"本批次覆盖矩阵配额（合计 {b_count} 条）：\n{batch_slices_json}\n\n"
                        f"近期已生成样本摘要（请避免与以下测试输入语义重复）：\n{recent_samples}\n\n"
                        f"请只输出包含 cases 数组的 JSON 对象，共 {b_count} 条。"
                    )
                    generated = _request_json(
                        client,
                        snapshot["model"],
                        batch_system,
                        [{"role": "user", "content": user_prompt}],
                        max_tokens=16000,
                    )
                    batch_cases = normalize_cases(generated.get("cases"), run["title"], start_index=b_start, id_width=id_width)

                # Enforce strict per-batch upper bound so a single batch never overshoots its quota
                batch_cases = batch_cases[:b_count]
                for row in batch_cases:
                    seen_inputs.append(f"[{row['场景分类']}/{row['难度']}/{row['样本类型']}] {row['测试输入'][:80]}")
                all_cases.extend(batch_cases)

            # If any batch under-generated, top up missing cases in follow-up rounds (up to 3 rounds)
            topup_round = 0
            while len(all_cases) < sample_count and topup_round < 3:
                topup_round += 1
                missing = sample_count - len(all_cases)
                take = min(GENERATION_BATCH_SIZE, missing)
                start_idx = len(all_cases) + 1
                start_cid = f"CASE-{start_idx:0{id_width}d}"
                end_cid = f"CASE-{start_idx + take - 1:0{id_width}d}"
                self._update_generation_progress(run_id, len(batches), len(batches), len(all_cases), sample_count)
                recent_samples = "\n".join(f"- {s}" for s in seen_inputs[-40:])
                topup_slices = plan_generation_batches(spec.get("coverage_matrix"), take, take)[0]["slices"]
                user_prompt = (
                    f"评测对象：{run['title']}\n"
                    f"总样本目标：{sample_count} 条，当前已生成 {len(all_cases)} 条，还差 {missing} 条。"
                    f"请补充生成 {take} 条新样本（编号 {start_cid} 至 {end_cid}）。\n\n"
                    f"已锁定的指标与否决线配置（JSON）：\n{json.dumps(config, ensure_ascii=False, indent=2)}\n\n"
                    f"本次补齐配额（合计 {take} 条）：\n{json.dumps(topup_slices, ensure_ascii=False, indent=2)}\n\n"
                    f"近期已生成样本摘要（请避免语义重复）：\n{recent_samples}\n\n"
                    f"请只输出包含 cases 数组的 JSON 对象，严格返回 {take} 条。"
                )
                generated = _request_json(
                    client,
                    snapshot["model"],
                    batch_system,
                    [{"role": "user", "content": user_prompt}],
                    max_tokens=16000,
                )
                extra_cases = normalize_cases(generated.get("cases"), run["title"], start_index=start_idx, id_width=id_width)[:take]
                for row in extra_cases:
                    seen_inputs.append(f"[{row['场景分类']}/{row['难度']}/{row['样本类型']}] {row['测试输入'][:80]}")
                all_cases.extend(extra_cases)

            # Strict final trim and contiguous re-indexing
            all_cases = all_cases[:sample_count]
            final_cases: list[dict[str, str]] = []
            for idx, row in enumerate(all_cases, start=1):
                entry = dict(row)
                entry["case_id"] = f"CASE-{idx:0{id_width}d}"
                final_cases.append(entry)

            self._update_generation_progress(run_id, len(batches), len(batches), len(final_cases), sample_count)
            write_cases_csv(run_dir / "cases.csv", final_cases)
            (run_dir / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

            with self.lock:
                run = self._read(run_id)
                run.update(
                    stage="building",
                    config=config,
                    cases_preview=final_cases[:50],
                    case_count=len(final_cases),
                    metric_count=len(config["metrics"]),
                    generation_progress=None,
                )
                self._save(run)

            self._run_builder(run_id)
        except Exception as exc:
            self._fail(run_id, exc)

    def _work_build_only(self, run_id: str) -> None:
        try:
            self._run_builder(run_id)
        except Exception as exc:
            self._fail(run_id, exc)

    def _run_builder(self, run_id: str) -> None:
        run_dir = self._run_dir(run_id)
        csv_path = run_dir / "cases.csv"
        xlsx_path = run_dir / "eval-workbook.xlsx"
        cfg_path = run_dir / "config.json"

        try:
            result = build_eval_workbook(csv_path, xlsx_path, cfg_path if cfg_path.is_file() else None)
        except ValueError as exc:
            raise EvalWorkbookError(f"工作簿构建失败：{exc}", 400) from exc

        with self.lock:
            run = self._read(run_id)
            run.update(
                status="complete",
                stage="complete",
                error="",
                summary_table=result["summary_table"],
                formula_errors=result["formula_errors"],
                previews=result["previews"],
            )
            self._save(run)

    def _fail(self, run_id: str, exc: Exception, *, recover_to_interview: bool = False) -> None:
        if isinstance(exc, EvalWorkbookError):
            message = str(exc)
        elif isinstance(exc, (APITimeoutError, APIConnectionError, httpx.HTTPError)):
            message = "连接模型失败或请求超时，请检查左下角「模型设置」后重试。"
        elif isinstance(exc, BadRequestError):
            message = "模型拒绝了当前请求，请检查模型配置后重试。"
        elif isinstance(exc, APIStatusError):
            message = "模型服务暂时不可用，请检查连接、权限或额度后重试。"
        else:
            message = f"处理失败：{type(exc).__name__}"
            print(f"[eval-workbook] {run_id} {type(exc).__name__}: {exc}")
        with self.lock:
            run = self._read(run_id)
            if recover_to_interview:
                run.update(status="interviewing", stage="interviewing", error=message)
            else:
                run.update(status="failed", error=message)
            self._save(run)

    def artifact_path(self, run_id: str, kind: str) -> tuple[Path, str, str]:
        run = self.read(run_id)
        run_dir = self._run_dir(run_id)
        if kind == "download.xlsx":
            path = run_dir / "eval-workbook.xlsx"
            if not path.is_file():
                raise EvalWorkbookError("工作簿尚未生成。", 404)
            return path, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", f"eval-workbook-{run['id'][:8]}.xlsx"
        if kind == "cases.csv":
            path = run_dir / "cases.csv"
            if not path.is_file():
                raise EvalWorkbookError("样本 CSV 不存在。", 404)
            return path, "text/csv; charset=utf-8", f"eval-cases-{run['id'][:8]}.csv"
        if kind == "config.json":
            path = run_dir / "config.json"
            if not path.is_file():
                raise EvalWorkbookError("指标配置文件不存在。", 404)
            return path, "application/json; charset=utf-8", f"eval-config-{run['id'][:8]}.json"
        raise EvalWorkbookError("资源不存在。", 404)

    def preview_image(self, run_id: str, filename: str) -> tuple[bytes, str]:
        run = self.read(run_id)
        allowed = {item["file"] for item in run.get("previews", [])}
        if filename not in allowed:
            raise EvalWorkbookError("预览图不存在。", 404)
        path = self._run_dir(run_id) / filename
        if not path.is_file():
            raise EvalWorkbookError("预览图文件缺失。", 404)
        return path.read_bytes(), "image/png"
