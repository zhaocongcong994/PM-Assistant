"""Rich, self-contained HTML and inline-SVG renderer for Nexus product teardowns.

All generated HTML is static, script-free, and CSP-safe (`default-src 'none';
style-src 'unsafe-inline'`), working identically in the sandboxed workbench
preview iframe and in offline downloaded ZIP archives.
"""

from __future__ import annotations

import html
import re
from collections import Counter


PHASE_META = {
    "journey": {
        "round": "Round 1",
        "label": "用户旅程图",
        "accent": "#2563eb",
        "accent_soft": "#eff6ff",
        "tagline": "基于截图证据还原三泳道用户旅程、分支决策、情绪痛点与机会点",
    },
    "contracts": {
        "round": "Round 2",
        "label": "Agent 契约",
        "accent": "#7c3aed",
        "accent_soft": "#f5f3ff",
        "tagline": "识别实际出现的 Agent，拆解 I/O 契约、工具表、全局上下文与数据流",
    },
    "prompts": {
        "round": "Round 3",
        "label": "参考 System Prompt",
        "accent": "#0d9488",
        "accent_soft": "#f0fdfa",
        "tagline": "单 Agent 功能等价 System Prompt、状态机、规则追溯与最小测试集",
    },
    "architecture": {
        "round": "Round 4",
        "label": "产品全景架构图",
        "accent": "#0f766e",
        "accent_soft": "#ecfdf5",
        "tagline": "9 层产品分层架构、数据实体 ER 图、端到端时序图、全景主图与 As-Is / To-Be",
    },
    "summary": {
        "round": "Round 5",
        "label": "拆解汇总",
        "accent": "#1e6b4b",
        "accent_soft": "#eff6f0",
        "tagline": "全流程拆解总入口：执行摘要、交付物索引、证据分布与关键风险",
    },
}

DELIVERABLE_PHASE_MAP = (
    ("用户旅程", "journey", "journey.html"),
    ("agent契约", "contracts", "agent-contracts.html"),
    ("agent 契约", "contracts", "agent-contracts.html"),
    ("systemprompt", "prompts", "agent-prompts.html"),
    ("system prompt", "prompts", "agent-prompts.html"),
    ("prompt", "prompts", "agent-prompts.html"),
    ("全景架构", "architecture", "architecture.html"),
    ("架构图", "architecture", "architecture.html"),
    ("拆解汇总", "summary", "index.html"),
)

JOURNEY_TABLE_FIELDS = (
    ("用户目标", "用户目标"),
    ("用户动作", "用户动作"),
    ("页面反馈", "页面反馈"),
    ("用户决定", "用户需要做的决定"),
    ("用户需要做的决定", "用户需要做的决定"),
    ("状态变化", "页面/资产状态变化"),
    ("页面/资产状态变化", "页面/资产状态变化"),
    ("问题/阻力", "问题或阻力"),
    ("问题或阻力", "问题或阻力"),
    ("证据", "证据"),
)

INLINE_TAG_RE = re.compile(
    r"【(页面事实|合理推断|尚未确认|已确认|建议设计|未知|事实规则|推断规则|建议规则|已确认展示实体|合理推断实体)】"
)


def _esc(value: str) -> str:
    return html.escape(str(value), quote=True)


def _wrap_lines(text: str, width: int = 16) -> list[str]:
    """Wrap CJK/Latin text into lines of approximate visual width for SVG labels."""
    text = text.strip()
    if not text:
        return [""]
    lines: list[str] = []
    current: list[str] = []
    acc = 0.0
    for ch in text:
        if ch == "\n":
            lines.append("".join(current))
            current = []
            acc = 0.0
            continue
        w = 1.0 if ord(ch) > 127 else 0.56
        if acc + w > width and current:
            lines.append("".join(current))
            current = [ch]
            acc = w
        else:
            current.append(ch)
            acc += w
    if current:
        lines.append("".join(current))
    return lines[:4]


def _svg_text_lines(x: float, y: float, lines: list[str], *, font_size: int = 12,
                    fill: str = "#1f2937", anchor: str = "middle",
                    font_weight: str = "500", line_height: float = 1.35) -> str:
    total_h = (len(lines) - 1) * font_size * line_height
    start_y = y - total_h / 2 + font_size * 0.35
    tspans = []
    for idx, line in enumerate(lines):
        dy = f"{start_y + idx * font_size * line_height:.1f}"
        tspans.append(f'<tspan x="{x:.1f}" y="{dy}">{_esc(line)}</tspan>')
    return (
        f'<text text-anchor="{anchor}" font-size="{font_size}" font-weight="{font_weight}" '
        f'fill="{fill}" font-family="system-ui,-apple-system,sans-serif">{"".join(tspans)}</text>'
    )


def _highlight_inline_tags(text: str) -> str:
    """Escape text and style 【已确认】/【合理推断】/【未知】 etc. inline badges."""
    escaped = _esc(text)

    def repl(match: re.Match[str]) -> str:
        tag = match.group(1)
        tone = "fact"
        if tag in ("合理推断", "推断规则", "合理推断实体"):
            tone = "infer"
        elif tag in ("尚未确认", "未知"):
            tone = "unknown"
        elif tag in ("建议设计", "建议规则"):
            tone = "suggest"
        return f'<span class="inline-tag" data-tone="{tone}">{_esc(tag)}</span>'

    return INLINE_TAG_RE.sub(repl, escaped)


# ---------------------------------------------------------------------------
# Pure-Python Mermaid -> Inline SVG Renderers
# ---------------------------------------------------------------------------

def _detect_mermaid(text: str) -> tuple[str, str] | None:
    """Detect raw or fenced Mermaid code inside item text."""
    stripped = text.strip()
    fenced = re.search(r"```mermaid\s*(.*?)```", stripped, flags=re.I | re.S)
    code = fenced.group(1).strip() if fenced else stripped
    first = code.splitlines()[0].strip() if code else ""
    if re.match(r"^(?:flowchart|graph)\s+(?:TB|TD|BT|LR|RL)\b", first, re.I):
        return "flowchart", code
    if re.match(r"^sequenceDiagram\b", first, re.I):
        return "sequence", code
    if re.match(r"^erDiagram\b", first, re.I):
        return "er", code
    if re.match(r"^stateDiagram(?:-v2)?\b", first, re.I):
        return "state", code
    return None


def _parse_mermaid_node_token(token: str) -> tuple[str, str | None, str]:
    """Parse node token like `U[用户]` or `D{是否满意}` -> (id, label, shape)."""
    token = token.strip()
    patterns = (
        (r"^([A-Za-z0-9_.-]+)\(\[(.*?)\]\)$", "stadium"),
        (r"^([A-Za-z0-9_.-]+)\(\((.*?)\)\)$", "circle"),
        (r"^([A-Za-z0-9_.-]+)\{(.*?)\}$", "diamond"),
        (r"^([A-Za-z0-9_.-]+)\[(.*?)\]$", "rect"),
        (r"^([A-Za-z0-9_.-]+)\((.*?)\)$", "round"),
    )
    for pattern, shape in patterns:
        match = re.match(pattern, token)
        if match:
            label = match.group(2).strip().strip('"').strip("'")
            return match.group(1), label, shape
    clean_id = re.sub(r"[^A-Za-z0-9_.-]", "", token)
    return clean_id or token, None, "rect"


