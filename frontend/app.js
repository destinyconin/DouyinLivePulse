/* ==========================================================================
   Douyin Live Pulse v2.0 — Multi-Room Controller, FFmpeg UI, Schedule Manager,
   Custom Neumorphic Right-Click Clipboard Menu & Mega-Room 60FPS Renderer
   ========================================================================== */

(() => {
  "use strict";

  const TYPE_LABELS = {
    chat: "弹幕",
    gift: "礼物",
    like: "点赞",
    member: "进场",
    fansclub: "粉丝团",
    stats: "人数",
    social: "社交",
    system: "系统",
  };

  const MAX_BUFFER_EVENTS = 600;
  const MAX_DOM_ROWS = 260;
  const MAX_HIGHLIGHT_ROWS = 120;

  const state = {
    rooms: [],
    activeRoomId: "",
    active: null,
    overviewMode: false,
    config: {
      theme: "light",
      cookie: "",
      has_cookie: false,
      last_room: "",
      recent_rooms: [],
      switches: {
        chat: true,
        gift: true,
        like: true,
        member: true,
        fansclub: true,
        stats: true,
        social: true,
      },
      options: {
        deep_mute: false,
        auto_reconnect: true,
        split_panel: true,
        compact_rows: false,
        use_system_proxy: false,
      },
      recorder: {
        ffmpeg_path: "",
        save_dir: "",
        quality: "FULL_HD1",
        format: "mp4",
        ffmpeg_available: false,
        resolved_ffmpeg: "",
      },
    },
    ranklistData: {
      items: [],
      count: 0,
      ranklist_soundwave_sum: 0,
      inferred_total_soundwave: 0,
      inferred_rmb_str: "¥0.0",
      score_hidden: false,
      source_label: "",
      updated_at: "",
    },
    rankSearch: "",
    events: [],
    activeTab: "all",
    searchKeyword: "",
    paused: false,
    unreadWhilePaused: 0,
    pinned: false,
    ws: null,
    wsRetryTimer: null,
    chartHoverIdx: -1,
    editingRoomId: "",
    // rAF coalesced render queue (prevents WebView2 UI stall in 2M+ mega-rooms)
    pendingRenderEvents: [],
    rafScheduled: false,
    // Context menu target tracking
    ctxTarget: null,
    ctxSelectionText: "",
  };

  const $ = (id) => document.getElementById(id);

  // ---------- Utility Helpers ----------

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const hh = String(Math.floor(s / 3600)).padStart(2, "0");
    const mm = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
    const ss = String(s % 60).padStart(2, "0");
    return `${hh}:${mm}:${ss}`;
  }

  function formatMMSS(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const mm = String(Math.floor(s / 60)).padStart(2, "0");
    const ss = String(s % 60).padStart(2, "0");
    return `${mm}:${ss}`;
  }

  function formatCompact(n) {
    const num = Number(n) || 0;
    if (num >= 100000000) return (num / 100000000).toFixed(2) + "亿";
    if (num >= 10000) return (num / 10000).toFixed(1) + "w";
    if (num >= 1000) return num.toLocaleString("zh-CN");
    return String(num);
  }

  function showToast(msg, variant = "info") {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = `toast-item ${variant}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateY(8px)";
      el.style.transition = "all 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, 2800);
  }

  async function apiPost(url, payload = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  // ---------- Native Win32 + Browser Clipboard Helpers ----------

  async function readClipboardText() {
    try {
      const res = await fetch("/api/clipboard");
      const d = await res.json();
      if (d.ok && typeof d.text === "string") return d.text;
    } catch (_) {}
    try {
      return await navigator.clipboard.readText();
    } catch (_) {
      return "";
    }
  }

  async function writeClipboardText(text) {
    try {
      await apiPost("/api/clipboard", { text: String(text ?? "") });
      return true;
    } catch (_) {}
    try {
      await navigator.clipboard.writeText(String(text ?? ""));
      return true;
    } catch (_) {
      return false;
    }
  }

  function setupRightClickMenu() {
    const menu = $("ctxMenu");

    const hideMenu = () => {
      menu.classList.add("hidden");
      state.ctxTarget = null;
      state.ctxSelectionText = "";
    };

    document.addEventListener("contextmenu", (e) => {
      const target = e.target;
      const isEditable =
        target instanceof HTMLInputElement &&
        !["checkbox", "radio", "button", "submit", "time", "number"].includes(target.type)
          ? true
          : target instanceof HTMLTextAreaElement;

      const selText = window.getSelection ? String(window.getSelection().toString() || "") : "";
      const rowEl = target.closest ? target.closest(".ev-row") : null;

      if (!isEditable && !selText && !rowEl) {
        hideMenu();
        return;
      }

      e.preventDefault();
      state.ctxTarget = isEditable ? target : null;
      state.ctxSelectionText = selText || (rowEl ? rowEl.innerText.trim() : "");

      const btnPaste = menu.querySelector('[data-act="paste"]');
      const btnCopy = menu.querySelector('[data-act="copy"]');
      const btnCut = menu.querySelector('[data-act="cut"]');
      const btnSelectAll = menu.querySelector('[data-act="selectAll"]');
      const btnClear = menu.querySelector('[data-act="clear"]');

      btnPaste.disabled = !isEditable;
      btnCut.disabled = !isEditable;
      btnSelectAll.disabled = !isEditable;
      btnClear.disabled = !isEditable;
      btnCopy.disabled = isEditable ? target.selectionStart === target.selectionEnd && !target.value : !state.ctxSelectionText;

      menu.classList.remove("hidden");
      const mw = menu.offsetWidth || 168;
      const mh = menu.offsetHeight || 180;
      const left = Math.min(window.innerWidth - mw - 8, Math.max(8, e.clientX));
      const top = Math.min(window.innerHeight - mh - 8, Math.max(8, e.clientY));
      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
    });

    menu.addEventListener("click", async (e) => {
      const btn = e.target.closest(".ctx-item");
      if (!btn || btn.disabled) return;
      const act = btn.dataset.act;
      const el = state.ctxTarget;

      if (act === "paste" && el) {
        const clip = await readClipboardText();
        if (clip) {
          el.focus();
          const start = el.selectionStart ?? el.value.length;
          const end = el.selectionEnd ?? el.value.length;
          el.value = el.value.slice(0, start) + clip + el.value.slice(end);
          const nextPos = start + clip.length;
          el.setSelectionRange(nextPos, nextPos);
          el.dispatchEvent(new Event("input", { bubbles: true }));
        }
      } else if (act === "copy") {
        let txt = "";
        if (el) {
          const s = el.selectionStart ?? 0;
          const en = el.selectionEnd ?? 0;
          txt = s !== en ? el.value.slice(s, en) : el.value;
        } else {
          txt = state.ctxSelectionText;
        }
        if (txt) {
          await writeClipboardText(txt);
          showToast("已复制到剪贴板");
        }
      } else if (act === "cut" && el) {
        const s = el.selectionStart ?? 0;
        const en = el.selectionEnd ?? 0;
        const txt = s !== en ? el.value.slice(s, en) : el.value;
        if (txt) {
          await writeClipboardText(txt);
          if (s !== en) {
            el.value = el.value.slice(0, s) + el.value.slice(en);
            el.setSelectionRange(s, s);
          } else {
            el.value = "";
          }
          el.dispatchEvent(new Event("input", { bubbles: true }));
        }
      } else if (act === "selectAll" && el) {
        el.focus();
        el.select();
      } else if (act === "clear" && el) {
        el.value = "";
        el.focus();
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
      hideMenu();
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest("#ctxMenu")) hideMenu();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") hideMenu();
    });
  }

  // ---------- Theme & Config Sync ----------

  function applyTheme(theme) {
    const t = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
    $("themeIconSun").classList.toggle("hidden", t === "dark");
    $("themeIconMoon").classList.toggle("hidden", t !== "dark");
    drawTrendChart();
  }

  function applyConfigUI() {
    const cfg = state.config;
    applyTheme(cfg.theme);

    document.querySelectorAll("input[data-switch]").forEach((input) => {
      const k = input.dataset.switch;
      const checked = cfg.switches[k] !== false;
      input.checked = checked;
      const row = input.closest(".switch-row");
      if (row) row.classList.toggle("off", !checked);
    });

    document.querySelectorAll("input[data-option]").forEach((input) => {
      const k = input.dataset.option;
      input.checked = Boolean(cfg.options[k]);
    });

    const statsOn = cfg.switches.stats !== false;
    $("dashboardBlock").classList.toggle("hidden", !statsOn);
    $("statsMutedBanner").classList.toggle("hidden", statsOn);
    $("cnt-stats").textContent = statsOn ? "ON" : "OFF";

    $("highlightPane").classList.toggle("hidden", !cfg.options.split_panel);
    $("streamPanes").classList.toggle("compact-rows", Boolean(cfg.options.compact_rows));

    $("cookieLed").classList.toggle("ready", Boolean(cfg.has_cookie));
    $("ffmpegLed").classList.toggle("ready", Boolean(cfg.recorder?.ffmpeg_available));

    renderRecentRooms();
    if (statsOn) requestAnimationFrame(drawTrendChart);
  }

  function renderRecentRooms() {
    const box = $("recentDropdown");
    const list = state.config.recent_rooms || [];
    if (!list.length) {
      box.innerHTML = `<div class="empty-mini">暂无历史直播间记录</div>`;
      return;
    }
    box.innerHTML = list
      .map(
        (r) => `
      <div class="recent-item" data-room="${escapeHtml(r.live_id)}">
        <span class="recent-item-name">${escapeHtml(r.anchor_name || r.live_id)}</span>
        <span class="recent-item-id">${escapeHtml(r.live_id)}</span>
      </div>`
      )
      .join("");
    box.querySelectorAll(".recent-item").forEach((el) => {
      el.addEventListener("click", () => {
        $("roomInput").value = el.dataset.room;
        box.classList.add("hidden");
      });
    });
  }

  // ---------- Multi-Room Tab Bar & Overview Grid ----------

  function selectRoom(liveId) {
    const rid = String(liveId || "").trim();
    state.activeRoomId = rid;
    state.overviewMode = false;
    $("overviewPanel").classList.add("hidden");
    $("detailStage").classList.remove("hidden");
    $("overviewToggleBtn").classList.remove("active");

    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ action: "select_room", room_id: rid }));
    }
    renderRoomTabs();
  }

  function renderRoomTabs() {
    const container = $("roomTabsList");
    const rooms = state.rooms || [];
    const liveCnt = rooms.filter((r) => r.status === "connected").length;
    const recCnt = rooms.filter((r) => r.recording?.recording).length;
    $("roomsSummaryPill").textContent =
      recCnt > 0 ? `${rooms.length} 房 · ${liveCnt} 在线 · ${recCnt} 录制` : `${rooms.length} 房 · ${liveCnt} 在线`;

    if (!rooms.length) {
      container.innerHTML = `<div class="room-tabs-empty">暂未添加直播间，可在上方输入房间号点击「添加监控」或「定时/录制」同时监控多个直播间</div>`;
      return;
    }

    container.innerHTML = rooms
      .map((r) => {
        const active = r.live_id === state.activeRoomId && !state.overviewMode;
        const name = r.room?.anchor_name || r.task?.alias || r.live_id;
        let subChip = "";
        if (r.status === "connected") {
          subChip = formatCompact(r.stats?.current_viewers || 0);
        } else if (r.status === "offline_wait" && r.offline_remaining_sec >= 0) {
          subChip = `⏳${formatMMSS(r.offline_remaining_sec)}`;
        } else if (r.status === "scheduled") {
          subChip = `⏰${r.task?.schedule_start || ""}`;
        } else if (r.status === "auto_stopped") {
          subChip = "已自动停";
        }
        const recHtml = r.recording?.recording ? `<span class="rt-rec">REC</span>` : "";
        return `
        <div class="room-tab ${active ? "active" : ""}" data-rid="${escapeHtml(r.live_id)}" title="${escapeHtml(name)} (${escapeHtml(r.live_id)}) - ${escapeHtml(r.status_message || "")}">
          <span class="rt-dot ${escapeHtml(r.status || "idle")}"></span>
          <span class="rt-name">${escapeHtml(name)}</span>
          ${subChip ? `<span class="rt-stat">${escapeHtml(subChip)}</span>` : ""}
          ${recHtml}
          <button class="rt-close" data-remove="${escapeHtml(r.live_id)}" title="移除该直播间监控">×</button>
        </div>`;
      })
      .join("");

    container.querySelectorAll(".room-tab").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest(".rt-close")) return;
        selectRoom(el.dataset.rid);
      });
    });
    container.querySelectorAll(".rt-close").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const rid = btn.dataset.remove;
        try {
          const res = await apiPost(`/api/rooms/${encodeURIComponent(rid)}/remove`);
          state.rooms = res.rooms || [];
          if (state.activeRoomId === rid) {
            state.activeRoomId = res.next_room_id || "";
            state.active = null;
            state.events = [];
            if (state.activeRoomId) selectRoom(state.activeRoomId);
            else {
              renderActiveRoom();
              rebuildFeeds();
            }
          }
          renderRoomTabs();
          if (state.overviewMode) renderOverviewGrid();
          showToast(`已移除直播间 ${rid}`);
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });

    if (state.overviewMode) renderOverviewGrid();
  }

  function renderOverviewGrid() {
    const grid = $("overviewGrid");
    const rooms = state.rooms || [];
    if (!rooms.length) {
      grid.innerHTML = `<div class="empty-mini">暂无已添加的直播间</div>`;
      return;
    }
    grid.innerHTML = rooms
      .map((r) => {
        const st = r.stats || {};
        const rec = r.recording || {};
        const name = r.room?.anchor_name || r.task?.alias || r.live_id;
        return `
        <div class="neu-card ov-card" data-rid="${escapeHtml(r.live_id)}">
          <div class="ov-top">
            <div class="ov-anchor">${escapeHtml(name)}</div>
            <span class="room-badge ${r.status === "connected" ? "live" : ""}">${escapeHtml(statusBadgeText(r.status))}</span>
          </div>
          <div class="ov-metrics">
            <div class="ov-m neu-inset"><span>当前在线</span><strong>${formatCompact(st.current_viewers || 0)}</strong></div>
            <div class="ov-m neu-inset"><span>累计观看</span><strong>${escapeHtml(st.total_viewers_str || "0")}</strong></div>
            <div class="ov-m neu-inset"><span>反推音浪</span><strong>${escapeHtml(st.inferred_total_soundwave_str || "0")}</strong></div>
          </div>
          <div class="ov-foot">
            <span>${escapeHtml(r.status_message || "")}</span>
            ${rec.recording ? `<span class="rt-rec">REC ${formatDuration(rec.duration_sec)}</span>` : `<span>${Number(st.danmu_per_min || 0).toFixed(0)} 弹幕/分</span>`}
          </div>
        </div>`;
      })
      .join("");

    grid.querySelectorAll(".ov-card").forEach((card) => {
      card.addEventListener("click", () => selectRoom(card.dataset.rid));
    });
  }

  function statusBadgeText(status) {
    const map = {
      connected: "LIVE 监听中",
      connecting: "连接中",
      waiting: "等待开播",
      scheduled: "定时待命",
      offline_wait: "下播倒计时",
      auto_stopped: "已自动停止",
      error: "连接异常",
      idle: "待启动",
    };
    return map[status] || "待启动";
  }

  // ---------- Active Room Card, KPIs & Fansclub Breakdown ----------

  function renderActiveRoom() {
    const a = state.active;
    if (!a) {
      $("statusDot").className = "status-dot";
      $("statusText").textContent = state.rooms.length ? `已管理 ${state.rooms.length} 个直播间` : "等待添加直播间";
      $("statusText").title = $("statusText").textContent;
      $("roomBadge").textContent = "未选择";
      $("roomBadge").className = "room-badge";
      $("roomUptime").textContent = "00:00:00";
      $("roomAnchor").textContent = "请先添加直播间";
      $("roomTitle").textContent = "支持多直播间并发监控、定时时段、下播30分钟自动停止与 FFmpeg 录制";
      $("roomRuleLine").classList.add("hidden");
      $("roomStartStopBtn").disabled = true;
      $("roomRecordBtn").disabled = true;
      $("roomEditTaskBtn").disabled = true;
      $("recStatusPill").classList.add("hidden");
      return;
    }

    const dot = $("statusDot");
    dot.className = `status-dot ${a.status || "idle"}`;
    const msg = a.status_message || "待启动监控";
    $("statusText").textContent = msg;
    $("statusText").title = msg;

    const badge = $("roomBadge");
    badge.textContent = statusBadgeText(a.status);
    badge.className = `room-badge ${a.status === "connected" ? "live" : ""}`;

    const room = a.room || {};
    const anchorText = room.anchor_name || a.task?.alias || a.live_id;
    const titleText = room.room_title || `房间号 ${a.live_id}`;
    $("roomAnchor").textContent = anchorText;
    $("roomAnchor").title = anchorText;
    $("roomTitle").textContent = titleText;
    $("roomTitle").title = titleText;

    // Schedule / Offline countdown / Auto-record summary line
    const task = a.task || {};
    const rules = [];
    if (task.schedule_enabled) {
      rules.push(`⏰${task.schedule_start}~${task.schedule_end || "下播止"}${task.schedule_daily ? "(每日)" : ""}`);
    }
    if (task.offline_stop_minutes > 0) {
      if (a.status === "offline_wait" && a.offline_remaining_sec >= 0) {
        rules.push(`⏳复播剩余 ${formatMMSS(a.offline_remaining_sec)}`);
      } else {
        rules.push(`下播${task.offline_stop_minutes}m停`);
      }
    }
    if (task.auto_record) rules.push("自动录");
    const ruleLine = $("roomRuleLine");
    if (rules.length) {
      ruleLine.textContent = rules.join(" · ");
      ruleLine.title = ruleLine.textContent;
      ruleLine.classList.remove("hidden");
    } else {
      ruleLine.classList.add("hidden");
    }

    // Room buttons
    const startStopBtn = $("roomStartStopBtn");
    startStopBtn.disabled = false;
    const isRunning = Boolean(a.running);
    startStopBtn.textContent = isRunning ? "停止监控" : "立即启动";
    startStopBtn.className = `micro-pill ${isRunning ? "danger-pill" : "primary-pill"}`;

    const rec = a.recording || {};
    const recBtn = $("roomRecordBtn");
    recBtn.disabled = !rec.recording && !a.has_stream;
    recBtn.textContent = rec.recording ? `停录 ${rec.size_str.replace(" ", "")}` : "开始录制";
    recBtn.className = `micro-pill rec-pill ${rec.recording ? "recording" : ""}`;
    recBtn.title = rec.recording
      ? `正在录制：${rec.file_name} (${formatDuration(rec.duration_sec)})`
      : a.has_stream
        ? "使用 FFmpeg 无损录制当前直播流"
        : "等待直播开播获取拉流地址后可录制";

    $("roomEditTaskBtn").disabled = false;

    const recPill = $("recStatusPill");
    if (rec.recording) {
      recPill.textContent = `● REC ${formatDuration(rec.duration_sec)} · ${rec.size_str}`;
      recPill.classList.remove("hidden");
    } else {
      recPill.classList.add("hidden");
    }

    renderStats(a.stats || {});
  }

  function renderStats(st) {
    const curExact = Number(st.current_viewers || 0);
    const totExact = Number(st.total_viewers || 0);
    const likesExact = Number(st.total_likes || 0);

    $("kpiCurrentViewers").textContent =
      curExact > 0 ? curExact.toLocaleString("zh-CN") : (st.current_viewers_str || "0");
    $("kpiCurrentViewers").title = `当前精确在线：${curExact.toLocaleString("zh-CN")} 人`;
    $("kpiPeakViewers").textContent =
      Number(st.peak_viewers || 0) > 0 ? Number(st.peak_viewers).toLocaleString("zh-CN") : "0";

    $("kpiTotalViewers").textContent =
      st.total_viewers_str || (totExact > 0 ? totExact.toLocaleString("zh-CN") : "0");
    $("kpiTotalViewers").title =
      totExact > 0 ? `累计精确场观：${totExact.toLocaleString("zh-CN")} 人次（大房权威增量校正）` : "";
    const deltaViews = Number(st.session_views_delta || 0);
    $("kpiTotalExactLabel").textContent = totExact > 0 ? "本场新增" : "进场捕获";
    $("kpiMemberCount").textContent = `+${formatCompact(deltaViews)}`;

    const inferredWave = Number(st.inferred_total_soundwave ?? st.total_diamonds ?? 0);
    const waveStr = st.inferred_total_soundwave_str || formatCompact(inferredWave);
    const rmbStr = st.inferred_rmb_str || `¥${(inferredWave / 10).toFixed(1)}`;
    $("kpiDiamonds").textContent = waveStr;
    $("kpiDiamonds").title =
      `推算总音浪：${inferredWave.toLocaleString("zh-CN")} 音浪（${st.ranklist_source_label || "实时统计"}）\n` +
      `贡献榜累加：${Number(st.ranklist_soundwave_sum || 0).toLocaleString("zh-CN")} 音浪 | 本场实时礼物：${Number(st.total_diamonds || 0).toLocaleString("zh-CN")} 钻`;
    $("kpiSoundwaveSubLabel").textContent = st.ranklist_score_hidden && inferredWave === 0 ? "贡献分隐藏" : "估算流水";
    $("kpiGiftUnits").textContent =
      st.ranklist_score_hidden && inferredWave === 0 ? `${formatCompact(st.gift_units)} 件礼物` : rmbStr;

    // Comprehensive Fansclub KPI (总成员 / 新入团 / 升级 / 点亮 / 活跃团员)
    const fcTotal = Number(st.fansclub_total_members || 0);
    const fcJoin = Number(st.fansclub_join_count || 0);
    const fcUpg = Number(st.fansclub_upgrade_count || 0);
    const fcLight = Number(st.fansclub_light_count || 0);
    const fcEvents = Number(st.fansclub_count || 0);
    const fcActive = Number(st.fansclub_active_seen || 0);

    $("kpiFansLabel").textContent = st.fansclub_name ? `粉丝团·${st.fansclub_name}` : "粉丝团全景";
    $("kpiFansMain").textContent =
      fcTotal > 0 ? (st.fansclub_total_members_str || formatCompact(fcTotal)) : formatCompact(fcEvents);
    $("kpiFansMain").title =
      `官方粉丝团总人数：${fcTotal > 0 ? fcTotal.toLocaleString("zh-CN") : "待推送"}\n` +
      `本场新入团：${fcJoin} | 升级：${fcUpg} | 点亮：${fcLight} | 活跃团员去重：${fcActive}`;
    $("kpiFansBreakdown").textContent = `入${fcJoin}·升${fcUpg}·亮${fcLight}`;
    $("kpiFansActive").textContent = `活${formatCompact(fcActive)}`;
    $("fansSubLine").textContent = `入团 ${fcJoin} · 升级 ${fcUpg} · 点亮 ${fcLight}`;

    $("kpiDanmuRate").textContent = Number(st.danmu_per_min || 0).toFixed(1);
    $("kpiChatCount").textContent = `${formatCompact(st.chat_count)} 条`;
    $("kpiTotalLikes").textContent = st.total_likes_str || formatCompact(likesExact);
    $("kpiTotalLikes").title = `本场权威总赞：${likesExact.toLocaleString("zh-CN")}`;
    $("kpiSessionLikes").textContent = `+${formatCompact(st.session_likes || 0)}`;

    $("roomUptime").textContent = formatDuration(st.uptime_sec || 0);
    $("throughputPill").textContent = `${Number(st.events_per_sec || 0).toFixed(1)} msg/s`;

    // Sidebar counters
    $("cnt-chat").textContent = formatCompact(st.chat_count || 0);
    $("cnt-gift").textContent = formatCompact(st.gift_count || 0);
    $("cnt-like").textContent = formatCompact(st.session_likes || 0);
    $("cnt-member").textContent = formatCompact(st.member_count || 0);
    $("cnt-fansclub").textContent = formatCompact(fcEvents);
    $("cnt-social").textContent = formatCompact(st.social_count || 0);

    // Real Douyin Contributor Ranklist (Sidebar Preview)
    const gifters = st.top_gifters || [];
    const rkCount = Number(st.ranklist_count || gifters.length || 0);
    $("rankCountBadge").textContent = `${rkCount}人`;
    $("rankHiddenTip").classList.toggle("hidden", !(st.ranklist_score_hidden && rkCount > 0));

    const gl = $("gifterList");
    if (!gifters.length) {
      gl.innerHTML = `<div class="empty-mini">连接直播间后自动获取真实贡献榜</div>`;
    } else {
      gl.innerHTML = gifters
        .slice(0, 6)
        .map((g, idx) => {
          const rankNo = g.display_rank || g.rank || idx + 1;
          const scoreVal = Number(g.score ?? g.diamonds ?? 0);
          const scoreLabel =
            scoreVal > 0 ? `${formatCompact(scoreVal)} 音浪` : st.ranklist_score_hidden ? "已隐藏" : "0 音浪";
          const lvHtml = g.pay_level > 0 ? `<span class="gifter-lv">Lv.${g.pay_level}</span>` : "";
          return `
        <div class="gifter-item" title="${escapeHtml(g.nickname)}${g.display_id ? " · 抖音号 " + escapeHtml(g.display_id) : ""} · 贡献值 ${scoreVal.toLocaleString("zh-CN")} 音浪">
          <div class="gifter-left">
            <span class="gifter-rank r${rankNo <= 3 ? rankNo : ""}">${rankNo}</span>
            ${lvHtml}
            <span class="gifter-name">${escapeHtml(g.nickname)}</span>
          </div>
          <span class="gifter-val ${scoreVal <= 0 ? "muted" : ""}">${escapeHtml(scoreLabel)}</span>
        </div>`;
        })
        .join("");
    }

    if (state.config.switches.stats !== false && !state.overviewMode) {
      drawTrendChart();
    }
  }

  // ---------- Ranklist Detail Modal ----------

  function renderRankModalTable() {
    const rk = state.ranklistData || {};
    const sumVal = Number(rk.ranklist_soundwave_sum || 0);
    const infVal = Number(rk.inferred_total_soundwave || 0);
    $("rmRankSum").textContent = `${sumVal.toLocaleString("zh-CN")} 音浪`;
    $("rmInferredTotal").textContent = `${infVal.toLocaleString("zh-CN")} (${rk.inferred_rmb_str || "¥0.0"})`;
    $("rmMeta").textContent = `${rk.count || 0} 人 · ${rk.updated_at || "--:--:--"}`;
    $("rankModalSource").textContent =
      `数据来源：${rk.source_label || "直播间在线贡献榜"}（1 贡献值 = 1 音浪，10 音浪 = ¥1 账面流水）`;
    $("rankUnlockCookieBtn").classList.toggle("hidden", !rk.score_hidden);

    const kw = (state.rankSearch || "").trim().toLowerCase();
    const items = (rk.items || []).filter((it) => {
      if (!kw) return true;
      return (
        String(it.nickname || "").toLowerCase().includes(kw) ||
        String(it.display_id || "").toLowerCase().includes(kw)
      );
    });

    const tbody = $("rankTableBody");
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-mini">暂无匹配的贡献榜用户</td></tr>`;
      return;
    }

    tbody.innerHTML = items
      .map((it) => {
        const sc = Number(it.score || 0);
        const pct = Number(it.share_pct || 0);
        const barW = Math.min(100, Math.max(sc > 0 ? 4 : 0, pct));
        const scoreText = sc > 0 ? sc.toLocaleString("zh-CN") : rk.score_hidden ? "隐藏(需登录)" : "0";
        const rmbText = sc > 0 ? `¥${(sc / 10).toFixed(1)}` : "-";
        return `
        <tr>
          <td><span class="gifter-rank r${it.display_rank <= 3 ? it.display_rank : ""}">${it.display_rank}</span></td>
          <td>
            <div class="rk-user-cell">
              <span class="rk-nick">${escapeHtml(it.nickname)}</span>
              ${it.display_id ? `<span class="rk-did">抖音号: ${escapeHtml(it.display_id)}</span>` : ""}
            </div>
          </td>
          <td>${it.pay_level > 0 ? `<span class="u-badge u-pay">Lv.${it.pay_level}</span>` : "-"}</td>
          <td class="rk-score">${escapeHtml(scoreText)}</td>
          <td>
            <div class="rk-bar-wrap">
              <div class="rk-bar-bg"><div class="rk-bar-fill" style="width:${barW}%"></div></div>
              <span class="rk-pct">${sc > 0 ? pct.toFixed(1) + "%" : "-"}</span>
            </div>
          </td>
          <td class="rk-rmb">${escapeHtml(rmbText)}</td>
        </tr>`;
      })
      .join("");
  }

  async function loadFullRanklist(refresh = false) {
    if (!state.activeRoomId) return;
    try {
      const res = await fetch(
        `/api/rooms/${encodeURIComponent(state.activeRoomId)}/ranklist?refresh=${refresh ? "1" : "0"}`
      );
      const data = await res.json();
      if (data.ok && data.ranklist) {
        state.ranklistData = data.ranklist;
        renderRankModalTable();
      }
    } catch (err) {
      showToast(`获取贡献榜失败: ${err.message}`, "error");
    }
  }

  // ---------- High-FPS Coalesced Live Feed Rendering ----------

  function isEventVisibleInMain(ev) {
    const type = ev.type;
    if (type !== "system" && state.config.switches[type] === false) return false;
    if (state.activeTab !== "all" && type !== state.activeTab) return false;
    const kw = state.searchKeyword.trim().toLowerCase();
    if (kw) {
      const nick = (ev.user?.nickname || "").toLowerCase();
      const text = (ev.content || "").toLowerCase();
      if (!nick.includes(kw) && !text.includes(kw)) return false;
    }
    return true;
  }

  function isEventHighlight(ev) {
    if (ev.type === "gift" && state.config.switches.gift !== false) return true;
    if (ev.type === "fansclub" && state.config.switches.fansclub !== false) return true;
    return false;
  }

  function buildEventRow(ev) {
    const row = document.createElement("div");
    row.className = `ev-row ev-${ev.type}`;

    const u = ev.user || {};
    const badges = [];
    if (ev.type !== "system" && ev.type !== "stats") {
      if (u.pay_level > 0) badges.push(`<span class="u-badge u-pay">Lv.${u.pay_level}</span>`);
      if (u.fans_level > 0) {
        const club = u.fans_club_name ? `${escapeHtml(u.fans_club_name)}·` : "团·";
        badges.push(`<span class="u-badge u-fans">${club}${u.fans_level}</span>`);
      }
    }

    const contentText = String(ev.content || "");
    const alreadyPrefixed =
      ev.type === "fansclub" && u.nickname && contentText.includes(u.nickname);
    const showNick = ev.type !== "system" && ev.type !== "stats" && u.nickname && u.nickname !== "系统" && !alreadyPrefixed;
    const nickHtml = showNick ? `<span class="ev-nick">${escapeHtml(u.nickname)}</span>` : "";

    row.innerHTML = `
      <span class="ev-time">${escapeHtml(ev.time || "")}</span>
      <span class="ev-tag tag-${escapeHtml(ev.type)}">${escapeHtml(TYPE_LABELS[ev.type] || ev.type)}</span>
      <div class="ev-body">${badges.join("")}${nickHtml}<span class="ev-text">${escapeHtml(contentText)}</span></div>
    `;
    return row;
  }

  function rebuildFeeds() {
    const mainFeed = $("mainFeed");
    const hiFeed = $("highlightFeed");
    mainFeed.innerHTML = "";
    hiFeed.innerHTML = "";

    const mainFrag = document.createDocumentFragment();
    const hiFrag = document.createDocumentFragment();
    const visibleMain = [];
    const visibleHi = [];
    for (const ev of state.events) {
      if (isEventVisibleInMain(ev)) visibleMain.push(ev);
      if (isEventHighlight(ev)) visibleHi.push(ev);
    }

    for (const ev of visibleMain.slice(-MAX_DOM_ROWS)) mainFrag.appendChild(buildEventRow(ev));
    for (const ev of visibleHi.slice(-MAX_HIGHLIGHT_ROWS)) hiFrag.appendChild(buildEventRow(ev));

    if (!visibleMain.length) {
      mainFeed.innerHTML = `
        <div class="empty-state">
          <div class="empty-orb neu-card">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
              <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"></path>
              <path d="M19 10v2a7 7 0 0 1-14 0v-2"></path>
              <line x1="12" y1="19" x2="12" y2="22"></line>
            </svg>
          </div>
          <h4>${state.activeRoomId ? "等待直播间实时消息" : "多直播间监控与录制已就绪"}</h4>
          <p>${state.activeRoomId ? "请确认对应功能开关已开启，或等待主播开播接收推送流。" : "在顶部输入直播间号点击「添加监控」立即开始，或点击「定时/录制」配置定时时段与自动录制。"}</p>
        </div>`;
    } else {
      mainFeed.appendChild(mainFrag);
      if (!state.paused) mainFeed.scrollTop = mainFeed.scrollHeight;
    }

    if (!visibleHi.length) {
      hiFeed.innerHTML = `<div class="empty-mini centered">收到礼物或粉丝团动态时将在此独立固定展示</div>`;
    } else {
      hiFeed.appendChild(hiFrag);
      hiFeed.scrollTop = hiFeed.scrollHeight;
    }
  }

  function enqueueEventsForRender(batch) {
    if (!batch || !batch.length) return;
    state.pendingRenderEvents.push(...batch);
    if (state.pendingRenderEvents.length > 150) {
      state.pendingRenderEvents.splice(0, state.pendingRenderEvents.length - 150);
    }
    if (!state.rafScheduled) {
      state.rafScheduled = true;
      requestAnimationFrame(flushRenderQueue);
    }
  }

  function flushRenderQueue() {
    state.rafScheduled = false;
    const batch = state.pendingRenderEvents.splice(0, state.pendingRenderEvents.length);
    if (!batch.length) return;

    const mainFeed = $("mainFeed");
    const hiFeed = $("highlightFeed");
    const mainFrag = document.createDocumentFragment();
    const hiFrag = document.createDocumentFragment();
    let addedMain = 0;
    let addedHi = 0;

    for (const ev of batch) {
      state.events.push(ev);
      if (isEventVisibleInMain(ev)) {
        mainFrag.appendChild(buildEventRow(ev));
        addedMain++;
      }
      if (isEventHighlight(ev)) {
        hiFrag.appendChild(buildEventRow(ev));
        addedHi++;
      }
    }

    if (state.events.length > MAX_BUFFER_EVENTS) {
      state.events.splice(0, state.events.length - MAX_BUFFER_EVENTS);
    }

    if (addedMain > 0) {
      const empty = mainFeed.querySelector(".empty-state");
      if (empty) empty.remove();
      mainFeed.appendChild(mainFrag);
      while (mainFeed.children.length > MAX_DOM_ROWS) {
        mainFeed.removeChild(mainFeed.firstElementChild);
      }
      if (state.paused) {
        state.unreadWhilePaused += addedMain;
        const btn = $("jumpBottomBtn");
        btn.textContent = `有 ${state.unreadWhilePaused} 条新消息 ↓`;
        btn.classList.remove("hidden");
      } else {
        mainFeed.scrollTop = mainFeed.scrollHeight;
      }
    }

    if (addedHi > 0) {
      const emptyMini = hiFeed.querySelector(".empty-mini");
      if (emptyMini) emptyMini.remove();
      hiFeed.appendChild(hiFrag);
      while (hiFeed.children.length > MAX_HIGHLIGHT_ROWS) {
        hiFeed.removeChild(hiFeed.firstElementChild);
      }
      hiFeed.scrollTop = hiFeed.scrollHeight;
    }
  }

  // ---------- Dual-Track Canvas Trend Chart ----------

  function drawTrendChart() {
    const canvas = $("trendCanvas");
    const well = $("chartWell");
    if (!canvas || !well || well.clientWidth < 40 || well.clientHeight < 30) return;

    const dpr = window.devicePixelRatio || 1;
    const w = well.clientWidth - 16;
    const h = well.clientHeight - 12;
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const cs = getComputedStyle(document.documentElement);
    const gridColor = cs.getPropertyValue("--chart-grid").trim() || "rgba(148,163,184,0.2)";
    const textMuted = cs.getPropertyValue("--text-3").trim() || "#8394AC";

    const pts = state.active?.stats?.trend || [];
    const padL = 48;
    const padR = 44;
    const padT = 14;
    const padB = 20;
    const plotW = Math.max(10, w - padL - padR);
    const plotH = Math.max(10, h - padT - padB);

    ctx.strokeStyle = gridColor;
    ctx.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
      const y = padT + (plotH * i) / 3;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
    }

    if (pts.length < 2) {
      ctx.fillStyle = textMuted;
      ctx.font = '12px "Microsoft YaHei UI", sans-serif';
      ctx.textAlign = "center";
      ctx.fillText("连接直播间后每 2 秒自动绘制实时在线人数与弹幕速率趋势曲线", w / 2, h / 2 + 4);
      return;
    }

    const viewersArr = pts.map((p) => Number(p.viewers) || 0);
    const ratesArr = pts.map((p) => Number(p.danmu_rate) || 0);

    const minV = Math.min(...viewersArr);
    const maxV = Math.max(...viewersArr, minV + 10);
    const spanV = Math.max(10, maxV - minV);
    const padMinV = Math.max(0, minV - spanV * 0.15);
    const padMaxV = maxV + spanV * 0.12;
    const maxR = Math.max(10, ...ratesArr) * 1.15;

    const xAt = (i) => padL + (plotW * i) / (pts.length - 1);
    const yV = (v) => padT + plotH * (1 - (v - padMinV) / Math.max(1, padMaxV - padMinV));
    const yR = (r) => padT + plotH * (1 - r / Math.max(1, maxR));

    ctx.fillStyle = textMuted;
    ctx.font = "10.5px Consolas, monospace";
    ctx.textAlign = "right";
    ctx.fillText(formatCompact(Math.round(padMaxV)), padL - 6, padT + 4);
    ctx.fillText(formatCompact(Math.round((padMaxV + padMinV) / 2)), padL - 6, padT + plotH / 2 + 3);
    ctx.fillText(formatCompact(Math.round(padMinV)), padL - 6, padT + plotH + 3);

    ctx.textAlign = "left";
    ctx.fillStyle = "#06B6D4";
    ctx.fillText(`${Math.round(maxR)}`, w - padR + 5, padT + 4);
    ctx.fillText("0", w - padR + 5, padT + plotH + 3);

    ctx.fillStyle = textMuted;
    ctx.textAlign = "center";
    const step = Math.max(1, Math.floor(pts.length / 5));
    for (let i = 0; i < pts.length; i += step) {
      ctx.fillText(pts[i].label || "", xAt(i), h - 4);
    }

    const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
    grad.addColorStop(0, "rgba(59, 130, 246, 0.28)");
    grad.addColorStop(1, "rgba(59, 130, 246, 0.01)");
    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xAt(i);
      const y = yV(p.viewers);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.lineTo(xAt(pts.length - 1), padT + plotH);
    ctx.lineTo(xAt(0), padT + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xAt(i);
      const y = yV(p.viewers);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#3B82F6";
    ctx.lineWidth = 2.2;
    ctx.lineJoin = "round";
    ctx.stroke();

    ctx.save();
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xAt(i);
      const y = yR(p.danmu_rate);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#06B6D4";
    ctx.lineWidth = 1.6;
    ctx.stroke();
    ctx.restore();

    const lastIdx = pts.length - 1;
    const lx = xAt(lastIdx);
    const ly = yV(pts[lastIdx].viewers);
    ctx.beginPath();
    ctx.arc(lx, ly, 4, 0, Math.PI * 2);
    ctx.fillStyle = "#3B82F6";
    ctx.fill();
    ctx.beginPath();
    ctx.arc(lx, ly, 7, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(59, 130, 246, 0.25)";
    ctx.fill();

    if (state.chartHoverIdx >= 0 && state.chartHoverIdx < pts.length) {
      const hx = xAt(state.chartHoverIdx);
      ctx.save();
      ctx.strokeStyle = "rgba(59, 130, 246, 0.45)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, padT + plotH);
      ctx.stroke();
      ctx.restore();
    }
  }

  // ---------- WebSocket Connection ----------

  function connectWebSocket() {
    if (state.wsRetryTimer) {
      clearTimeout(state.wsRetryTimer);
      state.wsRetryTimer = null;
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    state.ws = ws;

    ws.onmessage = (e) => {
      if (e.data === "pong") return;
      try {
        const msg = JSON.parse(e.data);
        if (msg.kind === "init") {
          const d = msg.data;
          if (d.app?.version) $("appVersion").textContent = `v${d.app.version}`;
          if (d.config) state.config = d.config;
          state.rooms = d.rooms || [];
          state.activeRoomId = d.active_room_id || "";
          state.active = d.active || null;
          state.events = Array.isArray(d.history) ? d.history : [];
          applyConfigUI();
          renderRoomTabs();
          renderActiveRoom();
          rebuildFeeds();
        } else if (msg.kind === "room_selected") {
          const d = msg.data;
          state.activeRoomId = d.active_room_id || "";
          state.active = d.active || null;
          state.events = Array.isArray(d.history) ? d.history : [];
          state.paused = false;
          state.unreadWhilePaused = 0;
          $("jumpBottomBtn").classList.add("hidden");
          $("pauseBtn").classList.remove("active");
          $("pauseBtn").textContent = "暂停滚动";
          renderRoomTabs();
          renderActiveRoom();
          rebuildFeeds();
        } else if (msg.kind === "tick") {
          const d = msg.data;
          state.rooms = d.rooms || [];
          if (d.active_room_id === state.activeRoomId) {
            state.active = d.active || null;
          }
          renderRoomTabs();
          renderActiveRoom();
        } else if (msg.kind === "events") {
          if (msg.room_id === state.activeRoomId) {
            enqueueEventsForRender(msg.data);
          }
        } else if (msg.kind === "config") {
          state.config = msg.data;
          applyConfigUI();
        } else if (msg.kind === "cookie_auto") {
          handleAutoCookieEvent(msg.data || {});
        }
      } catch (err) {
        console.error("WS message parse error:", err);
      }
    };

    ws.onclose = () => {
      state.wsRetryTimer = setTimeout(connectWebSocket, 1500);
    };
  }

  // ---------- Modals & Auto-Cookie ----------

  function handleAutoCookieEvent(d) {
    const statusBox = $("autoCookieStatus");
    const capBtn = $("captureNowCookieBtn");
    if (d.status === "waiting") {
      statusBox.textContent = "已打开抖音内置登录窗口，请扫码或短信登录，登录成功后将自动抓取并关闭窗口...";
      statusBox.classList.remove("hidden");
      capBtn.classList.remove("hidden");
    } else if (d.status === "captured") {
      if (d.config) {
        state.config = d.config;
        applyConfigUI();
      }
      if (d.cookie) $("cookieTextarea").value = d.cookie;
      capBtn.classList.add("hidden");
      statusBox.textContent = `已自动获取${d.is_logged_in ? "登录态" : "游客态"} Cookie（共 ${d.token_count || 0} 个字段）并保存生效！`;
      statusBox.classList.remove("hidden");
      showToast(`自动获取${d.is_logged_in ? "登录" : ""} Cookie 成功，已自动刷新所有房间贡献榜！`, "success");
      if (!$("rankModal").classList.contains("hidden")) {
        setTimeout(() => loadFullRanklist(true), 1200);
      }
    } else if (d.status === "closed") {
      capBtn.classList.add("hidden");
      statusBox.textContent = "内置登录窗口已关闭（如未完成登录，可重新点击「一键内置登录自动获取」）。";
      statusBox.classList.remove("hidden");
    }
  }

  function openCookieModal() {
    $("cookieTextarea").value = state.config.cookie || "";
    $("cookieDiag").classList.add("hidden");
    $("cookieModal").classList.remove("hidden");
  }

  function openRoomTaskModal(editRoom = null) {
    if (editRoom) {
      state.editingRoomId = editRoom.live_id;
      $("roomTaskModalTitle").textContent = `编辑监控规则 · ${editRoom.room?.anchor_name || editRoom.live_id}`;
      $("taskRoomInput").value = editRoom.live_id;
      $("taskRoomInput").disabled = true;
      const t = editRoom.task || {};
      $("taskAliasInput").value = t.alias || "";
      $("taskSchedEnabled").checked = Boolean(t.schedule_enabled);
      $("taskSchedStart").value = t.schedule_start || "20:00";
      $("taskSchedEnd").value = t.schedule_end || "";
      $("taskSchedDaily").checked = t.schedule_daily !== false;
      $("taskOfflineMin").value = String(t.offline_stop_minutes ?? 30);
      $("taskAutoRecord").checked = Boolean(t.auto_record);
      $("taskRecQuality").value = t.record_quality || "FULL_HD1";
      $("taskRecFormat").value = t.record_format || "mp4";
    } else {
      state.editingRoomId = "";
      $("roomTaskModalTitle").textContent = "添加直播间监控任务（定时 / 录制）";
      $("taskRoomInput").value = $("roomInput").value.trim();
      $("taskRoomInput").disabled = false;
      $("taskAliasInput").value = "";
      $("taskSchedEnabled").checked = false;
      $("taskSchedStart").value = "20:00";
      $("taskSchedEnd").value = "";
      $("taskSchedDaily").checked = true;
      $("taskOfflineMin").value = "30";
      $("taskAutoRecord").checked = false;
      $("taskRecQuality").value = state.config.recorder?.quality || "FULL_HD1";
      $("taskRecFormat").value = state.config.recorder?.format || "mp4";
    }
    $("taskSchedFields").style.opacity = $("taskSchedEnabled").checked ? "1" : "0.5";
    $("roomTaskModal").classList.remove("hidden");
  }

  async function openRecorderModal() {
    const rec = state.config.recorder || {};
    $("recFfmpegInput").value = rec.ffmpeg_path || "";
    $("recSaveDirInput").value = rec.save_dir || "";
    $("recDefaultQuality").value = rec.quality || "FULL_HD1";
    $("recDefaultFormat").value = rec.format || "mp4";
    $("recorderModal").classList.remove("hidden");
    await checkFfmpegUI();
  }

  async function checkFfmpegUI() {
    const box = $("ffmpegDiagBox");
    box.className = "cookie-diag";
    box.textContent = "正在检测 FFmpeg 可用性...";
    try {
      const p = encodeURIComponent($("recFfmpegInput").value.trim());
      const res = await fetch(`/api/ffmpeg/check?path=${p}`);
      const d = await res.json();
      const ff = d.ffmpeg || {};
      box.classList.add(ff.available ? "ok" : "warn");
      box.innerHTML = ff.available
        ? `<div><strong>FFmpeg 已就绪：</strong>${escapeHtml(ff.path)}</div><div>${escapeHtml(ff.version || "")}</div>`
        : `<div><strong>未检测到 FFmpeg：</strong>${escapeHtml(ff.error || "请指定 ffmpeg.exe 路径")}</div>`;
      $("ffmpegLed").classList.toggle("ready", Boolean(ff.available));
    } catch (err) {
      box.classList.add("warn");
      box.textContent = `检测异常：${err.message}`;
    }
  }

  // ---------- UI Event Bindings ----------

  function bindUI() {
    // Quick Add Room & Start Immediately
    $("quickAddBtn").addEventListener("click", async () => {
      const room = $("roomInput").value.trim();
      if (!room) {
        showToast("请先输入直播间号或链接（支持右键粘贴）", "error");
        $("roomInput").focus();
        return;
      }
      try {
        $("quickAddBtn").disabled = true;
        const res = await apiPost("/api/rooms/add", {
          room,
          auto_start: true,
          offline_stop_minutes: 30,
        });
        state.rooms = res.rooms || [];
        $("roomInput").value = "";
        selectRoom(res.room.live_id);
        showToast(`已添加并开始监控直播间 ${res.room.live_id}`, "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        $("quickAddBtn").disabled = false;
      }
    });

    $("roomInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") $("quickAddBtn").click();
    });

    $("recentToggleBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      $("recentDropdown").classList.toggle("hidden");
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".room-input-wrap")) $("recentDropdown").classList.add("hidden");
    });

    // Multi-Room Overview Toggle
    $("overviewToggleBtn").addEventListener("click", () => {
      state.overviewMode = !state.overviewMode;
      $("overviewToggleBtn").classList.toggle("active", state.overviewMode);
      $("overviewPanel").classList.toggle("hidden", !state.overviewMode);
      $("detailStage").classList.toggle("hidden", state.overviewMode);
      renderRoomTabs();
      if (state.overviewMode) renderOverviewGrid();
    });
    $("closeOverviewBtn").addEventListener("click", () => {
      state.overviewMode = false;
      $("overviewToggleBtn").classList.remove("active");
      $("overviewPanel").classList.add("hidden");
      $("detailStage").classList.remove("hidden");
      renderRoomTabs();
    });

    // Active Room Actions (Start/Stop, Record/Stop Record, Edit Schedule/Rules)
    $("roomStartStopBtn").addEventListener("click", async () => {
      if (!state.active) return;
      const rid = state.active.live_id;
      try {
        if (state.active.running) {
          const res = await apiPost(`/api/rooms/${encodeURIComponent(rid)}/stop`, { disarm_schedule: false });
          state.active = res.room;
          state.rooms = res.rooms || state.rooms;
          showToast(`已停止监控 ${rid}`);
        } else {
          const res = await apiPost(`/api/rooms/${encodeURIComponent(rid)}/start`);
          state.active = res.room;
          state.rooms = res.rooms || state.rooms;
          showToast(`已启动监控 ${rid}`, "success");
        }
        renderRoomTabs();
        renderActiveRoom();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("roomRecordBtn").addEventListener("click", async () => {
      if (!state.active) return;
      const rid = state.active.live_id;
      const isRec = Boolean(state.active.recording?.recording);
      try {
        if (isRec) {
          await apiPost(`/api/rooms/${encodeURIComponent(rid)}/record/stop`);
          showToast("FFmpeg 录制已停止并保存", "success");
        } else {
          await apiPost(`/api/rooms/${encodeURIComponent(rid)}/record/start`, {});
          showToast("FFmpeg 已开始无损录制当前直播", "success");
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("roomEditTaskBtn").addEventListener("click", () => {
      if (state.active) openRoomTaskModal(state.active);
    });

    // Schedule / Add Room Task Modal
    $("scheduleAddBtn").addEventListener("click", () => openRoomTaskModal(null));
    const closeTaskModal = () => $("roomTaskModal").classList.add("hidden");
    $("closeRoomTaskModalBtn").addEventListener("click", closeTaskModal);
    $("cancelRoomTaskBtn").addEventListener("click", closeTaskModal);
    $("roomTaskModal").addEventListener("click", (e) => {
      if (e.target === $("roomTaskModal")) closeTaskModal();
    });
    $("taskSchedEnabled").addEventListener("change", () => {
      $("taskSchedFields").style.opacity = $("taskSchedEnabled").checked ? "1" : "0.5";
    });
    $("saveRoomTaskBtn").addEventListener("click", async () => {
      const payload = {
        room: $("taskRoomInput").value.trim(),
        alias: $("taskAliasInput").value.trim(),
        schedule_enabled: $("taskSchedEnabled").checked,
        schedule_start: $("taskSchedStart").value || "20:00",
        schedule_end: $("taskSchedEnd").value || "",
        schedule_daily: $("taskSchedDaily").checked,
        offline_stop_minutes: Math.max(0, parseInt($("taskOfflineMin").value || "30", 10) || 0),
        auto_record: $("taskAutoRecord").checked,
        record_quality: $("taskRecQuality").value,
        record_format: $("taskRecFormat").value,
      };
      if (!state.editingRoomId && !payload.room) {
        showToast("请输入直播间号或链接", "error");
        return;
      }
      try {
        if (state.editingRoomId) {
          const res = await apiPost(`/api/rooms/${encodeURIComponent(state.editingRoomId)}/update`, payload);
          state.active = res.room;
          state.rooms = res.rooms || state.rooms;
          renderRoomTabs();
          renderActiveRoom();
          showToast("房间监控与定时规则已更新", "success");
        } else {
          const res = await apiPost("/api/rooms/add", { ...payload, auto_start: !payload.schedule_enabled });
          state.rooms = res.rooms || [];
          $("roomInput").value = "";
          selectRoom(res.room.live_id);
          showToast(
            payload.schedule_enabled
              ? `已添加定时监控任务（${payload.schedule_start} 启动）`
              : `已添加并启动监控 ${res.room.live_id}`,
            "success"
          );
        }
        closeTaskModal();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // FFmpeg Recorder Settings Modal
    $("recorderCfgBtn").addEventListener("click", openRecorderModal);
    const closeRecModal = () => $("recorderModal").classList.add("hidden");
    $("closeRecorderModalBtn").addEventListener("click", closeRecModal);
    $("recorderModal").addEventListener("click", (e) => {
      if (e.target === $("recorderModal")) closeRecModal();
    });
    $("recheckFfmpegBtn").addEventListener("click", checkFfmpegUI);
    $("openRecDirBtn").addEventListener("click", async () => {
      try {
        await apiPost("/api/recorder/open_dir");
      } catch (err) {
        showToast(err.message, "error");
      }
    });
    $("pickFfmpegBtn").addEventListener("click", async () => {
      if (window.pywebview?.api?.pick_ffmpeg_exe) {
        const res = await window.pywebview.api.pick_ffmpeg_exe();
        if (res?.ok) {
          $("recFfmpegInput").value = res.path;
          if (res.config) state.config = res.config;
          await checkFfmpegUI();
        }
      } else {
        showToast("文件选择弹窗仅在桌面端生效，可直接输入路径");
      }
    });
    $("pickRecDirBtn").addEventListener("click", async () => {
      if (window.pywebview?.api?.pick_recordings_folder) {
        const res = await window.pywebview.api.pick_recordings_folder();
        if (res?.ok) {
          $("recSaveDirInput").value = res.path;
          if (res.config) state.config = res.config;
        }
      } else {
        showToast("目录选择弹窗仅在桌面端生效，可直接输入目录路径");
      }
    });
    $("saveRecorderBtn").addEventListener("click", async () => {
      try {
        const res = await apiPost("/api/config", {
          recorder: {
            ffmpeg_path: $("recFfmpegInput").value.trim(),
            save_dir: $("recSaveDirInput").value.trim(),
            quality: $("recDefaultQuality").value,
            format: $("recDefaultFormat").value,
          },
        });
        state.config = res.config;
        applyConfigUI();
        closeRecModal();
        showToast("FFmpeg 录制设置已保存", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Independent Feature Switches
    document.querySelectorAll("input[data-switch]").forEach((input) => {
      input.addEventListener("change", async () => {
        const key = input.dataset.switch;
        const val = input.checked;
        state.config.switches[key] = val;
        applyConfigUI();
        rebuildFeeds();
        try {
          await apiPost("/api/switches", { switches: { [key]: val } });
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });

    $("enableAllBtn").addEventListener("click", async () => {
      const next = { chat: true, gift: true, like: true, member: true, fansclub: true, stats: true, social: true };
      Object.assign(state.config.switches, next);
      applyConfigUI();
      rebuildFeeds();
      await apiPost("/api/switches", { switches: next });
      showToast("已开启全部监听开关", "success");
    });

    $("focusCoreBtn").addEventListener("click", async () => {
      const next = { chat: true, gift: true, like: false, member: false, fansclub: true, stats: true, social: false };
      Object.assign(state.config.switches, next);
      applyConfigUI();
      rebuildFeeds();
      await apiPost("/api/switches", { switches: next });
      showToast("已切换专注模式（弹幕 + 礼物 + 粉丝团 + 人数统计）");
    });

    document.querySelectorAll("input[data-option]").forEach((input) => {
      input.addEventListener("change", async () => {
        const key = input.dataset.option;
        const val = input.checked;
        state.config.options[key] = val;
        applyConfigUI();
        try {
          await apiPost("/api/switches", { options: { [key]: val } });
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });

    // Filter tabs & search
    $("filterTabs").querySelectorAll(".tab-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("filterTabs").querySelectorAll(".tab-pill").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.activeTab = btn.dataset.tab;
        rebuildFeeds();
      });
    });

    $("searchInput").addEventListener("input", (e) => {
      state.searchKeyword = e.target.value;
      rebuildFeeds();
    });

    function setPaused(flag) {
      state.paused = Boolean(flag);
      $("pauseBtn").classList.toggle("active", state.paused);
      $("pauseBtn").textContent = state.paused ? "恢复滚动" : "暂停滚动";
      if (!state.paused) {
        state.unreadWhilePaused = 0;
        $("jumpBottomBtn").classList.add("hidden");
        const feed = $("mainFeed");
        feed.scrollTop = feed.scrollHeight;
      }
    }
    $("pauseBtn").addEventListener("click", () => setPaused(!state.paused));
    $("jumpBottomBtn").addEventListener("click", () => setPaused(false));
    $("mainFeed").addEventListener("scroll", () => {
      const el = $("mainFeed");
      const distBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
      if (distBottom > 48 && !state.paused) setPaused(true);
      else if (distBottom <= 16 && state.paused) setPaused(false);
    });

    $("clearBtn").addEventListener("click", async () => {
      state.events = [];
      state.unreadWhilePaused = 0;
      $("jumpBottomBtn").classList.add("hidden");
      rebuildFeeds();
      if (state.activeRoomId) {
        try {
          await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/clear`);
        } catch (_) {}
      }
      showToast("已清空当前房间信息流");
    });

    $("exportBtn").addEventListener("click", async () => {
      if (!state.activeRoomId) {
        showToast("请先选择一个直播间", "error");
        return;
      }
      if (window.pywebview?.api?.save_csv_dialog) {
        const res = await window.pywebview.api.save_csv_dialog(state.activeRoomId);
        if (res?.ok) showToast(`已导出 ${res.count} 条记录至 ${res.path}`, "success");
        else if (!res?.cancelled) showToast(res?.error || "导出失败", "error");
      } else {
        window.open(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export.csv`, "_blank");
      }
    });

    // Zero-deadlock Win32 Async Window Pin (uses HTTP REST, NEVER blocks WebView2 UI thread!)
    $("pinBtn").addEventListener("click", async () => {
      const next = !state.pinned;
      try {
        const res = await apiPost("/api/window/pin", { enabled: next });
        if (res.ok) {
          state.pinned = next;
          $("pinBtn").classList.toggle("active", state.pinned);
          showToast(state.pinned ? "已开启窗口置顶" : "已取消窗口置顶");
        } else {
          showToast(res.error || "置顶仅在桌面窗口生效");
        }
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Light / Dark Neumorphism Theme Toggle
    $("themeBtn").addEventListener("click", async () => {
      const next = state.config.theme === "dark" ? "light" : "dark";
      state.config.theme = next;
      applyTheme(next);
      try {
        await apiPost("/api/config", { theme: next });
      } catch (_) {}
    });

    // Ranklist Modal
    const openRankModal = async () => {
      if (!state.activeRoomId) {
        showToast("请先添加并选择一个直播间");
        return;
      }
      $("rankModal").classList.remove("hidden");
      await loadFullRanklist(true);
    };
    $("openRankModalBtn").addEventListener("click", openRankModal);
    $("kpiSoundwaveCard").addEventListener("click", openRankModal);
    $("closeRankModalBtn").addEventListener("click", () => $("rankModal").classList.add("hidden"));
    $("rankModal").addEventListener("click", (e) => {
      if (e.target === $("rankModal")) $("rankModal").classList.add("hidden");
    });
    $("refreshRankBtn").addEventListener("click", async () => {
      if (!state.activeRoomId) return;
      await loadFullRanklist(true);
      showToast("已刷新直播间贡献榜", "success");
    });
    $("rankModalRefreshBtn").addEventListener("click", async () => {
      await loadFullRanklist(true);
      showToast("贡献榜与总音浪已刷新", "success");
    });
    $("rankSearchInput").addEventListener("input", (e) => {
      state.rankSearch = e.target.value;
      renderRankModalTable();
    });
    $("rankHiddenTip").addEventListener("click", openCookieModal);
    $("rankUnlockCookieBtn").addEventListener("click", () => {
      $("rankModal").classList.add("hidden");
      openCookieModal();
    });
    $("exportRankCsvBtn").addEventListener("click", async () => {
      if (!state.activeRoomId) return;
      if (window.pywebview?.api?.save_ranklist_csv_dialog) {
        const res = await window.pywebview.api.save_ranklist_csv_dialog(state.activeRoomId);
        if (res?.ok) showToast(`已导出 ${res.count} 位贡献榜用户至 ${res.path}`, "success");
        else if (!res?.cancelled) showToast(res?.error || "导出失败", "error");
      } else {
        window.open(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export_ranklist.csv`, "_blank");
      }
    });

    // Cookie Modal & Auto-Fetch
    $("cookieBtn").addEventListener("click", openCookieModal);
    const closeCookie = () => $("cookieModal").classList.add("hidden");
    $("closeCookieModalBtn").addEventListener("click", closeCookie);
    $("cookieModal").addEventListener("click", (e) => {
      if (e.target === $("cookieModal")) closeCookie();
    });

    $("autoLoginCookieBtn").addEventListener("click", async () => {
      const rid = state.activeRoomId || $("roomInput").value.trim();
      if (window.pywebview?.api?.auto_fetch_cookie_login) {
        const res = await window.pywebview.api.auto_fetch_cookie_login(rid);
        if (res?.ok) handleAutoCookieEvent({ status: "waiting" });
        else showToast(res?.error || "无法打开内置登录窗口", "error");
      } else {
        showToast("内置登录窗口仅在桌面端生效，改用快速获取游客 Cookie...");
        $("autoGuestCookieBtn").click();
      }
    });

    $("captureNowCookieBtn").addEventListener("click", async () => {
      if (window.pywebview?.api?.capture_login_window_now) {
        const res = await window.pywebview.api.capture_login_window_now();
        if (!res?.ok) showToast(res?.error || "提取失败", "error");
      }
    });

    $("autoGuestCookieBtn").addEventListener("click", async () => {
      const statusBox = $("autoCookieStatus");
      statusBox.textContent = "正在直连 live.douyin.com 自动握手获取最新游客 Cookie...";
      statusBox.classList.remove("hidden");
      try {
        const res = await apiPost("/api/auto_guest_cookie");
        if (res.config) {
          state.config = res.config;
          applyConfigUI();
          $("cookieTextarea").value = res.config.cookie || "";
        }
        statusBox.textContent = `已自动获取游客 Cookie（共 ${res.result?.token_count || 0} 个字段${res.result?.has_ttwid ? "，含 ttwid" : ""}）并保存！`;
        showToast("已自动刷新游客 Cookie", "success");
      } catch (err) {
        statusBox.textContent = `获取失败：${err.message}`;
        showToast(err.message, "error");
      }
    });

    $("openDouyinWebBtn").addEventListener("click", () => {
      const rid = state.activeRoomId || $("roomInput").value.trim();
      if (window.pywebview?.api?.open_live_page) window.pywebview.api.open_live_page(rid);
      else window.open("https://live.douyin.com/", "_blank");
    });

    $("testCookieBtn").addEventListener("click", async () => {
      const ck = $("cookieTextarea").value.trim();
      const diag = $("cookieDiag");
      diag.classList.remove("hidden", "ok", "warn");
      diag.textContent = "正在检测 Cookie 凭证与 live.douyin.com 连通性...";
      try {
        const res = await apiPost("/api/validate_cookie", { cookie: ck, test_network: true });
        const r = res.result;
        diag.classList.add(r.ok ? "ok" : "warn");
        diag.innerHTML = `
          <div><strong>解析结果：</strong>共 ${r.token_count} 个字段 · ${escapeHtml((r.details || []).join("；"))}</div>
          <div><strong>网络握手：</strong>${escapeHtml(r.network_msg || "未测试")}</div>
        `;
      } catch (err) {
        diag.classList.add("warn");
        diag.textContent = `检测失败：${err.message}`;
      }
    });

    $("saveCookieBtn").addEventListener("click", async () => {
      const ck = $("cookieTextarea").value.trim();
      try {
        const res = await apiPost("/api/config", { cookie: ck });
        state.config = res.config;
        applyConfigUI();
        closeCookie();
        showToast(ck ? "Cookie 已保存并同步至全部监控房间" : "已清空本地 Cookie", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    // Chart hover tooltip & resize redraw
    const canvas = $("trendCanvas");
    const tooltip = $("chartTooltip");
    canvas.addEventListener("mousemove", (e) => {
      const pts = state.active?.stats?.trend || [];
      if (pts.length < 2) return;
      const rect = canvas.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const padL = 48;
      const padR = 44;
      const plotW = Math.max(10, rect.width - padL - padR);
      const ratio = Math.max(0, Math.min(1, (x - padL) / plotW));
      const idx = Math.round(ratio * (pts.length - 1));
      state.chartHoverIdx = idx;
      drawTrendChart();

      const p = pts[idx];
      tooltip.innerHTML = `
        <div><strong>${escapeHtml(p.label)}</strong></div>
        <div>在线：${formatCompact(p.viewers)} 人</div>
        <div>弹幕：${Number(p.danmu_rate || 0).toFixed(1)} 条/分</div>
      `;
      tooltip.classList.remove("hidden");
      const tipX = Math.min(rect.width - 135, Math.max(10, x + 12));
      tooltip.style.left = `${tipX}px`;
      tooltip.style.top = "8px";
    });
    canvas.addEventListener("mouseleave", () => {
      state.chartHoverIdx = -1;
      tooltip.classList.add("hidden");
      drawTrendChart();
    });

    window.addEventListener("resize", () => requestAnimationFrame(drawTrendChart));
  }

  document.addEventListener("DOMContentLoaded", () => {
    setupRightClickMenu();
    bindUI();
    connectWebSocket();
  });
})();
