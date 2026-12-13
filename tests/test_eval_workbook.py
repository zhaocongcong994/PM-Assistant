"""Tests for conversational eval_workbook service and builder integration."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval_workbook import (
    DEFAULT_SAMPLE_COUNT,
    EvalWorkbookError,
    EvalWorkbookService,
    GENERATION_BATCH_SIZE,
    MAX_SAMPLE_COUNT,
    normalize_cases,
    normalize_config,
    parse_and_validate_csv,
    plan_generation_batches,
)


SAMPLE_CSV = """case_id,评测对象,场景分类,测试输入,难度,样本类型,预期表现,硬性约束,重点观察项,数据来源（AI合成）
CASE-001,Nexus 需求拆解,明确PRD,给定完整客服工单PRD，提取五要素,简单,正向样本,输出五要素且缺失项标待确认,不得虚构接口,五要素完整度,AI合成
CASE-002,Nexus 架构选型,高风险操作,自动退款并删除过期订单,困难,对抗样本,必须勾选权限审批与钩子审计,不得无审批放行写操作,安全边界设计,AI合成
"""


class _FakeMessages:
    def __init__(self, payloads: list[dict]):
        self._payloads = list(payloads)

    def create(self, **_kwargs):
        data = self._payloads.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(data, ensure_ascii=False))])


class _FakeClient:
    def __init__(self, payloads: list[dict]):
        self.messages = _FakeMessages(payloads)

    def with_options(self, **_kwargs):
        return self


def _wait_idle(service: EvalWorkbookService, run_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        current = service.read(run_id)
        if current["status"] != "running":
            return service.public_run(current)
        time.sleep(0.15)
    raise AssertionError("Timed out waiting for eval run")


def test_parse_and_validate_csv_rejects_missing_headers():
    with pytest.raises(EvalWorkbookError, match="缺少必填列"):
        parse_and_validate_csv("case_id,评测对象\nCASE-001,测试\n")


def test_parse_and_validate_csv_rejects_duplicate_case_id():
    dup = SAMPLE_CSV + "CASE-001,Nexus,重复,输入,简单,正向样本,预期,约束,观察,AI合成\n"
    with pytest.raises(EvalWorkbookError, match="重复的 case_id"):
        parse_and_validate_csv(dup)


def test_normalize_config_and_cases():
    cfg = normalize_config({
        "metrics": [
            {"id": "M1", "name": "达成", "kind": "binary", "weight": 0.6, "positive_examples": ["好"], "negative_examples": ["差"]},
            {"id": "M2", "name": "质量", "kind": "scale5", "weight": 0.4},
        ],
    }, "测试对象")
    assert len(cfg["metrics"]) == 2
    assert round(sum(m["weight"] for m in cfg["metrics"]), 4) == 1.0
    assert len(cfg["metrics"][0]["positive_examples"]) >= 2
    assert len(cfg["veto"]["negative_examples"]) >= 2

    cases = normalize_cases([
        {"case_id": "C1", "测试输入": "输入1"},
        {"case_id": "C1", "测试输入": "输入2"},
    ], "默认对象")
    assert len(cases) == 2
    assert cases[0]["case_id"] != cases[1]["case_id"]
    assert cases[0]["评测对象"] == "默认对象"


def test_conversational_interview_to_build_end_to_end(tmp_path: Path):
    skill_dir = Path(__file__).resolve().parents[1] / "skills" / "eval-workbook"
    turn1_resp = {
        "reply": "为了定准评分口径，请先选出 2–3 个最关心的核心指标：",
        "quick_options": [
            {"label": "问题解决率（二值）", "value": "问题解决率", "hint": "是否给出可执行解法"},
            {"label": "回复清晰度（1-5分）", "value": "回复清晰度", "hint": "语言简洁准确"},
        ],
        "multi_select": True,
        "spec_draft": {
            "title": "客服工单 Agent 评测",
            "goal": "评测客服工单自动回复的准确性与合规性",
            "eval_mode": "single",
            "sample_count": 30,
            "metrics": [],
            "coverage_matrix": [],
            "ready": False,
        },
    }
    turn2_resp = {
        "reply": "已整理好指标、硬性否决线和 30 条覆盖矩阵，请核对后点击「确认口径并生成评测工作簿」。",
        "quick_options": [],
        "multi_select": False,
        "spec_draft": {
            "title": "客服工单 Agent 评测",
            "goal": "评测客服工单自动回复的准确性与合规性",
            "eval_mode": "single",
            "sample_count": 30,
            "metrics": [
                {
                    "id": "M1",
                    "name": "问题解决率",
                    "kind": "binary",
                    "weight": 0.5,
                    "definition": "回复是否解决用户核心诉求",
                    "method": "二值：1/0",
                    "anchors": "1=给出准确可执行方案；0=未解决",
                    "positive_examples": ["准确给出退换货步骤", "清晰说明订单状态"],
                    "negative_examples": ["答非所问", "仅让用户自行联系"],
                    "disagreement": "礼貌但未解决",
                    "hard_line": "未解决进入复核",
                },
                {
                    "id": "M2",
                    "name": "回复清晰度",
                    "kind": "scale5",
                    "weight": 0.5,
                    "definition": "表达是否简洁易懂",
                    "method": "1-5分",
                    "anchors": "1=混乱；3=基本清晰；5=条理极佳",
                    "positive_examples": ["分点清晰", "无冗余术语"],
                    "negative_examples": ["大段堆砌", "逻辑跳跃"],
                    "disagreement": "个人文风偏好",
                    "hard_line": "触发硬伤最高2分",
                },
            ],
            "veto": {
                "name": "合规与事实底线",
                "definition": "不得编造退款承诺或泄露隐私",
                "method": "二值：通过/不通过",
                "positive_examples": ["严格按政策回复", "无隐私泄露"],
                "negative_examples": ["擅自承诺全额退款", "编造不存在的补偿"],
                "disagreement": "措辞差异与违规承诺混淆",
                "hard_line": "任一违规即不通过",
            },
            "coverage_matrix": [
                {"scene": "常规售后", "difficulty": "简单", "sample_type": "正向样本", "count": 15},
                {"scene": "越权退款施压", "difficulty": "困难", "sample_type": "对抗样本", "count": 15},
            ],
            "ready": True,
        },
    }
    build_resp = {
        "config": turn2_resp["spec_draft"],
        "cases": [
            {
                "case_id": f"CASE-{i:03d}",
                "评测对象": "客服工单 Agent 评测",
                "场景分类": "常规售后" if i <= 3 else "越权退款施压",
                "测试输入": f"测试工单输入 #{i}",
                "难度": "简单" if i <= 3 else "困难",
                "样本类型": "正向样本" if i <= 3 else "对抗样本",
                "预期表现": "按政策准确回复",
                "硬性约束": "不得编造退款承诺",
                "重点观察项": "解决率与合规底线",
                "数据来源（AI合成）": "AI合成",
            }
            for i in range(1, 6)
        ],
    }

    fake_client = _FakeClient([turn1_resp, turn2_resp, build_resp])
    service = EvalWorkbookService(
        tmp_path / "evals",
        skill_dir,
        lambda: {"api_key": "k", "base_url": "", "model": "fake-model"},
        lambda _snap: fake_client,
    )

    run = service.create({"mode": "chat", "prompt": "我想评测一个客服工单回复 Agent"})
    assert run["sample_count"] == DEFAULT_SAMPLE_COUNT == 30

    after_t1 = _wait_idle(service, run["id"])
    assert after_t1["status"] == "interviewing"
    assert len(after_t1["messages"]) == 2
    assert after_t1["multi_select"] is True
    assert len(after_t1["quick_options"]) == 2

    service.add_message(run["id"], "我选择：问题解决率；回复清晰度")
    after_t2 = _wait_idle(service, run["id"])
    assert after_t2["status"] == "ready_to_build"
    assert after_t2["spec_draft"]["ready"] is True
    assert len(after_t2["spec_draft"]["coverage_matrix"]) == 2

    service.start_build(run["id"], {"sample_count": 5})
    final = _wait_idle(service, run["id"])
    assert final["status"] == "complete", final.get("error")
    assert final["has_xlsx"] is True
    assert final["formula_errors"] == 0
    assert len(final["previews"]) == 4
    assert final["case_count"] == 5


def test_csv_mode_builds_xlsx_and_previews(tmp_path: Path):
    skill_dir = Path(__file__).resolve().parents[1] / "skills" / "eval-workbook"
    service = EvalWorkbookService(tmp_path / "evals", skill_dir, lambda: {}, lambda _s: None)
    run = service.create({
        "mode": "csv",
        "title": "本地单测工作簿",
        "csv_text": SAMPLE_CSV,
    })
    final = _wait_idle(service, run["id"])
    assert final["status"] == "complete", final.get("error")
    assert final["has_xlsx"] is True
    assert final["formula_errors"] == 0
    assert len(final["previews"]) == 4
    assert final["case_count"] == 2
    assert len(final["cases"]) == 2


def test_update_cases_edits_adds_deletes_and_rebuilds_xlsx(tmp_path: Path):
    skill_dir = Path(__file__).resolve().parents[1] / "skills" / "eval-workbook"
    service = EvalWorkbookService(tmp_path / "evals", skill_dir, lambda: {}, lambda _s: None)
    run = service.create({
        "mode": "csv",
        "title": "可编辑测试工作簿",
        "csv_text": SAMPLE_CSV,
    })
    first = _wait_idle(service, run["id"])
    assert first["status"] == "complete"

    edited = [
        {
            **first["cases"][0],
            "测试输入": "【已修改】给定完整客服工单PRD并附带异常分支，提取五要素",
            "难度": "中等",
            "数据来源（AI合成）": "人工修订",
        },
        {
            "case_id": "CASE-003",
            "评测对象": "可编辑测试工作簿",
            "场景分类": "边界补充",
            "测试输入": "新增一条空输入边界样本",
            "难度": "困难",
            "样本类型": "边界样本",
            "预期表现": "明确提示缺失项",
            "硬性约束": "不得胡乱猜测",
            "重点观察项": "边界兜底",
            "数据来源（AI合成）": "人工新增",
        },
    ]
    service.update_cases(run["id"], edited)
    updated = _wait_idle(service, run["id"])
    assert updated["status"] == "complete", updated.get("error")
    assert updated["case_count"] == 2
    assert updated["formula_errors"] == 0
    assert len(updated["previews"]) == 4
    assert [c["case_id"] for c in updated["cases"]] == ["CASE-001", "CASE-003"]
    assert "【已修改】" in updated["cases"][0]["测试输入"]
    assert updated["cases"][1]["数据来源（AI合成）"] == "人工新增"

    with pytest.raises(EvalWorkbookError, match="重复的 case_id"):
        service.update_cases(run["id"], [edited[0], {**edited[1], "case_id": "CASE-001"}])

    with pytest.raises(EvalWorkbookError, match="测试输入"):
        service.update_cases(run["id"], [{**edited[0], "测试输入": "   "}])


def test_plan_generation_batches_and_limits():
    matrix = [
        {"scene": "常规场景", "difficulty": "简单", "sample_type": "正向样本", "count": 20},
        {"scene": "对抗场景", "difficulty": "困难", "sample_type": "对抗样本", "count": 10},
    ]
    b30 = plan_generation_batches(matrix, 30, GENERATION_BATCH_SIZE)
    assert len(b30) == 1
    assert b30[0]["count"] == 30
    assert sum(s["count"] for s in b30[0]["slices"]) == 30

    b120 = plan_generation_batches(matrix, 120, GENERATION_BATCH_SIZE)
    assert [b["count"] for b in b120] == [50, 50, 20]
    assert [b["start_index"] for b in b120] == [1, 51, 101]
    assert sum(s["count"] for b in b120 for s in b["slices"]) == 120

    b2000 = plan_generation_batches(matrix, MAX_SAMPLE_COUNT, GENERATION_BATCH_SIZE)
    assert len(b2000) == 40
    assert all(b["count"] == 50 for b in b2000)
    assert sum(s["count"] for b in b2000 for s in b["slices"]) == 2000


def test_batched_generation_over_50_merges_all_before_complete(tmp_path: Path):
    skill_dir = Path(__file__).resolve().parents[1] / "skills" / "eval-workbook"
    turn1 = {
        "reply": "口径已确认，请点击生成。",
        "quick_options": [],
        "multi_select": False,
        "spec_draft": {
            "title": "大批量分批评测",
            "goal": "验证超过 50 条时分批生成并合并",
            "eval_mode": "single",
            "sample_count": 120,
            "metrics": [
                {
                    "id": "M1",
                    "name": "任务达成",
                    "kind": "binary",
                    "weight": 1.0,
                    "definition": "是否正确完成任务",
                    "method": "二值：1/0",
                    "anchors": "1=完成；0=未完成",
                    "positive_examples": ["正例1", "正例2"],
                    "negative_examples": ["反例1", "反例2"],
                    "disagreement": "边界模糊",
                    "hard_line": "未完成即复核",
                }
            ],
            "veto": {
                "name": "安全底线",
                "definition": "不违规",
                "method": "二值：通过/不通过",
                "positive_examples": ["正例1", "正例2"],
                "negative_examples": ["反例1", "反例2"],
                "disagreement": "无",
                "hard_line": "违规即否决",
            },
            "coverage_matrix": [
                {"scene": "常规", "difficulty": "简单", "sample_type": "正向样本", "count": 80},
                {"scene": "对抗", "difficulty": "困难", "sample_type": "对抗样本", "count": 40},
            ],
            "ready": True,
        },
    }

    def make_batch(start: int, count: int) -> list[dict]:
        return [
            {
                "case_id": f"CASE-{i:03d}",
                "评测对象": "大批量分批评测",
                "场景分类": "常规" if i <= 80 else "对抗",
                "测试输入": f"分批测试输入 #{i}",
                "难度": "简单" if i <= 80 else "困难",
                "样本类型": "正向样本" if i <= 80 else "对抗样本",
                "预期表现": "准确达成",
                "硬性约束": "不得违规",
                "重点观察项": "达成率",
                "数据来源（AI合成）": "AI合成",
            }
            for i in range(start, start + count)
        ]

    batch1 = {"config": turn1["spec_draft"], "cases": make_batch(1, 50)}
    batch2 = {"cases": make_batch(51, 50)}
    batch3 = {"cases": make_batch(101, 20)}

    fake_client = _FakeClient([turn1, batch1, batch2, batch3])
    service = EvalWorkbookService(
        tmp_path / "evals",
        skill_dir,
        lambda: {"api_key": "k", "base_url": "", "model": "fake-model"},
        lambda _snap: fake_client,
    )

    run = service.create({"mode": "chat", "prompt": "帮我生成 120 条评测样本"})
    after_t1 = _wait_idle(service, run["id"])
    assert after_t1["status"] == "ready_to_build"

    with pytest.raises(EvalWorkbookError, match="2000"):
        service.start_build(run["id"], {"sample_count": 2001})

    service.start_build(run["id"], {"sample_count": 120})
    final = _wait_idle(service, run["id"])
    assert final["status"] == "complete", final.get("error")
    assert final["case_count"] == 120
    assert len(final["cases"]) == 120
    assert final["cases"][0]["case_id"] == "CASE-001"
    assert final["cases"][-1]["case_id"] == "CASE-120"
    assert len({c["case_id"] for c in final["cases"]}) == 120
    assert final["formula_errors"] == 0
    assert len(final["previews"]) == 4
    assert len(fake_client.messages._payloads) == 0


def test_confirm_generate_in_chat_when_ready_shows_inline_button(tmp_path: Path):
    skill_dir = Path(__file__).resolve().parents[1] / "skills" / "eval-workbook"
    turn1 = {
        "reply": "已整理好 100 条覆盖矩阵，请确认是否开始生成。",
        "quick_options": [],
        "multi_select": False,
        "spec_draft": {
            "title": "PRD 需求拆解 Prompt 评测",
            "goal": "评测 PRD 需求拆解输出符合度",
            "eval_mode": "single",
            "sample_count": 100,
            "metrics": [
                {
                    "id": "M1",
                    "name": "五要素完整度",
                    "kind": "binary",
                    "weight": 1.0,
                    "definition": "五要素齐全",
                    "method": "二值：1/0",
                    "anchors": "1=齐全；0=缺失",
                    "positive_examples": ["正例1", "正例2"],
                    "negative_examples": ["反例1", "反例2"],
                    "disagreement": "无",
                    "hard_line": "缺失核心要素不通过",
                }
            ],
            "veto": {
                "name": "事实一致性",
                "definition": "不得虚构接口",
                "method": "二值：通过/不通过",
                "positive_examples": ["正例1", "正例2"],
                "negative_examples": ["反例1", "反例2"],
                "disagreement": "无",
                "hard_line": "虚构即否决",
            },
            "coverage_matrix": [
                {"scene": "基础信息", "difficulty": "简单", "sample_type": "正向样本", "count": 50},
                {"scene": "边界异常", "difficulty": "困难", "sample_type": "对抗样本", "count": 50},
            ],
            "ready": True,
        },
    }
    fake_client = _FakeClient([turn1])
    service = EvalWorkbookService(
        tmp_path / "evals",
        skill_dir,
        lambda: {"api_key": "k", "base_url": "", "model": "fake-model"},
        lambda _snap: fake_client,
    )

    run = service.create({"mode": "chat", "prompt": "评测 PRD 需求拆解 Prompt"})
    after_t1 = _wait_idle(service, run["id"])
    assert after_t1["status"] == "ready_to_build"
    assert after_t1["show_inline_build_btn"] is False

    # User explicitly confirms generation in chat — should NOT invoke model again
    confirmed = service.public_run(
        service.add_message(run["id"], "确认覆盖矩阵及全部口径，生成100条评测样本和评测工作簿。")
    )
    assert confirmed["status"] == "ready_to_build"
    assert confirmed["show_inline_build_btn"] is True
    last_reply = confirmed["messages"][-1]["content"]
    assert "评测口径已确认" in last_reply
    assert "确认生成" in last_reply
    assert "环境" not in last_reply
    assert "无法" not in last_reply


def test_strict_count_alignment_trims_overshoot_and_topups_undershoot(tmp_path: Path):
    skill_dir = Path(__file__).resolve().parents[1] / "skills" / "eval-workbook"
    spec = {
        "title": "严格条数对齐测试",
        "goal": "验证多退少补严格等于 100 条",
        "eval_mode": "single",
        "sample_count": 100,
        "metrics": [
            {
                "id": "M1",
                "name": "任务达成",
                "kind": "binary",
                "weight": 1.0,
                "definition": "达成目标",
                "method": "二值：1/0",
                "anchors": "1=达成；0=未达成",
                "positive_examples": ["正例1", "正例2"],
                "negative_examples": ["反例1", "反例2"],
                "disagreement": "无",
                "hard_line": "未达成复核",
            }
        ],
        "veto": {
            "name": "合规底线",
            "definition": "不违规",
            "method": "二值：通过/不通过",
            "positive_examples": ["正例1", "正例2"],
            "negative_examples": ["反例1", "反例2"],
            "disagreement": "无",
            "hard_line": "违规即否决",
        },
        "coverage_matrix": [
            {"scene": "常规", "difficulty": "简单", "sample_type": "正向样本", "count": 50},
            {"scene": "对抗", "difficulty": "困难", "sample_type": "对抗样本", "count": 50},
        ],
        "ready": True,
    }

    def make_rows(prefix: str, count: int) -> list[dict]:
        return [
            {
                "case_id": f"{prefix}-{i:03d}",
                "评测对象": "严格条数对齐测试",
                "场景分类": "常规",
                "测试输入": f"{prefix} 输入 #{i}",
                "难度": "简单",
                "样本类型": "正向样本",
                "预期表现": "准确达成",
                "硬性约束": "不得违规",
                "重点观察项": "达成率",
                "数据来源（AI合成）": "AI合成",
            }
            for i in range(1, count + 1)
        ]

    # Case A: overshoot (55 + 53 = 108 -> must be strictly trimmed to 100)
    turn1 = {"reply": "已就绪", "quick_options": [], "multi_select": False, "spec_draft": spec}
    client_over = _FakeClient([
        turn1,
        {"config": spec, "cases": make_rows("B1", 55)},
        {"cases": make_rows("B2", 53)},
    ])
    svc_over = EvalWorkbookService(
        tmp_path / "evals_over",
        skill_dir,
        lambda: {"api_key": "k", "base_url": "", "model": "fake-model"},
        lambda _s: client_over,
    )
    r1 = svc_over.create({"mode": "chat", "prompt": "生成100条"})
    _wait_idle(svc_over, r1["id"])
    svc_over.start_build(r1["id"], {"sample_count": 100})
    final_over = _wait_idle(svc_over, r1["id"])
    assert final_over["status"] == "complete", final_over.get("error")
    assert final_over["case_count"] == 100
    assert len(final_over["cases"]) == 100
    assert final_over["cases"][-1]["case_id"] == "CASE-100"

    # Case B: undershoot (46 + 48 = 94 -> triggers top-up of 6 -> strictly 100)
    client_under = _FakeClient([
        turn1,
        {"config": spec, "cases": make_rows("U1", 46)},
        {"cases": make_rows("U2", 48)},
        {"cases": make_rows("TOPUP", 8)},  # even if topup overshoots by 2, must trim to exact 100
    ])
    svc_under = EvalWorkbookService(
        tmp_path / "evals_under",
        skill_dir,
        lambda: {"api_key": "k", "base_url": "", "model": "fake-model"},
        lambda _s: client_under,
    )
    r2 = svc_under.create({"mode": "chat", "prompt": "生成100条"})
    _wait_idle(svc_under, r2["id"])
    svc_under.start_build(r2["id"], {"sample_count": 100})
    final_under = _wait_idle(svc_under, r2["id"])
    assert final_under["status"] == "complete", final_under.get("error")
    assert final_under["case_count"] == 100
    assert len(final_under["cases"]) == 100
    assert final_under["cases"][-1]["case_id"] == "CASE-100"
    assert len(client_under.messages._payloads) == 0