def _render_flowchart_svg(code: str) -> str:
    """Render Mermaid flowchart/graph (with optional subgraphs) to clean inline SVG."""
    subgraphs: list[dict] = []
    current_sg: dict | None = None
    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    node_order: list[str] = []
    risk_nodes: set[str] = set()

    edge_re = re.compile(
        r"^(.+?)\s*(-->|-.->|==>|--\s+([^->]+?)\s+-->|-\.\s+([^->]+?)\s+\.->|==\s+([^=>]+?)\s+==>)\s*(?:\|([^|]+)\|)?\s*(.+)$"
    )
    sg_re = re.compile(r"^subgraph\s+([A-Za-z0-9_.-]+)(?:\s*\[(.*?)\])?(?:\s+\"(.*?)\")?$", re.I)

    def ensure_node(nid: str, label: str | None = None, shape: str = "rect", sg_id: str | None = None) -> None:
        if nid not in nodes:
            nodes[nid] = {"id": nid, "label": label or nid, "shape": shape, "sg": sg_id}
            node_order.append(nid)
        else:
            if label:
                nodes[nid]["label"] = label
            if shape != "rect":
                nodes[nid]["shape"] = shape
            if sg_id and not nodes[nid]["sg"]:
                nodes[nid]["sg"] = sg_id

    for raw in code.splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        if line.lower() == "end":
            current_sg = None
            continue
        if line.lower().startswith(("style ", "classdef ", "class ", "linkstyle ")):
            if "red" in line.lower() or "#ef4444" in line.lower() or "#dc2626" in line.lower() or "risk" in line.lower():
                parts = line.split()
                if len(parts) >= 2:
                    for nid in parts[1].split(","):
                        risk_nodes.add(nid.strip())
            continue
        sg_match = sg_re.match(line)
        if sg_match:
            sg_id = sg_match.group(1)
            sg_title = (sg_match.group(2) or sg_match.group(3) or sg_id).strip().strip('"')
            current_sg = {"id": sg_id, "title": sg_title, "nodes": []}
            subgraphs.append(current_sg)
            continue
        edge_match = edge_re.match(line)
        if edge_match:
            left_tok, op, lbl1, lbl2, lbl3, pipe_lbl, right_tok = edge_match.groups()
            src_id, src_lbl, src_shape = _parse_mermaid_node_token(left_tok)
            dst_id, dst_lbl, dst_shape = _parse_mermaid_node_token(right_tok)
            ensure_node(src_id, src_lbl, src_shape, current_sg["id"] if current_sg else None)
            ensure_node(dst_id, dst_lbl, dst_shape, current_sg["id"] if current_sg else None)
            if current_sg:
                for nid in (src_id, dst_id):
                    if nid not in current_sg["nodes"]:
                        current_sg["nodes"].append(nid)
            style = "solid"
            if "-." in op:
                style = "dashed"
            elif "==" in op:
                style = "thick"
            label = (pipe_lbl or lbl1 or lbl2 or lbl3 or "").strip()
            edges.append({"src": src_id, "dst": dst_id, "style": style, "label": label})
            continue
        nid, lbl, shape = _parse_mermaid_node_token(line)
        if nid and (lbl is not None or current_sg is not None):
            ensure_node(nid, lbl, shape, current_sg["id"] if current_sg else None)
            if current_sg and nid not in current_sg["nodes"]:
                current_sg["nodes"].append(nid)

    if not nodes:
        return f'<pre class="mermaid-fallback">{_esc(code)}</pre>'

    # Group nodes into visual rows (by subgraph if present, else chunks of 4)
    groups: list[dict] = []
    placed: set[str] = set()
    for sg in subgraphs:
        sg_nodes = [nid for nid in sg["nodes"] if nid in nodes and nid not in placed]
        if sg_nodes:
            groups.append({"id": sg["id"], "title": sg["title"], "nodes": sg_nodes})
            placed.update(sg_nodes)
    remaining = [nid for nid in node_order if nid not in placed]
    if remaining:
        for i in range(0, len(remaining), 4):
            groups.append({"id": f"G{i}", "title": "" if not subgraphs else "其他节点", "nodes": remaining[i:i + 4]})

    palette = [
        ("#eff6ff", "#bfdbfe", "#1d4ed8"),
        ("#f0fdfa", "#99f6e4", "#0f766e"),
        ("#f5f3ff", "#ddd6fe", "#6d28d9"),
        ("#ecfdf5", "#a7f3d0", "#047857"),
        ("#fffbeb", "#fde68a", "#b45309"),
        ("#fdf2f8", "#fbcfe8", "#be185d"),
        ("#f1f5f9", "#cbd5e1", "#334155"),
        ("#eef2ff", "#c7d2fe", "#4338ca"),
        ("#fef2f2", "#fecaca", "#b91c1c"),
    ]

    canvas_w = 880
    pad_x = 24
    inner_w = canvas_w - pad_x * 2
    box_h = 46
    box_gap_x = 12
    box_gap_y = 12
    sg_pad_top = 34
    sg_pad_bottom = 14
    sg_gap = 18

    coords: dict[str, tuple[float, float, float, float]] = {}
    sg_rects: list[tuple[dict, float, float, tuple[str, str, str]]] = []
    cursor_y = 18.0

    for g_idx, group in enumerate(groups):
        colors = palette[g_idx % len(palette)]
        g_nodes = group["nodes"]
        cols = min(4, max(1, len(g_nodes)))
        rows = (len(g_nodes) + cols - 1) // cols
        header_h = sg_pad_top if group["title"] else 14
        sg_h = header_h + rows * box_h + (rows - 1) * box_gap_y + sg_pad_bottom
        sg_rects.append((group, cursor_y, sg_h, colors))

        for idx, nid in enumerate(g_nodes):
            r = idx // cols
            c = idx % cols
            row_count = min(cols, len(g_nodes) - r * cols)
            avail = inner_w - 28 - (row_count - 1) * box_gap_x
            w = min(195.0, avail / row_count)
            row_total_w = row_count * w + (row_count - 1) * box_gap_x
            start_x = pad_x + (inner_w - row_total_w) / 2
            x = start_x + c * (w + box_gap_x)
            y = cursor_y + header_h + r * (box_h + box_gap_y)
            coords[nid] = (x, y, w, float(box_h))

        cursor_y += sg_h + sg_gap

    # Reserve space for legend if edges exist
    legend_h = 34 if edges else 8
    total_h = int(cursor_y + legend_h)

    parts = [
        f'<svg class="teardown-svg" viewBox="0 0 {canvas_w} {total_h}" width="100%" '
        f'role="img" aria-label="架构与流程图" xmlns="http://www.w3.org/2000/svg">',
        "<defs>"
        '<marker id="arr-solid" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#475569"/></marker>'
        '<marker id="arr-dashed" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/></marker>'
        '<marker id="arr-thick" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#0f766e"/></marker>'
        "</defs>",
    ]

    # Subgraph backgrounds
    for group, y, h, (bg, border, title_col) in sg_rects:
        parts.append(
            f'<rect x="{pad_x}" y="{y:.1f}" width="{inner_w}" height="{h:.1f}" rx="10" '
            f'fill="{bg}" stroke="{border}" stroke-width="1.2"/>'
        )
        if group["title"]:
            parts.append(
                f'<text x="{pad_x + 14}" y="{y + 22:.1f}" font-size="13" font-weight="700" '
                f'fill="{title_col}" font-family="system-ui,-apple-system,sans-serif">{_esc(group["title"])}</text>'
            )

    # Edges (drawn behind nodes when spanning layers, with clean curved paths)
    for edge in edges:
        if edge["src"] not in coords or edge["dst"] not in coords:
            continue
        sx, sy, sw, sh = coords[edge["src"]]
        dx, dy, dw, dh = coords[edge["dst"]]
        x1, y1 = sx + sw / 2, sy + sh
        x2, y2 = dx + dw / 2, dy
        if abs(sy - dy) < 10:
            # Same row horizontal edge
            if sx < dx:
                x1, y1 = sx + sw, sy + sh / 2
                x2, y2 = dx, dy + dh / 2
            else:
                x1, y1 = sx, sy + sh / 2
                x2, y2 = dx + dw, dy + dh / 2
            path_d = f"M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + x2) / 2, y1 - 6
        elif sy > dy:
            # Upward feedback edge
            x1, y1 = sx + sw * 0.75, sy
            x2, y2 = dx + dw * 0.75, dy + dh
            mid_y = (y1 + y2) / 2
            path_d = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {mid_y:.1f}, {x2:.1f} {mid_y:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + x2) / 2 + 6, mid_y
        else:
            mid_y = (y1 + y2) / 2
            path_d = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {mid_y:.1f}, {x2:.1f} {mid_y:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + x2) / 2, mid_y

        stroke = "#475569"
        dash = ""
        width = "1.4"
        marker = "url(#arr-solid)"
        if edge["style"] == "dashed":
            stroke = "#64748b"
            dash = ' stroke-dasharray="5,4"'
            marker = "url(#arr-dashed)"
        elif edge["style"] == "thick":
            stroke = "#0f766e"
            dash = ' stroke-dasharray="2,3"'
            width = "2.2"
            marker = "url(#arr-thick)"
        parts.append(
            f'<path d="{path_d}" fill="none" stroke="{stroke}" stroke-width="{width}"{dash} '
            f'marker-end="{marker}" opacity="0.82"/>'
        )
        if edge["label"]:
            lbl = edge["label"][:18]
            bw = max(36, len(lbl) * 10 + 10)
            parts.append(
                f'<rect x="{lx - bw / 2:.1f}" y="{ly - 9:.1f}" width="{bw:.1f}" height="17" rx="4" '
                f'fill="#ffffff" stroke="#e2e8f0" stroke-width="0.8" opacity="0.94"/>'
                f'<text x="{lx:.1f}" y="{ly + 3.5:.1f}" text-anchor="middle" font-size="10.5" '
                f'fill="#334155" font-family="system-ui,-apple-system,sans-serif">{_esc(lbl)}</text>'
            )

    # Nodes
    for nid, (x, y, w, h) in coords.items():
        node = nodes[nid]
        is_risk = nid in risk_nodes or "冲突" in node["label"] or "风险" in node["label"] or "缺口" in node["label"]
        fill = "#fef2f2" if is_risk else "#ffffff"
        stroke = "#dc2626" if is_risk else "#94a3b8"
        text_fill = "#991b1b" if is_risk else "#1e293b"
        if node["shape"] == "diamond":
            cx, cy = x + w / 2, y + h / 2
            pts = f"{cx:.1f},{y:.1f} {x + w:.1f},{cy:.1f} {cx:.1f},{y + h:.1f} {x:.1f},{cy:.1f}"
            parts.append(f'<polygon points="{pts}" fill="#fffbeb" stroke="#d97706" stroke-width="1.4"/>')
        else:
            rx = "22" if node["shape"] == "stadium" else ("12" if node["shape"] == "round" else "7")
            parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" '
                f'fill="{fill}" stroke="{stroke}" stroke-width="1.25"/>'
            )
        lines = _wrap_lines(node["label"], width=max(8, int(w / 11)))
        parts.append(_svg_text_lines(x + w / 2, y + h / 2, lines, font_size=11.5, fill=text_fill))

    # Legend
    if edges:
        ly = total_h - 14
        parts.append(
            f'<g font-size="11" fill="#475569" font-family="system-ui,-apple-system,sans-serif">'
            f'<line x1="28" y1="{ly - 4}" x2="58" y2="{ly - 4}" stroke="#475569" stroke-width="1.5" marker-end="url(#arr-solid)"/>'
            f'<text x="66" y="{ly}">实线：已确认调用/数据流</text>'
            f'<line x1="226" y1="{ly - 4}" x2="256" y2="{ly - 4}" stroke="#64748b" stroke-width="1.5" stroke-dasharray="5,4" marker-end="url(#arr-dashed)"/>'
            f'<text x="264" y="{ly}">虚线：合理推断</text>'
            f'<line x1="372" y1="{ly - 4}" x2="402" y2="{ly - 4}" stroke="#0f766e" stroke-width="2.2" stroke-dasharray="2,3" marker-end="url(#arr-thick)"/>'
            f'<text x="410" y="{ly}">点线：建议设计/治理机制</text>'
            f'<rect x="572" y="{ly - 11}" width="12" height="12" rx="3" fill="#fef2f2" stroke="#dc2626"/>'
            f'<text x="590" y="{ly}">红框：状态冲突/校验缺口</text>'
            f"</g>"
        )

    parts.append("</svg>")
    return "".join(parts)


