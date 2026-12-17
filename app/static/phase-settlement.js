(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const isOwner = () => document.body.dataset.role !== "guest" && /^[1-9]\d*$/.test(document.body.dataset.viewerId || "");

  const fmtDuration = (seconds) => {
    const s = Math.max(0, Math.floor(Number(seconds) || 0));
    return [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60].map((v) => String(v).padStart(2, "0")).join(":");
  };
  const fmtHours = (seconds) => {
    const h = (Math.max(0, Number(seconds) || 0) / 3600);
    return h >= 100 ? `${h.toFixed(1)}h` : `${h.toFixed(1)} 小时`;
  };
  const fmtPoint = (value) => Number.isFinite(Number(value)) ? Number(value).toFixed(3) : "—";
  const fmtPct = (value, digits = 1) => Number.isFinite(Number(value)) ? `${Number(value).toFixed(digits).replace(/\.0$/, "")}%` : "—";
  const fmtSignedPct = (value) => {
    if (!Number.isFinite(Number(value))) return "—";
    const n = Number(value);
    return `${n > 0 ? "+" : n < 0 ? "−" : "±"}${Math.abs(n).toFixed(2)}%`;
  };

  async function api(url, options = {}) {
    const response = await fetch(url, {
      credentials: "same-origin",
      cache: "no-store",
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const map = {
        invalid_phase_name: "主线名称请填写 1–32 个字符。",
        invalid_target_date: "请选择有效的目标日期。",
        target_date_must_be_future: "目标日期必须晚于今天。",
        main_phase_still_active: "当前仍有进行中的主线阶段。",
        main_phase_not_active: "当前没有进行中的主线阶段。",
        focus_session_active: "请先结束当前进行中的专注，再收官本主线阶段。",
        main_phase_not_found: "未找到该主线阶段的结算档案。",
      };
      throw new Error(map[data.error] || data.message || "操作失败，请稍后重试。");
    }
    return data;
  }

  let latestPhaseCtx = null;
  let peekMode = false;
  let selectedPhaseId = null;
  const settlementCache = new Map();

  function buildCurveSvg(series, startVal, endVal) {
    if (!Array.isArray(series) || series.length === 0) {
      return '<div class="phase-note">本阶段暂无指数交易日记录。</div>';
    }
    const width = 580;
    const height = 188;
    const padX = 20;
    const padTop = 20;
    const padBottom = 26;
    const values = series.map((item) => Number(item.close));
    if (Number.isFinite(Number(startVal))) values.unshift(Number(startVal));
    const minVal = Math.min(...values);
    const maxVal = Math.max(...values);
    const span = Math.max(1.0, maxVal - minVal);
    const plotW = width - padX * 2;
    const plotH = height - padTop - padBottom;

    const points = series.map((item, idx) => {
      const ratio = series.length === 1 ? 0.5 : idx / (series.length - 1);
      const x = padX + ratio * plotW;
      const y = padTop + (1 - (Number(item.close) - minVal) / span) * plotH;
      return { x, y, item };
    });
    const linePath = points.map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
    const baseY = padTop + plotH;
    const areaPath = `${linePath} L${points[points.length - 1].x.toFixed(1)},${baseY.toFixed(1)} L${points[0].x.toFixed(1)},${baseY.toFixed(1)} Z`;
    const isRise = Number(endVal) >= Number(startVal);
    const strokeVar = isRise ? "var(--index-rise, #d66c58)" : "var(--index-fall, #4d8a73)";
    const lastPt = points[points.length - 1];
    const firstDate = series[0]?.date || "";
    const lastDate = series[series.length - 1]?.date || "";
    const midDate = series[Math.floor(series.length / 2)]?.date || "";

    return `<svg class="phase-curve-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="本阶段专注指数收盘走势">
      <defs>
        <linearGradient id="phaseIndexGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${strokeVar}" stop-opacity="0.28" />
          <stop offset="100%" stop-color="${strokeVar}" stop-opacity="0.02" />
        </linearGradient>
      </defs>
      <line x1="${padX}" y1="${padTop}" x2="${width - padX}" y2="${padTop}" stroke="var(--line)" stroke-dasharray="3 4" stroke-width="1" />
      <line x1="${padX}" y1="${(padTop + plotH / 2).toFixed(1)}" x2="${width - padX}" y2="${(padTop + plotH / 2).toFixed(1)}" stroke="var(--line)" stroke-dasharray="3 4" stroke-width="1" />
      <line x1="${padX}" y1="${baseY}" x2="${width - padX}" y2="${baseY}" stroke="var(--line)" stroke-width="1" />
      <path d="${areaPath}" fill="url(#phaseIndexGrad)" />
      <path d="${linePath}" fill="none" stroke="${strokeVar}" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round" />
      <circle cx="${lastPt.x.toFixed(1)}" cy="${lastPt.y.toFixed(1)}" r="4.5" fill="${strokeVar}" stroke="var(--surface)" stroke-width="2" />
      <text x="${padX}" y="${height - 8}" fill="var(--muted)" font-size="10">${esc(firstDate)}</text>
      ${series.length > 2 ? `<text x="${(width / 2).toFixed(0)}" y="${height - 8}" text-anchor="middle" fill="var(--muted)" font-size="10">${esc(midDate)}</text>` : ""}
      <text x="${width - padX}" y="${height - 8}" text-anchor="end" fill="var(--muted)" font-size="10">${esc(lastDate)} · 定格</text>
    </svg>`;
  }

  function renderSettlementHtml(settlement, ctx, { inModal = false } = {}) {
    if (!settlement) {
      return '<div class="phase-card"><p class="phase-note">正在读取阶段结算档案…</p></div>';
    }
    const endedPhases = (ctx?.phases || []).filter((p) => p.status === "ended");
    const idx = settlement.index || {};
    const ret = Number(idx.return_percent || 0);
    const toneClass = ret > 0 ? "is-rise" : ret < 0 ? "is-fall" : "";
    const tasks = settlement.daily_tasks || {};
    const checkins = settlement.checkins || {};
    const scores = settlement.scores || {};
    const subjects = Array.isArray(settlement.subject_totals) ? settlement.subject_totals : [];
    const peak = settlement.peak_day;
    const owner = isOwner();
    const isLocked = Boolean(ctx?.is_locked);
    const reasonText = settlement.end_reason === "manual" ? "手动收官" : "倒计时自然收官";

    const switcherHtml = endedPhases.length > 1
      ? `<div class="phase-switcher"><span class="phase-switcher-label">历史主线切换</span>${endedPhases.map((p) => `<button type="button" class="phase-switch-pill${Number(p.id) === Number(settlement.phase_id) ? " is-selected" : ""}" data-phase-select-id="${p.id}" data-phase-target="${inModal ? "modal" : "page"}">${esc(p.name)} · ${esc(p.frozen_end_date || p.target_date)}</button>`).join("")}</div>`
      : "";

    const actionsHtml = inModal
      ? ""
      : `<div class="phase-hero-actions">
          ${owner && isLocked ? '<button type="button" class="ui-button ui-button--primary" data-phase-open-register>开启下一主线阶段</button>' : ""}
          <button type="button" class="ui-button ui-button--secondary" data-phase-peek-console>查看已冻结控制台</button>
        </div>`;

    const subjectHtml = subjects.length
      ? `<ul class="phase-subject-list">${subjects.slice(0, 8).map((item) => `
          <li class="phase-subject-item">
            <div class="phase-subject-row">
              <strong>${esc(item.subject)}</strong>
              <span>${esc(fmtDuration(item.seconds))} · ${esc(fmtPct(item.percent))}</span>
            </div>
            <div class="phase-bar-track"><i style="width:${Math.max(2, Math.min(100, Number(item.percent) || 0))}%"></i></div>
          </li>`).join("")}</ul>`
      : '<p class="phase-note">本阶段暂未记录科目专注时长。</p>';

    const checkinRulesHtml = (checkins.rules || []).length
      ? `<ul class="phase-mini-list">${checkins.rules.slice(0, 6).map((rule) => `
          <li>
            <span>${esc(rule.name)}${rule.nfc_enabled ? '<span class="phase-tag">NFC</span>' : ""}</span>
            <b>${Number(rule.count) || 0} 次</b>
          </li>`).join("")}</ul>`
      : '<p class="phase-note">本阶段未配置打卡规则。</p>';

    const scoreRows = scores.by_subject || [];
    const scoresHtml = scoreRows.length
      ? `<ul class="phase-mini-list">${scoreRows.slice(0, 6).map((row) => {
          const d = Number(row.delta || 0);
          const dCls = d > 0 ? "is-rise" : d < 0 ? "is-fall" : "";
          const dStr = `${d > 0 ? "+" : d < 0 ? "−" : "±"}${Math.abs(d).toFixed(1).replace(/\.0$/, "")}`;
          return `<li><span>${esc(row.subject)} <small>(${row.first} → ${row.latest})</small></span><b>最高 ${row.best} <span class="phase-delta ${dCls}">${dStr}</span></b></li>`;
        }).join("")}</ul>`
      : '<p class="phase-note">本阶段暂未录入模拟考成绩，专注记录与指数已完整封存。</p>';

    return `
      <section class="phase-hero">
        <div class="phase-hero-top">
          <div class="phase-hero-title-wrap">
            <span class="phase-kicker">MAIN PHASE SETTLEMENT · 主线阶段收官结算</span>
            <h1>${esc(settlement.name)} · 圆满收官</h1>
            <div class="phase-hero-meta">
              <span>${esc(settlement.started_date)} — ${esc(settlement.frozen_end_date)}</span>
              <span>·</span>
              <span>跨度 ${Number(settlement.span_days) || 0} 天</span>
              <span>·</span>
              <span>${esc(reasonText)}</span>
            </div>
          </div>
          ${actionsHtml}
        </div>
        <div class="phase-status-strip">
          <span class="phase-status-chip"><i></i>专注指数定格于 ${esc(settlement.frozen_end_date)}</span>
          <span class="phase-status-chip"><i></i>热度图已锁定（休赛期不计入空白列）</span>
          <span class="phase-status-chip"><i></i>未完成每日任务与打卡规则已归档</span>
        </div>
        ${switcherHtml}
      </section>

      <section class="phase-kpi-grid" aria-label="阶段核心数据">
        <article class="phase-kpi">
          <span>累计有效专注</span>
          <strong>${esc(fmtDuration(settlement.total_seconds))}</strong>
          <small>${esc(fmtHours(settlement.total_seconds))} · 共 ${Number(settlement.session_count) || 0} 段</small>
        </article>
        <article class="phase-kpi">
          <span>有效投入天数</span>
          <strong>${Number(settlement.active_days) || 0} <small style="font-size:14px;font-weight:500">/ ${Number(settlement.span_days) || 0} 天</small></strong>
          <small>最长连续 ${Number(settlement.longest_streak_days) || 0} 天</small>
        </article>
        <article class="phase-kpi">
          <span>活跃日均投入</span>
          <strong>${esc(fmtDuration(settlement.daily_average_seconds))}</strong>
          <small>最长单段 ${esc(fmtDuration(settlement.longest_session_seconds))}</small>
        </article>
        <article class="phase-kpi">
          <span>巅峰单日纪录</span>
          <strong>${peak ? esc(fmtDuration(peak.seconds)) : "—"}</strong>
          <small>${peak ? esc(peak.date) : "暂无专注记录"}</small>
        </article>
        <article class="phase-kpi">
          <span>专注指数定格</span>
          <strong class="${toneClass}">${esc(fmtPoint(idx.end))}</strong>
          <small class="${toneClass}">${esc(fmtSignedPct(idx.return_percent))} · 起点 ${esc(fmtPoint(idx.start))}</small>
        </article>
      </section>

      <section class="phase-main-grid">
        <article class="phase-card">
          <div class="phase-card-head">
            <h2>专注指数阶段走势</h2>
            <span>${Number(idx.trading_days) || 0} 个交易日 · 下一主线将从 ${esc(fmtPoint(idx.end))} 无缝续接</span>
          </div>
          <div class="phase-curve-wrap">
            ${buildCurveSvg(idx.series, idx.start, idx.end)}
            <div class="phase-curve-stats">
              <div><span>阶段起点</span><b>${esc(fmtPoint(idx.start))}</b><small>${esc(settlement.started_date)}</small></div>
              <div><span>定格收盘</span><b class="${toneClass}">${esc(fmtPoint(idx.end))}</b><small>${esc(settlement.frozen_end_date)}</small></div>
              <div><span>阶段最高</span><b>${esc(fmtPoint(idx.high))}</b><small>${esc(idx.high_date || "—")}</small></div>
              <div><span>阶段最低</span><b>${esc(fmtPoint(idx.low))}</b><small>${esc(idx.low_date || "—")}</small></div>
            </div>
          </div>
        </article>

        <article class="phase-card">
          <div class="phase-card-head">
            <h2>科目投入分布</h2>
            <span>${subjects.length} 个科目</span>
          </div>
          ${subjectHtml}
        </article>
      </section>

      <section class="phase-detail-grid">
        <article class="phase-card">
          <div class="phase-card-head">
            <h2>每日任务归档总结</h2>
            <span>${esc(fmtPct(tasks.completion_percent))} 完成率</span>
          </div>
          <div class="phase-big-ratio">
            <strong>${Number(tasks.completed) || 0}</strong>
            <span>/ ${Number(tasks.total) || 0} 项已完成</span>
          </div>
          <div class="phase-bar-track"><i style="width:${Math.max(0, Math.min(100, Number(tasks.completion_percent) || 0))}%"></i></div>
          <p class="phase-note">收官时剩余 ${Number(tasks.archived_uncompleted) || 0} 项未完成任务已自动归档封存，不会干扰下一主线。</p>
        </article>

        <article class="phase-card">
          <div class="phase-card-head">
            <h2>打卡任务归档总结</h2>
            <span>累计 ${Number(checkins.total_records) || 0} 次打卡</span>
          </div>
          ${checkinRulesHtml}
          <p class="phase-note">原 ${Number(checkins.archived_rules) || 0} 条活跃打卡规则已归档；开启新主线时可一键勾选复用（含 NFC 贴纸绑定）。</p>
        </article>

        <article class="phase-card">
          <div class="phase-card-head">
            <h2>模拟考成绩轨迹</h2>
            <span>共 ${Number(scores.count) || 0} 条成绩</span>
          </div>
          ${scoresHtml}
        </article>
      </section>
    `;
  }

  function renderPageSettlement() {
    const host = $("#phase-settlement-host");
    if (!host || !latestPhaseCtx) return;
    const ended = latestPhaseCtx.ended_phase;
    if (!ended) return;
    const targetId = selectedPhaseId || ended.id;
    const cached = settlementCache.get(targetId) || (targetId === ended.id ? ended.settlement : null);
    if (cached) {
      settlementCache.set(targetId, cached);
      host.innerHTML = renderSettlementHtml(cached, latestPhaseCtx, { inModal: false });
    } else {
      host.innerHTML = '<div class="phase-card"><p class="phase-note">正在读取阶段结算档案…</p></div>';
      api(`/api/main-phases/${targetId}/settlement`).then((res) => {
        if (res?.phase?.settlement) {
          settlementCache.set(targetId, res.phase.settlement);
          renderPageSettlement();
        }
      }).catch((err) => {
        host.innerHTML = `<div class="phase-card"><p class="phase-note">${esc(err.message)}</p></div>`;
      });
    }
  }

  function applyPhaseState(ctx) {
    if (!ctx) return;
    latestPhaseCtx = ctx;
    if (ctx.ended_phase?.settlement) {
      settlementCache.set(ctx.ended_phase.id, ctx.ended_phase.settlement);
    }
    const isLocked = Boolean(ctx.is_locked);
    if (!isLocked) {
      peekMode = false;
      selectedPhaseId = null;
    }
    if (document.body.dataset.page === "home") {
      document.body.classList.toggle("is-phase-offseason", isLocked);
      document.body.classList.toggle("is-phase-peek", isLocked && peekMode);
      const settlementView = $("#phase-settlement-view");
      const frozenBanner = $("#phase-frozen-banner");
      if (settlementView) settlementView.hidden = !(isLocked && !peekMode);
      if (frozenBanner) frozenBanner.hidden = !(isLocked && peekMode);
      const bannerText = $("#phase-frozen-banner-text");
      if (bannerText && ctx.ended_phase) {
        bannerText.textContent = `主线「${ctx.ended_phase.name}」已于 ${ctx.ended_phase.frozen_end_date || ctx.ended_phase.target_date} 收官 · 专注指数与热度图已锁定，每日任务与打卡已归档。`;
      }
      if (isLocked) renderPageSettlement();
    }
    refreshSettingsPhase(ctx);
  }

  function refreshSettingsPhase(ctx) {
    if (ctx) latestPhaseCtx = ctx;
    const badge = $("#settings-phase-badge");
    const actions = $("#settings-phase-actions");
    const nameInput = document.querySelector('#settings-form [name="phase_name"]');
    const dateInput = document.querySelector('#settings-form [name="exam_date"]');
    if (!badge || !actions || !latestPhaseCtx) return;

    const active = latestPhaseCtx.active_phase;
    const ended = latestPhaseCtx.ended_phase;
    const endedCount = (latestPhaseCtx.phases || []).filter((p) => p.status === "ended").length;

    if (active) {
      badge.textContent = "进行中";
      badge.className = "phase-lock-pill is-active";
      if (nameInput) { nameInput.disabled = false; nameInput.value = active.name; }
      if (dateInput) { dateInput.disabled = false; dateInput.value = active.target_date; }
    } else if (ended) {
      badge.textContent = "休赛期 · 已冻结";
      badge.className = "phase-lock-pill";
      if (nameInput) { nameInput.disabled = true; nameInput.value = ended.name; }
      if (dateInput) { dateInput.disabled = true; dateInput.value = ended.target_date; }
    }

    const buttons = [];
    if (active) {
      buttons.push('<button type="button" class="ui-button ui-button--secondary ui-button--sm" data-phase-end-current>提前收官当前主线</button>');
    } else {
      buttons.push('<button type="button" class="ui-button ui-button--primary ui-button--sm" data-phase-open-register>开启下一主线阶段</button>');
    }
    if (endedCount > 0) {
      buttons.push(`<button type="button" class="ui-button ui-button--quiet ui-button--sm" data-phase-open-history>历史主线结算 (${endedCount})</button>`);
    }
    actions.innerHTML = buttons.join("");
  }

  function tomorrowIso() {
    const d = new Date();
    d.setDate(d.getDate() + 1);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function updateDatePreview() {
    const dateInput = $("#phase-register-date");
    const preview = $("#phase-register-days");
    if (!dateInput || !preview) return;
    if (!dateInput.value) {
      preview.textContent = "请选择未来日期";
      return;
    }
    const target = Date.parse(`${dateInput.value}T00:00:00`);
    const now = new Date();
    const todayStart = Date.parse(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}T00:00:00`);
    const diff = Math.round((target - todayStart) / 86400000);
    preview.textContent = diff > 0 ? `距目标共 ${diff} 天` : "目标日期需晚于今天";
  }

  async function openRegister() {
    const dialog = $("#phase-register-modal");
    if (!dialog) return;
    if (!latestPhaseCtx) {
      try { latestPhaseCtx = await api("/api/main-phases"); } catch (_) {}
    }
    const nameInput = $("#phase-register-name");
    const dateInput = $("#phase-register-date");
    const errorEl = $("#phase-register-error");
    const reuseBox = $("#phase-reuse-checkins");
    const reuseList = $("#phase-reuse-checkin-list");
    if (errorEl) { errorEl.hidden = true; errorEl.textContent = ""; }
    if (nameInput) nameInput.value = "";
    if (dateInput) {
      const minDate = tomorrowIso();
      dateInput.min = minDate;
      const defaultTarget = new Date();
      defaultTarget.setDate(defaultTarget.getDate() + 60);
      dateInput.value = `${defaultTarget.getFullYear()}-${String(defaultTarget.getMonth() + 1).padStart(2, "0")}-${String(defaultTarget.getDate()).padStart(2, "0")}`;
    }
    updateDatePreview();

    const reusable = latestPhaseCtx?.reusable_checkins || [];
    if (reuseBox && reuseList) {
      reuseBox.hidden = reusable.length === 0;
      reuseList.innerHTML = reusable.map((rule) => {
        const meta = [
          rule.time_start && rule.time_end ? `${rule.time_start}-${rule.time_end}` : "",
          rule.nfc_enabled ? `NFC (${rule.nfc_tag_count}卡)` : rule.has_location ? (rule.place_label || "地理围栏") : "",
        ].filter(Boolean).join(" · ");
        return `<label class="phase-reuse-item"><input type="checkbox" name="restore_checkin_ids" value="${rule.id}" checked><span>${esc(rule.name)}</span>${meta ? `<small>${esc(meta)}</small>` : ""}</label>`;
      }).join("");
    }
    if (!dialog.open) dialog.showModal();
    nameInput?.focus();
  }

  async function openEndConfirm() {
    const active = latestPhaseCtx?.active_phase;
    if (!active) return;
    const confirmed = window.DashboardController?.confirm
      ? await window.DashboardController.confirm({
          title: `提前收官「${active.name}」？`,
          message: "收官后将立即生成本阶段结算展示页，锁定专注指数与热度图，并自动归档当前未完成每日任务与打卡规则，直到你注册下一个主线阶段。",
          label: "确认收官",
          tone: "danger",
        })
      : window.confirm(`确认提前收官「${active.name}」？收官后将锁定指数与热度图并归档任务与打卡。`);
    if (!confirmed) return;
    try {
      const result = await api("/api/main-phases/current/end", { method: "POST", body: "{}" });
      if (result.main_phase) applyPhaseState(result.main_phase);
      window.DashboardController?.showToast?.(`主线「${active.name}」已收官`);
      if (document.body.dataset.page === "settings") {
        window.location.href = "/";
      } else {
        peekMode = false;
        window.MutsumiWeb?.refresh?.();
      }
    } catch (error) {
      window.DashboardController?.showToast?.(error.message) || window.alert(error.message);
    }
  }

  async function openHistoryModal(phaseId = null) {
    const dialog = $("#phase-history-modal");
    const body = $("#phase-history-body");
    if (!dialog || !body) return;
    if (!latestPhaseCtx) {
      try { latestPhaseCtx = await api("/api/main-phases"); } catch (_) {}
    }
    const endedPhases = (latestPhaseCtx?.phases || []).filter((p) => p.status === "ended");
    if (!endedPhases.length) return;
    const targetId = phaseId || endedPhases[0].id;
    body.innerHTML = '<p class="phase-note">正在读取历史主线结算…</p>';
    if (!dialog.open) dialog.showModal();
    try {
      let settlement = settlementCache.get(targetId);
      if (!settlement) {
        const res = await api(`/api/main-phases/${targetId}/settlement`);
        settlement = res.phase?.settlement;
        if (settlement) settlementCache.set(targetId, settlement);
      }
      body.innerHTML = renderSettlementHtml(settlement, latestPhaseCtx, { inModal: true });
    } catch (error) {
      body.innerHTML = `<p class="phase-note">${esc(error.message)}</p>`;
    }
  }

  function showSettlement() {
    peekMode = false;
    applyPhaseState(latestPhaseCtx);
  }

  function peekConsole() {
    peekMode = true;
    applyPhaseState(latestPhaseCtx);
    window.dispatchEvent(new Event("resize"));
  }

  // Event wiring
  document.addEventListener("dashboard:updated", (event) => {
    if (event.detail?.main_phase) {
      applyPhaseState(event.detail.main_phase);
    }
  });

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;

    if (target.closest("[data-phase-open-register]")) {
      openRegister();
      return;
    }
    if (target.closest("[data-phase-peek-console]")) {
      peekConsole();
      return;
    }
    if (target.closest("[data-phase-show-settlement]")) {
      showSettlement();
      return;
    }
    if (target.closest("[data-phase-end-current]")) {
      openEndConfirm();
      return;
    }
    if (target.closest("[data-phase-open-history]")) {
      openHistoryModal();
      return;
    }
    const presetBtn = target.closest("[data-phase-preset]");
    if (presetBtn) {
      const input = $("#phase-register-name");
      if (input) { input.value = presetBtn.dataset.phasePreset || ""; input.focus(); }
      return;
    }
    const switchBtn = target.closest("[data-phase-select-id]");
    if (switchBtn) {
      const id = Number(switchBtn.dataset.phaseSelectId);
      if (switchBtn.dataset.phaseTarget === "modal") {
        openHistoryModal(id);
      } else {
        selectedPhaseId = id;
        renderPageSettlement();
      }
      return;
    }
    if (target.closest("#exam-countdown-btn")) {
      if (latestPhaseCtx?.is_locked) {
        if (document.body.dataset.page === "home") {
          peekMode ? showSettlement() : peekConsole();
        } else {
          window.location.href = "/";
        }
      } else if (isOwner()) {
        if (document.body.dataset.page === "settings") {
          document.querySelector('#settings-form [name="phase_name"]')?.focus();
        } else {
          window.location.href = "/settings";
        }
      }
      return;
    }
    if (target.closest("#phase-register-cancel")) {
      $("#phase-register-modal")?.close();
      return;
    }
    if (target.closest("#phase-history-close")) {
      $("#phase-history-modal")?.close();
    }
  });

  document.addEventListener("input", (event) => {
    if (event.target?.id === "phase-register-date") updateDatePreview();
  });

  document.addEventListener("submit", async (event) => {
    if (event.target?.id !== "phase-register-form") return;
    event.preventDefault();
    const form = event.target;
    const submitBtn = $("#phase-register-submit");
    const errorEl = $("#phase-register-error");
    if (errorEl) { errorEl.hidden = true; errorEl.textContent = ""; }
    const name = String($("#phase-register-name")?.value || "").trim();
    const targetDate = String($("#phase-register-date")?.value || "").trim();
    const restoreIds = [...form.querySelectorAll('input[name="restore_checkin_ids"]:checked')]
      .map((el) => Number(el.value))
      .filter((n) => Number.isInteger(n) && n > 0);
    if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "开启中…"; }
    try {
      const result = await api("/api/main-phases", {
        method: "POST",
        body: JSON.stringify({ name, target_date: targetDate, restore_checkin_ids: restoreIds }),
      });
      $("#phase-register-modal")?.close();
      peekMode = false;
      selectedPhaseId = null;
      if (result.main_phase) applyPhaseState(result.main_phase);
      const reusedNote = result.restored_checkins ? `，已复用 ${result.restored_checkins} 条打卡规则` : "";
      window.DashboardController?.showToast?.(`新主线「${name}」已开启${reusedNote}`);
      if (document.body.dataset.page === "settings") {
        window.location.href = "/";
      } else {
        window.MutsumiWeb?.refresh?.();
      }
    } catch (error) {
      if (errorEl) { errorEl.textContent = error.message; errorEl.hidden = false; }
    } finally {
      if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "开启新主线"; }
    }
  });

  window.MainPhaseController = {
    openRegister,
    openEndConfirm,
    openHistoryModal,
    showSettlement,
    peekConsole,
    refreshSettingsPhase,
    getState: () => latestPhaseCtx,
  };
})();
