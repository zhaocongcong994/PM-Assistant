(() => {
  const apiBase = '/api/evals/runs';
  const statusText = {
    interviewing: '问答梳理中',
    ready_to_build: '待确认生成',
    running: '处理中',
    failed: '待重试',
    complete: '已完成',
  };
  const stageText = {
    interviewing: 'AI 正在思考下一个关键问题……',
    generating: '正在根据已确认口径与覆盖矩阵生成规范样本……',
    building: '正在构建四工作表 XLSX、扫描公式并渲染预览……',
    complete: '四表联动 XLSX 已生成，可查看预览或直接下载。',
  };

  let run = null;
  let busy = false;
  let timer = null;
  let initialLoad = false;
  let selectedMulti = new Set();
  let multiLimitWarning = '';
  let editingCases = false;
  let draftCases = [];
  let caseEditError = '';
  let casesPage = 1;
  const CASES_PAGE_SIZE = 50;

  const DIFFICULTY_OPTIONS = ['简单', '中等', '困难'];
  const SAMPLE_TYPE_OPTIONS = ['正向样本', '边界样本', '对抗样本'];

  function cloneCases(list) {
    return (list || []).map(row => ({
      case_id: String(row.case_id || ''),
      '评测对象': String(row['评测对象'] || run?.title || ''),
      '场景分类': String(row['场景分类'] || ''),
      '测试输入': String(row['测试输入'] || ''),
      '难度': String(row['难度'] || '中等'),
      '样本类型': String(row['样本类型'] || '正向样本'),
      '预期表现': String(row['预期表现'] || ''),
      '硬性约束': String(row['硬性约束'] || ''),
      '重点观察项': String(row['重点观察项'] || ''),
      '数据来源（AI合成）': String(row['数据来源（AI合成）'] || 'AI合成'),
    }));
  }

  function nextCaseId(list) {
    const used = new Set((list || []).map(r => String(r.case_id || '').trim()));
    let maxNum = 0;
    for (const id of used) {
      const m = id.match(/(\d+)$/);
      if (m) maxNum = Math.max(maxNum, Number(m[1]));
    }
    let candidateNum = Math.max(maxNum + 1, (list || []).length + 1);
    while (used.has(`CASE-${String(candidateNum).padStart(3, '0')}`)) {
      candidateNum += 1;
    }
    return `CASE-${String(candidateNum).padStart(3, '0')}`;
  }

  function resetCaseEditor() {
    editingCases = false;
    draftCases = [];
    caseEditError = '';
    casesPage = 1;
  }

  function renderSelectOptions(options, current) {
    const val = String(current || '').trim();
    const list = val && !options.includes(val) ? [val, ...options] : options;
    return list.map(opt => `<option value="${escapeHtml(opt)}"${opt === val ? ' selected' : ''}>${escapeHtml(opt)}</option>`).join('');
  }

  function notice(message = '') {
    const el = $('evalNotice');
    el.textContent = message;
    el.classList.toggle('hidden', !message);
    if (message) el.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  }

  function friendlyError(err) {
    const msg = err?.message || String(err || '请求失败');
    if (/failed to fetch|networkerror|load failed/i.test(msg)) {
      return '无法连接本地工作台服务（http://127.0.0.1:8765），请确认本地服务正在运行。';
    }
    return msg;
  }

  function csvError(message = '') {
    $('evalCsvError').textContent = message;
    $('evalCsvError').classList.toggle('hidden', !message);
  }

  async function loadProjectSources() {
    const select = $('evalProjectSource');
    if (!select) return;
    try {
      const data = await request('/api/sessions');
      const items = data.sessions || [];
      const current = select.value;
      select.replaceChildren(
        new Option('从已有项目带入（选填）', ''),
        ...items.map(s => new Option(s.title || '未命名项目', s.id)),
      );
      select.value = current;
    } catch {
      // ignore
    }
  }

  function summarizeProjectIntro(proj) {
    const title = proj.title || '未命名项目';
    const facts = proj.discovery?.facts || {};
    const introParts = [];
    for (const [k, v] of Object.entries(facts)) {
      const text = String(v || '').trim();
      if (text) introParts.push(`${k}：${text}`);
      if (introParts.length >= 3) break;
    }
    if (!introParts.length && proj.brief) {
      const lines = String(proj.brief)
        .split('\n')
        .map(l => l.replace(/^[#>*\-\s|]+/, '').replace(/\|/g, ' ').trim())
        .filter(l => l && !/^[-:]+$/.test(l) && !l.startsWith('维度'));
      if (lines.length) introParts.push(lines.slice(0, 3).join('；').slice(0, 220));
    }
    const intro = introParts.length ? introParts.join('\n') : '已选择该项目，点击「开始梳理评测」后将自动读取其需求文档、技术文档与代码。';
    return `我想为项目「${title}」梳理一套评测工作簿。\n\n项目简介：\n${intro}`;
  }

  async function importFromProject(sessionId) {
    if (!sessionId) return;
    notice('');
    try {
      const data = await request(`/api/sessions/${encodeURIComponent(sessionId)}`);
      const proj = data.session;
      if (!proj) return;
      $('evalPromptInput').value = summarizeProjectIntro(proj);
      $('evalPromptInput').focus();
    } catch (err) {
      notice(`带入项目失败：${err.message}`);
    }
  }

  async function loadHistory(selectId = '') {
    try {
      const data = await request(apiBase);
      const runs = data.runs || [];
      const select = $('evalHistory');
      select.classList.toggle('hidden', !runs.length);
      select.replaceChildren(
        new Option('＋ 新建评测工作簿', ''),
        ...runs.map(item => new Option(
          `${item.title} · ${statusText[item.status] || item.status}${item.case_count ? ` (${item.case_count}条)` : ''}`,
          item.id,
        )),
      );
      select.value = selectId || run?.id || '';
    } catch {
      // ignore
    }
  }

  function stopPolling() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function schedulePoll() {
    stopPolling();
    if (!run || run.status !== 'running') return;
    timer = setTimeout(async () => {
      if (!run || run.status !== 'running') return;
      try {
        const data = await request(`${apiBase}/${run.id}`);
        run = data.run;
        selectedMulti.clear();
      multiLimitWarning = '';
        renderRun();
        if (run.status === 'running') {
          schedulePoll();
        } else {
          resetCaseEditor();
          loadHistory(run.id);
        }
      } catch (err) {
        notice(err.message);
      }
    }, 1400);
  }

  async function sendReply(text) {
    const cleaned = String(text || '').trim();
    if (!cleaned || !run || busy) return;
    busy = true;
    const sendSel = $('evalSendSelectedBtn');
    const replySub = $('evalReplySubmit');
    if (sendSel) { sendSel.disabled = true; sendSel.textContent = '发送中…'; }
    if (replySub) replySub.disabled = true;
    notice('');
    try {
      const data = await request(`${apiBase}/${run.id}/message`, {
        method: 'POST',
        body: JSON.stringify({text: cleaned}),
      });
      run = data.run;
      selectedMulti.clear();
      multiLimitWarning = '';
      renderRun();
      schedulePoll();
    } catch (err) {
      notice(friendlyError(err));
      renderRun();
    } finally {
      busy = false;
    }
  }

  async function confirmAndBuild() {
    if (!run || busy) return;
    const countInput = $('evalSpecSampleCount');
    const overrides = {};
    if (countInput) {
      overrides.sample_count = Number(countInput.value || 30);
    }
    busy = true;
    notice('');
    try {
      const data = await request(`${apiBase}/${run.id}/build`, {
        method: 'POST',
        body: JSON.stringify(overrides),
      });
      run = data.run;
      renderRun();
      loadHistory(run.id);
      schedulePoll();
    } catch (err) {
      notice(err.message);
    } finally {
      busy = false;
    }
  }

  async function saveEditedCases() {
    if (!run || busy) return;
    caseEditError = '';
    if (!draftCases.length) {
      caseEditError = '评测集至少需要保留 1 条样本。';
      renderRun();
      return;
    }
    const seen = new Set();
    for (let i = 0; i < draftCases.length; i += 1) {
      const row = draftCases[i];
      const cid = String(row.case_id || '').trim();
      if (!cid) {
        caseEditError = `第 ${i + 1} 行的 case_id 不能为空。`;
        renderRun();
        return;
      }
      if (seen.has(cid)) {
        caseEditError = `存在重复的 case_id：${cid}，请修改后再保存。`;
        renderRun();
        return;
      }
      seen.add(cid);
      if (!String(row['测试输入'] || '').trim()) {
        caseEditError = `样本 ${cid} 的「测试输入」不能为空。`;
        renderRun();
        return;
      }
    }

    busy = true;
    const saveBtn = $('evalSaveCasesBtn');
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = '保存并重建中…';
    }
    notice('');
    try {
      const data = await request(`${apiBase}/${run.id}/cases`, {
        method: 'POST',
        body: JSON.stringify({cases: draftCases}),
      });
      run = data.run;
      resetCaseEditor();
      renderRun();
      loadHistory(run.id);
      schedulePoll();
    } catch (err) {
      caseEditError = friendlyError(err);
      renderRun();
    } finally {
      busy = false;
    }
  }

  function renderSpecPanel(spec) {
    const s = spec || {};
    const metrics = s.metrics || [];
    const matrix = s.coverage_matrix || [];
    const weightSum = metrics.reduce((acc, m) => acc + Number(m.weight || 0), 0);
    const matrixTotal = matrix.reduce((acc, r) => acc + Number(r.count || 0), 0);
    const sampleCount = Number(s.sample_count || run.sample_count || 30);
    const canBuild = run.status !== 'running' && (s.ready || metrics.length > 0 || (run.messages || []).length >= 2);

    const meta = run.project_context_meta;
    return `<aside class="eval-card eval-spec-card">
      <h3 class="eval-section-title">评测口径与覆盖矩阵</h3>
      ${meta ? `<div class="eval-spec-section">
        <p class="eval-spec-label">已读取关联项目资料</p>
        <p class="eval-spec-text"><strong>${escapeHtml(meta.title)}</strong> · 已载入 ${(meta.phases || []).length} 份阶段文档、${Number(meta.file_count || 0)} 个代码/产出文件</p>
      </div>` : ''}
      <div class="eval-spec-section">
        <p class="eval-spec-label">评测对象与目标</p>
        <p class="eval-spec-text">${escapeHtml(s.goal || '对话梳理中，明确核心目标后将自动沉淀在此。')}</p>
      </div>
      <div class="eval-spec-section">
        <p class="eval-spec-label">评测设置</p>
        <div class="eval-spec-meta">
          <span>模式：<strong>${s.eval_mode === 'compare' ? '版本对比' : '单版本符合度'}</strong></span>
          <label>样本数：<input id="evalSpecSampleCount" type="number" min="5" max="2000" value="${sampleCount}" ${run.status === 'running' ? 'disabled' : ''}> 条</label>
          <span class="eval-spec-hint">支持 5–2000 条；超过 50 条自动按每批 50 条分批生成</span>
        </div>
      </div>
      <div class="eval-spec-section">
        <p class="eval-spec-label">核心指标（${metrics.length ? `权重合计 ${Math.round(weightSum * 100)}%` : '待确认'}）</p>
        ${metrics.length
          ? `<ul class="eval-spec-list">${metrics.map(m => `<li><strong>${escapeHtml(m.id)}｜${escapeHtml(m.name)}</strong>（${escapeHtml(m.kind)} · ${Math.round(Number(m.weight || 0) * 100)}%）<br>${escapeHtml(m.definition)}</li>`).join('')}</ul>`
          : '<p class="eval-spec-empty">尚未选定指标，请在左侧问答中选择或补充。</p>'}
      </div>
      <div class="eval-spec-section">
        <p class="eval-spec-label">独立硬性否决线</p>
        ${s.veto?.name
          ? `<p class="eval-spec-text"><strong>${escapeHtml(s.veto.name)}</strong>：${escapeHtml(s.veto.hard_line || s.veto.definition || '')}</p>`
          : '<p class="eval-spec-empty">待确认不可触碰的硬性约束底线。</p>'}
      </div>
      <div class="eval-spec-section">
        <p class="eval-spec-label">覆盖矩阵（${matrix.length ? `共 ${matrixTotal} 条` : '待确认'}）</p>
        ${matrix.length
          ? `<div class="eval-table-wrap"><table class="eval-table">
              <thead><tr><th>场景分类</th><th>难度</th><th>类型</th><th>数量</th></tr></thead>
              <tbody>${matrix.map(r => `<tr>
                <td>${escapeHtml(r.scene)}</td>
                <td>${escapeHtml(r.difficulty)}</td>
                <td>${escapeHtml(r.sample_type)}</td>
                <td><strong>${Number(r.count || 0)}</strong></td>
              </tr>`).join('')}</tbody>
            </table></div>`
          : '<p class="eval-spec-empty">指标确认后，AI 会先产出覆盖矩阵供你核对。</p>'}
      </div>
      <div class="eval-spec-build-bar">
        <button id="evalConfirmBuildBtn" type="button" class="${s.ready ? 'send-button' : 'secondary-button'}" ${canBuild ? '' : 'disabled'}>
          ${s.ready ? '确认口径并生成评测工作簿（XLSX）' : '跳过剩余提问，直接按当前口径生成'}
        </button>
      </div>
    </aside>`;
  }

  function renderRun() {
    const startView = $('evalStartView');
    const container = $('evalRun');
    const hasRun = Boolean(run);
    startView.classList.toggle('hidden', hasRun);
    container.classList.toggle('hidden', !hasRun);
    if (!hasRun) return;

    const status = run.status;
    const stage = run.stage;
    const isRunning = status === 'running';
    const isComplete = status === 'complete';
    const isFailed = status === 'failed';
    const inInterview = status === 'interviewing' || status === 'ready_to_build' || (isRunning && stage === 'interviewing');
    const base = `${apiBase}/${run.id}`;

    const actions = [];
    if (isComplete && run.has_xlsx) {
      actions.push(`<a class="send-button" href="${base}/download.xlsx" download>下载 XLSX 工作簿</a>`);
    }
    if (run.has_csv) {
      actions.push(`<a class="secondary-button" href="${base}/cases.csv" download>下载样本 CSV</a>`);
    }
    if (run.has_config) {
      actions.push(`<a class="secondary-button" href="${base}/config.json" download>下载配置文件</a>`);
    }
    if (isFailed || (inInterview && run.error)) {
      actions.push(`<button id="evalRetryBtn" type="button" class="send-button">重试本轮</button>`);
    }
    actions.push(`<button id="evalNewBtn" type="button" class="secondary-button">新建评测</button>`);

    let html = `<div class="eval-card">
      <div class="eval-run-top">
        <div>
          <div class="eval-run-title">
            <h2>${escapeHtml(run.title)}</h2>
            <span class="eval-badge" data-status="${escapeHtml(status)}">${escapeHtml(statusText[status] || status)}</span>
            ${run.mode === 'csv' ? '<span class="eval-badge">CSV 直通</span>' : ''}
          </div>
          <p>${escapeHtml(run.mode === 'csv' ? '由上传的规范 CSV 直接构建四工作表联动 XLSX。' : '通过问答明确评测目标、指标、硬性否决线与覆盖矩阵，确认后生成四表联动 XLSX。')}</p>
        </div>
        <div class="eval-actions">${actions.join('')}</div>
      </div>
      ${(isRunning || isFailed || run.error) ? `<div class="eval-status">
        <p>${isRunning ? '<span class="spinner" aria-hidden="true"></span>' : ''}${escapeHtml(run.error || (stage === 'generating' && run.generation_progress?.total_batches > 1 ? `正在分批生成样本：第 ${run.generation_progress.current_batch}/${run.generation_progress.total_batches} 批（已完成 ${run.generation_progress.generated_count} / ${run.generation_progress.target_count} 条），全部生成完毕后统一构建并展示……` : (stageText[stage] || '处理中……')))}</p>
      </div>` : ''}
    </div>`;

    if (inInterview) {
      const messages = run.messages || [];
      const options = run.quick_options || [];
      const multi = Boolean(run.multi_select);
      const maxSelect = Math.max(1, Math.min(5, Number(run.max_select || 5)));
      const reachedLimit = multi && selectedMulti.size >= maxSelect;

      html += `<div class="eval-interview-grid">
        <section class="eval-card eval-chat-card">
          <div id="evalMessages" class="eval-messages">
            ${messages.map(m => `<div class="eval-msg eval-msg-${m.role === 'user' ? 'user' : 'assistant'}"><span class="eval-msg-role">${m.role === 'user' ? '你' : '评测助手'}</span>${escapeHtml(m.content)}</div>`).join('')}
            ${isRunning ? `<div class="eval-msg eval-msg-assistant"><span class="spinner" aria-hidden="true"></span> ${escapeHtml(stageText.interviewing)}</div>` : ''}
            ${(!isRunning && run.spec_draft?.ready && run.show_inline_build_btn) ? `<div class="eval-inline-build-wrap">
              <button id="evalInlineBuildBtn" type="button" class="send-button">确认生成</button>
            </div>` : ''}
          </div>
          ${(!isRunning && options.length) ? `<div class="eval-options-wrap">
            <p class="eval-options-hint">${multi ? `可多选 1–${maxSelect} 项（已选 ${selectedMulti.size}/${maxSelect}），或在下方自由输入：` : '点击以下选项快速回复，或在下方自由输入：'}</p>
            <div class="eval-options-grid">
              ${options.map((opt, idx) => {
                const isSelected = selectedMulti.has(idx);
                const locked = reachedLimit && !isSelected;
                return `<button type="button" class="eval-option-btn${locked ? ' eval-option-locked' : ''}" data-opt-idx="${idx}" aria-pressed="${isSelected ? 'true' : 'false'}">
                <strong>${escapeHtml(opt.label)}</strong>
                ${opt.hint ? `<small>${escapeHtml(opt.hint)}</small>` : ''}
              </button>`;
              }).join('')}
            </div>
            ${multi && multiLimitWarning ? `<p class="eval-options-warn" role="alert">${escapeHtml(multiLimitWarning)}</p>` : ''}
            ${multi ? `<div class="eval-multi-bar"><button id="evalSendSelectedBtn" type="button" class="send-button" ${selectedMulti.size ? '' : 'disabled'}>发送已选（${selectedMulti.size}/${maxSelect} 项）</button></div>` : ''}
          </div>` : ''}
          <form id="evalReplyForm" class="eval-reply-form">
            <textarea id="evalReplyInput" rows="2" placeholder="输入你的回答或补充要求（Enter 发送，Shift+Enter 换行）……" ${isRunning ? 'disabled' : ''}></textarea>
            <button id="evalReplySubmit" type="submit" class="send-button" ${isRunning ? 'disabled' : ''}>发送</button>
          </form>
        </section>
        ${renderSpecPanel(run.spec_draft)}
      </div>`;
    } else if (isComplete) {
      const cfgStatus = run.summary_table?.find(r => r[0] === '配置状态')?.[3] || '通过';
      const errCount = Number(run.formula_errors || 0);
      html += `<div class="eval-stats">
        <div class="eval-stat"><small>评测样本数</small><strong>${run.case_count}</strong></div>
        <div class="eval-stat"><small>核心指标数</small><strong>${run.metric_count} + 1 否决项</strong></div>
        <div class="eval-stat"><small>公式错误扫描</small><strong class="${errCount === 0 ? 'ok' : 'warn'}">${errCount === 0 ? '0 错误' : `${errCount} 处错误`}</strong></div>
        <div class="eval-stat"><small>权重与配置状态</small><strong class="${cfgStatus === '通过' ? 'ok' : 'warn'}">${escapeHtml(cfgStatus)}</strong></div>
      </div>`;

      if (run.previews && run.previews.length) {
        const ver = encodeURIComponent(run.updated_at || '');
        html += `<div class="eval-card">
          <h3 class="eval-section-title">四张工作表渲染预览（点击放大）</h3>
          <div class="eval-preview-grid">
            ${run.previews.map(p => `<button type="button" class="eval-preview-card" data-preview-src="${base}/previews/${encodeURIComponent(p.file)}?v=${ver}" data-preview-title="${escapeHtml(p.sheet)}">
              <header>${escapeHtml(p.sheet)}<span>点击查看大图</span></header>
              <img src="${base}/previews/${encodeURIComponent(p.file)}?v=${ver}" alt="${escapeHtml(p.sheet)} 预览">
            </button>`).join('')}
          </div>
        </div>`;
      }

      if (run.config?.metrics?.length) {
        const veto = run.config.veto;
        html += `<div class="eval-card">
          <h3 class="eval-section-title">评分标准概览（指标与独立否决项）</h3>
          <div class="eval-table-wrap"><table class="eval-table">
            <thead><tr><th>维度</th><th>类型 / 权重</th><th>定义</th><th>档位锚点</th><th>硬性线</th></tr></thead>
            <tbody>
              ${run.config.metrics.map(m => `<tr>
                <td><strong>${escapeHtml(m.id)}｜${escapeHtml(m.name)}</strong></td>
                <td>${escapeHtml(m.kind)} · ${Math.round(Number(m.weight || 0) * 100)}%</td>
                <td>${escapeHtml(m.definition)}</td>
                <td>${escapeHtml(m.anchors)}</td>
                <td>${escapeHtml(m.hard_line)}</td>
              </tr>`).join('')}
              ${veto ? `<tr>
                <td><strong>${escapeHtml(veto.name)}</strong></td>
                <td>独立硬门槛</td>
                <td>${escapeHtml(veto.definition)}</td>
                <td>通过=满足全部硬性条件；不通过=任一失败</td>
                <td>${escapeHtml(veto.hard_line)}</td>
              </tr>` : ''}
            </tbody>
          </table></div>
        </div>`;
      }

      const allCases = run.cases?.length ? run.cases : (run.cases_preview || []);
      if (allCases.length || editingCases) {
        const rows = editingCases ? draftCases : allCases;
        const totalPages = Math.max(1, Math.ceil(rows.length / CASES_PAGE_SIZE));
        if (casesPage > totalPages) casesPage = totalPages;
        if (casesPage < 1) casesPage = 1;
        const pageStart = (casesPage - 1) * CASES_PAGE_SIZE;
        const pageRows = rows.slice(pageStart, pageStart + CASES_PAGE_SIZE);
        html += `<div class="eval-card">
          <div class="eval-cases-header">
            <div>
              <h3 class="eval-section-title">评测集样本明细（共 ${rows.length} 条${totalPages > 1 ? ` · 第 ${casesPage}/${totalPages} 页` : ''}）</h3>
              <p class="eval-cases-sub">${editingCases ? '可直接修改各列内容、新增或删除样本；保存后将自动同步 cases.csv 并重新构建四表联动 XLSX。' : '点击右侧「编辑评测集」可直接修改、增删样本并重建工作簿。'}</p>
            </div>
            <div class="eval-cases-toolbar">
              ${editingCases ? `
                <button id="evalAddCaseBtn" type="button" class="secondary-button">＋ 新增样本</button>
                <button id="evalCancelCasesBtn" type="button" class="secondary-button">放弃修改</button>
                <button id="evalSaveCasesBtn" type="button" class="send-button">保存并重建 XLSX</button>
              ` : `
                <button id="evalEditCasesBtn" type="button" class="secondary-button">编辑评测集</button>
              `}
            </div>
          </div>
          ${editingCases && caseEditError ? `<p class="eval-options-warn eval-cases-warn" role="alert">${escapeHtml(caseEditError)}</p>` : ''}
          <div class="eval-table-wrap eval-cases-table${editingCases ? ' eval-cases-editing' : ''}">
            <table class="eval-table">
              <thead><tr>
                <th class="col-id">case_id</th>
                <th class="col-sm">评测对象</th>
                <th class="col-sm">场景分类</th>
                <th class="col-xs">难度</th>
                <th class="col-xs">样本类型</th>
                <th class="col-lg">测试输入</th>
                <th class="col-lg">预期表现</th>
                <th class="col-md">硬性约束</th>
                <th class="col-md">重点观察项</th>
                <th class="col-xs">数据来源</th>
                ${editingCases ? '<th class="col-op">操作</th>' : ''}
              </tr></thead>
              <tbody>
                ${editingCases ? pageRows.map((c, offset) => {
                  const idx = pageStart + offset;
                  return `<tr data-case-idx="${idx}">
                  <td><input class="eval-cell-input" type="text" data-case-field="case_id" data-case-idx="${idx}" value="${escapeHtml(c.case_id)}"></td>
                  <td><input class="eval-cell-input" type="text" data-case-field="评测对象" data-case-idx="${idx}" value="${escapeHtml(c['评测对象'])}"></td>
                  <td><input class="eval-cell-input" type="text" data-case-field="场景分类" data-case-idx="${idx}" value="${escapeHtml(c['场景分类'])}"></td>
                  <td><select class="eval-cell-select" data-case-field="难度" data-case-idx="${idx}">${renderSelectOptions(DIFFICULTY_OPTIONS, c['难度'])}</select></td>
                  <td><select class="eval-cell-select" data-case-field="样本类型" data-case-idx="${idx}">${renderSelectOptions(SAMPLE_TYPE_OPTIONS, c['样本类型'])}</select></td>
                  <td><textarea class="eval-cell-textarea" rows="3" data-case-field="测试输入" data-case-idx="${idx}">${escapeHtml(c['测试输入'])}</textarea></td>
                  <td><textarea class="eval-cell-textarea" rows="3" data-case-field="预期表现" data-case-idx="${idx}">${escapeHtml(c['预期表现'])}</textarea></td>
                  <td><textarea class="eval-cell-textarea" rows="3" data-case-field="硬性约束" data-case-idx="${idx}">${escapeHtml(c['硬性约束'])}</textarea></td>
                  <td><textarea class="eval-cell-textarea" rows="3" data-case-field="重点观察项" data-case-idx="${idx}">${escapeHtml(c['重点观察项'])}</textarea></td>
                  <td><input class="eval-cell-input" type="text" data-case-field="数据来源（AI合成）" data-case-idx="${idx}" value="${escapeHtml(c['数据来源（AI合成）'])}"></td>
                  <td><button type="button" class="text-button eval-del-case-btn" data-del-case-idx="${idx}" ${rows.length <= 1 ? 'disabled' : ''}>删除</button></td>
                </tr>`;
                }).join('') : pageRows.map(c => `<tr>
                  <td><strong>${escapeHtml(c.case_id)}</strong></td>
                  <td>${escapeHtml(c['评测对象'])}</td>
                  <td>${escapeHtml(c['场景分类'])}</td>
                  <td>${escapeHtml(c['难度'])}</td>
                  <td>${escapeHtml(c['样本类型'])}</td>
                  <td>${escapeHtml(c['测试输入'])}</td>
                  <td>${escapeHtml(c['预期表现'])}</td>
                  <td>${escapeHtml(c['硬性约束'])}</td>
                  <td>${escapeHtml(c['重点观察项'])}</td>
                  <td>${escapeHtml(c['数据来源（AI合成）'])}</td>
                </tr>`).join('')}
              </tbody>
            </table>
          </div>
          ${totalPages > 1 ? `<div class="eval-cases-pager">
            <span>显示第 ${pageStart + 1}–${Math.min(pageStart + pageRows.length, rows.length)} 条，共 ${rows.length} 条</span>
            <div class="eval-cases-pager-btns">
              <button id="evalCasesPrevBtn" type="button" class="secondary-button" ${casesPage <= 1 ? 'disabled' : ''}>上一页</button>
              <span>第 ${casesPage} / ${totalPages} 页</span>
              <button id="evalCasesNextBtn" type="button" class="secondary-button" ${casesPage >= totalPages ? 'disabled' : ''}>下一页</button>
            </div>
          </div>` : ''}
        </div>`;
      }
    }

    container.innerHTML = html;

    const msgBox = $('evalMessages');
    if (msgBox) msgBox.scrollTop = msgBox.scrollHeight;

    const newBtn = $('evalNewBtn');
    if (newBtn) {
      newBtn.addEventListener('click', () => {
        stopPolling();
        run = null;
        selectedMulti.clear();
        multiLimitWarning = '';
        resetCaseEditor();
        $('evalHistory').value = '';
        notice('');
        renderRun();
      });
    }

    const retryBtn = $('evalRetryBtn');
    if (retryBtn) {
      retryBtn.addEventListener('click', async () => {
        if (busy) return;
        busy = true;
        retryBtn.disabled = true;
        notice('');
        try {
          const data = await request(`${apiBase}/${run.id}/retry`, {method: 'POST', body: '{}'});
          run = data.run;
          renderRun();
          schedulePoll();
        } catch (err) {
          notice(err.message);
        } finally {
          busy = false;
        }
      });
    }

    const confirmBtn = $('evalConfirmBuildBtn');
    if (confirmBtn) {
      confirmBtn.addEventListener('click', confirmAndBuild);
    }

    const inlineBuildBtn = $('evalInlineBuildBtn');
    if (inlineBuildBtn) {
      inlineBuildBtn.addEventListener('click', confirmAndBuild);
    }

    const replyForm = $('evalReplyForm');
    if (replyForm) {
      const input = $('evalReplyInput');
      replyForm.addEventListener('submit', e => {
        e.preventDefault();
        sendReply(input.value);
      });
      input.addEventListener('keydown', e => {
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          sendReply(input.value);
        }
      });
    }

    container.querySelectorAll('[data-opt-idx]').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.optIdx);
        const opt = (run.quick_options || [])[idx];
        if (!opt) return;
        if (run.multi_select) {
          const maxSelect = Math.max(1, Math.min(5, Number(run.max_select || 5)));
          if (selectedMulti.has(idx)) {
            selectedMulti.delete(idx);
            multiLimitWarning = '';
          } else if (selectedMulti.size >= maxSelect) {
            multiLimitWarning = `最多只能选择 ${maxSelect} 项（符合 eval-workbook 1–5 个指标规范），请先取消 1 项后再选。`;
          } else {
            selectedMulti.add(idx);
            multiLimitWarning = '';
          }
          renderRun();
        } else {
          sendReply(opt.value || opt.label);
        }
      });
    });

    const sendSelectedBtn = $('evalSendSelectedBtn');
    if (sendSelectedBtn) {
      sendSelectedBtn.addEventListener('click', () => {
        const chosen = Array.from(selectedMulti)
          .sort((a, b) => a - b)
          .map(i => (run.quick_options || [])[i])
          .filter(Boolean)
          .map(o => o.value || o.label);
        if (chosen.length) {
          sendReply(`我选择以下选项：${chosen.join('；')}`);
        }
      });
    }

    const editCasesBtn = $('evalEditCasesBtn');
    if (editCasesBtn) {
      editCasesBtn.addEventListener('click', () => {
        const src = run.cases?.length ? run.cases : (run.cases_preview || []);
        draftCases = cloneCases(src);
        editingCases = true;
        caseEditError = '';
        renderRun();
      });
    }

    const cancelCasesBtn = $('evalCancelCasesBtn');
    if (cancelCasesBtn) {
      cancelCasesBtn.addEventListener('click', () => {
        resetCaseEditor();
        renderRun();
      });
    }

    const addCaseBtn = $('evalAddCaseBtn');
    if (addCaseBtn) {
      addCaseBtn.addEventListener('click', () => {
        const sampleTarget = draftCases[0]?.['评测对象'] || run?.title || '';
        const newRow = {
          case_id: nextCaseId(draftCases),
          '评测对象': sampleTarget,
          '场景分类': draftCases[draftCases.length - 1]?.['场景分类'] || '核心场景',
          '测试输入': '',
          '难度': '中等',
          '样本类型': '正向样本',
          '预期表现': '',
          '硬性约束': draftCases[0]?.['硬性约束'] || '不得编造事实或违反安全合规要求',
          '重点观察项': draftCases[0]?.['重点观察项'] || '核心目标达成与硬性约束',
          '数据来源（AI合成）': '人工新增',
        };
        draftCases.push(newRow);
        casesPage = Math.ceil(draftCases.length / CASES_PAGE_SIZE);
        caseEditError = '';
        renderRun();
        const lastInput = container.querySelector(`textarea[data-case-field="测试输入"][data-case-idx="${draftCases.length - 1}"]`);
        if (lastInput) {
          lastInput.scrollIntoView({behavior: 'smooth', block: 'center'});
          lastInput.focus();
        }
      });
    }

    const prevPageBtn = $('evalCasesPrevBtn');
    if (prevPageBtn) {
      prevPageBtn.addEventListener('click', () => {
        if (casesPage > 1) {
          casesPage -= 1;
          renderRun();
        }
      });
    }

    const nextPageBtn = $('evalCasesNextBtn');
    if (nextPageBtn) {
      nextPageBtn.addEventListener('click', () => {
        casesPage += 1;
        renderRun();
      });
    }

    const saveCasesBtn = $('evalSaveCasesBtn');
    if (saveCasesBtn) {
      saveCasesBtn.addEventListener('click', saveEditedCases);
    }

    container.querySelectorAll('[data-case-field]').forEach(el => {
      const sync = () => {
        const idx = Number(el.dataset.caseIdx);
        const field = el.dataset.caseField;
        if (!Number.isNaN(idx) && draftCases[idx] && field) {
          draftCases[idx][field] = el.value;
        }
      };
      el.addEventListener('input', sync);
      el.addEventListener('change', sync);
    });

    container.querySelectorAll('[data-del-case-idx]').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.delCaseIdx);
        if (!Number.isNaN(idx) && draftCases.length > 1) {
          draftCases.splice(idx, 1);
          caseEditError = '';
          renderRun();
        }
      });
    });

    container.querySelectorAll('[data-preview-src]').forEach(btn => {
      btn.addEventListener('click', () => {
        const dialog = $('teardownImageDialog');
        if (!dialog) return;
        $('teardownImageTitle').textContent = btn.dataset.previewTitle || '工作表预览';
        $('teardownImage').src = btn.dataset.previewSrc;
        $('teardownImage').alt = btn.dataset.previewTitle || '';
        dialog.showModal();
      });
    });
  }

  async function openRun(runId) {
    stopPolling();
    selectedMulti.clear();
    multiLimitWarning = '';
    resetCaseEditor();
    notice('');
    if (!runId) {
      run = null;
      renderRun();
      return;
    }
    try {
      const data = await request(`${apiBase}/${runId}`);
      run = data.run;
      renderRun();
      if (run.status === 'running') schedulePoll();
    } catch (err) {
      notice(err.message);
    }
  }

  function readFileIntoTextarea(fileInput, textarea, titleInput) {
    const file = fileInput.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      textarea.value = String(reader.result || '');
      if (titleInput && !titleInput.value.trim()) {
        titleInput.value = file.name.replace(/\.[^.]+$/, '').slice(0, 80);
      }
    };
    reader.readAsText(file, 'utf-8');
  }

  async function startInterview(event) {
    event.preventDefault();
    if (busy) return;
    notice('');
    const prompt = $('evalPromptInput').value.trim();
    const sourceProjectId = $('evalProjectSource').value;
    if (!prompt) return notice('请先一句话描述你想评测什么。');

    busy = true;
    $('evalStartBtn').disabled = true;
    try {
      const data = await request(apiBase, {
        method: 'POST',
        body: JSON.stringify({mode: 'chat', prompt, source_project_id: sourceProjectId}),
      });
      run = data.run;
      $('evalPromptInput').value = '';
      $('evalProjectSource').value = '';
      renderRun();
      loadHistory(run.id);
      schedulePoll();
    } catch (err) {
      notice(err.message);
    } finally {
      busy = false;
      $('evalStartBtn').disabled = false;
    }
  }

  async function submitCsv(event) {
    event.preventDefault();
    if (busy) return;
    csvError('');
    const title = $('evalCsvTitleInput').value.trim();
    const csvText = $('evalCsvText').value.trim();
    const configText = $('evalConfigText').value.trim();
    if (!title) return csvError('请填写评测对象名称。');
    if (!csvText) return csvError('请上传或粘贴规范 CSV 内容。');

    busy = true;
    $('evalCsvSubmit').disabled = true;
    try {
      const data = await request(apiBase, {
        method: 'POST',
        body: JSON.stringify({mode: 'csv', title, csv_text: csvText, config_text: configText}),
      });
      $('evalCsvDialog').close();
      run = data.run;
      renderRun();
      loadHistory(run.id);
      schedulePoll();
    } catch (err) {
      csvError(err.message);
    } finally {
      busy = false;
      $('evalCsvSubmit').disabled = false;
    }
  }

  function onWorkbenchChange() {
    if (window.location.hash !== '#eval') return;
    loadProjectSources();
    if (!initialLoad) {
      initialLoad = true;
      loadHistory();
    }
  }

  $('evalStartForm').addEventListener('submit', startInterview);
  $('evalPromptInput').addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      $('evalStartForm').requestSubmit();
    }
  });
  $('evalProjectSource').addEventListener('change', e => importFromProject(e.target.value));
  document.querySelectorAll('[data-eval-starter]').forEach(btn => {
    btn.addEventListener('click', () => {
      $('evalPromptInput').value = btn.dataset.evalStarter || '';
      $('evalPromptInput').focus();
    });
  });
  $('evalOpenCsvDialog').addEventListener('click', () => {
    csvError('');
    $('evalCsvDialog').showModal();
  });
  $('evalCsvCancel').addEventListener('click', () => $('evalCsvDialog').close());
  $('evalCsvForm').addEventListener('submit', submitCsv);
  $('evalCsvFile').addEventListener('change', e => readFileIntoTextarea(e.target, $('evalCsvText'), $('evalCsvTitleInput')));
  $('evalConfigFile').addEventListener('change', e => readFileIntoTextarea(e.target, $('evalConfigText')));
  $('evalHistory').addEventListener('change', e => openRun(e.target.value));
  document.addEventListener('nexus:workbench', onWorkbenchChange);
  onWorkbenchChange();
})();