def _render_sequence_svg(code: str) -> str:
    """Render Mermaid sequenceDiagram to crisp inline SVG."""
    participants: list[tuple[str, str]] = []
    part_map: dict[str, str] = {}
    events: list[dict] = []
    autonumber = False

    def add_participant(pid: str, label: str | None = None) -> None:
        if pid not in part_map:
            part_map[pid] = label or pid
            participants.append((pid, part_map[pid]))
        elif label:
            part_map[pid] = label

    p_re = re.compile(r"^(?:participant|actor)\s+([A-Za-z0-9_.-]+)(?:\s+as\s+(.+))?$", re.I)
    m_re = re.compile(r"^([A-Za-z0-9_.-]+)\s*(-->>|->>|-->|->)\s*([A-Za-z0-9_.-]+)\s*:\s*(.*)$")
    block_stack: list[dict] = []
    blocks: list[dict] = []

    for raw in code.splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        if line.lower() == "autonumber":
            autonumber = True
            continue
        pm = p_re.match(line)
        if pm:
            add_participant(pm.group(1), (pm.group(2) or pm.group(1)).strip())
            continue
        if re.match(r"^(?:opt|alt|loop|par)\b", line, re.I):
            blk = {"label": line, "start": len(events), "end": len(events)}
            block_stack.append(blk)
            blocks.append(blk)
            continue
        if line.lower() == "end":
            if block_stack:
                block_stack.pop()["end"] = len(events)
            continue
        mm = m_re.match(line)
        if mm:
            src, arrow, dst, msg = mm.groups()
            add_participant(src)
            add_participant(dst)
            events.append({"src": src, "dst": dst, "dashed": arrow.startswith("--"), "msg": msg.strip()})

    if not participants or not events:
        return f'<pre class="mermaid-fallback">{_esc(code)}</pre>'

    col_w = max(86, min(124, int(980 / max(1, len(participants)))))
    pad_x = 24
    svg_w = max(720, pad_x * 2 + len(participants) * col_w)
    top_y = 20
    head_h = 44
    row_h = 34
    start_y = top_y + head_h + 24
    bottom_y = start_y + len(events) * row_h + 24
    svg_h = bottom_y + 20

    xs = {pid: pad_x + idx * col_w + col_w / 2 for idx, (pid, _) in enumerate(participants)}

    parts = [
        f'<svg class="teardown-svg" viewBox="0 0 {svg_w} {svg_h}" width="100%" '
        f'role="img" aria-label="端到端时序图" xmlns="http://www.w3.org/2000/svg">',
        "<defs>"
        '<marker id="seq-arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#334155"/></marker>'
        "</defs>",
    ]

    # Opt/alt blocks
    for blk in blocks:
        if blk["end"] <= blk["start"]:
            continue
        by = start_y + blk["start"] * row_h - 16
        bh = (blk["end"] - blk["start"]) * row_h + 14
        parts.append(
            f'<rect x="{pad_x - 8}" y="{by:.1f}" width="{svg_w - (pad_x - 8) * 2}" height="{bh:.1f}" rx="8" '
            f'fill="#fffbeb" fill-opacity="0.65" stroke="#f59e0b" stroke-dasharray="4,3" stroke-width="1.2"/>'
            f'<text x="{pad_x}" y="{by + 14:.1f}" font-size="11" font-weight="700" fill="#b45309" '
            f'font-family="system-ui,-apple-system,sans-serif">{_esc(blk["label"])}</text>'
        )

    # Lifelines & participant headers
    for pid, label in participants:
        cx = xs[pid]
        parts.append(
            f'<line x1="{cx:.1f}" y1="{top_y + head_h}" x2="{cx:.1f}" y2="{bottom_y}" '
            f'stroke="#cbd5e1" stroke-width="1.2" stroke-dasharray="4,4"/>'
        )
        bw = col_w - 10
        parts.append(
            f'<rect x="{cx - bw / 2:.1f}" y="{top_y}" width="{bw:.1f}" height="{head_h}" rx="7" '
            f'fill="#f0fdfa" stroke="#0d9488" stroke-width="1.2"/>'
        )
        lines = _wrap_lines(label, width=max(6, int(bw / 11)))
        parts.append(_svg_text_lines(cx, top_y + head_h / 2, lines, font_size=11, fill="#115e59", font_weight="600"))

    # Messages
    for idx, ev in enumerate(events, 1):
        y = start_y + (idx - 1) * row_h
        x1, x2 = xs[ev["src"]], xs[ev["dst"]]
        dash = ' stroke-dasharray="5,3"' if ev["dashed"] else ""
        label = f"{idx}. {ev['msg']}" if autonumber else ev["msg"]
        if len(label) > 34:
            label = label[:33] + "…"
        if abs(x1 - x2) < 1:
            parts.append(
                f'<path d="M {x1:.1f} {y - 4:.1f} H {x1 + 36:.1f} V {y + 12:.1f} H {x1 + 2:.1f}" '
                f'fill="none" stroke="#334155" stroke-width="1.3"{dash} marker-end="url(#seq-arr)"/>'
                f'<text x="{x1 + 42:.1f}" y="{y + 6:.1f}" font-size="10.5" fill="#1e293b" '
                f'font-family="system-ui,-apple-system,sans-serif">{_esc(label)}</text>'
            )
        else:
            parts.append(
                f'<line x1="{x1:.1f}" y1="{y:.1f}" x2="{x2:.1f}" y2="{y:.1f}" '
                f'stroke="#334155" stroke-width="1.3"{dash} marker-end="url(#seq-arr)"/>'
                f'<text x="{(x1 + x2) / 2:.1f}" y="{y - 5:.1f}" text-anchor="middle" font-size="10.5" '
                f'fill="#1e293b" font-family="system-ui,-apple-system,sans-serif">{_esc(label)}</text>'
            )

    parts.append("</svg>")
    return "".join(parts)


