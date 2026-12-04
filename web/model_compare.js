(() => {
  const byId = (id) => document.getElementById(id);
  const esc = (v = '') => String(v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const state = {
    initialized: false,
    presets: [],
    models: [],
    evalHistory: [],
    currentEval: null,
    evalRunning: false,
    drawerOpen: false,
    recHistoryOpen: false,
    recRunning: false,
    recResult: null,
    recHistory: [],
    catalogStatus: null,
  };

  const JUDGMENT_LABELS = {
    a_better: '← A 更好',
    both_good: '⇄ 都好',
    both_bad: '⊘ 都不好',
    b_better: 'B 更好 →',
  };

  const CACHE_ORIGIN_LABELS = {
    live_refresh: '已同步最新目录',
    local_cache: '本地缓存',
    stale_cache: '离线缓存回退',
    bundled_snapshot: '内置离线快照',
  };

  async function api(path, options = {}) {
    const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
    const res = await fetch(path, { ...options, headers });
    const data = await res.json().catch(() => ({ error: '服务器返回了无法读取的响应。' }));
    if (!res.ok) {
      const err = new Error(data.error || `请求失败 (${res.status})`);
      err.status = res.status;
      err.code = data.code;
      throw err;
    }
    return data;
  }

  function encodeSelection(item) {
    return item ? `${encodeURIComponent(item.provider_id)}|${encodeURIComponent(item.model)}` : '';
  }

  function decodeSelection(value) {
    if (!value) return null;
    const [provider_id, model] = value.split('|').map(decodeURIComponent);
    return provider_id && model ? { provider_id, model } : null;
  }

  function setEvalNotice(message = '', isInfo = false) {
    const el = byId('mcEvalNotice');
    if (!el) return;
    el.textContent = message;
    el.classList.toggle('info', Boolean(isInfo));
    el.classList.toggle('hidden', !message);
  }

  function setRecNotice(message = '', isInfo = false) {
    const el = byId('mcRecNotice');
    if (!el) return;
    el.textContent = message;
    el.classList.toggle('info', Boolean(isInfo));
    el.classList.toggle('hidden', !message);
  }

  function renderModelSelects() {
    const selA = byId('mcModelA');
    const selB = byId('mcModelB');
    if (!selA || !selB) return;

    const prevA = selA.value;
    const prevB = selB.value;

    const options = state.models.length
      ? state.models.map((m) => `<option value="${esc(encodeSelection(m))}">${esc(m.label)}</option>`).join('')
      : '<option value="">请先在左下角「模型设置」绑定模型</option>';

    selA.innerHTML = options;
    selB.innerHTML = options;

    if (prevA && [...selA.options].some((o) => o.value === prevA)) selA.value = prevA;
    if (prevB && [...selB.options].some((o) => o.value === prevB)) selB.value = prevB;

    if (state.models.length >= 2 && (!selA.value || !selB.value || selA.value === selB.value)) {
      selA.value = encodeSelection(state.models[0]);
      selB.value = encodeSelection(state.models[1]);
    }

    const hint = byId('mcModelSetupHint');
    if (hint) {
      if (state.models.length < 2) {
        hint.innerHTML = `当前已配置 ${state.models.length} 个模型，双模型评测至少需要 2 个不同模型。<button type="button" class="mc-link-btn" id="mcGoModelSettings">前往左下角「模型设置」添加</button>`;
        hint.classList.remove('hidden');
        byId('mcGoModelSettings')?.addEventListener('click', () => byId('openSettings')?.click());
      } else {
        hint.classList.add('hidden');
      }
    }
    const submitBtn = byId('mcEvalSubmit');
    if (submitBtn) submitBtn.disabled = state.evalRunning || state.models.length < 2;
  }

  function renderPromptSelect() {
    const select = byId('mcPromptSelect');
    if (!select) return;
    const prev = select.value;
    const presetOptions = state.presets
      .map((p) => `<option value="${esc(p.id)}">${esc(p.title)}（内置标准场景）</option>`)
      .join('');
    select.innerHTML = `${presetOptions}<option value="__custom__">自定义提示词</option>`;
    if (prev && [...select.options].some((o) => o.value === prev)) {
      select.value = prev;
    }
    syncPromptPreview();
  }

  function activeSceneLabel() {
    const select = byId('mcPromptSelect');
    if (!select) return '文本生成';
    if (select.value === '__custom__') {
      const customTitle = byId('mcCustomTitle')?.value.trim();
      return customTitle || '自定义文本场景';
    }
    const preset = state.presets.find((p) => p.id === select.value);
    return preset ? preset.title : '文本生成';
  }

  function syncPromptPreview() {
    const select = byId('mcPromptSelect');
    const customWrap = byId('mcCustomPromptWrap');
    const previewWrap = byId('mcPromptPreview');
    const previewBody = byId('mcPromptPreviewBody');
    const previewLen = byId('mcPromptPreviewLen');
    if (!select) return;

    const isCustom = select.value === '__custom__';
    customWrap?.classList.toggle('hidden', !isCustom);
    previewWrap?.classList.toggle('hidden', isCustom);

    if (!isCustom) {
      const preset = state.presets.find((p) => p.id === select.value);
      if (preset && previewBody && previewLen) {
        previewBody.textContent = preset.content;
        previewLen.textContent = `（${preset.content.length} 字）`;
      }
    }
    updateDrawerSceneText();
  }

  function renderEvalHistorySelect() {
    const select = byId('mcEvalHistory');
    if (!select) return;
    if (!state.evalHistory.length) {
      select.classList.add('hidden');
      return;
    }
    select.classList.remove('hidden');
    const items = state.evalHistory.map((run) => {
      const judge = run.judgment ? ` · ${JUDGMENT_LABELS[run.judgment.choice] || ''}` : '';
      const timeText = run.createdAt ? new Date(run.createdAt).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
      return `<option value="${esc(run.id)}">${esc(run.promptTitle)} (${esc(run.modelA?.model)} vs ${esc(run.modelB?.model)})${esc(judge)} ${esc(timeText)}</option>`;
    });
    select.innerHTML = `<option value="">评测历史 (${state.evalHistory.length})</option>${items.join('')}`;
    if (state.currentEval) select.value = state.currentEval.id;
  }

  function renderEvalResult() {
    const judgeBar = byId('mcJudgmentBar');
    const resultsWrap = byId('mcEvalResults');
    const emptyWrap = byId('mcEvalEmpty');
    if (!judgeBar || !resultsWrap || !emptyWrap) return;

    const run = state.currentEval;
    if (!run) {
      judgeBar.classList.add('hidden');
      resultsWrap.innerHTML = '';
      emptyWrap.classList.remove('hidden');
      return;
    }

    emptyWrap.classList.add('hidden');
    judgeBar.classList.remove('hidden');

    const picked = run.judgment?.choice || '';
    judgeBar.querySelectorAll('button[data-judgment]').forEach((btn) => {
      const choice = btn.dataset.judgment;
      btn.classList.toggle('picked', picked === choice);
      btn.disabled = Boolean(picked);
    });

    const cards = (run.results || []).map((res) => {
      const sideLabel = res.side === 'A' ? '模型 A' : '模型 B';
      const duration = Number.isFinite(res.durationMs) ? `${(res.durationMs / 1000).toFixed(1)}s` : '—';
      const body = res.error
        ? `<div class="mc-eval-error">调用失败：${esc(res.error)}</div>`
        : `<p class="mc-eval-output">${esc(res.content || '（空响应）')}</p>`;
      return `
        <article class="mc-eval-col">
          <div class="mc-eval-col-head">
            <h3>${esc(sideLabel)} · ${esc(res.provider_name || res.provider_id)} / ${esc(res.model)}</h3>
            <span class="mc-badge ${res.error ? 'muted' : ''}">耗时 ${esc(duration)}</span>
          </div>
          ${body}
        </article>
      `;
    });
    resultsWrap.innerHTML = cards.join('');
  }

  async function refreshEvaluationContext() {
    try {
      const [promptRes, historyRes] = await Promise.all([
        api('/api/model-compare/evaluations/prompts'),
        api('/api/model-compare/evaluations/history'),
      ]);
      state.presets = promptRes.data?.prompts || [];
      state.models = promptRes.data?.models || [];
      state.evalHistory = historyRes.data?.runs || [];
      renderPromptSelect();
      renderModelSelects();
      renderEvalHistorySelect();
      if (!state.currentEval && state.evalHistory.length) {
        state.currentEval = state.evalHistory[0];
      }
      renderEvalResult();
    } catch (err) {
      setEvalNotice(err.message);
    }
  }

  async function handleEvalSubmit(event) {
    event.preventDefault();
    if (state.evalRunning) return;
    setEvalNotice('');

    const modelA = decodeSelection(byId('mcModelA')?.value);
    const modelB = decodeSelection(byId('mcModelB')?.value);
    if (!modelA || !modelB) {
      setEvalNotice('请先在左下角「模型设置」中配置至少两个模型。');
      return;
    }
    if (modelA.provider_id === modelB.provider_id && modelA.model === modelB.model) {
      setEvalNotice('模型 A 与模型 B 不能相同，请选择两款不同的模型。');
      return;
    }

    const promptVal = byId('mcPromptSelect')?.value;
    const isCustom = promptVal === '__custom__';
    const payload = {
      modelA,
      modelB,
      promptMode: isCustom ? 'custom' : 'preset',
      ...(isCustom
        ? {
            customTitle: byId('mcCustomTitle')?.value.trim() || '自定义提示词',
            customPrompt: byId('mcCustomPrompt')?.value.trim() || '',
          }
        : { promptId: promptVal }),
    };

    if (isCustom && !payload.customPrompt) {
      setEvalNotice('请输入自定义提示词内容。');
      return;
    }

    state.evalRunning = true;
    const submitBtn = byId('mcEvalSubmit');
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = '并发评测中…';
    }
    try {
      const res = await api('/api/model-compare/evaluations', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      state.currentEval = res.data;
      state.evalHistory = [res.data, ...state.evalHistory.filter((r) => r.id !== res.data.id)];
      renderEvalHistorySelect();
      renderEvalResult();
    } catch (err) {
      setEvalNotice(err.message);
    } finally {
      state.evalRunning = false;
      if (submitBtn) {
        submitBtn.disabled = state.models.length < 2;
        submitBtn.textContent = '发起测评';
      }
    }
  }

  async function handleJudgment(choice) {
    if (!state.currentEval || state.currentEval.judgment) return;
    setEvalNotice('');
    try {
      const res = await api(`/api/model-compare/evaluations/${encodeURIComponent(state.currentEval.id)}/judgment`, {
        method: 'POST',
        body: JSON.stringify({ choice }),
      });
      state.currentEval = res.data;
      state.evalHistory = state.evalHistory.map((r) => (r.id === res.data.id ? res.data : r));
      renderEvalHistorySelect();
      renderEvalResult();
    } catch (err) {
      setEvalNotice(err.message);
    }
  }

  /* ---- Right-hand Smart Recommendation Drawer ---- */

  function updateDrawerSceneText() {
    const el = byId('mcDrawerScene');
    if (el) el.textContent = `当前关联场景：${activeSceneLabel()}`;
  }

  function renderCatalogMeta() {
    const el = byId('mcCatalogStatus');
    if (!el || !state.catalogStatus) return;
    const origin = CACHE_ORIGIN_LABELS[state.catalogStatus.cacheOrigin] || '本地目录';
    const timeStr = state.catalogStatus.fetchedAt
      ? new Date(state.catalogStatus.fetchedAt).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
      : '未知';
    el.textContent = `${origin} · ${state.catalogStatus.modelCount || 0} 款模型 · 更新于 ${timeStr}`;
  }

  async function loadCatalogStatus(forceRefresh = false) {
    const btn = byId('mcRefreshCatalogBtn');
    if (btn) btn.disabled = true;
    try {
      const res = await api(`/api/model-compare/catalog${forceRefresh ? '?refresh=1' : ''}`);
      state.catalogStatus = res.data;
      renderCatalogMeta();
      if (forceRefresh && state.catalogStatus.refreshError) {
        setRecNotice(`实时刷新失败，已自动使用本地缓存：${state.catalogStatus.refreshError}`, true);
      } else if (forceRefresh) {
        setRecNotice('模型目录已刷新。', true);
      }
    } catch (err) {
      setRecNotice(err.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadRecommendationHistory() {
    try {
      const res = await api('/api/model-compare/recommendations?limit=20');
      state.recHistory = res.data?.runs || [];
      const btn = byId('mcRecHistoryToggle');
      if (btn) btn.textContent = `选型记录 (${res.data?.total || 0})`;
      renderRecHistoryList();
    } catch {
      // Ignore silent history load error
    }
  }

  function renderRecHistoryList() {
    const wrap = byId('mcRecHistoryWrap');
    if (!wrap) return;
    wrap.classList.toggle('hidden', !state.recHistoryOpen);
    if (!state.recHistoryOpen) return;
    if (!state.recHistory.length) {
      wrap.innerHTML = '<p class="mc-disclaimer">暂无选型记录。</p>';
      return;
    }
    wrap.innerHTML = `<div class="mc-history-list">${state.recHistory.map((run) => {
      const names = (run.items || []).map((i) => `${i.name || i.id}${i.score != null ? ` (${i.score}分)` : ''}`).join('、') || '无候选';
      const ts = run.createdAt ? new Date(run.createdAt).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
      return `<button type="button" class="mc-history-item" data-rec-id="${esc(run.recommendationId)}"><strong>${esc(run.query || '智能推荐')}</strong><span>${esc(names)} · ${esc(ts)}</span></button>`;
    }).join('')}</div>`;
    wrap.querySelectorAll('[data-rec-id]').forEach((btn) => {
      btn.addEventListener('click', () => openRecSnapshot(btn.dataset.recId));
    });
  }

  async function openRecSnapshot(id) {
    setRecNotice('');
    try {
      const res = await api(`/api/model-compare/recommendations/${encodeURIComponent(id)}`);
      state.recResult = res.data;
      state.recHistoryOpen = false;
      renderRecHistoryList();
      renderRecResults();
    } catch (err) {
      setRecNotice(err.message);
    }
  }

  function fillEvalModel(side, localMatch) {
    if (!localMatch) return;
    const val = encodeSelection(localMatch);
    const select = byId(side === 'A' ? 'mcModelA' : 'mcModelB');
    if (select && [...select.options].some((o) => o.value === val)) {
      select.value = val;
      setEvalNotice(`已将 ${localMatch.provider_name} / ${localMatch.model} 填入模型 ${side}。`, true);
    }
  }

  function renderRecResults() {
    const wrap = byId('mcRecResults');
    if (!wrap) return;
    const data = state.recResult;
    if (!data) {
      wrap.innerHTML = '';
      return;
    }

    const items = data.items || [];
    if (!items.length) {
      const relax = (data.relaxations || []).map((r) => `<li>${esc(r)}</li>`).join('');
      wrap.innerHTML = `
        <div class="mc-model-card">
          <strong>未找到满足全部硬约束的模型</strong>
          <p class="mc-tradeoffs">共排除了 ${data.excludedCount || 0} 款模型。可尝试放宽以下条件：</p>
          <ul class="mc-reasons">${relax}</ul>
        </div>
      `;
      return;
    }

    const configuredItems = items.filter((i) => i.localMatch);
    const top2Banner = configuredItems.length >= 2 && encodeSelection(configuredItems[0].localMatch) !== encodeSelection(configuredItems[1].localMatch)
      ? `<div class="mc-top2-banner"><button type="button" class="mc-btn-primary" id="mcFillTop2Btn">一键将 Top 2 填入模型 A / B</button></div>`
      : '';

    const cards = items.map((item) => {
      const m = item.model || {};
      const ctx = m.contextSize ? `${Math.round(m.contextSize / 1000)}K` : '未知';
      const monthly = item.costEstimate?.comparableMonthly;
      const costText = Number.isFinite(monthly)
        ? `月估 ${monthly < 0.01 ? monthly.toFixed(4) : monthly.toFixed(2)} ${item.costEstimate.comparisonCurrency}`
        : '价格未知';
      const localBadge = item.localMatch
        ? `<span class="mc-badge">✓ 本机已配置</span>`
        : `<span class="mc-badge muted">未在本机配置</span>`;
      const actions = item.localMatch
        ? `<button type="button" class="mc-btn-ghost" data-fill-side="A" data-rank="${item.rank}">填入模型 A</button>
           <button type="button" class="mc-btn-ghost" data-fill-side="B" data-rank="${item.rank}">填入模型 B</button>`
        : `<button type="button" class="mc-btn-ghost" data-open-settings="1">去「模型设置」绑定</button>`;

      return `
        <article class="mc-model-card">
          <div class="mc-model-top">
            <div class="mc-model-title">
              <span class="mc-badge">推荐 #${item.rank}</span>
              <strong>${esc(m.displayName || m.id)}</strong>
              <span class="mc-vendor-tag">${esc(m.vendorName || m.vendorId || '')}</span>
            </div>
            <div class="mc-score">${item.score != null ? `${item.score} 分` : '满足条件'}</div>
          </div>
          <div class="mc-meta">
            <span>上下文 ${esc(ctx)}</span>
            <span>${esc(costText)}</span>
            <span>${esc(m.openSource || '未披露')}</span>
            ${localBadge}
          </div>
          <ul class="mc-reasons">${(item.reasons || []).map((r) => `<li>${esc(r)}</li>`).join('')}</ul>
          ${item.tradeoffs?.length ? `<p class="mc-tradeoffs">说明：${esc(item.tradeoffs.join('；'))}</p>` : ''}
          <div class="mc-card-actions">${actions}</div>
        </article>
      `;
    });

    wrap.innerHTML = `${top2Banner}${cards.join('')}<p class="mc-disclaimer">推荐仅供选型参考，价格与字段以厂商官方实时信息为准。</p>`;

    wrap.querySelectorAll('[data-fill-side]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const item = items.find((i) => String(i.rank) === btn.dataset.rank);
        if (item?.localMatch) {
          fillEvalModel(btn.dataset.fillSide, item.localMatch);
          closeDrawer();
        }
      });
    });

    wrap.querySelectorAll('[data-open-settings]').forEach((btn) => {
      btn.addEventListener('click', () => {
        closeDrawer();
        byId('openSettings')?.click();
      });
    });

    byId('mcFillTop2Btn')?.addEventListener('click', () => {
      fillEvalModel('A', configuredItems[0].localMatch);
      fillEvalModel('B', configuredItems[1].localMatch);
      setEvalNotice(`已将 ${configuredItems[0].model.displayName} 与 ${configuredItems[1].model.displayName} 填入模型 A / B。`, true);
      closeDrawer();
    });
  }

  async function handleRecSubmit(event) {
    event.preventDefault();
    if (state.recRunning) return;
    setRecNotice('');

    const minCtxRaw = byId('mcRecContext')?.value.trim();
    const budgetRaw = byId('mcRecBudget')?.value.trim();
    const payload = {
      query: activeSceneLabel(),
      requirements: {
        deployment: byId('mcRecDeployment')?.value || 'either',
        modality: byId('mcRecModality')?.value || 'either',
        openSource: byId('mcRecOpenSource')?.value || 'either',
        requiresReasoning: byId('mcRecReasoning')?.value === 'required',
        billing: 'per_token',
        budgetCurrency: byId('mcRecCurrency')?.value || 'USD',
        ...(minCtxRaw ? { minContextSize: Number.parseInt(minCtxRaw, 10) } : {}),
        ...(budgetRaw ? { maxMonthlyBudget: Number.parseFloat(budgetRaw) } : {}),
        workload: {
          inputTokens: Number.parseInt(byId('mcRecInputTokens')?.value || '1000', 10),
          outputTokens: Number.parseInt(byId('mcRecOutputTokens')?.value || '500', 10),
          cacheRatio: Number.parseFloat(byId('mcRecCacheRatio')?.value || '0'),
          dailyRequests: Number.parseInt(byId('mcRecDailyRequests')?.value || '100', 10),
          daysPerMonth: Number.parseInt(byId('mcRecDaysPerMonth')?.value || '30', 10),
        },
      },
      preferences: {
        cost: Number(byId('mcCostWeight')?.value || 50) / 100,
        context: Number(byId('mcContextWeight')?.value || 25) / 100,
        quality: Number(byId('mcQualityWeight')?.value || 25) / 100,
      },
    };

    state.recRunning = true;
    const btn = byId('mcRecSubmit');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '筛选中…';
    }
    try {
      const res = await api('/api/model-compare/recommendations', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      state.recResult = res.data;
      state.recHistoryOpen = false;
      renderRecHistoryList();
      renderRecResults();
      loadRecommendationHistory();
    } catch (err) {
      setRecNotice(err.message);
    } finally {
      state.recRunning = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = '开始推荐';
      }
    }
  }

  function openDrawer() {
    state.drawerOpen = true;
    byId('mcDrawerBackdrop')?.classList.remove('hidden');
    byId('mcRecommendDrawer')?.classList.remove('hidden');
    updateDrawerSceneText();
    if (!state.catalogStatus) loadCatalogStatus(false);
    loadRecommendationHistory();
  }

  function closeDrawer() {
    state.drawerOpen = false;
    byId('mcDrawerBackdrop')?.classList.add('hidden');
    byId('mcRecommendDrawer')?.classList.add('hidden');
  }

  function bindEvents() {
    if (state.initialized) return;
    state.initialized = true;

    byId('mcPromptSelect')?.addEventListener('change', syncPromptPreview);
    byId('mcCustomTitle')?.addEventListener('input', updateDrawerSceneText);
    byId('mcEvalForm')?.addEventListener('submit', handleEvalSubmit);

    byId('mcJudgmentBar')?.querySelectorAll('button[data-judgment]').forEach((btn) => {
      btn.addEventListener('click', () => handleJudgment(btn.dataset.judgment));
    });

    byId('mcEvalHistory')?.addEventListener('change', (e) => {
      const id = e.target.value;
      if (!id) return;
      const found = state.evalHistory.find((r) => r.id === id);
      if (found) {
        state.currentEval = found;
        renderEvalResult();
      }
    });

    byId('mcOpenRecommendBtn')?.addEventListener('click', openDrawer);
    byId('mcInlineRecommendBtn')?.addEventListener('click', openDrawer);
    byId('mcCloseDrawerBtn')?.addEventListener('click', closeDrawer);
    byId('mcDrawerBackdrop')?.addEventListener('click', closeDrawer);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && state.drawerOpen) closeDrawer();
    });

    byId('mcRefreshCatalogBtn')?.addEventListener('click', () => loadCatalogStatus(true));
    byId('mcRecHistoryToggle')?.addEventListener('click', () => {
      state.recHistoryOpen = !state.recHistoryOpen;
      renderRecHistoryList();
    });

    byId('mcAdvToggle')?.addEventListener('click', () => {
      const panel = byId('mcAdvPanel');
      const btn = byId('mcAdvToggle');
      if (!panel || !btn) return;
      const open = panel.classList.toggle('hidden');
      btn.setAttribute('aria-expanded', String(!open));
    });

    for (const [inputId, outId] of [
      ['mcCostWeight', 'mcCostWeightVal'],
      ['mcContextWeight', 'mcContextWeightVal'],
      ['mcQualityWeight', 'mcQualityWeightVal'],
    ]) {
      byId(inputId)?.addEventListener('input', (e) => {
        const out = byId(outId);
        if (out) out.textContent = `${e.target.value}%`;
      });
    }

    byId('mcRecForm')?.addEventListener('submit', handleRecSubmit);
  }

  function onWorkbenchOrModels() {
    bindEvents();
    const visible = window.location.hash === '#model-compare';
    if (visible) {
      refreshEvaluationContext();
    } else if (state.drawerOpen) {
      closeDrawer();
    }
  }

  document.addEventListener('nexus:workbench', onWorkbenchOrModels);
  document.addEventListener('nexus:models', () => {
    if (state.initialized) refreshEvaluationContext();
  });
  document.addEventListener('DOMContentLoaded', onWorkbenchOrModels);
})();
