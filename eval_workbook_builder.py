"""Open-source Python builder for eval-workbook 4-sheet XLSX and PNG previews.

Replaces the proprietary `@oai/artifact-tool` Node runtime with standard open-source
libraries (`openpyxl` + `Pillow`) so the project works out-of-the-box on any machine
and in GitHub Actions CI.
"""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

from openpyxl import Workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table, TableStyleInfo
from PIL import Image, ImageDraw, ImageFont


REQUIRED_HEADERS = [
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

COLORS = {
    "navy": "17365D",
    "gray": "F3F6F9",
    "red_bg": "FCE4D6",
    "red_fg": "9C0006",
    "amber_bg": "FFF2CC",
    "amber_fg": "7F6000",
    "border": "B7C9D6",
    "text": "1F2937",
    "white": "FFFFFF",
    "zebra": "F8FAFC",
}

DEFAULT_CONFIG = {
    "title": "产品输出质量评测汇总",
    "version": "eval-workbook-v1.0",
    "metrics": [
        {
            "id": "M1",
            "name": "核心指标1（待配置）",
            "kind": "binary",
            "weight": 0.5,
            "definition": "目标卡中的第一个核心结果。",
            "method": "二值：达成=1；未达成=0。",
            "anchors": "1=满足目标卡全部必要条件；0=任一必要条件缺失。",
            "positive_examples": ["正例：满足全部必要条件。", "正例：目标结果在输出中可观察。"],
            "negative_examples": ["反例：遗漏至少一个必要条件。", "反例：只有形式完整但未达成目标。"],
            "disagreement": "将形式完整误判为业务目标达成。",
            "hard_line": "核心目标未达成时进入复核。",
        },
        {
            "id": "M2",
            "name": "核心指标2（待配置）",
            "kind": "scale5",
            "weight": 0.5,
            "definition": "目标卡中的第二个核心结果强度。",
            "method": "1–5 绝对评分。",
            "anchors": "1=无有效表现；3=部分满足；5=满足全部锚点且无硬伤。",
            "positive_examples": ["正例：关键行为和结果均可观察。", "正例：输出满足全部评分锚点。"],
            "negative_examples": ["反例：表现停留在抽象表述。", "反例：触发硬伤或关键缺口。"],
            "disagreement": "用个人偏好替代业务结果判断。",
            "hard_line": "触发硬性错误时最高2分。",
        },
    ],
    "veto": {
        "name": "硬性约束",
        "definition": "不得违反目标卡、法规、安全或事实约束。",
        "method": "二值：通过/不通过。",
        "positive_examples": ["正例：全部硬性约束满足。", "正例：无安全、事实或权限冲突。"],
        "negative_examples": ["反例：触发禁止项。", "反例：关键事实被改写。"],
        "disagreement": "低影响措辞差异与硬性冲突混淆。",
        "hard_line": "任一硬性约束失败即不通过。",
    },
}

ERROR_TOKEN_RE = re.compile(r"#(?:REF!|DIV/0!|VALUE!|NAME\?|N/A|NUM!)")
SHEET_REF_RE = re.compile(r"'([^']+)'!")


def _safe_sheet_filename(sheet_name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", sheet_name)
    return f"preview-{cleaned}.png"


def _thin_border() -> Border:
    side = Side(style="thin", color=COLORS["border"])
    return Border(left=side, right=side, top=side, bottom=side)


def _style_header(ws, row_idx: int, col_count: int) -> None:
    fill = PatternFill("solid", fgColor=COLORS["navy"])
    font = Font(name="Calibri", size=11, bold=True, color=COLORS["white"])
    align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    border = _thin_border()
    ws.row_dimensions[row_idx].height = 32
    for col_idx in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=col_idx)
        cell.fill = fill
        cell.font = font
        cell.alignment = align
        cell.border = border


def _style_body(ws, start_row: int, end_row: int, col_count: int) -> None:
    font = Font(name="Calibri", size=10, color=COLORS["text"])
    align = Alignment(vertical="top", wrap_text=True)
    border = _thin_border()
    for row_idx in range(start_row, end_row + 1):
        for col_idx in range(1, col_count + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = font
            cell.alignment = align
            cell.border = border


def _set_widths(ws, widths: dict[str, float]) -> None:
    for col_letter, width in widths.items():
        ws.column_dimensions[col_letter].width = width


def _add_table(ws, ref: str, name: str) -> None:
    table = Table(displayName=name, ref=ref)
    table.tableStyleInfo = TableStyleInfo(
        name="TableStyleLight1",
        showFirstColumn=False,
        showLastColumn=False,
        showRowStripes=True,
        showColumnStripes=False,
    )
    ws.add_table(table)


def _normalize_metric(metric: dict, index: int) -> dict:
    return {
        "id": str(metric.get("id") or f"M{index + 1}"),
        "name": str(metric.get("name") or f"指标{index + 1}"),
        "kind": str(metric.get("kind") or "binary"),
        "weight": float(metric.get("weight") or 0),
        "definition": str(metric.get("definition") or ""),
        "method": str(metric.get("method") or ""),
        "anchors": str(metric.get("anchors") or ""),
        "positive_examples": list(metric.get("positive_examples") or []),
        "negative_examples": list(metric.get("negative_examples") or []),
        "disagreement": str(metric.get("disagreement") or ""),
        "hard_line": str(metric.get("hard_line") or ""),
        "normalization": metric.get("normalization") if isinstance(metric.get("normalization"), dict) else None,
    }


def _scan_workbook_formula_errors(wb: Workbook) -> int:
    sheet_names = set(wb.sheetnames)
    errors = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for val in row:
                if not isinstance(val, str):
                    continue
                if ERROR_TOKEN_RE.search(val):
                    errors += 1
                    continue
                if val.startswith("="):
                    if val.count("(") != val.count(")"):
                        errors += 1
                        continue
                    for ref_sheet in SHEET_REF_RE.findall(val):
                        if ref_sheet not in sheet_names:
                            errors += 1
                            break
    return errors


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc" if bold else "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)] + "…"