def _render_er_svg(code: str) -> str:
    """Render Mermaid erDiagram into a clean inline SVG entity-relationship diagram."""
    entities: list[str] = []
    rels: list[tuple[str, str, str, str]] = []
    rel_re = re.compile(r"^([A-Za-z0-9_.-]+)\s+([|o}{]+--[|o}{]+)\s+([A-Za-z0-9_.-]+)\s*:\s*(.*)$")

    def add_ent(name: str) -> None:
        if name not in entities:
            entities.append(name)

    for raw in code.splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        m = rel_re.match(line)
        if m:
            left, card, right, lbl = m.groups()
            add_ent(left)
            add_ent(right)
            rels.append((left, card, right, lbl.strip().strip('"')))

    if not entities:
        return f'<pre class="mermaid-fallback">{_esc(code)}</pre>'

    cols = min(3, max(2, len(entities)))
    box_w, box_h = 190, 44
    gap_x, gap_y = 82, 46
    pad_x, pad_y = 28, 24
    rows = (len(entities) + cols - 1) // cols
    svg_w = pad_x * 2 + cols * box_w + (cols - 1) * gap_x
    svg_h = pad_y * 2 + rows * box_h + (rows - 1) * gap_y

    coords: dict[str, tuple[float, float]] = {}
    for idx, ent in enumerate(entities):
        r, c = divmod(idx, cols)
        coords[ent] = (pad_x + c * (box_w + gap_x), pad_y + r * (box_h + gap_y))

    parts = [
        f'<svg class="teardown-svg" viewBox="0 0 {svg_w} {svg_h}" width="100%" '
        f'role="img" aria-label="数据实体 ER 图" xmlns="http://www.w3.org/2000/svg">',
    ]
    for left, card, right, lbl in rels:
        x1, y1 = coords[left]
        x2, y2 = coords[right]
        cx1, cy1 = x1 + box_w / 2, y1 + box_h / 2
        cx2, cy2 = x2 + box_w / 2, y2 + box_h / 2
        mx, my = (cx1 + cx2) / 2, (cy1 + cy2) / 2
        parts.append(
            f'<line x1="{cx1:.1f}" y1="{cy1:.1f}" x2="{cx2:.1f}" y2="{cy2:.1f}" '
            f'stroke="#64748b" stroke-width="1.4" opacity="0.8"/>'
        )
        tag = f"{lbl} ({card})" if lbl else card
        tw = max(44, len(tag) * 7.2 + 12)
        parts.append(
            f'<rect x="{mx - tw / 2:.1f}" y="{my - 9:.1f}" width="{tw:.1f}" height="18" rx="4" '
            f'fill="#ffffff" stroke="#cbd5e1" stroke-width="0.9"/>'
            f'<text x="{mx:.1f}" y="{my + 3.5:.1f}" text-anchor="middle" font-size="10" '
            f'fill="#334155" font-family="system-ui,-apple-system,sans-serif">{_esc(tag)}</text>'
        )
    for ent, (x, y) in coords.items():
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{box_w}" height="{box_h}" rx="8" '
            f'fill="#eef2ff" stroke="#4f46e5" stroke-width="1.3"/>'
        )
        parts.append(_svg_text_lines(x + box_w / 2, y + box_h / 2, [ent], font_size=12, fill="#312e81", font_weight="700"))
    parts.append("</svg>")
    return "".join(parts)


def _render_state_svg(code: str) -> str:
    """Render Mermaid stateDiagram or arrow-chain state text into inline SVG."""
    nodes: list[str] = []
    edges: list[tuple[str, str, str]] = []
    arrow_re = re.compile(r"^([^\s:-]+)\s*-->\s*([^\s:]+)(?:\s*:\s*(.*))?$")

    for raw in code.splitlines():
        line = raw.strip()
        if not line or line.startswith("%%") or line.lower().startswith("statediagram"):
            continue
        m = arrow_re.match(line)
        if m:
            src, dst, lbl = m.groups()
            src = "START" if src == "[*]" else src
            dst = "END" if dst == "[*]" else dst
            for n in (src, dst):
                if n not in nodes:
                    nodes.append(n)
            edges.append((src, dst, (lbl or "").strip()))

    if not nodes:
        # Try parsing natural arrow chains like: waiting_input → planning → executing
        chain_tokens = [tok.strip() for tok in re.split(r"\s*(?:→|->|=>)\s*", code.split("；")[0].split("\n")[0]) if tok.strip()]
        if len(chain_tokens) >= 2:
            for tok in chain_tokens:
                if tok not in nodes:
                    nodes.append(tok)
            for a, b in zip(chain_tokens, chain_tokens[1:]):
                edges.append((a, b, ""))

    if not nodes:
        return ""

    box_w, box_h = 136, 38
    gap_x = 34
    cols = min(5, max(1, len(nodes)))
    rows = (len(nodes) + cols - 1) // cols
    gap_y = 44
    pad = 22
    svg_w = pad * 2 + cols * box_w + (cols - 1) * gap_x
    svg_h = pad * 2 + rows * box_h + (rows - 1) * gap_y
    coords = {}
    for idx, n in enumerate(nodes):
        r, c = divmod(idx, cols)
        coords[n] = (pad + c * (box_w + gap_x), pad + r * (box_h + gap_y))

    parts = [
        f'<svg class="teardown-svg" viewBox="0 0 {svg_w} {svg_h}" width="100%" '
        f'role="img" aria-label="状态机流转图" xmlns="http://www.w3.org/2000/svg">',
        "<defs>"
        '<marker id="st-arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">'
        '<path d="M 0 1 L 10 5 L 0 9 z" fill="#0d9488"/></marker>'
        "</defs>",
    ]
    for src, dst, lbl in edges:
        x1, y1 = coords[src]
        x2, y2 = coords[dst]
        if abs(y1 - y2) < 5 and x2 > x1:
            sx, sy, dx, dy = x1 + box_w, y1 + box_h / 2, x2, y2 + box_h / 2
            d = f"M {sx:.1f} {sy:.1f} L {dx:.1f} {dy:.1f}"
        else:
            sx, sy, dx, dy = x1 + box_w / 2, y1 + box_h, x2 + box_w / 2, y2
            cy = (sy + dy) / 2
            d = f"M {sx:.1f} {sy:.1f} C {sx:.1f} {cy:.1f}, {dx:.1f} {cy:.1f}, {dx:.1f} {dy:.1f}"
        parts.append(f'<path d="{d}" fill="none" stroke="#0d9488" stroke-width="1.5" marker-end="url(#st-arr)"/>')
        if lbl:
            mx, my = (sx + dx) / 2, (sy + dy) / 2 - 5
            parts.append(
                f'<text x="{mx:.1f}" y="{my:.1f}" text-anchor="middle" font-size="10" fill="#475569" '
                f'font-family="system-ui,-apple-system,sans-serif">{_esc(lbl[:16])}</text>'
            )
    for n, (x, y) in coords.items():
        is_err = any(k in n.lower() for k in ("fail", "error", "interrupt"))
        fill = "#fef2f2" if is_err else "#f0fdfa"
        stroke = "#dc2626" if is_err else "#0d9488"
        text_fill = "#991b1b" if is_err else "#115e59"
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{box_w}" height="{box_h}" rx="19" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="1.3"/>'
        )
        parts.append(_svg_text_lines(x + box_w / 2, y + box_h / 2, _wrap_lines(n, 14), font_size=11, fill=text_fill, font_weight="600"))
    parts.append("</svg>")
    return "".join(parts)


