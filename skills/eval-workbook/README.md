<div align="center">

# 通用评测集工作簿 eval-workbook

**把评测目标卡和评测集，变成一个可评分、可复核、公式联动的 XLSX**

<p>
  <img src="https://img.shields.io/badge/%E8%BE%93%E5%87%BA-XLSX%20%E5%9B%9B%E5%B7%A5%E4%BD%9C%E8%A1%A8-217346" alt="输出：XLSX 四工作表">
  <img src="https://img.shields.io/badge/%E8%BF%90%E8%A1%8C%E6%97%B6-Node.js%20%2B%20artifact--tool-339933?logo=node.js&logoColor=white" alt="运行时：Node.js + artifact-tool">
</p>

**评测集 · 评分工作台 · 评分标准 · 评分汇总 —— 四张表名称固定，公式自动联动**

[快速开始](#快速开始) · [怎么用](#怎么用) · [能评测什么](#能评测什么) · [常见问题](#常见问题)

</div>

---

## eval-workbook 是什么

做评测最难受的三件事：**凭感觉打分、口径对不上、汇总算错**。eval-workbook 是一套交给 AI 助手（如 Codex）使用的 Skill：你把确认过的《评测目标卡》和评测集交给它，它会帮你整理成一个结构固定的 Excel 工作簿——评分的每一列怎么填、每个指标打几分、汇总怎么算，全部预先钉死，还会随着录入自动更新。

<table>
  <tr>
    <td width="33%" valign="top">
      <h3>📋 四张固定表</h3>
      评测集、评分工作台、评分标准、评分汇总，名称和结构不得改动。打开就知道该在哪填什么。
    </td>
    <td width="33%" valign="top">
      <h3>🔗 公式联动</h3>
      汇总表只引用工作台，录一分算一分；Bad Case 由公式自动判定，空白状态下不会显示虚假的完成结果。
    </td>
    <td width="33%" valign="top">
      <h3>🛡️ 口径先确认</h3>
      目标卡已确认的指标不擅自修改；核心目标未知时先给候选让你选，不替你拍板；硬性否决线不会被加权平均抵消。
    </td>
  </tr>
</table>

**你可以用它：**

- 验收一个产品版本：当前输出是否符合已确认的预期？
- 评测一段 Prompt、一个 Skill 或一条 Agent 流程的输出质量
- 沉淀一套团队统一的评分口径：锚点、正例、反例、易分歧点都写进工作簿

---

## 快速开始

> **前提：** 本机装有 Node.js；脚本的依赖是 AI 助手运行时自带的 `@oai/artifact-tool`，不需要另外安装。

**① 安装 Skill**：把本目录放进你的 AI 助手的 skills 目录（如 Codex 的 `~/.codex/skills/`），或让助手直接加载本目录的 `SKILL.md`。

**② 建立运行时链接**（只需一次）：在 `scripts/` 目录建一个指向运行时 `node_modules` 的 symlink，例如：

```bash
cd scripts
ln -s ~/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules node_modules
```

具体路径以你机器上 `@oai/artifact-tool` 所在的位置为准。

**③ 跟 AI 说需求**，例如：

> 「用 eval-workbook 把已确认的评测目标卡和评测集整理为四工作表、公式联动的 XLSX。」

AI 会先确认目标和指标，再生成样本，最后调用构建器：

```bash
node scripts/build_eval_workbook.mjs <input.csv> <output.xlsx> [config.json]
```

**成功标准**：得到一个恰好含四个工作表的 `.xlsx`，打开后评分区为空白、汇总区不显示虚假数字，四张表都能正常渲染。

<details>
<summary><b>config.json 不传会怎样？</b></summary>

<br>

构建器会使用通用占位指标并明确标记"待按目标卡替换"——它**不会**虚构业务含义。正式的指标定义、权重、锚点、正例反例，仍应按 [references/workbook-schema.md](references/workbook-schema.md) 里的格式补齐。

</details>

---

## 怎么用

交给 AI 后，它按固定流程走：

| 步骤 | 做什么 |
| ---- | ------ |
| ① 读目标卡 | 读取已有《评测目标卡》、评测集和产品说明；已确认的目标、指标、样本数量和范围不得自行修改 |
| ② 确认口径 | 核心目标或指标未知时，先给 5–8 个候选项，说明业务结果关系和取舍，等你选择 |
| ③ 出覆盖矩阵 | 目标未确认时，第一轮只输出"场景分类 × 难度 × 样本类型 × 数量"的覆盖矩阵，确认后才生成样本 |
| ④ 生成样本 | 默认 30 条（以你确认的数量为准）；检查 case_id 唯一、语义去重、每个核心指标至少 5 条覆盖；不确定项单独列出请你裁定 |
| ⑤ 构建工作簿 | 调用构建脚本生成四表 XLSX，并检查关键公式和四张渲染预览 |
| ⑥ 录入评分 | 模型输出、指标评分、否决裁定和理由在工作台里逐行填写，汇总自动更新 |

**评分方式**优先可观察的口径：二值、1–5 绝对评分、比例、数量、时限或对照样张。每个指标都要能回答"为什么这个场景必须测它"；**硬性否决线**必须写成通过/不通过，且不能被加权平均抵消。

---

## 能评测什么

文本、图片、音频、视频、代码、Agent 流程，或其他任何产品输出。评测对象可以是模型、Skill、Prompt、工作流或产品版本。

默认评测**单版本**——"当前输出是否符合已确认预期"。只有你明确要求版本对比时，才会建立配对输入和对比评分（A/B、GSB），不会擅自切换模式。

---

## 四个工作表

| 工作表 | 内容 |
| ------ | ---- |
| `评测集` | 样本的 10 个字段：case_id、评测对象、场景分类、测试输入、难度、样本类型、预期表现、硬性约束、重点观察项、数据来源（AI合成） |
| `评分工作台` | 每个 case 一行：模型输出、动态指标评分、独立否决、否决原因、评分理由和公式化的 Bad Case 判定 |
| `评分标准` | 每个指标和否决项一行：定义、权重/门槛、打分方式、档位锚点、至少 2 个正例、至少 2 个反例、易分歧点、硬性线 |
| `评分汇总` | 只引用工作台：各指标已评分数/平均值或通过率、否决通过率、Bad Case 数、已填输出数和加权参考分 |

所有公式使用带单引号的跨表引用，并扫描 `#REF!`、`#DIV/0!`、`#VALUE!`、`#NAME?`、`#N/A` 五类错误。权重应合计为 1——若不合计，工作簿会**显示配置错误**而不是悄悄归一化。

---

## 常见问题

<details>
<summary><b>为什么生成的工作簿评分区全是空白？</b></summary>

<br>

这是设计如此。工作台中的模型输出、指标评分、否决裁定和理由初始必须为空，避免"还没评就有分数"的虚假结果。汇总表在没有数据时留空或显示"待裁定"。

</details>

<details>
<summary><b>硬性否决和指标加权是什么关系？</b></summary>

<br>

两回事。指标加权算出的是参考分；否决是独立的一票——只要触发硬性约束（违反禁止项、安全/合规要求、关键事实被改写），该 case 就是不通过，加权平均分再高也不能抵消。

</details>

<details>
<summary><b>样本数量、难度比例可以自定义吗？</b></summary>

<br>

可以。默认 30 条，但以你确认的数量为准；难度按确认的比例做整数化分配，并报告实际计数与偏差——不会因四舍五入静默改变目标。

</details>

<details>
<summary><b>脚本需要什么运行环境？</b></summary>

<br>

Node.js + AI 助手运行时自带的 `@oai/artifact-tool`。不使用 openpyxl、pandas.ExcelWriter 或系统级替代库；`scripts/node_modules` 是指向运行时依赖目录的 symlink。

</details>

<details>
<summary><b>交付前怎么验收？</b></summary>

<br>

完整清单见 [references/workbook-schema.md](references/workbook-schema.md) 末尾，要点：恰好四个工作表、case_id 唯一、每个核心指标至少 5 条覆盖、所有指标具备定义/锚点/正反例/硬线、工作台输入列为空、公式错误扫描干净、四张表渲染可读。

</details>

---

## 给维护者

<details>
<summary><b>文件结构与修改入口</b></summary>

<br>

| 文件 | 职责 |
| ---- | ---- |
| `SKILL.md` | 给 AI 助手的完整指令：适用范围、交互决策规则、指标配置、固定输出、执行方式（修改评测流程从这里改） |
| `scripts/build_eval_workbook.mjs` | 构建器：CSV → 四工作表 XLSX，含样式、数据验证、跨表公式和错误扫描 |
| `references/workbook-schema.md` | 输入 CSV 字段、config.json 示例、四表结构说明和验收清单 |
| `agents/openai.yaml` | OpenAI 平台的界面元数据（显示名、描述、默认提示词） |

</details>