def _render_sheet_preview(
    output_path: Path,
    sheet_title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[str]],
    total_rows: int,
) -> None:
    max_cols = min(len(headers), 8)
    vis_headers = headers[:max_cols]
    if len(headers) > max_cols:
        vis_headers[-1] = f"…共 {len(headers)} 列"

    max_rows = 12
    vis_rows = rows[:max_rows]

    font_title = _load_font(20, bold=True)
    font_sub = _load_font(12, bold=False)
    font_head = _load_font(13, bold=True)
    font_cell = _load_font(12, bold=False)

    padding = 24
    title_h = 46
    sub_h = 26
    header_h = 36
    row_h = 34
    footer_h = 28

    col_w = max(120, min(220, int((1120 - padding * 2) / max(1, len(vis_headers)))))
    img_w = max(920, padding * 2 + col_w * len(vis_headers))
    img_h = padding * 2 + title_h + sub_h + header_h + row_h * max(1, len(vis_rows)) + footer_h

    img = Image.new("RGB", (img_w, img_h), "#FFFFFF")
    draw = ImageDraw.Draw(img)

    # Top title banner
    draw.rectangle([padding, padding, img_w - padding, padding + title_h], fill="#17365D")
    draw.text((padding + 14, padding + 11), f"工作表：{sheet_title}", fill="#FFFFFF", font=font_title)

    # Subtitle bar
    sub_top = padding + title_h
    draw.rectangle([padding, sub_top, img_w - padding, sub_top + sub_h], fill="#F3F6F9", outline="#B7C9D6")
    draw.text((padding + 12, sub_top + 6), subtitle, fill="#4B5563", font=font_sub)

    # Table header
    head_top = sub_top + sub_h + 6
    max_chars = max(8, int((col_w - 16) / 11))
    for c_idx, col_name in enumerate(vis_headers):
        x0 = padding + c_idx * col_w
        x1 = x0 + col_w
        draw.rectangle([x0, head_top, x1, head_top + header_h], fill="#244B7A", outline="#B7C9D6")
        draw.text((x0 + 8, head_top + 9), _truncate_text(col_name, max_chars), fill="#FFFFFF", font=font_head)

    # Table body
    body_top = head_top + header_h
    for r_idx, row in enumerate(vis_rows):
        y0 = body_top + r_idx * row_h
        y1 = y0 + row_h
        bg = "#F8FAFC" if r_idx % 2 == 1 else "#FFFFFF"
        for c_idx in range(len(vis_headers)):
            x0 = padding + c_idx * col_w
            x1 = x0 + col_w
            val = ""
            if c_idx < len(row):
                val = str(row[c_idx] if row[c_idx] is not None else "")
            if len(headers) > max_cols and c_idx == len(vis_headers) - 1:
                val = "…"
            cell_bg = bg
            text_color = "#1F2937"
            if val in ("通过", "已检查", "已更新"):
                cell_bg = "#E8F5E9"
                text_color = "#1B5E20"
            elif val in ("不通过", "错误", "需修正"):
                cell_bg = "#FCE4D6"
                text_color = "#9C0006"
            elif val in ("待评分", "待裁定", "待填输出"):
                cell_bg = "#FFF8E1"
                text_color = "#7F6000"
            draw.rectangle([x0, y0, x1, y1], fill=cell_bg, outline="#D6E0EA")
            draw.text((x0 + 8, y0 + 9), _truncate_text(val, max_chars), fill=text_color, font=font_cell)

    footer_top = body_top + row_h * max(1, len(vis_rows)) + 8
    footer_note = (
        f"预览展示前 {len(vis_rows)} 行（共 {total_rows} 行，{len(headers)} 列）；完整联动公式与下拉校验请下载 XLSX 查看。"
        if total_rows > len(vis_rows)
        else f"共 {total_rows} 行，{len(headers)} 列；完整联动公式与样式请下载 XLSX 查看。"
    )
    draw.text((padding, footer_top), footer_note, fill="#6B7280", font=font_sub)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(output_path, format="PNG")