def _render_mermaid_block(kind: str, code: str) -> str:
    if kind == "flowchart":
        svg = _render_flowchart_svg(code)
    elif kind == "sequence":
        svg = _render_sequence_svg(code)
    elif kind == "er":
        svg = _render_er_svg(code)
    else:
        svg = _render_state_svg(code) or f'<pre class="mermaid-fallback">{_esc(code)}</pre>'
    return (
        f'<div class="diagram-box">{svg}'
        f'<details class="diagram-source"><summary>查看 Mermaid 源码</summary>'
        f'<pre>{_esc(code)}</pre></details></div>'
    )


# ---------------------------------------------------------------------------
# Structured Pattern Parsers (Tables, Swimlanes, Prompts, Contracts, Layers)
# ---------------------------------------------------------------------------

def _render_table_html(headers: list[str], rows: list[list[str]], *, raw_html_cells: bool = False) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body_rows = []
    for row in rows:
        cells = []
        for idx, cell in enumerate(row):
            content = cell if raw_html_cells else _highlight_inline_tags(cell)
            cls = ' class="col-primary"' if idx == 0 else ""
            cells.append(f"<td{cls}>{content}</td>")
        body_rows.append(f"<tr>{''.join(cells)}</tr>")
    return f'<div class="table-wrap"><table class="teardown-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table></div>'


def _try_parse_markdown_table(text: str) -> tuple[list[str], list[list[str]]] | None:
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if len(lines) < 3 or not lines[0].startswith("|") or not re.match(r"^\|[\s:|-]+\|$", lines[1]):
        return None
    headers = [c.strip() for c in lines[0].strip("|").split("|")]
    rows = []
    for line in lines[2:]:
        if not line.startswith("|"):
            break
        cols = [c.strip() for c in line.strip("|").split("|")]
        while len(cols) < len(headers):
            cols.append("")
        rows.append(cols[:len(headers)])
    return (headers, rows) if rows else None


def _try_render_journey_evidence_table(section: dict, citation_markup) -> str | None:
    """Detect Round 1 用户旅程证据表 items and render as a rich 8-column HTML table."""
    if "证据表" not in section["title"]:
        return None
    headers = ["阶段", "用户目标", "用户动作", "页面反馈", "用户需要做的决定", "页面/资产状态变化", "问题或阻力", "证据"]
    rows: list[list[str]] = []
    field_keys = [k for k, _ in JOURNEY_TABLE_FIELDS]
    pattern = re.compile(r"(" + "|".join(re.escape(k) for k in field_keys) + r")[:：]")

    for item in section["items"]:
        text = item["text"]
        matches = list(pattern.finditer(text))
        if len(matches) < 3:
            return None
        parsed: dict[str, str] = {}
        for idx, m in enumerate(matches):
            key = m.group(1)
            start = m.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            val = text[start:end].strip().rstrip("。；;")
            canonical = dict(JOURNEY_TABLE_FIELDS)[key]
            parsed[canonical] = val
        cites = " ".join(citation_markup(k) for k in item["screenshots"])
        ev_text = parsed.get("证据", "")
        ev_cell = f'{_esc(ev_text)}<div class="teardown-citations">{cites}</div>' if cites else _esc(ev_text)
        stage_cell = (
            f'<strong>{_esc(item["title"])}</strong>'
            f'<div><span class="teardown-level" data-level="{_esc(item["level"])}">{_esc(item["level"])}</span></div>'
        )
        rows.append([
            stage_cell,
            _esc(parsed.get("用户目标", "—")),
            _esc(parsed.get("用户动作", "—")),
            _esc(parsed.get("页面反馈", "—")),
            _esc(parsed.get("用户需要做的决定", "—")),
            _esc(parsed.get("页面/资产状态变化", "—")),
            _esc(parsed.get("问题或阻力", "—")),
            ev_cell,
        ])
    return _render_table_html(headers, rows, raw_html_cells=True) if rows else None


def _try_render_swimlane_section(section: dict, citation_markup) -> str | None:
    """Render Round 1 三泳道用户旅程图 (用户 / 产品界面 / 系统结果 + 菱形判断)."""
    if "泳道" not in section["title"] and "旅程图节点" not in section["title"]:
        return None
    blocks = []
    matched_any = False
    for item in section["items"]:
        text = item["text"]
        lanes = {}
        for lane_name in ("用户", "产品界面", "系统结果"):
            m = re.search(rf"(?:^|\n)\s*{lane_name}[:：]\s*(.+)", text)
            if m:
                lanes[lane_name] = m.group(1).strip()
        cites = " ".join(citation_markup(k) for k in item["screenshots"])
        level = _esc(item["level"])
        if lanes:
            matched_any = True
            path_tone = "main"
            if "修改" in item["title"] or "纠偏" in item["title"]:
                path_tone = "edit"
            elif "失败" in item["title"] or "中断" in item["title"]:
                path_tone = "fail"
            lane_rows = []
            for lane_name, lane_cls in (("用户", "lane-user"), ("产品界面", "lane-ui"), ("系统结果", "lane-sys")):
                val = lanes.get(lane_name, "—")
                steps = [s.strip() for s in re.split(r"\s*(?:→|->|；)\s*", val) if s.strip()]
                if len(steps) > 1:
                    chips = '<span class="lane-arrow">→</span>'.join(
                        f'<span class="lane-node">{_esc(step)}</span>' for step in steps
                    )
                else:
                    chips = f'<span class="lane-node">{_esc(val)}</span>'
                lane_rows.append(
                    f'<div class="swimlane-row {lane_cls}">'
                    f'<div class="swimlane-label">{lane_name}</div>'
                    f'<div class="swimlane-track">{chips}</div></div>'
                )
            blocks.append(
                f'<div class="swimlane-card" data-path="{path_tone}">'
                f'<div class="swimlane-head"><strong>{_esc(item["title"])}</strong>'
                f'<span class="teardown-level" data-level="{level}">{level}</span></div>'
                f'<div class="swimlane-board">{"".join(lane_rows)}</div>'
                f'{f"<div class=teardown-citations>{cites}</div>" if cites else ""}</div>'
            )
        elif "判断" in item["title"] or "菱形" in text:
            matched_any = True
            raw_parts = re.split(r"[；;。\n]+", re.sub(r"^菱形判断包括[:：]?", "", text).strip())
            diamonds = [p.strip() for p in raw_parts if p.strip()]
            chips = "".join(f'<span class="diamond-chip">◆ {_esc(d)}</span>' for d in diamonds)
            blocks.append(
                f'<div class="decision-card">'
                f'<div class="swimlane-head"><strong>◆ {_esc(item["title"])}</strong>'
                f'<span class="teardown-level" data-level="{level}">{level}</span></div>'
                f'<div class="diamond-list">{chips}</div>'
                f'{f"<div class=teardown-citations>{cites}</div>" if cites else ""}</div>'
            )
        else:
            blocks.append(
                f'<div class="teardown-finding"><div class="teardown-finding-title">'
                f'<strong>{_esc(item["title"])}</strong>'
                f'<span class="teardown-level" data-level="{level}">{level}</span></div>'
                f'{_render_item_body("journey", section, item)}'
                f'{f"<div class=teardown-citations>{cites}</div>" if cites else ""}</div>'
            )
    return "".join(blocks) if matched_any else None


def _try_render_layered_arch_section(section: dict, citation_markup) -> str | None:
    """Render Round 4 9-layer architecture stack (L1-L9)."""
    if "分层架构" not in section["title"]:
        return None
    if not any(re.match(r"^L\d+\b", item["title"]) for item in section["items"]):
        return None
    layers = []
    for idx, item in enumerate(section["items"], 1):
        cites = " ".join(citation_markup(k) for k in item["screenshots"])
        level = _esc(item["level"])
        body = _render_item_body("architecture", section, item)
        layers.append(
            f'<div class="arch-layer" data-layer="{idx}">'
            f'<div class="arch-layer-head"><strong>{_esc(item["title"])}</strong>'
            f'<span class="teardown-level" data-level="{level}">{level}</span></div>'
            f'<div class="arch-layer-body">{body}</div>'
            f'{f"<div class=teardown-citations>{cites}</div>" if cites else ""}</div>'
        )
    return f'<div class="arch-stack">{"".join(layers)}</div>'


def _try_render_deliverable_index(section: dict, preview: bool, citation_markup,
                                  navigation: list[tuple[str, str]]) -> str | None:
    """Render Round 5 交付物索引 as clickable navigation cards."""
    if "交付物索引" not in section["title"]:
        return None
    nav_links = [link for link, _ in navigation]
    cards = []
    for item in section["items"]:
        lower = (item["title"] + " " + item["text"]).lower()
        target_phase = None
        target_file = None
        for keyword, ph, fname in DELIVERABLE_PHASE_MAP:
            if keyword in lower:
                target_phase, target_file = ph, fname
                break
        action = ""
        if target_phase:
            if preview:
                action = f'<a class="deliverable-link" data-phase="{target_phase}" href="#phase-{target_phase}">打开此阶段报告 →</a>'
            else:
                resolved = target_file
                if resolved not in nav_links and target_phase == "prompts":
                    resolved = next((lnk for lnk in nav_links if lnk.startswith("agent-prompt")), target_file)
                action = f'<a class="deliverable-link" href="{resolved}">打开 {resolved} →</a>'
        cites = " ".join(citation_markup(k) for k in item["screenshots"])
        level = _esc(item["level"])
        cards.append(
            f'<div class="deliverable-card">'
            f'<div class="deliverable-card-head"><strong>{_esc(item["title"])}</strong>'
            f'<span class="teardown-level" data-level="{level}">{level}</span></div>'
            f'<p class="finding">{_highlight_inline_tags(item["text"])}</p>'
            f'<div class="deliverable-card-foot">{action}'
            f'{f"<div class=teardown-citations>{cites}</div>" if cites else ""}</div></div>'
        )
    return f'<div class="deliverable-grid">{"".join(cards)}</div>'


def _try_render_prompt_block(section: dict, item: dict) -> str | None:
    """Render Round 3 参考 System Prompt as a dedicated styled prompt specification block."""
    if "system prompt" not in section["title"].lower() and "system prompt" not in item["title"].lower():
        return None
    if len(item["text"]) < 120 and "【" not in item["text"]:
        return None
    escaped = _esc(item["text"])
    styled = re.sub(
        r"^(【[^】]+】)$",
        r'<span class="prompt-heading">\1</span>',
        escaped,
        flags=re.M,
    )
    return f'<div class="prompt-panel"><div class="prompt-panel-bar">System Prompt 规范</div><pre class="prompt-code">{styled}</pre></div>'


def _render_item_body(phase: str, section: dict, item: dict) -> str:
    """Render an individual finding item's body using rich components when applicable."""
    # 1. Explicit structured table from upgraded schema
    if isinstance(item.get("table"), dict):
        headers = item["table"].get("headers") or []
        rows = item["table"].get("rows") or []
        if headers and rows:
            extra = f'<p class="finding">{_highlight_inline_tags(item["text"])}</p>' if item.get("text") else ""
            return extra + _render_table_html(headers, rows)

    # 2. Explicit structured mermaid diagram from upgraded schema
    if isinstance(item.get("mermaid"), str) and item["mermaid"].strip():
        detected = _detect_mermaid(item["mermaid"])
        kind, code = detected if detected else ("flowchart", item["mermaid"].strip())
        extra = f'<p class="finding">{_highlight_inline_tags(item["text"])}</p>' if item.get("text") else ""
        return extra + _render_mermaid_block(kind, code)

    text = item["text"]

    # 3. Auto-detect Mermaid code inside text (works on existing runs like 清诺谛听!)
    detected = _detect_mermaid(text)
    if detected:
        return _render_mermaid_block(*detected)

    # 4. Auto-detect Markdown tables inside text
    md_table = _try_parse_markdown_table(text)
    if md_table:
        return _render_table_html(*md_table)

    # 5. Round 3 state diagram text (arrow chain)
    if phase == "prompts" and ("状态图" in item["title"] or "状态机" in section["title"]) and ("→" in text or "->" in text):
        svg = _render_state_svg(text)
        if svg:
            return f'<div class="diagram-box">{svg}</div><p class="finding">{_highlight_inline_tags(text)}</p>'

    # 6. Round 3 System Prompt code panel
    if phase == "prompts":
        prompt_html = _try_render_prompt_block(section, item)
        if prompt_html:
            return prompt_html

    # 7. Default styled finding text with inline tag highlights
    return f'<p class="finding">{_highlight_inline_tags(text)}</p>'


def _section_kind_class(phase: str, section_title: str) -> str:
    t = section_title.lower()
    if "痛点" in t or "情绪" in t or "机会" in t:
        return " section-insights"
    if "风险" in t:
        return " section-risks"
    if "as-is" in t or "to-be" in t or "现状" in t or "建议架构" in t:
        return " section-compare"
    if phase == "contracts" and ("契约" in t or "i/o" in t):
        return " section-contract"
    return ""


def _render_sections(phase: str, report: dict, citation_markup, report_number: int,
                     heading_tag: str, *, preview: bool, navigation: list[tuple[str, str]]) -> str:
    sections_html = []
    for index, section in enumerate(report["sections"], 1):
        specialized = None
        if phase == "journey":
            specialized = (
                _try_render_journey_evidence_table(section, citation_markup)
                or _try_render_swimlane_section(section, citation_markup)
            )
        elif phase == "architecture":
            specialized = _try_render_layered_arch_section(section, citation_markup)
        elif phase == "summary":
            specialized = _try_render_deliverable_index(section, preview, citation_markup, navigation)

        if specialized is not None:
            body = specialized
        else:
            items_html = []
            for item in section["items"]:
                citations = " ".join(citation_markup(key) for key in item["screenshots"])
                evidence = f'<div class="teardown-citations">{citations}</div>' if citations else ""
                label = _esc(item["level"])
                item_cls = "teardown-finding"
                if "痛点" in item["title"]:
                    item_cls += " finding-pain"
                elif "机会" in item["title"]:
                    item_cls += " finding-opp"
                elif "情绪" in item["title"]:
                    item_cls += " finding-emotion"
                elif "风险" in section["title"]:
                    item_cls += " finding-risk"
                items_html.append(
                    f'<div class="{item_cls}"><div class="teardown-finding-title">'
                    f'<strong>{_esc(item["title"])}</strong>'
                    f'<span class="teardown-level" data-level="{label}">{label}</span>'
                    f'</div>{_render_item_body(phase, section, item)}{evidence}</div>'
                )
            body = "".join(items_html)

        extra_cls = _section_kind_class(phase, section["title"])
        sections_html.append(
            f'<section id="report-{report_number}-section-{index}" class="teardown-report-section{extra_cls}">'
            f'<{heading_tag}>{_esc(section["title"])}</{heading_tag}>{body}</section>'
        )
    return "".join(sections_html)