def build_eval_workbook(csv_path: Path, output_path: Path, config_path: Path | None = None) -> dict:
    """Build the 4-sheet linked eval workbook (.xlsx) and render 4 PNG previews."""
    csv_text = csv_path.read_text(encoding="utf-8").lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise ValueError("无法解析 CSV 表头")
    header = [str(h or "").strip() for h in reader.fieldnames]
    missing = [h for h in REQUIRED_HEADERS if h not in header]
    if missing:
        raise ValueError(f"输入 CSV 缺少列：{'、'.join(missing)}")

    rows: list[dict[str, str]] = []
    for raw_row in reader:
        if not any(str(v or "").strip() for v in raw_row.values()):
            continue
        rows.append({h: str(raw_row.get(h) or "").strip() for h in REQUIRED_HEADERS})
    if not rows:
        raise ValueError("输入 CSV 没有有效样本")

    config = dict(DEFAULT_CONFIG)
    if config_path and config_path.is_file():
        loaded_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded_cfg, dict):
            config.update(loaded_cfg)

    metrics = [_normalize_metric(m, i) for i, m in enumerate(config.get("metrics") or [])]
    if not metrics or len(metrics) > 5:
        raise ValueError("metrics 必须有 1–5 个指标")
    seen_ids: set[str] = set()
    for metric in metrics:
        if metric["id"] in seen_ids:
            raise ValueError(f"指标 id 重复：{metric['id']}")
        seen_ids.add(metric["id"])
        if metric["kind"] not in ("binary", "scale5", "number"):
            raise ValueError(f"不支持的指标类型：{metric['kind']}")
        if len(metric["positive_examples"]) < 2 or len(metric["negative_examples"]) < 2:
            raise ValueError(f"{metric['id']} 必须有至少 2 个正例和 2 个反例")

    weight_sum = sum(m["weight"] for m in metrics)
    config_problems: list[str] = []
    if abs(weight_sum - 1.0) > 0.001:
        config_problems.append(f"权重合计为 {weight_sum:.4f}，应为 1")
    for metric in metrics:
        if metric["kind"] == "number":
            norm = metric.get("normalization") or {}
            try:
                ok_norm = float(norm.get("max", 0)) > float(norm.get("min", 0))
            except (TypeError, ValueError):
                ok_norm = False
            if not ok_norm:
                config_problems.append(f"{metric['id']} 为 number，必须配置 normalization.min/max 才能计入加权参考分")
    config_error = "；".join(config_problems)
    veto = {**DEFAULT_CONFIG["veto"], **(config.get("veto") or {})}
    last_row = len(rows) + 1

    wb = Workbook()
    eval_sheet = wb.active
    eval_sheet.title = "评测集"
    workbench_sheet = wb.create_sheet("评分工作台")
    standards_sheet = wb.create_sheet("评分标准")
    summary_sheet = wb.create_sheet("评分汇总")

    # 1. 评测集
    eval_sheet.append(REQUIRED_HEADERS)
    eval_rows_data: list[list[str]] = []
    for row in rows:
        vals = [row[h] for h in REQUIRED_HEADERS]
        eval_rows_data.append(vals)
        eval_sheet.append(vals)
    _style_header(eval_sheet, 1, len(REQUIRED_HEADERS))
    _style_body(eval_sheet, 2, last_row, len(REQUIRED_HEADERS))
    eval_sheet.freeze_panes = "B2"
    eval_sheet.views.sheetView[0].showGridLines = False
    _set_widths(eval_sheet, {"A": 12, "B": 20, "C": 20, "D": 68, "E": 12, "F": 22, "G": 44, "H": 48, "I": 48, "J": 14})
    _add_table(eval_sheet, f"A1:J{last_row}", "EvalCasesTable")

    # 2. 评分工作台
    identity = ["case_id", "评测对象", "场景分类", "难度", "样本类型", "模型输出"]
    metric_headers = [f"{m['id']}｜{m['name']}" for m in metrics]
    workbench_header = [
        *identity,
        *metric_headers,
        "硬性否决（通过/不通过）",
        "否决原因",
        "评分理由",
        "是否Bad Case（公式）",
        "测试输入",
        "预期表现",
        "硬性约束",
        "重点观察项",
        "数据来源（AI合成）",
        "评分标准版本",
    ]
    metric_start = len(identity) + 1
    metric_cols = [get_column_letter(metric_start + i) for i in range(len(metrics))]
    veto_col = get_column_letter(metric_start + len(metrics))
    veto_reason_col = get_column_letter(metric_start + len(metrics) + 1)
    score_reason_col = get_column_letter(metric_start + len(metrics) + 2)
    bad_col = get_column_letter(metric_start + len(metrics) + 3)
    context_start = metric_start + len(metrics) + 4
    workbench_last_col = get_column_letter(len(workbench_header))
    version_str = str(config.get("version") or "eval-workbook-v1.0")

    workbench_sheet.append(workbench_header)
    risky_templates = [
        f"{metric_cols[i]}{{r}}=0" if m["kind"] == "binary" else f"{metric_cols[i]}{{r}}<=2"
        for i, m in enumerate(metrics)
        if m["kind"] in ("binary", "scale5")
    ]
    workbench_preview_rows: list[list[str]] = []
    for idx, row in enumerate(rows):
        r = idx + 2
        filled_checks = [f'F{r}<>""', *[f'{c}{r}<>""' for c in metric_cols], f'{veto_col}{r}<>""']
        bad_expr = f"OR({','.join(t.format(r=r) for t in risky_templates)})" if risky_templates else "FALSE"
        bad_formula = f'=IF(OR({",".join(filled_checks)}),IF({veto_col}{r}="不通过","是",IF({bad_expr},"需复核","否")),"")'
        wb_row = [
            row["case_id"], row["评测对象"], row["场景分类"], row["难度"], row["样本类型"], None,
            *([None] * len(metrics)), None, None, None, bad_formula,
            row["测试输入"], row["预期表现"], row["硬性约束"], row["重点观察项"], row["数据来源（AI合成）"], version_str,
        ]
        workbench_sheet.append(wb_row)
        workbench_preview_rows.append([
            row["case_id"], row["评测对象"], row["场景分类"], row["难度"], row["样本类型"], "（待填输出）",
            *(["—"] * len(metrics)), "待裁定", "", "", "（公式）",
        ])

    _style_header(workbench_sheet, 1, len(workbench_header))
    _style_body(workbench_sheet, 2, last_row, len(workbench_header))
    workbench_sheet.freeze_panes = "G2"
    workbench_sheet.views.sheetView[0].showGridLines = False
    widths: dict[str, float] = {"A": 12, "B": 20, "C": 20, "D": 12, "E": 22, "F": 56}
    for col in metric_cols:
        widths[col] = 18
    widths[veto_col] = 20
    widths[veto_reason_col] = 34
    widths[score_reason_col] = 40
    widths[bad_col] = 18
    for i in range(6):
        widths[get_column_letter(context_start + i)] = 68 if i == 0 else (44 if i == 1 else (48 if i < 5 else 24))
    _set_widths(workbench_sheet, widths)

    for i, metric in enumerate(metrics):
        col = metric_cols[i]
        rng = f"{col}2:{col}{last_row}"
        if metric["kind"] == "binary":
            dv = DataValidation(type="list", formula1='"0,1"', allow_blank=True)
            workbench_sheet.add_data_validation(dv)
            dv.add(rng)
        elif metric["kind"] == "scale5":
            dv = DataValidation(type="whole", operator="between", formula1="1", formula2="5", allow_blank=True)
            workbench_sheet.add_data_validation(dv)
            dv.add(rng)

    veto_dv = DataValidation(type="list", formula1='"通过,不通过"', allow_blank=True)
    workbench_sheet.add_data_validation(veto_dv)
    veto_dv.add(f"{veto_col}2:{veto_col}{last_row}")

    red_fill = PatternFill("solid", fgColor=COLORS["red_bg"])
    red_font = Font(name="Calibri", size=10, bold=True, color=COLORS["red_fg"])
    amber_fill = PatternFill("solid", fgColor=COLORS["amber_bg"])
    amber_font = Font(name="Calibri", size=10, bold=True, color=COLORS["amber_fg"])
    workbench_sheet.conditional_formatting.add(
        f"{bad_col}2:{bad_col}{last_row}",
        CellIsRule(operator="equal", formula=['"是"'], fill=red_fill, font=red_font),
    )
    workbench_sheet.conditional_formatting.add(
        f"{bad_col}2:{bad_col}{last_row}",
        CellIsRule(operator="equal", formula=['"需复核"'], fill=amber_fill, font=amber_font),
    )
    workbench_sheet.conditional_formatting.add(
        f"{veto_col}2:{veto_col}{last_row}",
        CellIsRule(operator="equal", formula=['"不通过"'], fill=red_fill, font=red_font),
    )
    _add_table(workbench_sheet, f"A1:{workbench_last_col}{last_row}", "ScoringWorkbenchTable")

    # 3. 评分标准
    standards_header = ["维度", "定义", "权重/门槛", "打分方式", "档位锚点", "正例", "反例", "易分歧点", "硬性线"]
    standard_rows: list[list[str]] = []
    for m in metrics:
        standard_rows.append([
            f"{m['id']}｜{m['name']}",
            m["definition"],
            f"{round(m['weight'] * 100, 1):g}%",
            m["method"],
            m["anchors"],
            "；".join(m["positive_examples"]),
            "；".join(m["negative_examples"]),
            m["disagreement"],
            m["hard_line"],
        ])
    standard_rows.append([
        str(veto.get("name") or "硬性约束"),
        str(veto.get("definition") or ""),
        "独立硬门槛",
        str(veto.get("method") or "二值：通过/不通过"),
        "通过=满足全部硬性条件；不通过=任一硬性条件失败。",
        "；".join(veto.get("positive_examples") or []),
        "；".join(veto.get("negative_examples") or []),
        str(veto.get("disagreement") or ""),
        str(veto.get("hard_line") or ""),
    ])
    standards_sheet.append(standards_header)
    for srow in standard_rows:
        standards_sheet.append(srow)
    _style_header(standards_sheet, 1, len(standards_header))
    _style_body(standards_sheet, 2, len(standard_rows) + 1, len(standards_header))
    standards_sheet.freeze_panes = "A2"
    standards_sheet.views.sheetView[0].showGridLines = False
    _set_widths(standards_sheet, {"A": 24, "B": 44, "C": 18, "D": 32, "E": 58, "F": 44, "G": 44, "H": 48, "I": 48})
    _add_table(standards_sheet, f"A1:I{len(standard_rows) + 1}", "ScoringStandardsTable")

    # 4. 评分汇总
    title_text = str(config.get("title") or "产品输出质量评测汇总")
    summary_sheet.merge_cells("A1:F1")
    summary_sheet["A1"] = title_text
    summary_sheet["A1"].fill = PatternFill("solid", fgColor=COLORS["navy"])
    summary_sheet["A1"].font = Font(name="Calibri", size=14, bold=True, color=COLORS["white"])
    summary_sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
    summary_sheet.row_dimensions[1].height = 34

    summary_sheet.merge_cells("A2:F2")
    summary_sheet["A2"] = "填入‘评分工作台’后，以下结果由公式自动更新；硬性否决独立判断，不被平均分抵消。"
    summary_sheet["A2"].fill = PatternFill("solid", fgColor=COLORS["gray"])
    summary_sheet["A2"].font = Font(name="Calibri", size=10, italic=True, color=COLORS["text"])
    summary_sheet["A2"].alignment = Alignment(vertical="center", wrap_text=True)
    summary_sheet.row_dimensions[2].height = 24

    summary_headers = ["指标", "公式口径", "权重", "当前值", "状态", "备注"]
    for c_idx, text in enumerate(summary_headers, start=1):
        summary_sheet.cell(row=4, column=c_idx, value=text)
    _style_header(summary_sheet, 4, 6)

    score_prefix = "'评分工作台'!"
    summary_table_preview: list[list[str]] = [summary_headers]
    weighted_terms: list[str] = []

    for i, m in enumerate(metrics):
        row_idx = 5 + i
        col = metric_cols[i]
        label = f"{m['id']}｜{m['name']}"
        caliber = "通过数 / 已评分数" if m["kind"] == "binary" else "评分平均值"
        summary_sheet.cell(row=row_idx, column=1, value=label)
        summary_sheet.cell(row=row_idx, column=2, value=caliber)
        summary_sheet.cell(row=row_idx, column=3, value=m["weight"])
        summary_sheet.cell(row=row_idx, column=4, value=f'=IFERROR(AVERAGE({score_prefix}{col}2:{col}{last_row}),"")')
        summary_sheet.cell(row=row_idx, column=5, value=f'=IF(D{row_idx}="","待评分","已更新")')
        summary_sheet.cell(row=row_idx, column=6, value=m["definition"])
        summary_sheet.cell(row=row_idx, column=4).number_format = "0.0" if m["kind"] in ("scale5", "number") else "0.0%"
        summary_table_preview.append([label, caliber, f"{round(m['weight'] * 100)}%", "", "待评分", m["definition"]])
        if m["kind"] == "scale5":
            weighted_terms.append(f"D{row_idx}/5*{m['weight']}")
        elif m["kind"] == "binary":
            weighted_terms.append(f"D{row_idx}*{m['weight']}")
        elif m["kind"] == "number" and m.get("normalization"):
            nmin = float(m["normalization"].get("min", 0))
            nmax = float(m["normalization"].get("max", 0))
            if nmax > nmin:
                weighted_terms.append(f"(D{row_idx}-{nmin})/({nmax}-{nmin})*{m['weight']}")

    veto_row = 5 + len(metrics)
    bad_row = veto_row + 1
    output_row = bad_row + 1
    weighted_row = output_row + 1
    config_row = weighted_row + 1

    veto_name = str(veto.get("name") or "硬性约束")
    summary_sheet.cell(row=veto_row, column=1, value=veto_name)
    summary_sheet.cell(row=veto_row, column=2, value="通过数 / 已裁定数")
    summary_sheet.cell(row=veto_row, column=3, value=0)
    summary_sheet.cell(
        row=veto_row,
        column=4,
        value=f'=IFERROR(COUNTIF({score_prefix}{veto_col}2:{veto_col}{last_row},"通过")/(COUNTIF({score_prefix}{veto_col}2:{veto_col}{last_row},"通过")+COUNTIF({score_prefix}{veto_col}2:{veto_col}{last_row},"不通过")),"")',
    )
    summary_sheet.cell(row=veto_row, column=5, value=f'=IF(D{veto_row}="","待裁定",IF(D{veto_row}<1,"存在否决失败","已更新"))')
    summary_sheet.cell(row=veto_row, column=6, value="独立硬门槛")
    summary_table_preview.append([veto_name, "通过数 / 已裁定数", "0%", "", "待裁定", "独立硬门槛"])

    summary_sheet.cell(row=bad_row, column=1, value="Bad Case数")
    summary_sheet.cell(row=bad_row, column=2, value="是否Bad Case=是的case数")
    summary_sheet.cell(row=bad_row, column=3, value=0)
    summary_sheet.cell(row=bad_row, column=4, value=f'=COUNTIF({score_prefix}{bad_col}2:{bad_col}{last_row},"是")')
    summary_sheet.cell(row=bad_row, column=5, value=f'=IF(D{bad_row}=0,"无Bad Case","需复核")')
    summary_sheet.cell(row=bad_row, column=6, value="由工作台公式标记")
    summary_table_preview.append(["Bad Case数", "是否Bad Case=是的case数", "0%", "0", "无Bad Case", "由工作台公式标记"])

    summary_sheet.cell(row=output_row, column=1, value="已填模型输出数")
    summary_sheet.cell(row=output_row, column=2, value="模型输出非空case数")
    summary_sheet.cell(row=output_row, column=3, value=0)
    summary_sheet.cell(row=output_row, column=4, value=f'=COUNTIF({score_prefix}F2:F{last_row},"<>")')
    summary_sheet.cell(row=output_row, column=5, value=f'=IF(D{output_row}=0,"待填输出","已填输出")')
    summary_sheet.cell(row=output_row, column=6, value="用于判断是否已开始评分")
    summary_table_preview.append(["已填模型输出数", "模型输出非空case数", "0%", "0", "待填输出", "用于判断是否已开始评分"])

    summary_sheet.cell(row=weighted_row, column=1, value="加权参考分")
    summary_sheet.cell(row=weighted_row, column=2, value="按指标权重归一化后加权")
    summary_sheet.cell(row=weighted_row, column=3, value=None)
    weighted_formula = (
        f'=IF(COUNT(D5:D{4 + len(metrics)})<{len(weighted_terms)},"",{"+".join(weighted_terms)})'
        if weighted_terms
        else '=""'
    )
    summary_sheet.cell(row=weighted_row, column=4, value=weighted_formula)
    summary_sheet.cell(row=weighted_row, column=5, value=f'=IF(D{weighted_row}="","待评分","已更新")')
    summary_sheet.cell(row=weighted_row, column=6, value=config_error or "仅作参考；硬门槛失败时仍不通过")
    summary_table_preview.append(["加权参考分", "按指标权重归一化后加权", "", "", "待评分", config_error or "仅作参考；硬门槛失败时仍不通过"])

    cfg_val = "错误" if config_error else "通过"
    cfg_status = "需修正" if config_error else "已检查"
    summary_sheet.cell(row=config_row, column=1, value="配置状态")
    summary_sheet.cell(row=config_row, column=2, value="指标权重合计与指标定义检查")
    summary_sheet.cell(row=config_row, column=3, value=None)
    summary_sheet.cell(row=config_row, column=4, value=cfg_val)
    summary_sheet.cell(row=config_row, column=5, value=cfg_status)
    summary_sheet.cell(row=config_row, column=6, value=config_error or "配置通过")
    summary_table_preview.append(["配置状态", "指标权重合计与指标定义检查", "", cfg_val, cfg_status, config_error or "配置通过"])

    _style_body(summary_sheet, 5, config_row, 6)
    bold_font = Font(name="Calibri", size=10, bold=True, color=COLORS["text"])
    for r in range(5, config_row + 1):
        summary_sheet.cell(row=r, column=1).font = bold_font
        summary_sheet.cell(row=r, column=3).number_format = "0%"
    summary_sheet.cell(row=veto_row, column=4).number_format = "0.0%"
    summary_sheet.cell(row=bad_row, column=4).number_format = "0"
    summary_sheet.cell(row=output_row, column=4).number_format = "0"
    summary_sheet.cell(row=weighted_row, column=4).number_format = "0.0%"
    summary_sheet.freeze_panes = "A5"
    summary_sheet.views.sheetView[0].showGridLines = False
    _set_widths(summary_sheet, {"A": 28, "B": 44, "C": 14, "D": 16, "E": 18, "F": 58})
    _add_table(summary_sheet, f"A4:F{config_row}", "SummaryTable")

    formula_errors = _scan_workbook_formula_errors(wb)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)

    # Render 4 sheet previews as PNG using Pillow
    previews_spec = [
        ("评测集", f"{title_text} · 规范 10 列评测样本", REQUIRED_HEADERS, eval_rows_data, len(eval_rows_data)),
        ("评分工作台", f"{title_text} · 含动态指标下拉校验与 Bad Case 联动公式", workbench_header, workbench_preview_rows, len(workbench_preview_rows)),
        ("评分标准", f"{title_text} · {len(metrics)} 个核心指标 + 1 个独立硬性否决项", standards_header, standard_rows, len(standard_rows)),
        ("评分汇总", f"{title_text} · 自动跨表汇总与权重状态校验", summary_headers, summary_table_preview[1:], len(summary_table_preview) - 1),
    ]
    previews: list[dict[str, str]] = []
    for sheet_name, sub, hdrs, body_rows, total in previews_spec:
        filename = _safe_sheet_filename(sheet_name)
        _render_sheet_preview(output_path.parent / filename, sheet_name, sub, hdrs, body_rows, total)
        previews.append({"sheet": sheet_name, "file": filename})

    return {
        "summary_table": summary_table_preview,
        "formula_errors": formula_errors,
        "previews": previews,
    }