def _evidence_kpi_bar(reports: list[dict], screenshot_count: int) -> str:
    counts = Counter(
        item["level"]
        for report in reports
        for section in report["sections"]
        for item in section["items"]
    )
    total = sum(counts.values()) or 1
    fact = counts.get("页面事实", 0)
    infer = counts.get("合理推断", 0)
    unknown = counts.get("尚未确认", 0)
    fact_pct = fact * 100 / total
    infer_pct = infer * 100 / total
    unknown_pct = unknown * 100 / total
    return (
        '<div class="kpi-strip">'
        f'<div class="kpi-item"><span class="kpi-label">截图证据</span><strong>{screenshot_count} 张</strong></div>'
        f'<div class="kpi-item"><span class="kpi-label">页面事实</span><strong class="tone-fact">{fact} 条</strong></div>'
        f'<div class="kpi-item"><span class="kpi-label">合理推断</span><strong class="tone-infer">{infer} 条</strong></div>'
        f'<div class="kpi-item"><span class="kpi-label">尚未确认</span><strong class="tone-unknown">{unknown} 条</strong></div>'
        '<div class="kpi-bar" aria-label="证据等级分布">'
        f'<span class="bar-fact" style="width:{fact_pct:.1f}%"></span>'
        f'<span class="bar-infer" style="width:{infer_pct:.1f}%"></span>'
        f'<span class="bar-unknown" style="width:{unknown_pct:.1f}%"></span>'
        '</div></div>'
    )


def render_html_report(
    run: dict,
    reports: list[dict],
    phase: str,
    navigation: list[tuple[str, str]],
    *,
    phase_label: str,
    preview: bool = False,
) -> str:
    """Render a phase's structured reports into a rich, self-contained HTML document."""
    meta = PHASE_META.get(phase, PHASE_META["summary"])
    screens = {screen["id"]: screen for screen in run["screenshots"]}

    def screenshot_link(key: str) -> str:
        if preview:
            ref = _esc(key)
            return (
                f'<a class="teardown-cite" data-evidence="{ref}" aria-label="查看截图 {ref}" '
                f'href="/api/teardown/runs/{run["id"]}/screenshots/{ref}">{ref}</a>'
            )
        return f'<a class="teardown-cite" href="screenshots/{screens[key]["file"]}">{_esc(key)}</a>'

    section_links = []
    content = []
    agent_pills = []
    several = len(reports) > 1
    for number, report in enumerate(reports, 1):
        report_name = f'{_esc(report["title"])} · ' if several else ""
        if several:
            agent_pills.append(f'<a class="agent-pill" href="#report-{number}-section-1">{_esc(report["title"])}</a>')
        for index, section in enumerate(report["sections"], 1):
            section_links.append(
                f'<li><a href="#report-{number}-section-{index}">{report_name}{_esc(section["title"])}</a></li>'
            )
        heading = f'<h2>{_esc(report["title"])}</h2>' if several else ""
        sections_markup = _render_sections(
            phase, report, screenshot_link, number, "h3" if several else "h2",
            preview=preview, navigation=navigation,
        )
        content.append(f'<article class="report-article">{heading}{sections_markup}</article>')

    agent_nav = (
        f'<nav class="agent-switcher" aria-label="Agent 列表"><span>本阶段共 {len(reports)} 个 Agent</span>'
        f'<div class="agent-pill-row">{"".join(agent_pills)}</div></nav>'
        if several else ""
    )

    outline = ""
    if len(section_links) > 1:
        outline = (
            '<nav class="report-outline" aria-label="报告目录">'
            f'<h2>报告目录</h2><ol>{"".join(section_links)}</ol></nav>'
        )

    bundle_links = ""
    evidence = ""
    if not preview:
        links = "".join(f'<li><a href="{link}">{_esc(name)}</a></li>' for link, name in navigation)
        bundle_links = f'<nav class="bundle-nav" aria-label="拆解报告"><ul>{links}<li><a href="图片清单.csv">图片清单 CSV</a></li></ul></nav>'
        if archive := run.get("upload_archive"):
            entries = f'<li><a href="source.zip">{_esc(archive["name"])}</a></li>'
        else:
            entries = "".join(
                f'<li>{screenshot_link(screen["id"])} · {_esc(screen["name"])}</li>'
                for screen in screens.values()
            )
        evidence = f'<section class="evidence-footer"><h2>截图证据</h2><ol>{entries}</ol></section>'

    title = _esc(phase_label if several else reports[0]["title"])
    product = _esc(run["title"])
    kpi_bar = _evidence_kpi_bar(reports, len(screens))

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · {product}</title>
<style>
:root{{--accent:{meta["accent"]};--accent-soft:{meta["accent_soft"]};--bg:#f6f7f4;--card:#ffffff;--ink:#1f2937;--muted:#5b6770;--line:#e2e6de}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:14.5px/1.68 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
main{{display:flow-root;margin:0 auto;max-width:68rem;padding:clamp(14px,3.5vw,26px);overflow-wrap:anywhere}}
a{{color:#1b5e43;text-underline-offset:.18em}}
header,section,nav{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:clamp(14px,2.8vw,22px);margin:0 0 16px;box-shadow:0 1px 2px rgba(15,23,42,.03)}}
.report-hero{{border-top:4px solid var(--accent);background:linear-gradient(180deg,var(--accent-soft) 0%,#fff 52%)}}
.hero-meta{{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:8px;font-size:12.5px;color:var(--muted)}}
.round-badge{{display:inline-block;padding:2px 9px;border-radius:999px;background:var(--accent);color:#fff;font-weight:700;font-size:11.5px;letter-spacing:.02em}}
.hero-tagline{{margin:6px 0 0;color:var(--muted);font-size:13.5px}}
h1,h2,h3,p{{margin:0}}
h1{{font-size:clamp(20px,4vw,27px);line-height:1.3;color:#111827}}
h2{{font-size:17.5px;color:#111827}}
h3{{font-size:15.5px;color:#111827}}
.report-article>h2{{margin:22px 0 12px;padding:10px 14px;background:var(--accent-soft);border-left:4px solid var(--accent);border-radius:8px;font-size:18px}}
.teardown-report-section>h2,.teardown-report-section>h3{{margin-bottom:12px;padding-bottom:8px;border-bottom:1px solid #eef1ec}}
article+article{{margin-top:24px}}
.kpi-strip{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-top:14px;padding-top:12px;border-top:1px solid rgba(15,23,42,.08)}}
.kpi-item{{background:#fff;border:1px solid var(--line);border-radius:8px;padding:8px 10px;display:flex;flex-direction:column;gap:2px}}
.kpi-label{{font-size:11.5px;color:var(--muted)}}
.kpi-item strong{{font-size:15px}}
.tone-fact{{color:#166534}}.tone-infer{{color:#1d4ed8}}.tone-unknown{{color:#b45309}}
.kpi-bar{{grid-column:1/-1;height:7px;border-radius:999px;overflow:hidden;display:flex;background:#e5e7eb}}
.bar-fact{{background:#22c55e}}.bar-infer{{background:#3b82f6}}.bar-unknown{{background:#f59e0b}}
.bundle-nav ul{{display:flex;flex-wrap:wrap;gap:8px;list-style:none;margin:0;padding:0}}
.bundle-nav a{{display:inline-block;padding:5px 11px;border-radius:8px;background:#f3f6f2;text-decoration:none;font-size:13px;font-weight:600}}
.bundle-nav a:hover{{background:#e1ede4}}
.agent-switcher{{display:flex;flex-direction:column;gap:8px;background:var(--accent-soft)}}
.agent-switcher>span{{font-size:12.5px;font-weight:700;color:var(--accent)}}
.agent-pill-row{{display:flex;flex-wrap:wrap;gap:8px}}
.agent-pill{{display:inline-block;padding:5px 12px;border-radius:999px;background:#fff;border:1px solid var(--line);text-decoration:none;font-size:13px;font-weight:600;color:var(--ink)}}
.agent-pill:hover{{border-color:var(--accent);color:var(--accent)}}
.report-outline ol{{display:grid;grid-template-columns:repeat(auto-fill,minmax(14rem,1fr));gap:6px 14px;list-style:none;margin:8px 0 0;padding:0}}
.report-outline li a{{display:block;padding:4px 8px;border-radius:6px;text-decoration:none;font-size:13px;color:#334155}}
.report-outline li a:hover{{background:var(--accent-soft);color:var(--accent)}}
.teardown-finding+.teardown-finding{{border-top:1px solid #eef1ec;margin-top:12px;padding-top:12px}}
.teardown-finding-title{{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px}}
.finding{{margin-top:6px;white-space:pre-wrap;color:#27303a}}
.finding-pain{{border-left:3px solid #ef4444;padding-left:12px;background:#fef2f2;border-radius:6px;padding:10px 12px}}
.finding-opp{{border-left:3px solid #10b981;padding-left:12px;background:#ecfdf5;border-radius:6px;padding:10px 12px}}
.finding-emotion{{border-left:3px solid #6366f1;padding-left:12px;background:#eef2ff;border-radius:6px;padding:10px 12px}}
.finding-risk{{border-left:3px solid #f59e0b;padding-left:12px;background:#fffbeb;border-radius:6px;padding:10px 12px}}
.finding-pain+.finding-pain,.finding-opp+.finding-opp,.finding-risk+.finding-risk{{border-top:none}}
.teardown-level,.teardown-cite,.inline-tag{{display:inline-block;padding:1px 7px;border-radius:5px;font-size:11.5px;font-weight:600}}
.teardown-level{{background:#dcfce7;color:#166534}}
.teardown-level[data-level="合理推断"]{{background:#dbeafe;color:#1e40af}}
.teardown-level[data-level="尚未确认"]{{background:#fef3c7;color:#92400e}}
.inline-tag[data-tone="fact"]{{background:#dcfce7;color:#166534;margin:0 2px}}
.inline-tag[data-tone="infer"]{{background:#dbeafe;color:#1e40af;margin:0 2px}}
.inline-tag[data-tone="unknown"]{{background:#fef3c7;color:#92400e;margin:0 2px}}
.inline-tag[data-tone="suggest"]{{background:#ede9fe;color:#5b21b6;margin:0 2px}}
.teardown-citations{{display:flex;flex-wrap:wrap;gap:5px;margin-top:8px}}
.teardown-cite{{background:#eff6f0;color:#1b5e43;text-decoration:none}}
.teardown-cite:hover{{background:#d4ebd9}}
.table-wrap{{overflow-x:auto;margin-top:8px;border:1px solid var(--line);border-radius:8px}}
.teardown-table{{width:100%;border-collapse:collapse;font-size:13px;min-width:44rem}}
.teardown-table th{{background:#f8faf8;color:#334155;text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);font-weight:700;white-space:nowrap}}
.teardown-table td{{padding:9px 10px;border-bottom:1px solid #eef1ec;vertical-align:top;line-height:1.55}}
.teardown-table tr:last-child td{{border-bottom:none}}
.teardown-table tr:nth-child(even) td{{background:#fbfcfa}}
.teardown-table td.col-primary{{min-width:8.5rem;font-weight:600}}
.swimlane-card,.decision-card{{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-top:12px;background:#fcfdfb}}
.swimlane-card[data-path="main"]{{border-left:4px solid #2563eb}}
.swimlane-card[data-path="edit"]{{border-left:4px solid #d97706}}
.swimlane-card[data-path="fail"]{{border-left:4px solid #dc2626}}
.decision-card{{border-left:4px solid #7c3aed;background:#faf8ff}}
.swimlane-head{{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:10px}}
.swimlane-board{{display:flex;flex-direction:column;gap:8px}}
.swimlane-row{{display:grid;grid-template-columns:5.5rem 1fr;gap:10px;align-items:start;padding:8px 10px;border-radius:8px}}
.lane-user{{background:#eff6ff;border:1px solid #dbeafe}}
.lane-ui{{background:#f0fdfa;border:1px solid #ccfbf1}}
.lane-sys{{background:#f5f3ff;border:1px solid #ede9fe}}
.swimlane-label{{font-weight:700;font-size:12.5px;color:#1e293b;padding-top:3px}}
.swimlane-track{{display:flex;flex-wrap:wrap;align-items:center;gap:6px}}
.lane-node{{display:inline-block;background:#fff;border:1px solid rgba(15,23,42,.12);border-radius:6px;padding:4px 9px;font-size:12.5px;line-height:1.45}}
.lane-arrow{{color:#64748b;font-weight:700}}
.diamond-list{{display:flex;flex-wrap:wrap;gap:8px}}
.diamond-chip{{display:inline-block;background:#fff;border:1px solid #ddd6fe;color:#5b21b6;border-radius:999px;padding:4px 11px;font-size:12.5px;font-weight:600}}
.diagram-box{{margin-top:10px;padding:12px;background:#fafbfa;border:1px solid var(--line);border-radius:10px;overflow-x:auto}}
.teardown-svg{{display:block;max-width:100%;height:auto}}
.diagram-source{{margin-top:8px;font-size:12px;color:var(--muted)}}
.diagram-source summary{{cursor:pointer;user-select:none}}
.diagram-source pre,.mermaid-fallback{{margin:8px 0 0;padding:10px;background:#1e293b;color:#e2e8f0;border-radius:8px;overflow-x:auto;font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace}}
.prompt-panel{{margin-top:8px;border:1px solid #cbd5e1;border-radius:10px;overflow:hidden;background:#0f172a}}
.prompt-panel-bar{{padding:7px 12px;background:#1e293b;color:#94a3b8;font-size:12px;font-weight:700;letter-spacing:.03em}}
.prompt-code{{margin:0;padding:14px;color:#e2e8f0;white-space:pre-wrap;font:13px/1.68 ui-monospace,SFMono-Regular,Menlo,monospace;overflow-x:auto}}
.prompt-heading{{display:inline-block;color:#5eead4;font-weight:700;margin-top:4px}}
.arch-stack{{display:flex;flex-direction:column;gap:10px}}
.arch-layer{{border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:8px;padding:10px 14px;background:#fbfdfb}}
.arch-layer-head{{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-bottom:6px}}
.arch-layer-body{{white-space:pre-wrap;font-size:13.5px;color:#27303a}}
.deliverable-grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(17rem,1fr));gap:12px}}
.deliverable-card{{border:1px solid var(--line);border-radius:10px;padding:12px 14px;background:#fcfdfb;display:flex;flex-direction:column;justify-content:space-between;gap:8px}}
.deliverable-card-head{{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:6px}}
.deliverable-card-foot{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin-top:4px}}
.deliverable-link{{display:inline-block;padding:4px 10px;border-radius:6px;background:var(--accent-soft);color:var(--accent);font-size:12.5px;font-weight:700;text-decoration:none}}
.deliverable-link:hover{{opacity:.85}}
.evidence-footer ol{{margin:8px 0 0;padding-left:1.5em}}
@media (max-width:640px){{.kpi-strip{{grid-template-columns:repeat(2,minmax(0,1fr))}}.swimlane-row{{grid-template-columns:1fr}}}}
</style></head><body>
<main>
<header class="report-hero">
  <div class="hero-meta"><span class="round-badge">{_esc(meta["round"])}</span><span>{product}</span></div>
  <h1>{title}</h1>
  <p class="hero-tagline">{_esc(meta["tagline"])}</p>
  {kpi_bar}
</header>
{bundle_links}{agent_nav}{outline}{"".join(content)}{evidence}
</main></body></html>"""
