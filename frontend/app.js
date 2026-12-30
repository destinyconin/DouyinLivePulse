/* Douyin Live Pulse · Multi-Tenant Claude-Style Web Console */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const TYPE_LABELS = {
    chat: "弹幕",
    gift: "礼物",
    like: "点赞",
    member: "进场",
    fansclub: "粉丝团",
    pk: "PK",
    ecom: "小黄车",
    stats: "统计",
    social: "关注",
    system: "系统",
  };

  const STATUS_LABELS = {
    idle: "已停止",
    scheduled: "定时待命",
    connecting: "连接中",
    waiting: "等待开播",
    connected: "监控中",
    offline_wait: "下播等待",
    auto_stopped: "已自动停",
    error: "连接异常",
  };

  const state = {
    user: null,
    quota: null,
    config: {
      theme: "light",
      switches: { chat: true, gift: true, like: true, member: true, fansclub: true, pk: true, ecom: true, stats: true, social: true },
      options: { deep_mute: false, auto_reconnect: true, compact_rows: false, use_system_proxy: false },
      recorder: { quality: "FULL_HD1", format: "mp4", ffmpeg_available: true },
      recent_rooms: [],
    },
    rooms: [],
    activeRoomId: "",
    active: null,
    deletingRoom: null,
    insightsOpen: false,
    insightTab: "portrait",
    svMode: "creator",
    svReport: null,
    svReports: [],
    playingRecId: null,
    hbTab: "hot_search",
    hbHotSub: "total",
    hbRisingMode: "words",
    hbVideoCh: "all",
    hbSearch: "",
    hbData: { hot_search: null, rising: null, hot_videos: null },
    pbTab: "hot_24h",
    pbCat: "all",
    pbPriceBand: "all",
    pbSalesSort: "sales",
    pbSearchCat: "all",
    pbSearchSeed: "",
    pbFilter: "",
    pbData: { hot_24h: null, sales: null, search: null, live_ecom: null, seeding: null },
    prodReport: null,
    prodReports: [],
    roomPlatformFilter: "all",
    roomFilterKeyword: "",
    roomsCollapsed: false,
    _sigs: { rooms: "", rank: "", ecom: "", pk: "", insights: "", trend: "" },
    events: [],
    pendingEvents: [],
    rafScheduled: false,
    activeView: "monitor",
    monitorTab: (() => {
      const saved = localStorage.getItem("dlp_monitor_tab") || "";
      const valid = ["overview", "rank", "feed", "pk", "ecom", "insights"];
      if (window.innerWidth <= 860) {
        return valid.includes(saved) && saved !== "overview" ? saved : "feed";
      }
      return valid.includes(saved) ? saved : "overview";
    })(),
    fastDlAbort: null,
    activeTab: "all",
    giftSubFilter: "all",
    searchKeyword: "",
    paused: false,
    unreadWhilePaused: 0,
    ws: null,
    wsRetryTimer: null,
    wsPingTimer: null,
    ranklistData: null,
    rankSearch: "",
    editingRoomId: "",
    historyRooms: [],
    historyRoomFilter: "all",
    historyRoomSearch: "",
    historyData: null,
    historyDrawerOpen: false,
    historySubtab: "daily",
    pkHistoryOpen: false,
    pkqTab: "battles",
    pkqData: null,
    pkDetailData: null,
    pkDetailSide: "self",
    pkDetailSearch: "",
    ecomListOpen: false,
    ecomFilter: "all",
    ecomSearch: "",
    trendCollapsed: false,
    sidebarSwitchesCollapsed: false,
    cookieModalPlatform: "douyin",
    qrSessionId: "",
    qrPlatform: "",
    qrPollTimer: null,
    qrCountdownTimer: null,
    qrRemainSec: 0,
    adminUsers: [],
    adminInvites: [],
    toolsStatus: null,
    toolsJobs: {},
    toolsBannerDismissed: false,
    toolsPollTimer: null,
    desktopMode: false,
    cloudAuth: false,
    cloudAuthUrl: "",
    desktopStorage: null,
    onTop: false,
    lastSavedClipPath: "",
  };

  let openCookieModalFn = null;
  let setCookieModalPlatformFn = null;

  // ---------- Helpers ----------

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeImgUrl(url) {
    const u = String(url || "").trim();
    if (!u) return "";
    const low = u.toLowerCase();
    // Proxy .heic/.heif (e.g. Starbucks local-life groupon images) through server-side HEIC->JPEG transcoder
    if (low.includes(".heic") || low.includes(".heif") || low.includes("user-heic") || low.includes("life-live-marketing-tool")) {
      return `/api/img_proxy?url=${encodeURIComponent(u)}`;
    }
    return u;
  }

  function getSavedRoomId() {
    try { return String(localStorage.getItem("pulse_active_room") || "").trim(); } catch (_) { return ""; }
  }

  function saveRoomId(rid) {
    try {
      if (rid) localStorage.setItem("pulse_active_room", String(rid));
      else localStorage.removeItem("pulse_active_room");
    } catch (_) {}
  }

  function formatCompact(n) {
    const num = Number(n || 0);
    if (num >= 100000000) return (num / 100000000).toFixed(2) + "亿";
    if (num >= 10000) return (num / 10000).toFixed(2) + "万";
    return Math.round(num).toLocaleString("zh-CN");
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    return [h, m, r].map((v) => String(v).padStart(2, "0")).join(":");
  }

  function formatShortDur(sec) {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}m`;
  }

  function showToast(msg, kind = "") {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 3400);
  }

  function triggerDownloadUrl(url) {
    const a = document.createElement("a");
    a.href = url;
    a.download = "";
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function apiReq(url, opts = {}) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (res.status === 401 && data.auth_required) {
      enterAuthScreen();
      throw new Error("登录态已失效，请重新登录");
    }
    if (!res.ok || data.ok === false) {
      const err = new Error(data.error || `请求失败 (${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  const apiGet = (url) => apiReq(url);
  const apiPost = (url, body = {}) =>
    apiReq(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  const apiDelete = (url) => apiReq(url, { method: "DELETE" });

  // ---------- Auth Flow ----------

  function enterAuthScreen() {
    if (state.wsPingTimer) {
      clearInterval(state.wsPingTimer);
      state.wsPingTimer = null;
    }
    if (state.ws) {
      const oldWs = state.ws;
      state.ws = null;
      try { oldWs.close(); } catch (_) {}
    }
    if (state.wsRetryTimer) {
      clearTimeout(state.wsRetryTimer);
      state.wsRetryTimer = null;
    }
    stopToolsPolling();
    if (state.qrPollTimer) { clearTimeout(state.qrPollTimer); state.qrPollTimer = null; }
    if (state.qrCountdownTimer) { clearInterval(state.qrCountdownTimer); state.qrCountdownTimer = null; }
    state.qrSessionId = "";
    state.qrPlatform = "";
    if (state.fastDlAbort) {
      try { state.fastDlAbort.abort(); } catch (_) {}
      state.fastDlAbort = null;
    }
    // Close all open modals & stop any playing video so nothing bleeds across account switches
    document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.add("hidden"));
    const vEl = $("videoPlayerEl");
    if (vEl) {
      try { vEl.pause(); vEl.removeAttribute("src"); vEl.load(); } catch (_) {}
    }
    state.playingRecId = null;
    state.lastSavedClipPath = "";
    state.user = null;
    state.quota = null;
    state.rooms = [];
    state.activeRoomId = "";
    state.active = null;
    state.events = [];
    state.pendingEvents = [];
    state.toolsStatus = null;
    state.toolsJobs = {};
    state.desktopStorage = null;
    state.historyRooms = [];
    state.historyData = null;
    state.pkqData = null;
    state.pkDetailData = null;
    state.svReport = null;
    state.svReports = [];
    state.prodReport = null;
    state.prodReports = [];
    state.adminUsers = [];
    state.adminInvites = [];
    state._lastRecState = undefined;
    saveRoomId("");
    resetRenderSigs();
    // Reset back to monitor view & clear sensitive tables / password fields
    switchView("monitor");
    if ($("adminUsersBody")) $("adminUsersBody").innerHTML = "";
    if ($("adminInvitesBody")) $("adminInvitesBody").innerHTML = "";
    if ($("recordingsTableBody")) $("recordingsTableBody").innerHTML = `<tr><td colspan="8" class="empty-mini">暂无录制视频</td></tr>`;
    if ($("loginPassword")) $("loginPassword").value = "";
    if ($("regPassword")) $("regPassword").value = "";
    if ($("regPassword2")) $("regPassword2").value = "";
    $("appShell").classList.add("hidden");
    $("authOverlay").classList.remove("hidden");
    applyDesktopAuthOverlayCopy();
  }

  function applyDesktopAuthOverlayCopy() {
    const hybrid = Boolean(isDesktopMode() && state.cloudAuth);
    if ($("authSubtitle")) {
      $("authSubtitle").textContent = hybrid
        ? "桌面客户端 · 账号登录与邀请码注册由云端统一验证，监控、录制与配置数据全部保存在本机"
        : "多房间抖音直播实时监控 · 精准音浪与送礼统计 · 24h 后台定时录制";
    }
    if ($("authFootNote")) {
      $("authFootNote").textContent = hybrid
        ? "☁ 账号验证连接云端（需管理员邀请码注册）· 💾 所有监控历史、录像与 Cookie 均本地独立保存"
        : "数据独立隔离 · 关掉网页后台依然定时监控与录制";
    }
  }

  function isDesktopMode() {
    return Boolean(state.desktopMode || (window.pywebview && window.pywebview.api));
  }

  function applyDesktopModeUI() {
    const desk = isDesktopMode();
    const hybrid = Boolean(desk && state.cloudAuth);
    applyDesktopAuthOverlayCopy();

    // In Hybrid Cloud-Auth Desktop mode: KEEP real user account controls (admin panel for admins,
    // change password, logout/switch account) while keeping ALL local desktop storage & window features!
    if ($("navAdminBtn")) {
      $("navAdminBtn").classList.toggle("hidden", state.user?.role !== "admin" || (desk && !hybrid));
    }
    if ($("changePwdBtn")) $("changePwdBtn").classList.toggle("hidden", desk && !hybrid);
    if ($("logoutBtn")) $("logoutBtn").classList.toggle("hidden", desk && !hybrid);
    if ($("desktopPinBtn")) $("desktopPinBtn").classList.toggle("hidden", !(desk && window.pywebview?.api?.toggle_on_top));
    if ($("desktopOpenRecFootBtn")) $("desktopOpenRecFootBtn").classList.toggle("hidden", !desk);

    // Recordings page: swap cloud quota/BBR banner for local folder & disk space banner
    if ($("recPageSub")) {
      $("recPageSub").textContent = desk
        ? "所有录制视频直接保存在您指定的本地文件夹，支持内置预览高光切片、系统播放器直播与资源管理器一键定位。"
        : "所有录制视频严格按用户独立隔离存储，支持在线播放、下载与删除释放会员配额。";
    }
    if ($("quotaBanner")) $("quotaBanner").classList.toggle("hidden", desk);
    if ($("desktopStorageBanner")) $("desktopStorageBanner").classList.toggle("hidden", !desk);

    // Recorder preferences & Room task modal desktop enhancements
    if ($("desktopRecPrefsSection")) $("desktopRecPrefsSection").classList.toggle("hidden", !desk);
    if ($("recorderModalSub")) {
      $("recorderModalSub").innerHTML = desk
        ? "采用本机 FFmpeg <code>-c copy</code> 零转码无损封装，视频直接保存到您选定的本地文件夹。"
        : "采用服务端 FFmpeg <code>-c copy</code> 零转码无损封装，视频保存至您的独立空间。";
    }
    if ($("taskSaveDirGroup")) $("taskSaveDirGroup").classList.toggle("hidden", !desk);
    if ($("roomTaskModalSub")) {
      $("roomTaskModalSub").innerHTML = desk
        ? "所有定时时段均按<strong>北京时间</strong>运行；最小化窗口后仍会在后台持续监控与录制（请保持软件运行）。"
        : "所有定时时段均按<strong>北京时间</strong>在服务端后台运行，关闭网页后依然自动监控与录制。";
    }
    if ($("roomTaskQuotaNote")) {
      $("roomTaskQuotaNote").textContent = desk
        ? "本地桌面版不限制录制数量，自动写入指定本地文件夹"
        : "普通会员最多保存 1 个录制，满额时定时录制会提示跳过";
    }
    if ($("clipExportBtn")) {
      $("clipExportBtn").textContent = desk ? "无损切片保存到本地 MP4" : "无损导出切片 MP4";
    }
    if ($("cookieModalSub")) {
      $("cookieModalSub").textContent = desk
        ? "抖音、TikTok 与 YouTube 完全独立存储在本机，支持内置浏览器窗口一键登录抓 Cookie（Twitch 无需 Cookie 即可录制）。"
        : "抖音、TikTok 与 YouTube 完全独立存储与热重载，互不混淆覆盖（Twitch 无需 Cookie 即可监控与录制）。";
    }
    if ($("delRoomRecHint")) {
      $("delRoomRecHint").textContent = desk
        ? "默认保留已录制的本地视频，勾选后将一并删除本地磁盘文件"
        : "默认保留已录制视频，勾选后将一并删除磁盘文件并释放配额";
    }
    if ($("adminPageSub")) {
      $("adminPageSub").textContent = hybrid
        ? `直连云端用户系统 (${state.cloudAuthUrl || "VPS"}) · 管理全局账号、会员等级、启停、重置密码与发放邀请码。`
        : "管理平台用户、会员等级配额、账号启停、密码重置与邀请码发放。";
    }
    renderDesktopStorageBanner();
  }

  function renderDesktopStorageBanner() {
    if (!isDesktopMode()) return;
    const rec = state.config?.recorder || {};
    const st = state.desktopStorage || {};
    const saveDir = st.save_dir || rec.save_dir || "-";
    const freeGb = Number(st.disk_free_gb ?? rec.disk_free_gb ?? 0);
    const totalGb = Number(st.disk_total_gb ?? rec.disk_total_gb ?? 0);
    const askBefore = Boolean(st.ask_dir_before_record ?? rec.ask_dir_before_record ?? false);
    if ($("desktopSaveDirPath")) $("desktopSaveDirPath").textContent = saveDir;
    if ($("desktopAskDirToggle")) $("desktopAskDirToggle").checked = askBefore;
    const diskEl = $("desktopDiskFreeText");
    if (diskEl) {
      if (totalGb > 0) {
        diskEl.textContent = freeGb < 2.0
          ? `⚠ 磁盘空间不足：剩余 ${freeGb.toFixed(2)} GB / ${totalGb.toFixed(0)} GB`
          : `所在磁盘剩余 ${freeGb.toFixed(1)} GB / ${totalGb.toFixed(0)} GB`;
        diskEl.classList.toggle("dsb-disk-low", freeGb < 2.0);
      } else {
        diskEl.textContent = "本地硬盘存储";
        diskEl.classList.remove("dsb-disk-low");
      }
    }
  }

  async function desktopOpenPath(action, extra = {}) {
    try {
      if (isDesktopBridge()) {
        const api = window.pywebview.api;
        if (action === "open_recordings_dir" && api.open_recordings_folder) {
          const r = await api.open_recordings_folder(extra.folder || "");
          if (r && r.ok === false) throw new Error(r.error || "打开文件夹失败");
          return;
        }
        if (action === "open_data_dir" && api.open_data_dir) {
          const r = await api.open_data_dir();
          if (r && r.ok === false) throw new Error(r.error || "打开数据目录失败");
          return;
        }
        if ((action === "reveal_recording" || action === "reveal_clip") && extra.file_path && api.reveal_file) {
          const r = await api.reveal_file(extra.file_path);
          if (r && r.ok === false) throw new Error(r.error || "定位文件失败");
          return;
        }
        if ((action === "play_recording" || action === "play_clip") && extra.file_path && api.open_file_external) {
          const r = await api.open_file_external(extra.file_path);
          if (r && r.ok === false) throw new Error(r.error || "打开系统播放器失败");
          return;
        }
      }
      await apiPost("/api/desktop/open_path", { action, ...extra });
    } catch (err) {
      showToast(err.message || "打开本地路径失败", "error");
    }
  }

  async function pickLocalFolder(updateGlobal = true, initialDir = "") {
    if (isDesktopBridge()) {
      const api = window.pywebview.api;
      if (updateGlobal && api.pick_recordings_folder) {
        const res = await api.pick_recordings_folder();
        if (res?.cancelled) return null;
        if (!res?.ok) throw new Error(res?.error || "选择文件夹失败");
        if (res.config) {
          state.config = res.config;
          state.desktopStorage = {
            ...(state.desktopStorage || {}),
            save_dir: res.config.recorder?.save_dir || res.path,
            disk_free_gb: res.config.recorder?.disk_free_gb,
            disk_total_gb: res.config.recorder?.disk_total_gb,
          };
          applyConfigUI();
          renderDesktopStorageBanner();
        }
        return res.path;
      }
      if (!updateGlobal && api.pick_folder_dialog) {
        const res = await api.pick_folder_dialog(initialDir || "");
        if (res?.cancelled) return null;
        if (!res?.ok) throw new Error(res?.error || "选择文件夹失败");
        return res.path;
      }
    }
    // Fallback for fallback-browser desktop launch without pywebview bridge
    const cur = initialDir || state.config?.recorder?.save_dir || "";
    const entered = prompt("请输入录制视频保存的本地文件夹完整路径（例如 D:\\DouyinRecordings）：", cur);
    if (entered === null) return null;
    const trimmed = entered.trim();
    if (!trimmed) return "";
    if (updateGlobal) {
      const res = await apiPost("/api/config", { recorder: { save_dir: trimmed } });
      state.config = res.config;
      state.desktopStorage = {
        ...(state.desktopStorage || {}),
        save_dir: res.config.recorder?.save_dir || trimmed,
        disk_free_gb: res.config.recorder?.disk_free_gb,
        disk_total_gb: res.config.recorder?.disk_total_gb,
      };
      applyConfigUI();
      renderDesktopStorageBanner();
    }
    return trimmed;
  }

  function enterAppShell(user, quota) {
    state.user = user;
    if (quota) state.quota = quota;
    $("authOverlay").classList.add("hidden");
    $("appShell").classList.remove("hidden");
    renderUserProfile();
    applyDesktopModeUI();
    connectWebSocket();
    loadToolsStatus(true);
  }

  function renderUserProfile() {
    const u = state.user;
    if (!u) return;
    if (isDesktopMode() && !state.cloudAuth) {
      $("userAvatar").textContent = "💻";
      $("userNameDisplay").textContent = "本地桌面版";
      const badge = $("userTierBadge");
      badge.textContent = "本机独享";
      badge.className = "tier-pill tier-vip";
      $("navAdminBtn").classList.add("hidden");
      updateQuotaNavBadge();
      return;
    }
    $("userAvatar").textContent = (u.username || "U").slice(0, 1).toUpperCase();
    $("userNameDisplay").textContent = u.username;
    const badge = $("userTierBadge");
    badge.textContent = u.tier_label || "普通会员";
    badge.className = `tier-pill tier-${u.role === "admin" ? "admin" : (u.tier || "normal")}`;
    $("navAdminBtn").classList.toggle("hidden", u.role !== "admin");
    updateQuotaNavBadge();
  }

  function updateQuotaNavBadge() {
    const q = state.quota;
    if (!q) return;
    if (isDesktopMode()) {
      $("navQuotaBadge").textContent = String(q.used || 0);
      return;
    }
    $("navQuotaBadge").textContent = q.unlimited ? `${q.used}/∞` : `${q.used}/${q.limit}`;
  }

  async function bootstrapAuth() {
    try {
      const res = await fetch("/api/auth/me");
      const data = await res.json();
      if (typeof data.desktop_mode === "boolean") state.desktopMode = data.desktop_mode;
      if (typeof data.cloud_auth === "boolean") state.cloudAuth = data.cloud_auth;
      if (data.cloud_auth_url) state.cloudAuthUrl = data.cloud_auth_url;
      if (data.authenticated && data.user) {
        enterAppShell(data.user, data.quota);
      } else {
        enterAuthScreen();
        if (data.cloud_error) {
          $("loginError").textContent = data.cloud_error;
          $("loginError").classList.remove("hidden");
        }
      }
    } catch (_) {
      enterAuthScreen();
    }
  }

  // ---------- View Navigation ----------

  function switchView(view) {
    if (view === "admin" && state.user?.role !== "admin") return;
    state.activeView = view;
    document.querySelectorAll(".cl-nav-item[data-view], .mbn-item[data-view]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === view);
    });
    ["monitor", "overview", "pkquery", "history", "shortvideo", "hotboards", "productboards", "product", "recordings", "admin"].forEach((v) => {
      const paneId = v === "shortvideo"
        ? "viewShortVideo"
        : v === "hotboards"
        ? "viewHotBoards"
        : v === "productboards"
        ? "viewProductBoards"
        : v === "pkquery"
        ? "viewPkQuery"
        : ("view" + v.charAt(0).toUpperCase() + v.slice(1));
      const pane = $(paneId);
      if (pane) pane.classList.toggle("hidden", v !== view);
    });
    closeMobileSidebar();

    if (view === "overview") renderOverviewGrid();
    else if (view === "pkquery") loadPkQuery();
    else if (view === "history") loadHistoryRooms();
    else if (view === "shortvideo") { renderSvQuickAnchors(); loadSvReports(); }
    else if (view === "hotboards") loadHotBoard(false);
    else if (view === "productboards") loadProductBoard(false);
    else if (view === "product") loadProductReports();
    else if (view === "recordings") loadRecordings();
    else if (view === "admin") loadAdminAll();
    else if (view === "monitor") {
      applyMonitorTabUI();
      if (state.monitorTab === "insights") requestAnimationFrame(drawLiveChart);
    }
  }

  function setMonitorTab(tab) {
    const valid = ["overview", "rank", "feed", "pk", "ecom", "insights"];
    let next = valid.includes(tab) ? tab : "overview";
    if (window.innerWidth <= 860 && next === "overview") next = "feed";
    state.monitorTab = next;
    try { localStorage.setItem("dlp_monitor_tab", next); } catch (_) {}
    if (next === "pk") {
      state.pkHistoryOpen = true;
      state._sigs.pk = "";
    } else if (next === "ecom") {
      state.ecomListOpen = true;
      state._sigs.ecom = "";
    } else if (next === "insights") {
      state.insightsOpen = true;
      state._sigs.insights = "";
    }
    applyMonitorTabUI();
    if (next === "pk" && state.active) renderPkDashboard(state.active.pk);
    else if (next === "ecom" && state.active) renderEcomDashboard(state.active.ecom);
    else if (next === "insights") {
      if (state.active) renderDeepInsights(state.active.analytics || null);
      requestAnimationFrame(() => drawLiveChart());
    }
  }

  function applyMonitorTabUI() {
    let tab = state.monitorTab || "overview";
    if (window.innerWidth <= 860 && tab === "overview") {
      tab = "feed";
      state.monitorTab = "feed";
    }
    document.querySelectorAll("#monitorWorkbenchBar .mwb-tab[data-mwb]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mwb === tab);
    });

    const showCore = tab === "overview" || tab === "feed" || tab === "rank";
    const coreEl = $("mwbCoreSplit");
    if (coreEl) {
      coreEl.classList.toggle("hidden", !showCore);
      coreEl.classList.toggle("mwb-single", tab === "feed" || tab === "rank");
    }
    if ($("mwbFeedPanel")) $("mwbFeedPanel").classList.toggle("hidden", !(tab === "overview" || tab === "feed"));
    if ($("mwbRankPanel")) $("mwbRankPanel").classList.toggle("hidden", !(tab === "overview" || tab === "rank"));

    const showMod = tab === "pk" || tab === "ecom" || tab === "insights";
    if ($("mwbModulesStack")) $("mwbModulesStack").classList.toggle("hidden", !showMod);
    if ($("pkDashboardCard")) $("pkDashboardCard").classList.toggle("hidden", tab !== "pk");
    if ($("ecomDashboardCard")) $("ecomDashboardCard").classList.toggle("hidden", tab !== "ecom");
    if ($("mwbInsightsPanel")) $("mwbInsightsPanel").classList.toggle("hidden", tab !== "insights");

    // Refresh PK quick alert strip visibility when switching away from PK tab
    const pkAct = state.active?.pk?.active;
    const pkLive = Boolean(pkAct && (pkAct.status === "active" || pkAct.status === "punish"));
    if ($("pkQuickBanner")) {
      $("pkQuickBanner").classList.toggle("hidden", !(pkLive && tab !== "pk"));
    }
  }

  function closeMobileSidebar() {
    $("clSidebar").classList.remove("open");
    $("sidebarBackdrop").classList.add("hidden");
  }

  // ---------- WebSocket Real-Time Engine ----------

  function connectWebSocket() {
    if (!state.user) return;
    if (state.wsRetryTimer) {
      clearTimeout(state.wsRetryTimer);
      state.wsRetryTimer = null;
    }
    if (state.wsPingTimer) {
      clearInterval(state.wsPingTimer);
      state.wsPingTimer = null;
    }
    if (state.ws) {
      const oldWs = state.ws;
      state.ws = null;
      try { oldWs.close(); } catch (_) {}
    }
    const wantRid = state.activeRoomId || getSavedRoomId() || "";
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${location.host}/ws${wantRid ? `?room_id=${encodeURIComponent(wantRid)}` : ""}`;
    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onopen = () => {
      if (state.ws !== ws) return;
      state.wsPingTimer = setInterval(() => {
        if (state.ws === ws && ws.readyState === WebSocket.OPEN) {
          try { ws.send("ping"); } catch (_) {}
        }
      }, 25000);
    };

    ws.onmessage = (e) => {
      if (state.ws !== ws) return;
      if (e.data === "pong") return;
      try {
        const msg = JSON.parse(e.data);
        if (msg.kind === "init") {
          const d = msg.data;
          if (d.app?.version) $("appVersion").textContent = `v${d.app.version}`;
          if (typeof d.app?.desktop_mode === "boolean") state.desktopMode = d.app.desktop_mode;
          if (typeof d.app?.cloud_auth === "boolean") state.cloudAuth = d.app.cloud_auth;
          if (d.app?.cloud_auth_url) state.cloudAuthUrl = d.app.cloud_auth_url;
          if (d.user) { state.user = d.user; renderUserProfile(); }
          if (d.quota) { state.quota = d.quota; updateQuotaNavBadge(); }
          if (d.config) state.config = d.config;
          applyDesktopModeUI();
          state.rooms = d.rooms || [];

          const prevRid = state.activeRoomId || getSavedRoomId() || "";
          const prevStillExists = Boolean(prevRid && state.rooms.some((r) => r.live_id === prevRid));
          const isSameRoomReconnect = Boolean(
            prevStillExists && d.active_room_id === prevRid && state.active && state.active.live_id === prevRid
          );

          if (isSameRoomReconnect) {
            // Seamless reconnect on the same room: preserve scroll position & loaded feed without jumping!
            state.active = d.active || state.active;
            applyConfigUI();
            renderRoomTabs();
            renderActiveRoom();
          } else if (prevStillExists && d.active_room_id !== prevRid) {
            // Never jump back to the first room if the user's selected room still exists
            state.activeRoomId = prevRid;
            applyConfigUI();
            renderRoomTabs();
            selectRoom(prevRid);
          } else {
            state.activeRoomId = d.active_room_id || "";
            saveRoomId(state.activeRoomId);
            state.active = d.active || null;
            state.events = Array.isArray(d.history) ? d.history : [];
            applyConfigUI();
            renderRoomTabs();
            renderActiveRoom();
            rebuildFeeds();
          }
          if (state.activeView === "overview") renderOverviewGrid();
        } else if (msg.kind === "room_selected") {
          const d = msg.data;
          if (d.active_room_id && state.activeRoomId && d.active_room_id !== state.activeRoomId) return;
          state.activeRoomId = d.active_room_id || "";
          saveRoomId(state.activeRoomId);
          state.active = d.active || null;
          state.events = Array.isArray(d.history) ? d.history : [];
          state.pendingEvents = [];
          resetRenderSigs();
          renderRoomTabs();
          renderActiveRoom();
          rebuildFeeds();
        } else if (msg.kind === "tick") {
          const d = msg.data;
          const nextRooms = Array.isArray(d.rooms) ? d.rooms : null;
          if (nextRooms) state.rooms = nextRooms;
          if (state.activeRoomId && nextRooms && nextRooms.length > 0 && !nextRooms.some((r) => r.live_id === state.activeRoomId)) {
            state.activeRoomId = nextRooms[0]?.live_id || "";
            saveRoomId(state.activeRoomId);
            if (state.activeRoomId) selectRoom(state.activeRoomId);
          } else if (state.activeRoomId && nextRooms && nextRooms.length === 0) {
            state.activeRoomId = "";
            saveRoomId("");
            state.active = null; state.events = []; resetRenderSigs(); rebuildFeeds();
          } else if (d.active_room_id === state.activeRoomId && d.active) {
            state.active = d.active;
          }
          renderRoomTabs();
          if (state.activeView === "monitor") renderActiveRoom();
          else if (state.activeView === "overview") renderOverviewGrid();
        } else if (msg.kind === "rooms") {
          state.rooms = msg.rooms || [];
          if (msg.removed_room_id && state.activeRoomId === msg.removed_room_id) {
            state.activeRoomId = msg.next_room_id || "";
            saveRoomId(state.activeRoomId);
            if (state.activeRoomId) selectRoom(state.activeRoomId);
            else { state.active = null; state.events = []; renderActiveRoom(); rebuildFeeds(); }
          }
          renderRoomTabs();
          if (state.activeView === "overview") renderOverviewGrid();
          if (state.activeView === "history") loadHistoryRooms();
        } else if (msg.kind === "events") {
          if (msg.room_id === state.activeRoomId && Array.isArray(msg.data)) {
            state.pendingEvents.push(...msg.data);
            scheduleFeedFlush();
          }
        } else if (msg.kind === "config") {
          state.config = msg.data;
          applyConfigUI();
          renderDesktopStorageBanner();
        } else if (msg.kind === "tool_progress") {
          handleToolProgressEvent(msg.data);
        } else if (msg.kind === "cookie_event") {
          handleDesktopCookieEvent(msg.data);
        } else if (msg.kind === "auth_revoked") {
          enterAuthScreen();
          const errMsg = msg.error || "账号登录态已失效或已被管理员停用，请重新登录";
          $("loginError").textContent = errMsg;
          $("loginError").classList.remove("hidden");
          showToast(errMsg, "error");
        }
      } catch (_) {}
    };

    ws.onclose = () => {
      if (state.ws !== ws) return;
      if (state.wsPingTimer) {
        clearInterval(state.wsPingTimer);
        state.wsPingTimer = null;
      }
      if (state.user) {
        state.wsRetryTimer = setTimeout(connectWebSocket, 2000);
      }
    };
  }

  function resetRenderSigs() {
    state._sigs = { rooms: "", rank: "", ecom: "", pk: "", insights: "", trend: "" };
  }

  function getRoomPlatform(r) {
    const p = String(r?.platform || r?.room?.platform || "").toLowerCase();
    if (p === "tiktok" || p === "youtube" || p === "twitch" || p === "douyin") return p;
    const lid = String(r?.live_id || r || "").toLowerCase();
    if (lid.startsWith("tt:")) return "tiktok";
    if (lid.startsWith("yt:")) return "youtube";
    if (lid.startsWith("tw:")) return "twitch";
    return "douyin";
  }

  function isTikTokRoom(r) {
    return getRoomPlatform(r) === "tiktok";
  }

  function platformBadgeHtml(r, compact = false) {
    const p = getRoomPlatform(r);
    if (p === "tiktok") return `<span class="plat-tag plat-tt">${compact ? "TT" : "TikTok"}</span>`;
    if (p === "youtube") return `<span class="plat-tag plat-yt">${compact ? "YT" : "YouTube"}</span>`;
    if (p === "twitch") return `<span class="plat-tag plat-tw">${compact ? "TW" : "Twitch"}</span>`;
    return `<span class="plat-tag plat-dy">抖音</span>`;
  }

  function platformPrefixText(r) {
    const p = getRoomPlatform(r);
    if (p === "tiktok") return "[TikTok] ";
    if (p === "youtube") return "[YouTube] ";
    if (p === "twitch") return "[Twitch] ";
    return "";
  }

  function selectRoom(roomId) {
    const rid = String(roomId || "").trim();
    if (!rid) return;
    const changed = state.activeRoomId !== rid;
    state.activeRoomId = rid;
    saveRoomId(rid);

    // Optimistic zero-lag UI switch: immediately toggle active card highlight & preview cached summary!
    const list = $("roomTabsList");
    if (list) {
      list.querySelectorAll(".room-tab").forEach((el) => el.classList.toggle("active", el.dataset.rid === rid));
    }
    if (changed) {
      const cached = (state.rooms || []).find((r) => r.live_id === rid);
      state.events = [];
      state.pendingEvents = [];
      resetRenderSigs();
      if (cached) {
        state.active = {
          ...cached,
          stats: { ...(cached.stats || {}), top_gifters: [], trend: [] },
          pk: state.active?.live_id === rid ? state.active.pk : null,
          ecom: state.active?.live_id === rid ? state.active.ecom : null,
          analytics: null,
        };
        renderActiveRoom();
        rebuildFeeds();
      }
    }

    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ action: "select_room", room_id: rid }));
    }
    if (state.activeView !== "monitor") switchView("monitor");
  }

  // ---------- Config UI ----------

  function applyConfigUI() {
    const theme = state.config?.theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", theme);
    $("themeBtn").textContent = theme === "dark" ? "☀ 浅色" : "☾ 深色";
    if ($("metaThemeColor")) $("metaThemeColor").setAttribute("content", theme === "dark" ? "#1B1A18" : "#FAF9F5");

    const sw = state.config?.switches || {};
    document.querySelectorAll("[data-switch]").forEach((el) => {
      el.checked = sw[el.dataset.switch] !== false;
    });

    const opt = state.config?.options || {};
    document.querySelectorAll("[data-option]").forEach((el) => {
      el.checked = Boolean(opt[el.dataset.option]);
    });

    $("mainFeed").classList.toggle("compact", Boolean(opt.compact_rows));

    const dyHas = Boolean(state.config?.has_cookie);
    const dyLogin = Boolean(state.config?.has_douyin_login);
    const ttHas = Boolean(state.config?.has_tiktok_cookie);
    const ttLogin = Boolean(state.config?.has_tiktok_login);
    const ytHas = Boolean(state.config?.has_youtube_cookie);
    const ytLogin = Boolean(state.config?.has_youtube_login);
    $("cookieLed").classList.toggle("ok", dyLogin);
    $("cookieLed").classList.toggle("warn", dyHas && !dyLogin);
    if ($("ttCookieLed")) {
      $("ttCookieLed").classList.toggle("ok", ttLogin);
      $("ttCookieLed").classList.toggle("warn", ttHas && !ttLogin);
    }
    if ($("ytCookieLed")) {
      $("ytCookieLed").classList.toggle("ok", ytLogin);
      $("ytCookieLed").classList.toggle("warn", ytHas && !ytLogin);
    }
    if ($("ckTabStatusDouyin")) {
      const el = $("ckTabStatusDouyin");
      el.textContent = dyLogin ? "已登录" : (dyHas ? "仅游客" : "未配置");
      el.className = `ck-plat-state ${dyLogin ? "logged" : (dyHas ? "guest" : "")}`;
    }
    if ($("ckTabStatusTikTok")) {
      const el = $("ckTabStatusTikTok");
      el.textContent = ttLogin ? "已登录" : (ttHas ? "仅游客" : "未配置");
      el.className = `ck-plat-state ${ttLogin ? "logged" : (ttHas ? "guest" : "")}`;
    }
    if ($("ckTabStatusYouTube")) {
      const el = $("ckTabStatusYouTube");
      el.textContent = ytLogin ? "已登录" : (ytHas ? "仅游客" : "未配置");
      el.className = `ck-plat-state ${ytLogin ? "logged" : (ytHas ? "guest" : "")}`;
    }
    $("ffmpegLed").classList.toggle("ok", Boolean(state.config?.recorder?.ffmpeg_available));
    renderRecentDropdown();
  }

  function renderRecentDropdown() {
    const dd = $("recentDropdown");
    const recents = state.config?.recent_rooms || [];
    if (!recents.length) {
      dd.innerHTML = `<div class="empty-mini">暂无历史监控过的房间</div>`;
      return;
    }
    const headerHtml = `
      <div class="recent-head">
        <span>历史监控过的房间（${recents.length}）</span>
        <button class="btn btn-ghost btn-xxs" id="clearRecentRoomsBtn" title="清空快捷历史列表">清空列表</button>
      </div>`;
    dd.innerHTML =
      headerHtml +
      recents
        .map(
          (r) => `
      <div class="recent-item" data-lid="${escapeHtml(r.live_id)}">
        <div class="recent-item-main">
          <span class="recent-item-name">${escapeHtml(r.anchor_name || r.live_id)}</span>
          <span class="mono-text">${escapeHtml(r.live_id)}</span>
        </div>
        <button class="recent-del" data-del-recent="${escapeHtml(r.live_id)}" title="从历史房间中删除">✕</button>
      </div>`
        )
        .join("");

    dd.querySelectorAll(".recent-item").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest("[data-del-recent]")) return;
        $("roomInput").value = el.dataset.lid;
        dd.classList.add("hidden");
      };
    });
    dd.querySelectorAll("[data-del-recent]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        const lid = btn.dataset.delRecent;
        try {
          const res = await apiDelete(`/api/recent_rooms/${encodeURIComponent(lid)}`);
          if (res.config) { state.config = res.config; renderRecentDropdown(); }
          showToast(`已从历史房间移除 ${lid}`);
          if (state.activeView === "history") loadHistoryRooms();
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });
    const clearBtn = $("clearRecentRoomsBtn");
    if (clearBtn) {
      clearBtn.onclick = async (e) => {
        e.stopPropagation();
        if (!confirm("确定清空顶部的历史房间快捷列表吗？（不会删除已保存的近一周数据库统计）")) return;
        try {
          const res = await apiDelete("/api/recent_rooms");
          if (res.config) { state.config = res.config; renderRecentDropdown(); }
          showToast("已清空历史房间快捷列表");
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
  }

  // ---------- Render Monitor & Overview ----------

  function renderRoomTabs() {
    const list = $("roomTabsList");
    const rooms = state.rooms || [];
    const liveCnt = rooms.filter((r) => r.status === "connected").length;
    const recCnt = rooms.filter((r) => r.recording?.recording).length;
    $("roomsSummaryPill").textContent = `${rooms.length} 房间`;
    $("navRoomsBadge").textContent = String(rooms.length);
    if ($("roomsLiveCountPill")) {
      $("roomsLiveCountPill").textContent = `直播中 ${liveCnt}`;
      $("roomsLiveCountPill").classList.toggle("hidden", liveCnt <= 0);
    }
    if ($("roomsRecCountPill")) {
      $("roomsRecCountPill").textContent = `录制中 ${recCnt}`;
      $("roomsRecCountPill").classList.toggle("hidden", recCnt <= 0);
    }
    if ($("roomDeckToggleBtn")) {
      $("roomDeckToggleBtn").classList.toggle("hidden", rooms.length <= 6);
      $("roomDeckToggleBtn").textContent = state.roomsCollapsed ? `展开全部 (${rooms.length}) ▾` : "收起 ▴";
    }
    list.classList.toggle("collapsed", Boolean(state.roomsCollapsed));

    const pf = state.roomPlatformFilter || "all";
    const kw = (state.roomFilterKeyword || "").trim().toLowerCase();
    const filtered = rooms.filter((r) => {
      const rp = getRoomPlatform(r);
      if (pf !== "all" && rp !== pf) return false;
      if (kw) {
        const hay = `${r.task?.alias || ""} ${r.room?.anchor_name || ""} ${r.live_id || ""}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });

    // Memoize room deck DOM to prevent rebuilding & dropping clicks on unchanged 1.5s ticks!
    const sig = `${state.activeRoomId}|${pf}|${kw}|${state.roomsCollapsed}|` + filtered.map((r) =>
      `${r.live_id}:${r.status}:${r.task?.alias || r.room?.anchor_name || ""}:${r.stats?.current_viewers || 0}:${r.recording?.recording ? 1 : 0}:${r.pk?.active ? 1 : 0}:${r.ecom?.has_cart ? (r.ecom.session_sales || r.ecom.cart_total || 1) : 0}`
    ).join(";");
    if (sig === state._sigs.rooms) return;
    state._sigs.rooms = sig;

    if (!filtered.length) {
      list.innerHTML = `<div class="room-tabs-empty">${rooms.length ? "没有匹配的监控房间" : "暂未添加直播间 · 在上方输入抖音 / TikTok / YouTube / Twitch 直播链接点击「添加监控」"}</div>`;
      return;
    }

    list.innerHTML = filtered
      .map((r) => {
        const active = r.live_id === state.activeRoomId ? "active" : "";
        const name = r.task?.alias || r.room?.anchor_name || r.live_id;
        const platTag = platformBadgeHtml(r, true);
        const recDot = r.recording?.recording ? `<span class="rt-rec">●REC</span>` : "";
        const pkDot = r.pk?.active ? `<span class="rt-pk">⚔PK</span>` : "";
        const ecomDot = r.ecom?.has_cart ? `<span class="rt-ecom">${r.ecom.is_local_life ? "🎟" : "🛒"}${r.ecom.session_sales > 0 ? "+" + formatCompact(r.ecom.session_sales) : (r.ecom.cart_total || "")}</span>` : "";
        const viewers = r.stats?.current_viewers > 0 ? `<span class="rt-num">👁 ${formatCompact(r.stats.current_viewers)}</span>` : `<span>${escapeHtml(STATUS_LABELS[r.status] || r.status)}</span>`;
        return `
        <div class="room-tab ${active}" data-rid="${escapeHtml(r.live_id)}">
          <div class="rt-row-top">
            <span class="rt-dot st-${escapeHtml(r.status || "idle")}"></span>
            ${platTag}
            <span class="rt-name" title="${escapeHtml(name)} (${escapeHtml(r.live_id)})">${escapeHtml(name)}</span>
            <button class="rt-close" data-remove="${escapeHtml(r.live_id)}" data-remove-name="${escapeHtml(name)}" title="删除房间及数据">✕</button>
          </div>
          <div class="rt-row-bot">
            ${viewers}
            <span class="rt-badges">${pkDot}${ecomDot}${recDot}</span>
          </div>
        </div>`;
      })
      .join("");
  }

  function formatBytesSimple(bytes) {
    const n = Number(bytes || 0);
    if (n <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let v = n;
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v >= 100 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${units[i]}`;
  }

  async function openDeleteRoomModal(liveId, anchorName) {
    const lid = String(liveId || "").trim();
    if (!lid) return;
    const roomObj = (state.rooms || []).find((r) => r.live_id === lid);
    const label = anchorName || roomObj?.task?.alias || roomObj?.room?.anchor_name || `直播间 ${lid}`;
    state.deletingRoom = { live_id: lid, anchor_name: label };

    $("delRoomTargetName").textContent = label;
    $("delRoomTargetId").textContent = `房间号 ${lid}`;
    $("delRoomRunningWarn").classList.add("hidden");
    $("delRoomSummaryBox").textContent = "正在统计该房间的历史数据与录制文件...";
    $("delRoomPurgeData").checked = true;
    $("delRoomPurgeRecs").checked = false;
    $("delRoomRecHint").textContent = "默认保留已录制视频，勾选后将一并删除磁盘文件并释放配额";
    $("confirmDeleteRoomBtn").disabled = false;
    $("confirmDeleteRoomBtn").textContent = "确认删除房间";
    $("deleteRoomModal").classList.remove("hidden");

    try {
      const data = await apiGet(`/api/rooms/${encodeURIComponent(lid)}/data_summary`);
      if (!state.deletingRoom || state.deletingRoom.live_id !== lid) return;
      const s = data.summary || {};
      if (data.is_running || data.is_recording) {
        $("delRoomRunningWarn").textContent = data.is_recording
          ? "正在录制与监控中，删除前将先自动停止"
          : "正在后台监控中，删除前将先自动停止";
        $("delRoomRunningWarn").classList.remove("hidden");
      }
      const totalDb = (s.sessions || 0) + (s.snapshots || 0) + (s.pk_battles || 0) + (s.ecom_products || 0);
      $("delRoomSummaryBox").innerHTML =
        `将从房间列表与定时任务中永久删除；当前存储数据：` +
        `<strong>监控场次 ${s.sessions || 0}</strong> · ` +
        `<strong>快照 ${s.snapshots || 0}</strong> · ` +
        `<strong>PK 战绩 ${s.pk_battles || 0}</strong> · ` +
        `<strong>小黄车商品 ${s.ecom_products || 0}</strong>` +
        (totalDb === 0 ? ` <span class="sub-text">（暂无历史库记录）</span>` : "");
      if (s.recordings_count > 0) {
        $("delRoomRecHint").textContent = `该房间共有 ${s.recordings_count} 个录制视频（共 ${formatBytesSimple(s.recordings_bytes)}），勾选后将一并删除并释放配额`;
      } else {
        $("delRoomRecHint").textContent = "该房间当前暂无已录制视频文件";
      }
    } catch (_) {
      if (state.deletingRoom && state.deletingRoom.live_id === lid) {
        $("delRoomSummaryBox").textContent = "确认后将彻底移除该房间并清除该房间的全部历史监控数据、PK 战绩与小黄车记录。";
      }
    }
  }

  async function executeDeleteRoom() {
    if (!state.deletingRoom) return;
    const { live_id: lid, anchor_name: label } = state.deletingRoom;
    const deleteData = Boolean($("delRoomPurgeData").checked);
    const deleteRecordings = Boolean($("delRoomPurgeRecs").checked);
    const btn = $("confirmDeleteRoomBtn");
    btn.disabled = true;
    btn.textContent = "正在删除...";
    try {
      const res = await apiPost(`/api/rooms/${encodeURIComponent(lid)}/remove`, {
        delete_data: deleteData,
        delete_recordings: deleteRecordings,
      });
      state.rooms = res.rooms || [];
      if (res.config) {
        state.config = res.config;
        renderRecentDropdown();
      }
      if (res.quota) {
        state.quota = res.quota;
        updateQuotaNavBadge();
      }
      if (state.activeRoomId === lid) {
        state.activeRoomId = res.next_room_id || "";
        if (state.activeRoomId) selectRoom(state.activeRoomId);
        else { state.active = null; state.events = []; renderActiveRoom(); rebuildFeeds(); }
      }
      renderRoomTabs();
      if (state.activeView === "overview") renderOverviewGrid();
      if ($("historyRoomSelect") && $("historyRoomSelect").value === lid) {
        $("historyRoomSelect").value = "";
      }
      if (state.activeView === "history") await loadHistoryRooms();
      if (state.activeView === "recordings" && deleteRecordings) await loadRecordings();

      $("deleteRoomModal").classList.add("hidden");
      state.deletingRoom = null;

      const d = res.deleted || {};
      const dr = res.deleted_recordings || {};
      const parts = [];
      if (deleteData) {
        parts.push(`场次 ${d.sessions || 0} · 快照 ${d.snapshots || 0} · PK ${d.pk_battles || 0} · 小黄车 ${d.ecom_products || 0}`);
      }
      if (deleteRecordings && (dr.recordings || 0) > 0) {
        parts.push(`录制视频 ${dr.recordings} 个`);
      }
      showToast(
        parts.length
          ? `已彻底删除房间「${label}」（清空 ${parts.join(" · ")}）`
          : `已彻底移除房间「${label}」（历史数据已保留）`,
        "success"
      );
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "确认删除房间";
    }
  }

  function renderActiveRoom() {
    const a = state.active;
    const dot = $("statusDot");
    if (!a) {
      dot.className = "status-dot";
      $("statusText").textContent = "等待添加直播间";
      $("roomBadge").textContent = "未选择";
      $("roomBadge").className = "badge badge-neutral";
      $("roomAnchor").textContent = "请先添加或选择一个直播间";
      $("roomTitle").textContent = "支持多房间后台 24 小时并发监控、定时启停、精准音浪与送礼人数统计及 FFmpeg 无损录制";
      $("roomRuleLine").classList.add("hidden");
      $("roomStartStopBtn").disabled = true;
      $("roomRecordBtn").disabled = true;
      $("roomEditTaskBtn").disabled = true;
      if ($("roomSvJumpBtn")) $("roomSvJumpBtn").disabled = true;
      if ($("roomDeleteBtn")) $("roomDeleteBtn").disabled = true;
      if ($("roomFollowerBadge")) $("roomFollowerBadge").classList.add("hidden");
      if ($("roomRankBadges")) $("roomRankBadges").innerHTML = "";
      $("recStatusPill").classList.add("hidden");
      renderStats({});
      renderPkDashboard(null);
      renderEcomDashboard(null);
      renderDeepInsights(null);
      return;
    }

    dot.className = `status-dot ${a.status || "idle"}`;
    $("statusText").textContent = a.status_message || STATUS_LABELS[a.status] || "运行中";
    $("roomBadge").textContent = STATUS_LABELS[a.status] || a.status;
    $("roomBadge").className = `badge ${a.status === "connected" ? "badge-success" : a.status === "error" ? "badge-danger" : "badge-warm"}`;
    $("roomAnchor").textContent = a.room?.anchor_name || a.task?.alias || `直播间 ${a.live_id}`;
    $("roomTitle").textContent = a.room?.room_title || `房间号 ${a.live_id}`;

    // Schedule / Rule summary line
    const rules = [];
    if (a.task?.schedule_enabled) {
      rules.push(`定时(北京时间)：${a.task.schedule_start}~${a.task.schedule_end || "下播止"}${a.task.schedule_daily ? " (每日)" : " (单次)"}`);
    }
    if (a.task?.offline_stop_minutes > 0) rules.push(`下播 ${a.task.offline_stop_minutes} 分钟自动停`);
    if (a.task?.auto_record) rules.push(`开播自动录制(${a.task.record_format?.toUpperCase() || "MP4"})`);
    if (rules.length) {
      $("roomRuleLine").textContent = "后台规则：" + rules.join(" · ");
      $("roomRuleLine").classList.remove("hidden");
    } else {
      $("roomRuleLine").classList.add("hidden");
    }

    const startBtn = $("roomStartStopBtn");
    startBtn.disabled = false;
    startBtn.textContent = a.running ? "停止监控" : "启动监控";
    startBtn.className = a.running ? "btn btn-secondary btn-sm" : "btn btn-primary btn-sm";

    const recBtn = $("roomRecordBtn");
    const isRec = Boolean(a.recording?.recording);
    const isFin = Boolean(a.recording?.finalizing);
    if (state._lastRecState !== undefined && state._lastRecState !== isRec && state.activeView === "recordings") {
      loadRecordings();
    }
    state._lastRecState = isRec;
    recBtn.disabled = isFin || (!isRec && !a.has_stream);
    recBtn.textContent = isFin ? "封装中..." : (isRec ? "停止录制" : "开始录制");
    recBtn.className = isRec ? "btn btn-danger-active btn-sm" : "btn btn-outline-danger btn-sm";

    $("roomEditTaskBtn").disabled = false;
    const plat = getRoomPlatform(a);
    const isNonDy = plat !== "douyin";
    if ($("roomSvJumpBtn")) {
      $("roomSvJumpBtn").disabled = isNonDy;
      $("roomSvJumpBtn").title = isNonDy ? "非抖音直播间暂不支持抖音短视频画像" : "一键分析该主播的短视频与受众画像";
    }
    if ($("roomDeleteBtn")) $("roomDeleteBtn").disabled = false;
    $("roomAnchor").textContent = `${platformPrefixText(a)}${a.room?.anchor_name || a.task?.alias || `直播间 ${a.live_id}`}`;
    // If YouTube live is connected without stream URL due to datacenter LOGIN_REQUIRED, allow clicking Record to show clear guidance!
    if (plat === "youtube" && !isRec && !isFin && !a.has_stream && a.status === "connected" && a.stream_hint) {
      recBtn.disabled = false;
      recBtn.title = a.stream_hint;
    } else {
      recBtn.title = "";
    }

    // P0.1 Official Live Rankings & P0.2 Exact Anchor Followers on Room Banner
    const an = a.analytics || {};
    const rkBox = $("roomRankBadges");
    if (rkBox) {
      const rks = an.rankings || [];
      rkBox.innerHTML = rks.slice(0, 3).map((r) => `<span class="rank-chip">🏆 ${escapeHtml(r.label)}</span>`).join("");
    }
    const fBadge = $("roomFollowerBadge");
    if (fBadge) {
      const drv = an.derived || {};
      if (drv.current_followers > 0 || drv.net_follower_gain > 0) {
        const totStr = drv.current_followers > 0 ? `粉丝 ${formatCompact(drv.current_followers)}` : "本场涨粉";
        const gainStr = drv.net_follower_gain > 0 ? ` (+${drv.net_follower_gain.toLocaleString("zh-CN")})` : "";
        fBadge.textContent = `${totStr}${gainStr}`;
        fBadge.classList.remove("hidden");
      } else {
        fBadge.classList.add("hidden");
      }
    }

    const recPill = $("recStatusPill");
    if (isRec) {
      recPill.textContent = `● REC ${formatDuration(a.recording.duration_sec)} · ${a.recording.size_str || "0 B"}`;
      recPill.classList.remove("hidden");
    } else {
      recPill.classList.add("hidden");
    }

    renderStats(a.stats || {});
    renderPkDashboard(a.pk || null);
    renderEcomDashboard(a.ecom || null);
    renderDeepInsights(an);
  }

  function formatYuan(v) {
    const n = Number(v || 0);
    if (n >= 100000000) return `¥${(n / 100000000).toFixed(2)}亿`;
    if (n >= 10000) return `¥${(n / 10000).toFixed(2)}万`;
    return `¥${n.toLocaleString("zh-CN", { minimumFractionDigits: n > 0 && n < 100 ? 2 : 1, maximumFractionDigits: 2 })}`;
  }

  function renderEcomProductsRowsHtml(products, emptyMsg) {
    if (!products || !products.length) {
      return `<tr><td colspan="8" class="empty-mini">${escapeHtml(emptyMsg || "暂无小黄车商品记录")}</td></tr>`;
    }
    return products
      .map((p) => {
        const price = Number(p.price || 0);
        const reg = Number(p.regular_price || 0);
        const sTot = Number(p.sales_total || 0);
        const sDelta = Number(p.session_sales_delta || 0);
        const sGmv = Number(p.session_gmv || 0);
        const stBadge = p.is_explaining
          ? `<span class="badge badge-danger">● 讲解中</span>`
          : p.sold_out
            ? `<span class="badge badge-neutral">已抢光</span>`
            : `<span class="badge badge-success">在售</span>`;
        const thumb = p.cover
          ? `<img class="ecom-thumb" src="${escapeHtml(safeImgUrl(p.cover))}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'" />`
          : `<div class="ecom-thumb"></div>`;
        const titleHtml = p.detail_url
          ? `<a href="${escapeHtml(p.detail_url)}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none" class="ecom-prod-title">${escapeHtml(p.title)}</a>`
          : `<div class="ecom-prod-title">${escapeHtml(p.title)}</div>`;
        const analyzeKey = p.detail_url || p.product_id || p.promotion_id || p.title || "";
        const analyzeBtn = analyzeKey
          ? `<button class="btn btn-ghost btn-xxs" data-prod-analyze="${escapeHtml(analyzeKey)}" data-prod-pid="${escapeHtml(p.product_id || p.promotion_id || "")}" data-prod-title="${escapeHtml(p.title || "")}" data-prod-price="${price}" data-prod-reg="${reg}" data-prod-sales="${sTot}" data-prod-cover="${escapeHtml(p.cover || "")}" style="margin-top:3px">🔍 商品分析</button>`
          : "";
        const tags = [];
        if (p.campaign_label) tags.push(`<span class="ptag">${escapeHtml(p.campaign_label)}</span>`);
        if (Number(p.add_cart_count || 0) > 0) tags.push(`<span class="ptag ptag-green">加购 ${formatCompact(p.add_cart_count)}</span>`);
        (p.benefit_tags || []).slice(0, 2).forEach((t) => tags.push(`<span class="ptag">${escapeHtml(t)}</span>`));
        (p.sell_points || []).filter((s) => !s.includes("加购")).slice(0, 2).forEach((s) => tags.push(`<span class="ptag ptag-muted">${escapeHtml(s)}</span>`));
        const tagsHtml = tags.length ? `<div class="promo-tags-row">${tags.join("")}</div>` : "";
        return `
        <tr class="${p.is_explaining ? "pk-row-live" : ""}">
          <td class="mono-text"><strong>${p.index > 0 ? "#" + p.index : "-"}</strong></td>
          <td>
            <div class="ecom-prod-cell">
              ${thumb}
              <div style="min-width:0">
                ${titleHtml}
                ${p.elastic_title ? `<div class="sub-text">${escapeHtml(p.elastic_title)}</div>` : ""}
                ${tagsHtml}
                ${analyzeBtn}
              </div>
            </div>
          </td>
          <td class="mono-text" style="text-align:right;white-space:nowrap">
            <button type="button" class="ecom-price-edit-btn ${price > 0 ? "" : "empty"}" data-edit-price-pid="${escapeHtml(p.promotion_id || p.product_id || "")}" data-edit-price-cur="${price}" data-edit-price-reg="${reg}" data-edit-price-title="${escapeHtml(p.title || "")}" title="点击手动补录或校准单价以自动估算 GMV">
              ${price > 0 ? "¥" + price.toFixed(2) : "填价 ✎"}
            </button>
            ${reg > price && reg > 0 ? `<div class="ecom-reg-price">¥${reg.toFixed(2)}</div>` : ""}
          </td>
          <td>${stBadge}</td>
          <td class="mono-text" style="text-align:right">${sTot > 0 ? sTot.toLocaleString("zh-CN") + " 件" : "-"}</td>
          <td class="mono-text ${sDelta > 0 ? "pk-diff-pos" : ""}" style="text-align:right">${sDelta > 0 ? "+" + sDelta.toLocaleString("zh-CN") : "0"}</td>
          <td class="mono-text text-accent" style="text-align:right;font-weight:600">${sGmv > 0 ? formatYuan(sGmv) : "-"}</td>
          <td class="mono-text" style="text-align:right">${Number(p.explain_count || 0)} 次</td>
        </tr>`;
      })
      .join("");
  }

  function renderEcomDashboard(ecom) {
    const d = ecom || {
      has_cart: false, cart_total: 0, tracked_count: 0, sold_out_count: 0, need_login_cookie: false,
      explaining: null, session_sales_units: 0, session_est_gmv: 0, observed_total_sales: 0,
      observed_total_gmv: 0, products: [],
    };
    const products = d.products || [];
    const hasCart = Boolean(d.has_cart || products.length > 0);
    const exp = d.explaining;

    const badge = $("ecomStatusBadge");
    const isLife = Boolean(d.is_local_life);
    if (exp) {
      badge.textContent = isLife ? "● 本地生活团购热推中" : "● 正在讲解卖货";
      badge.className = "badge badge-danger";
    } else if (isLife) {
      badge.textContent = "🎟 已挂本地生活团购";
      badge.className = "badge badge-success";
    } else if (hasCart) {
      badge.textContent = `已挂小黄车`;
      badge.className = "badge badge-success";
    } else {
      badge.textContent = "未挂小黄车";
      badge.className = "badge badge-neutral";
    }

    $("ecomSummaryPill").textContent = hasCart
      ? `${isLife ? "团购 " : ""}${d.cart_total || products.length} 商品 · 本场 +${formatCompact(d.session_sales_units || 0)} 件 · ${formatYuan(d.session_est_gmv || 0)}`
      : "当前直播间未检测到小黄车或本地生活团购";
    if ($("cnt-ecom")) $("cnt-ecom").textContent = formatCompact(d.session_sales_units || d.cart_total || 0);
    if ($("mwbEcomCnt")) {
      $("mwbEcomCnt").textContent = formatCompact(d.cart_total || products.length || 0);
      $("mwbEcomCnt").classList.toggle("live-pulse", Boolean(exp));
    }

    $("ecomLoginTip").classList.toggle("hidden", !(d.need_login_cookie && hasCart));
    if ($("ecomLocalLifeNote")) $("ecomLocalLifeNote").classList.toggle("hidden", !isLife);
    $("ecomKpiStrip").classList.toggle("hidden", !hasCart);

    if (hasCart) {
      $("ecomKpiTotal").textContent = `${d.cart_total || products.length} 件${d.sold_out_count > 0 ? ` (售罄 ${d.sold_out_count})` : ""}`;
      $("ecomKpiSessionSales").textContent = `+${Number(d.session_sales_units || 0).toLocaleString("zh-CN")} 件`;
      $("ecomKpiSessionGmv").textContent = formatYuan(d.session_est_gmv || 0);
      $("ecomKpiObserved").textContent = `${formatCompact(d.observed_total_sales || 0)} 件 · ${formatYuan(d.observed_total_gmv || 0)}`;
    }

    $("ecomExplainBox").classList.toggle("hidden", !exp);
    if (exp) {
      const cov = $("ecomExplainCover");
      const nextSrc = safeImgUrl(exp.cover || "");
      if (cov.getAttribute("data-raw-src") !== (exp.cover || "")) {
        cov.setAttribute("data-raw-src", exp.cover || "");
        cov.style.visibility = "";
        cov.src = nextSrc;
      }
      cov.classList.toggle("hidden", !exp.cover);
      $("ecomExplainIndex").textContent = exp.index > 0 ? `#${exp.index}` : "讲解中";
      const hdr = $("ecomExplainHeader");
      if (exp.price_header) { hdr.textContent = exp.price_header; hdr.classList.remove("hidden"); }
      else hdr.classList.add("hidden");
      const lnk = $("ecomExplainLink");
      if (exp.detail_url) { lnk.href = exp.detail_url; lnk.classList.remove("hidden"); }
      else lnk.classList.add("hidden");
      $("ecomExplainTitle").textContent = exp.title || "-";
      $("ecomExplainElastic").textContent = exp.elastic_title || (exp.buy_intention > 0 ? `当前购买意向 ${exp.buy_intention} 人` : "");
      $("ecomExplainPrice").textContent = exp.price > 0 ? `¥${Number(exp.price).toFixed(2)}` : (isLife ? "App内见价（下方可填价）" : "售价待同步");
      const rp = $("ecomExplainRegPrice");
      if (exp.regular_price > exp.price && exp.regular_price > 0) {
        rp.textContent = `¥${Number(exp.regular_price).toFixed(2)}`;
        rp.classList.remove("hidden");
      } else rp.classList.add("hidden");
      $("ecomExplainSales").textContent = `已售 ${Number(exp.sales_total || 0).toLocaleString("zh-CN")} 件`;
      $("ecomExplainDelta").textContent = `本场 +${Number(exp.session_sales_delta || 0).toLocaleString("zh-CN")} 件`;
      $("ecomExplainGmv").textContent = `本场约 ${formatYuan(exp.session_gmv || 0)}`;
    }

    // Categories strip
    const catsRow = $("ecomCategoriesRow");
    if (catsRow) {
      const cats = d.categories || [];
      if (hasCart && cats.length) {
        catsRow.innerHTML = `<span class="sub-text" style="font-size:11.5px">货盘类目：</span>` + cats.slice(0, 12).map((c) => `<span class="cat-pill">${escapeHtml(c.name)}</span>`).join("");
        catsRow.classList.remove("hidden");
      } else {
        catsRow.classList.add("hidden");
      }
    }

    $("ecomProductsWrap").classList.toggle("hidden", !state.ecomListOpen);
    $("toggleEcomListBtn").textContent = state.ecomListOpen
      ? `收起橱窗 ▴`
      : `展开商品橱窗 (${products.length}) ▾`;

    if (state.ecomListOpen) {
      const kw = (state.ecomSearch || "").trim().toLowerCase();
      const flt = state.ecomFilter || "all";
      const showSegs = flt === "segments";
      if ($("ecomProductsTableWrap")) $("ecomProductsTableWrap").classList.toggle("hidden", showSegs);
      if ($("ecomSegmentsWrap")) $("ecomSegmentsWrap").classList.toggle("hidden", !showSegs);
      // Do NOT include d.last_sync_at in ecomSig (it changes every second on active rooms and resets scroll!)
      const ecomSig = `${state.activeRoomId}|${flt}|${kw}|${exp?.promotion_id || ""}|${(d.explain_segments || []).length}|` + products.slice(0, 100).map((p) =>
        `${p.promotion_id}:${p.price}:${p.regular_price}:${p.sales_total}:${p.session_sales_delta}:${p.is_explaining ? 1 : 0}:${p.sold_out ? 1 : 0}:${(p.title || "").slice(0, 12)}`
      ).join(",");
      if (ecomSig !== state._sigs.ecom) {
        state._sigs.ecom = ecomSig;
        const wrapEl = $("ecomProductsTableWrap");
        const prevScroll = wrapEl ? wrapEl.scrollTop : 0;
        if (showSegs) {
          const segs = d.explain_segments || [];
          $("ecomSegmentsBody").innerHTML = !segs.length
            ? `<tr><td colspan="7" class="empty-mini">暂无商品讲解切片记录（主播切换讲解商品后自动记录每段时长与转化）</td></tr>`
            : segs.map((s) => `
              <tr class="${s.is_active ? "pk-row-live" : ""}">
                <td class="mono-text">${escapeHtml(s.start_str || "-")} ~ ${escapeHtml(s.end_str || "-")}</td>
                <td><strong>${s.index > 0 ? "#" + s.index + " " : ""}${escapeHtml(s.title || "-")}</strong><div class="sub-text">¥${Number(s.price || 0).toFixed(2)}</div></td>
                <td class="mono-text" style="text-align:right">${formatMinSec(s.duration_sec || 0)}</td>
                <td class="mono-text" style="text-align:right">${formatCompact(s.viewers_avg || 0)} / ${formatCompact(s.viewers_peak || 0)}</td>
                <td class="mono-text ${s.sales_delta > 0 ? "pk-diff-pos" : ""}" style="text-align:right">${s.sales_delta > 0 ? "+" + s.sales_delta : "0"} 件</td>
                <td class="mono-text text-accent" style="text-align:right;font-weight:600">${s.gmv_delta > 0 ? formatYuan(s.gmv_delta) : "-"}</td>
                <td class="mono-text" style="text-align:right">${s.gmv_per_min > 0 ? formatYuan(s.gmv_per_min) + "/分" : "-"}</td>
              </tr>`).join("");
        } else {
          const filtered = products.filter((p) => {
            if (flt === "hot" && !(p.sales_total > 0 || p.session_sales_delta > 0 || p.is_explaining)) return false;
            if (flt === "instock" && p.sold_out) return false;
            if (flt === "soldout" && !p.sold_out) return false;
            if (kw) {
              const t = `${p.title || ""} ${p.elastic_title || ""} ${(p.sell_points || []).join(" ")}`.toLowerCase();
              if (!t.includes(kw)) return false;
            }
            return true;
          });
          $("ecomProductsBody").innerHTML = renderEcomProductsRowsHtml(filtered, isLife ? "暂无捕获到的本地生活团购商品（等待实时团购卖点推送）" : "暂无匹配的小黄车商品");
          if (wrapEl && prevScroll > 0) wrapEl.scrollTop = prevScroll;
        }
      }
    }
  }

  // ---------- P0+P1+P2 Deep Live Insights Rendering ----------

  function renderHbarRows(list, emptyMsg) {
    if (!list || !list.length) return `<div class="empty-mini">${escapeHtml(emptyMsg || "等待样本数据...")}</div>`;
    const maxPct = Math.max(10, ...list.map((x) => Number(x.pct || 0)));
    return list
      .map((x) => {
        const w = Math.max(2, Math.min(100, (Number(x.pct || 0) / maxPct) * 100));
        return `
        <div class="hbar-row" title="${escapeHtml(x.label)}：${x.count} (${x.pct}%)">
          <span class="hbar-lbl">${escapeHtml(x.label)}</span>
          <div class="hbar-track"><div class="hbar-fill" style="width:${w.toFixed(1)}%"></div></div>
          <span class="hbar-val">${Number(x.pct || 0).toFixed(1)}%</span>
        </div>`;
      })
      .join("");
  }

  function renderDeepInsights(an) {
    const d = an || {};
    const drv = d.derived || {};
    const lot = d.lotteries || { active: null, history: [], total_count: 0 };
    const pt = d.portrait || {};
    const nlp = d.barrage_nlp || {};
    const gl = d.group_live || { active: false, members: [] };
    const tline = d.timeline_events || [];

    // Derived Business KPI Strip
    if ($("dkStay")) $("dkStay").textContent = drv.avg_stay_sec > 0 ? formatMinSec(drv.avg_stay_sec) : "-";
    if ($("dkInteract")) $("dkInteract").textContent = `${Number(drv.interaction_rate || 0).toFixed(2)}%`;
    if ($("dkFollow")) {
      $("dkFollow").textContent = `+${Number(drv.net_follower_gain || 0).toLocaleString("zh-CN")} · ${Number(drv.follow_rate || 0).toFixed(2)}%`;
      const srcTip = drv.follower_source === "authoritative"
        ? `权威总粉差值：${Number(drv.initial_followers || 0).toLocaleString("zh-CN")} → ${Number(drv.current_followers || 0).toLocaleString("zh-CN")}（去重关注事件 ${Number(drv.gross_follow_events || 0).toLocaleString("zh-CN")} 人）`
        : `基于去重关注事件统计（${Number(drv.gross_follow_events || 0).toLocaleString("zh-CN")} 人，等待官方总粉丝数校准）`;
      $("dkFollow").title = srcTip;
    }
    if ($("dkGpm")) $("dkGpm").textContent = drv.gpm > 0 ? formatYuan(drv.gpm) : "¥0.0";
    if ($("dkUv")) $("dkUv").textContent = `¥${Number(drv.uv_value || 0).toFixed(2)}`;
    if ($("dkLottery")) {
      $("dkLottery").textContent = lot.active
        ? `● 进行中 (${lot.active.candidates || 0}人)`
        : `${lot.total_count || 0} 场`;
    }

    if ($("insightSamplePill")) {
      $("insightSamplePill").textContent = `观测 ${Number(pt.total_observed_users || 0).toLocaleString("zh-CN")} 人 · 画像抽样 ${pt.sampled_profiles || 0} 人`;
    }
    if ($("insightNegAlertPill")) {
      const nc = Number(nlp.negative_alert_count || 0);
      $("insightNegAlertPill").textContent = `负评预警 ${nc}`;
      $("insightNegAlertPill").classList.toggle("hidden", nc <= 0);
    }
    if ($("insightGroupLivePill")) {
      $("insightGroupLivePill").classList.toggle("hidden", !gl.active);
    }

    const body = $("deepInsightsBody");
    if (!body) return;
    body.classList.toggle("hidden", !state.insightsOpen);
    if ($("toggleInsightsBtn")) $("toggleInsightsBtn").textContent = state.insightsOpen ? "收起 ▴" : "展开 ▾";
    if (!state.insightsOpen) return;

    const tab = state.insightTab || "portrait";
    ["portrait", "barrage", "lottery", "timeline"].forEach((k) => {
      const p = $("insPane" + k.charAt(0).toUpperCase() + k.slice(1));
      if (p) p.classList.toggle("hidden", k !== tab);
    });

    if (tab === "portrait") {
      const g = pt.gender || {};
      const fp = Number(g.female_pct || 0);
      const mp = Number(g.male_pct || 0);
      $("ptGenderMeta").textContent = g.known_total > 0 ? `有效 ${g.known_total} 人` : "等待识别";
      $("ptGenderBar").innerHTML = g.known_total > 0
        ? `<div class="sb-f" style="width:${fp}%"></div><div class="sb-m" style="width:${mp}%"></div>`
        : `<div class="sb-f" style="width:50%;opacity:.25"></div><div class="sb-m" style="width:50%;opacity:.25"></div>`;
      $("ptGenderLegend").innerHTML = `<span>女 ${fp.toFixed(1)}% (${g.female || 0})</span><span>男 ${mp.toFixed(1)}% (${g.male || 0})</span>`;

      const fs = pt.fan_status || {};
      const op = Number(fs.old_fan_pct || 0);
      const np = Number(fs.new_viewer_pct || 0);
      $("ptFanMeta").textContent = fs.total > 0 ? `样本 ${fs.total} 人` : "等待识别";
      $("ptFanBar").innerHTML = fs.total > 0
        ? `<div class="sb-old" style="width:${op}%"></div><div class="sb-new" style="width:${np}%"></div>`
        : `<div class="sb-old" style="width:50%;opacity:.25"></div><div class="sb-new" style="width:50%;opacity:.25"></div>`;
      $("ptFanLegend").innerHTML = `<span>老粉 ${op.toFixed(1)}% (${fs.old_fan || 0})</span><span>新客 ${np.toFixed(1)}% (${fs.new_viewer || 0})</span>`;

      $("ptAppsList").innerHTML = renderHbarRows(pt.apps || [], "等待客户端 App 标识...");
      const ap = pt.apple_signal || {};
      $("ptAppleNote").textContent = ap.sampled > 0
        ? `Apple ID 绑定占比：${ap.pct}% (${ap.bound}/${ap.sampled}) · 抖音不向第三方暴露具体手机机型与系统版本`
        : "后台礼貌抽样主页后显示 Apple ID 绑定比例（抖音不公开手机具体系统型号）";

      $("ptPayGradeList").innerHTML = renderHbarRows(pt.pay_grades || [], "等待财富等级数据...");
      $("ptAgeMeta").textContent = `有效年龄 ${pt.age_valid_total || 0} / 抽样 ${pt.sampled_profiles || 0} 人`;
      $("ptAgeList").innerHTML = renderHbarRows((pt.ages || []).filter((x) => x.count > 0), "正在后台低频抽样活跃观众年龄...");
      $("ptRegionMeta").textContent = `有效地域 ${pt.region_valid_total || 0} 人`;
      $("ptRegionList").innerHTML = renderHbarRows(pt.regions || [], "正在后台抽样活跃观众地域...");

      const kols = pt.kol_arrivals || [];
      $("ptKolList").innerHTML = !kols.length
        ? `<div class="empty-mini">等待万粉以上达人进入或互动...</div>`
        : kols.map((k) => `
          <div class="mini-feed-item">
            <div class="mf-meta"><strong>${escapeHtml(k.nickname)}</strong><span class="mono-text">${escapeHtml(k.time_str)} · ${escapeHtml(k.action)}</span></div>
            <div class="sub-text">粉丝 <strong class="text-accent">${formatCompact(k.follower_count)}</strong>${k.pay_level > 0 ? ` · Lv.${k.pay_level}` : ""}</div>
          </div>`).join("");
    } else if (tab === "barrage") {
      $("nlpBuyIntentPill").textContent = `下单意愿信号 ${nlp.purchase_intent_count || 0} 条`;
      const words = nlp.top_words || [];
      const hots = new Set((nlp.hot_chats || []).map((x) => x.content));
      $("nlpWordCloud").innerHTML = !words.length
        ? `<div class="empty-mini">等待弹幕语义提取...</div>`
        : words.map((w, i) => `<span class="wchip ${i < 5 || hots.has(w.word) ? "hot" : ""}">${escapeHtml(w.word)}<small>${w.count}</small></span>`).join("");

      const feats = [
        ...(nlp.featured_comments || []).map((x) => ({ tag: x.scene || "精选", nick: x.nickname, text: x.content, meta: x.time_str })),
        ...(nlp.top_liked_chats || []).map((x) => ({ tag: `👍${x.likes}`, nick: x.nickname, text: x.content, meta: x.time_str })),
      ].slice(0, 14);
      $("nlpFeaturedList").innerHTML = !feats.length
        ? `<div class="empty-mini">暂无官方精选评论或高赞弹幕</div>`
        : feats.map((f) => `<div class="mini-feed-item"><div class="mf-meta"><span class="badge badge-warm">${escapeHtml(f.tag)}</span><span>${escapeHtml(f.nick)} · ${escapeHtml(f.meta || "")}</span></div><div>${escapeHtml(f.text)}</div></div>`).join("");

      $("nlpPresaleTotal").textContent = `共 ${nlp.presale_total || 0} 条`;
      $("nlpPresaleBars").innerHTML = renderHbarRows((nlp.presale_categories || []).map((x) => ({ label: x.category, count: x.count, pct: x.pct })), "暂无购前提问");
      const ps = nlp.presale_samples || [];
      $("nlpPresaleSamples").innerHTML = ps.slice(0, 8).map((s) => `<div class="mini-feed-item"><div class="mf-meta"><span class="badge badge-neutral">${escapeHtml(s.category)}</span><span>${escapeHtml(s.nickname)} · ${escapeHtml(s.time_str)}</span></div><div>${escapeHtml(s.content)}</div></div>`).join("");

      $("nlpNegTotal").textContent = `${nlp.negative_alert_count || 0} 条`;
      const negs = nlp.negative_alerts || [];
      $("nlpNegList").innerHTML = !negs.length
        ? `<div class="empty-mini">当前舆情平稳，无卡顿/负评异常告警</div>`
        : negs.map((n) => `<div class="mini-feed-item" style="border-color:rgba(196,69,54,0.35)"><div class="mf-meta"><strong class="text-danger">${escapeHtml(n.nickname)}</strong><span>${escapeHtml(n.time_str)}</span></div><div>${escapeHtml(n.content)}</div></div>`).join("");
    } else if (tab === "lottery") {
      const act = lot.active;
      const box = $("lotteryActiveBox");
      if (act) {
        box.innerHTML = `
          <div>
            <div class="head-inline"><span class="badge badge-danger">● 福袋进行中</span><strong>${escapeHtml(act.award_name || "直播间福袋")}</strong></div>
            <div class="sub-text" style="margin-top:4px">开始 ${escapeHtml(act.start_str || "")} · 起始在线 ${Number(act.viewers_start || 0).toLocaleString("zh-CN")} · 期间峰值 ${Number(act.viewers_peak || 0).toLocaleString("zh-CN")}（拉流 ${act.viewer_lift >= 0 ? "+" : ""}${act.viewer_lift || 0}）</div>
          </div>
          <div class="head-inline">
            <span class="badge badge-warm">实时参与 ${Number(act.candidates || 0).toLocaleString("zh-CN")} 人</span>
            <span class="badge badge-neutral">中奖 ${act.lucky_count || 0} 人</span>
            <span class="badge badge-success mono-text">剩余 ${formatMinSec(act.remain_sec || 0)}</span>
          </div>`;
        box.classList.remove("hidden");
      } else {
        box.classList.add("hidden");
      }
      const hist = lot.history || [];
      $("lotteryHistoryBody").innerHTML = !hist.length
        ? `<tr><td colspan="8" class="empty-mini">暂未监测到本场福袋发放（WRDS 实时监听中）</td></tr>`
        : hist.map((h) => `
          <tr>
            <td class="mono-text">${escapeHtml(h.start_str || "-")}</td>
            <td><strong>${escapeHtml(h.award_name || "福袋")}</strong></td>
            <td class="mono-text" style="text-align:right">${Number(h.candidates || 0).toLocaleString("zh-CN")}</td>
            <td class="mono-text" style="text-align:right">${Number(h.winners_count || h.lucky_count || 0)}</td>
            <td class="mono-text" style="text-align:right">${Number(h.viewers_start || 0).toLocaleString("zh-CN")}</td>
            <td class="mono-text" style="text-align:right">${Number(h.viewers_peak || 0).toLocaleString("zh-CN")}</td>
            <td class="mono-text ${h.viewer_lift > 0 ? "pk-diff-pos" : ""}" style="text-align:right">${h.viewer_lift >= 0 ? "+" : ""}${Number(h.viewer_lift || 0)}</td>
            <td><span class="badge badge-neutral">已开奖</span></td>
          </tr>`).join("");
    } else if (tab === "timeline") {
      $("insTimelineList").innerHTML = !tline.length
        ? `<div class="empty-mini">等待关键运营节奏节点（切品、福袋、PK、冲榜、在线飙升、高额礼物）...</div>`
        : [...tline].reverse().map((ev) => `
          <div class="mini-feed-item">
            <div class="mf-meta"><strong>${escapeHtml(ev.label)}</strong><span class="mono-text">${escapeHtml(ev.time_str)} · 在线 ${formatCompact(ev.viewers || 0)}</span></div>
            <div class="sub-text">${escapeHtml(ev.detail || "")}</div>
          </div>`).join("");

      $("groupLiveMeta").textContent = gl.active ? `最近更新 ${gl.updated_at}` : "团播间自动激活";
      const gmembers = gl.members || [];
      $("groupLiveBody").innerHTML = !gmembers.length
        ? `<tr><td colspan="3" class="empty-mini">当前房间非团播模式或暂未收到团员分值推送</td></tr>`
        : gmembers.map((m) => `
          <tr>
            <td class="mono-text"><strong>#${m.rank}</strong></td>
            <td><strong>${escapeHtml(m.nickname)}</strong></td>
            <td class="mono-text text-accent" style="text-align:right;font-weight:700">${Number(m.score || 0).toLocaleString("zh-CN")}</td>
          </tr>`).join("");
    }
  }

  function formatMinSec(sec) {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function renderPkRowsHtml(matches, emptyMsg) {
    if (!matches || !matches.length) {
      return `<tr><td colspan="9" class="empty-mini">${escapeHtml(emptyMsg || "暂无 PK 场次记录")}</td></tr>`;
    }
    return matches
      .map((m) => {
        const ss = Number(m.self_score || 0);
        const os = Number(m.opponent_score || 0);
        const diff = ss - os;
        const diffCls = diff > 0 ? "pk-diff-pos" : diff < 0 ? "pk-diff-neg" : "";
        const diffTxt = diff > 0 ? `+${diff.toLocaleString("zh-CN")}` : diff.toLocaleString("zh-CN");
        const isLive = m.status === "active" || m.status === "punish";
        let badge = `<span class="badge badge-neutral">平局</span>`;
        if (m.status === "active") badge = `<span class="badge badge-danger">● PK 进行中</span>`;
        else if (m.status === "punish") badge = `<span class="badge badge-warm">惩罚阶段</span>`;
        else if (m.result === "win") badge = `<span class="badge badge-success">胜</span>`;
        else if (m.result === "lose") badge = `<span class="badge badge-danger">负</span>`;

        const oppTipParts = [];
        if (m.opponent_display_id) oppTipParts.push(`抖音号: ${m.opponent_display_id}`);
        if (m.opponent_id) oppTipParts.push(`UID: ${m.opponent_id}`);
        const oppTip = oppTipParts.join(" · ");
        const isTeamBattle = String(m.mode_label || "").includes("团战");
        let multiDetail = "";
        if (Array.isArray(m.participants) && m.participants.length > 2) {
          if (isTeamBattle) {
            const selfParts = m.participants.filter((p) => p.team_side === "self" || (!p.team_side && p.is_self));
            const oppParts = m.participants.filter((p) => !(p.team_side === "self" || (!p.team_side && p.is_self)));
            const selfStr = selfParts.map((p) => `${escapeHtml(p.nickname)}:${Number(p.score || 0).toLocaleString("zh-CN")}`).join(" + ");
            const oppStr = oppParts.map((p) => `${escapeHtml(p.nickname)}:${Number(p.score || 0).toLocaleString("zh-CN")}`).join(" + ");
            multiDetail = `<div class="sub-text">[我方] ${selfStr} 🆚 [对方] ${oppStr}</div>`;
          } else {
            multiDetail = `<div class="sub-text">${m.participants.map((p) => `${escapeHtml(p.nickname)}:${Number(p.score || 0).toLocaleString("zh-CN")}`).join(" · ")}</div>`;
          }
        } else if (m.theme) {
          multiDetail = `<div class="sub-text">${escapeHtml(m.theme)}</div>`;
        } else if (m.opponent_display_id) {
          multiDetail = `<div class="sub-text mono-text">抖音号: ${escapeHtml(m.opponent_display_id)}</div>`;
        }
        const selfDisp = m.self_team_label || m.anchor_name || "我方";
        const endSub = m.ended_at ? `<div class="sub-text mono-text">止 ${escapeHtml(m.ended_at.slice(11))}</div>` : "";
        const topSelf = Array.isArray(m.top_self_contributors) ? m.top_self_contributors : [];
        let contribPreview = "";
        if (Number(m.matched_contributor_score || 0) > 0) {
          const mSideLbl = m.matched_contributor_side === "opp" ? "对方" : "我方";
          const mGifts = m.matched_contributor_gifts ? ` · ${escapeHtml(m.matched_contributor_gifts)}` : "";
          contribPreview += `<span class="pk-cchip match-hi">🎯 ${escapeHtml(m.matched_contributor_name || "")}(${mSideLbl}) <strong>+${Number(m.matched_contributor_score).toLocaleString("zh-CN")}</strong>${mGifts}</span>`;
        }
        if (topSelf.length) {
          contribPreview += topSelf
            .map((c, idx) => `<span class="pk-cchip">${idx === 0 ? "👑" : `#${idx + 1}`} ${escapeHtml(c.nickname)}<strong>${formatCompact(c.score)}</strong></span>`)
            .join("");
        }
        const contribHtml = contribPreview ? `<div class="pk-contrib-chips">${contribPreview}</div>` : "";
        const cCount = Number(m.contributor_count || 0);
        const detLbl = cCount > 0 ? `上分明细(${cCount})` : "上分明细";
        const detBtn = `<button class="btn btn-secondary btn-xxs" data-pk-detail-id="${Number(m.id || 0)}" data-pk-detail-lid="${escapeHtml(m.live_id || state.activeRoomId || "")}" data-pk-detail-bid="${escapeHtml(m.battle_id || "")}">${detLbl}</button>`;
        const delBtn =
          !isLive && Number(m.id || 0) > 0
            ? `<button class="btn btn-outline-danger btn-xxs" data-del-pk="${m.id}">删除</button>`
            : "";
        return `
        <tr class="${isLive ? "pk-row-live" : ""}">
          <td>
            <strong class="mono-text">#${m.match_no || "-"}</strong>
            <div class="sub-text">${escapeHtml(m.mode_label || "1v1 PK")}</div>
          </td>
          <td class="mono-text">${escapeHtml(m.started_at_short || m.started_at || "-")}${endSub}</td>
          <td>
            <strong>${escapeHtml(selfDisp)}</strong>
            <span class="sub-text"> vs </span>
            <strong class="text-accent" title="${escapeHtml(oppTip)}">${escapeHtml(m.opponent_name || "未知对手")}</strong>
            ${multiDetail}
            ${contribHtml}
          </td>
          <td class="mono-text text-accent" style="text-align:right;font-weight:700">${ss.toLocaleString("zh-CN")}</td>
          <td class="mono-text" style="text-align:right;font-weight:600">${os.toLocaleString("zh-CN")}</td>
          <td class="mono-text ${diffCls}" style="text-align:right">${diffTxt}</td>
          <td>${badge}</td>
          <td class="mono-text" style="text-align:right">${formatMinSec(m.status === "active" ? m.elapsed_sec : m.duration_sec)}</td>
          <td style="text-align:right;white-space:nowrap">${detBtn} ${delBtn}</td>
        </tr>`;
      })
      .join("");
  }

  function wirePkDeleteButtons(containerEl, onDeleted) {
    if (!containerEl) return;
    containerEl.querySelectorAll("[data-pk-detail-id]").forEach((btn) => {
      btn.onclick = () => {
        openPkBattleDetail({
          pkId: Number(btn.dataset.pkDetailId || 0),
          liveId: btn.dataset.pkDetailLid || "",
          battleId: btn.dataset.pkDetailBid || "",
        });
      };
    });
    containerEl.querySelectorAll("[data-del-pk]").forEach((btn) => {
      btn.onclick = async () => {
        if (!confirm("确定永久删除这条 PK 对阵记录吗？")) return;
        try {
          const res = await apiDelete(`/api/pk_battles/${btn.dataset.delPk}`);
          showToast("已删除该条 PK 记录", "success");
          if (onDeleted) await onDeleted(res);
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });
  }

  async function openPkBattleDetail({ pkId = 0, liveId = "", battleId = "" } = {}) {
    try {
      let url = "";
      if (pkId > 0) {
        url = `/api/pk_battles/${encodeURIComponent(pkId)}/detail`;
      } else if (liveId && battleId) {
        url = `/api/rooms/${encodeURIComponent(liveId)}/pk_battle/${encodeURIComponent(battleId)}/detail`;
      } else {
        showToast("无法定位该场 PK 记录", "error");
        return;
      }
      const data = await apiGet(url);
      state.pkDetailData = data;
      state.pkDetailSearch = "";
      if ($("pkDetailSearchInput")) $("pkDetailSearchInput").value = "";
      const selfLen = (data.self_contributors || []).length;
      const oppLen = (data.opp_contributors || []).length;
      state.pkDetailSide = selfLen > 0 ? "self" : (oppLen > 0 ? "opp" : "all");
      renderPkDetailModal();
      $("pkDetailModal").classList.remove("hidden");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderPkDetailModal() {
    const d = state.pkDetailData;
    if (!d || !d.battle) return;
    const b = d.battle;
    const selfList = d.self_contributors || [];
    const oppList = d.opp_contributors || [];
    const ss = Number(b.self_score || 0);
    const os = Number(b.opponent_score || 0);
    const diff = ss - os;

    $("pkDetailTitle").textContent = `⚔ 本场 PK 上分明细 · ${b.self_team_label || b.anchor_name}`;
    $("pkDetailSub").textContent = `${b.started_at || "-"} ${b.ended_at ? `~ ${b.ended_at.slice(11)}` : ""} · 已记录上分观众 ${d.total_contributors || 0} 人`;
    $("pkDetailModeBadge").textContent = b.mode_label || "1v1 PK";
    $("pkDetailSelfName").textContent = b.self_team_label || b.anchor_name || "我方";
    $("pkDetailSelfScore").textContent = ss.toLocaleString("zh-CN");
    $("pkDetailOppName").textContent = b.opponent_name || "对手";
    $("pkDetailOppScore").textContent = os.toLocaleString("zh-CN");
    $("pkDetailDiff").textContent = `分差 ${diff > 0 ? "+" : ""}${diff.toLocaleString("zh-CN")}`;
    $("pkDetailDurText").textContent = `时长 ${formatMinSec(b.duration_sec || 0)}`;

    const resBadge = $("pkDetailResBadge");
    if (b.status === "active") { resBadge.textContent = "● 进行中"; resBadge.className = "badge badge-danger"; }
    else if (b.status === "punish") { resBadge.textContent = "惩罚阶段"; resBadge.className = "badge badge-warm"; }
    else if (b.result === "win") { resBadge.textContent = "我方胜"; resBadge.className = "badge badge-success"; }
    else if (b.result === "lose") { resBadge.textContent = "我方负"; resBadge.className = "badge badge-danger"; }
    else { resBadge.textContent = "平局"; resBadge.className = "badge badge-neutral"; }

    const tot = ss + os;
    const spct = tot > 0 ? Math.max(4, Math.min(96, (ss / tot) * 100)) : 50;
    $("pkDetailBarSelf").style.width = `${spct.toFixed(1)}%`;
    $("pkDetailBarOpp").style.width = `${(100 - spct).toFixed(1)}%`;

    const chips = $("pkDetailPartChips");
    const parts = b.participants || [];
    if (parts.length > 2) {
      const isTeam = String(b.mode_label || "").includes("团战");
      chips.innerHTML = parts
        .map((p) => {
          const isSelfSide = p.team_side === "self" || (!p.team_side && p.is_self);
          const tag = isTeam ? (isSelfSide ? "[我方] " : "[对方] ") : "";
          return `<span class="pk-pchip ${isSelfSide ? "self pk-chip-self" : "pk-chip-opp"}">${tag}${escapeHtml(p.nickname)}<strong>${Number(p.score || 0).toLocaleString("zh-CN")}</strong></span>`;
        })
        .join("");
      chips.classList.remove("hidden");
    } else {
      chips.classList.add("hidden");
    }

    $("pkDetailExportBtn").classList.toggle("hidden", !Number(b.id || 0));
    $("pkDetailTabSelf").textContent = `我方上分榜 (${selfList.length})`;
    $("pkDetailTabOpp").textContent = `对方上分榜 (${oppList.length})`;
    $("pkDetailTabAll").textContent = `全部明细 (${selfList.length + oppList.length})`;
    document.querySelectorAll("#pkDetailSideTabs .sub-pill").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.pkdside === state.pkDetailSide);
    });

    let rows = [];
    if (state.pkDetailSide === "self") rows = selfList;
    else if (state.pkDetailSide === "opp") rows = oppList;
    else rows = [...selfList, ...oppList].sort((a, c) => (c.score || 0) - (a.score || 0));

    const kw = (state.pkDetailSearch || "").trim().toLowerCase();
    if (kw) {
      rows = rows.filter((r) =>
        `${r.nickname || ""} ${r.anchor_name || ""} ${r.gifts_text || ""} ${r.contributor_uid || ""}`.toLowerCase().includes(kw)
      );
    }

    const tbody = $("pkDetailBody");
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-mini">${
        d.total_contributors > 0
          ? "没有匹配该关键词的上分观众"
          : "该场为 v4.7 升级前或暂无上分明细记录的历史 PK；升级后新监控的每场 PK 将自动全量记录我方上分观众（含礼物明细）与官方 PK 军团"
      }</td></tr>`;
      return;
    }

    const srcLabels = { ws_gift: "实时全量送礼", pk_army: "官方PK军团", merged: "双源融合" };
    tbody.innerHTML = rows
      .map((c, idx) => {
        const rk = idx + 1;
        const sideTag = c.team_side === "opp"
          ? `<span class="badge badge-neutral">对方</span>`
          : `<span class="badge badge-warm">我方</span>`;
        const lvTag = Number(c.pay_level || 0) > 0 ? `<span class="u-badge u-pay">Lv.${c.pay_level}</span>` : "";
        const srcTag = `<span class="pb-tag">${escapeHtml(srcLabels[c.source] || c.source || "")}</span>`;
        const giftTxt = c.gifts_text ? `<div class="sub-text">${escapeHtml(c.gifts_text)}</div>` : "";
        return `
        <tr>
          <td><span class="hb-rank-num ${rk <= 3 ? "r" + rk : ""}">${rk}</span></td>
          <td>${sideTag} <span class="sub-text">${escapeHtml(c.anchor_name || "")}</span></td>
          <td>${lvTag} <strong>${escapeHtml(c.nickname)}</strong></td>
          <td class="mono-text text-accent" style="text-align:right;font-weight:700">${Number(c.score || 0).toLocaleString("zh-CN")}</td>
          <td class="mono-text" style="text-align:right">${Number(c.share_pct || 0).toFixed(1)}%</td>
          <td class="mono-text" style="text-align:right">¥${Number(c.est_rmb || 0).toLocaleString("zh-CN")}</td>
          <td>${srcTag}${giftTxt}</td>
        </tr>`;
      })
      .join("");
  }

  function buildPkQueryParams() {
    const p = new URLSearchParams();
    p.set("room", $("pkqRoomSelect")?.value || "all");
    p.set("days", $("pkqDaysSelect")?.value ?? "30");
    if ($("pkqResultSelect")?.value) p.set("result", $("pkqResultSelect").value);
    if ($("pkqOpponentInput")?.value.trim()) p.set("opponent", $("pkqOpponentInput").value.trim());
    if ($("pkqContributorInput")?.value.trim()) p.set("contributor", $("pkqContributorInput").value.trim());
    if ($("pkqMinScoreSelect")?.value && $("pkqMinScoreSelect").value !== "0") p.set("min_score", $("pkqMinScoreSelect").value);
    return p;
  }

  async function loadPkQuery() {
    try {
      const qs = buildPkQueryParams().toString();
      const data = await apiGet(`/api/pk/query?${qs}`);
      state.pkqData = data;
      // Populate room selector without losing current selection
      const sel = $("pkqRoomSelect");
      if (sel && Array.isArray(data.rooms)) {
        const curVal = sel.value || "all";
        sel.innerHTML = `<option value="all">全部监控房间</option>` + data.rooms
          .map((r) => `<option value="${escapeHtml(r.live_id)}">${escapeHtml(r.anchor_name)} (${r.pk_count}场)</option>`)
          .join("");
        if ([...sel.options].some((o) => o.value === curVal)) sel.value = curVal;
      }
      renderPkQuery();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderPkQuery() {
    const d = state.pkqData;
    if (!d) return;
    const s = d.summary || {};
    $("pkqKpiBattles").textContent = Number(s.total_battles || 0).toLocaleString("zh-CN");
    $("pkqKpiWinRate").textContent = `${Number(s.win_rate || 0).toFixed(1)}%`;
    $("pkqKpiRecord").textContent = `${s.wins || 0}胜 ${s.losses || 0}负`;
    $("pkqKpiDraws").textContent = `${s.draws || 0} 场`;
    $("pkqKpiSelfSum").textContent = formatCompact(s.total_self_score || 0);
    $("pkqKpiOppSum").textContent = formatCompact(s.total_opp_score || 0);
    $("pkqKpiMaxScore").textContent = formatCompact(s.max_self_score || 0);
    $("pkqKpiMaxRmb").textContent = `¥${formatCompact(Math.round((s.max_self_score || 0) / 10))}`;
    $("pkqKpiContribCnt").textContent = Number(s.unique_contributors || 0).toLocaleString("zh-CN");
    $("pkqKpiMvpName").textContent = s.mvp_name || "-";
    $("pkqKpiMvpName").title = s.mvp_name || "";
    $("pkqKpiMvpScore").textContent = Number(s.mvp_score || 0).toLocaleString("zh-CN");

    document.querySelectorAll("#pkqModeTabs .sub-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.pkqtab === state.pkqTab);
    });
    $("pkqBattlesPane").classList.toggle("hidden", state.pkqTab !== "battles");
    $("pkqContributorsPane").classList.toggle("hidden", state.pkqTab !== "contributors");

    const battles = d.battles || [];
    const tbody = $("pkqBattlesBody");
    tbody.innerHTML = renderPkRowsHtml(battles, "当前筛选条件下暂无匹配的 PK 场次记录");
    wirePkDeleteButtons(tbody, () => loadPkQuery());

    const contribs = d.top_contributors || [];
    const ctbody = $("pkqContributorsBody");
    if (!contribs.length) {
      ctbody.innerHTML = `<tr><td colspan="11" class="empty-mini">当前筛选条件下暂无已记录的 PK 上分观众（新开打的 PK 会实时记录每位上分观众）</td></tr>`;
    } else {
      ctbody.innerHTML = contribs
        .map((c, idx) => {
          const rk = idx + 1;
          const sideTag = c.team_side === "opp"
            ? `<span class="badge badge-neutral">对方</span>`
            : `<span class="badge badge-warm">我方</span>`;
          const lvTag = Number(c.pay_level || 0) > 0 ? `<span class="u-badge u-pay">Lv.${c.pay_level}</span>` : "";
          return `
          <tr>
            <td><span class="hb-rank-num ${rk <= 3 ? "r" + rk : ""}">${rk}</span></td>
            <td>${sideTag}</td>
            <td>${lvTag} <strong>${escapeHtml(c.nickname)}</strong></td>
            <td class="mono-text text-accent" style="text-align:right;font-weight:700">${Number(c.total_score || 0).toLocaleString("zh-CN")}</td>
            <td class="mono-text" style="text-align:right">¥${Number(c.est_rmb || 0).toLocaleString("zh-CN")}</td>
            <td class="mono-text" style="text-align:right">${c.battle_count} 场</td>
            <td class="mono-text" style="text-align:right">${Number(c.max_single_score || 0).toLocaleString("zh-CN")}</td>
            <td class="mono-text" style="text-align:right">${Number(c.win_rate || 0).toFixed(1)}%</td>
            <td class="sub-text" style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(c.gifts_text || "")}">${escapeHtml(c.gifts_text || "-")}</td>
            <td class="mono-text">${escapeHtml(c.last_battle_at || "-")}</td>
            <td style="text-align:right"><button class="btn btn-secondary btn-xxs" data-pkq-filter-user="${escapeHtml(c.nickname)}">查他场次</button></td>
          </tr>`;
        })
        .join("");
      ctbody.querySelectorAll("[data-pkq-filter-user]").forEach((btn) => {
        btn.onclick = () => {
          $("pkqContributorInput").value = btn.dataset.pkqFilterUser || "";
          state.pkqTab = "battles";
          loadPkQuery();
        };
      });
    }
  }

  function renderPkDashboard(pk) {
    const data = pk || { active: null, is_pk_active: false, matches: [], total_matches: 0, wins: 0, losses: 0, draws: 0 };
    const active = data.active;
    const isLive = Boolean(active && (active.status === "active" || active.status === "punish"));
    const matches = data.matches || [];

    const badge = $("pkStatusBadge");
    if (isLive && active.status === "active") {
      badge.textContent = "● PK 进行中";
      badge.className = "badge badge-danger";
    } else if (isLive && active.status === "punish") {
      badge.textContent = "惩罚阶段 · 比分已定";
      badge.className = "badge badge-warm";
    } else {
      badge.textContent = "空闲待战";
      badge.className = "badge badge-neutral";
    }

    $("pkSummaryPill").textContent = `共 ${data.total_matches || 0} 场 · ${data.wins || 0}胜 ${data.losses || 0}负 ${data.draws || 0}平`;
    if ($("cnt-pk")) $("cnt-pk").textContent = formatCompact(data.total_matches || 0);
    if ($("mwbPkCnt")) {
      $("mwbPkCnt").textContent = isLive ? "LIVE" : String(data.total_matches || 0);
      $("mwbPkCnt").classList.toggle("live-pulse", isLive);
    }
    if ($("pkQuickBanner")) {
      $("pkQuickBanner").classList.toggle("hidden", !(isLive && state.monitorTab !== "pk"));
      if (isLive && active && $("pkQuickBannerText")) {
        const sLbl = active.self_team_label || active.anchor_name || "我方";
        $("pkQuickBannerText").textContent =
          `${active.mode_label || "PK"}：${sLbl} ${Number(active.self_score || 0).toLocaleString("zh-CN")} vs ${active.opponent_name || "对手"} ${Number(active.opponent_score || 0).toLocaleString("zh-CN")}`;
      }
    }

    const showTable = state.pkHistoryOpen || isLive;
    $("pkHistoryWrap").classList.toggle("hidden", !showTable);
    $("togglePkHistoryBtn").textContent = showTable ? `收起记录 ▴` : `展开记录 (${matches.length}) ▾`;

    $("pkLiveArena").classList.toggle("hidden", !isLive);
    $("pkIdleStrip").classList.toggle("hidden", isLive);

    if (!isLive) {
      const latest = matches[0];
      if (latest) {
        const resLbl = latest.result === "win" ? "胜" : latest.result === "lose" ? "负" : "平";
        $("pkIdleText").textContent =
          `最近一场 PK（${latest.started_at_short || latest.started_at}）：我方 ${latest.anchor_name} ${Number(latest.self_score || 0).toLocaleString("zh-CN")} vs ${latest.opponent_name} ${Number(latest.opponent_score || 0).toLocaleString("zh-CN")}（${resLbl}）· 点击展开全部 ${matches.length} 场记录`;
      } else {
        $("pkIdleText").textContent =
          "当前暂无进行中的 PK · 开打 PK 时自动识别对手真实抖音昵称、实时比分与开始时间，并每场独立归档。";
      }
    }

    if (isLive && active) {
      $("pkArenaMode").textContent = active.mode_label || "1v1 PK";
      $("pkArenaStart").textContent = `开始时间：${active.started_at || "--:--:--"}`;
      if (active.status === "active" && active.remaining_sec > 0) {
        $("pkArenaTimer").textContent = `剩余 ${formatMinSec(active.remaining_sec)}`;
      } else if (active.status === "punish") {
        $("pkArenaTimer").textContent = `惩罚结算中`;
      } else {
        $("pkArenaTimer").textContent = `已进行 ${formatMinSec(active.elapsed_sec)}`;
      }
      const ss = Number(active.self_score || 0);
      const os = Number(active.opponent_score || 0);
      const diff = ss - os;
      const diffEl = $("pkArenaDiff");
      if (diff > 0) {
        diffEl.textContent = `领先 +${diff.toLocaleString("zh-CN")}`;
        diffEl.className = "pk-diff-pill lead";
      } else if (diff < 0) {
        diffEl.textContent = `落后 ${diff.toLocaleString("zh-CN")}`;
        diffEl.className = "pk-diff-pill trail";
      } else {
        diffEl.textContent = "势均力敌";
        diffEl.className = "pk-diff-pill";
      }

      $("pkSelfName").textContent = active.self_team_label || active.anchor_name || "我方主播";
      $("pkSelfScore").textContent = ss.toLocaleString("zh-CN");
      $("pkOppName").textContent = active.opponent_name || "等待识别对手";
      $("pkOppName").title = active.opponent_display_id ? `抖音号: ${active.opponent_display_id}` : (active.opponent_id ? `UID: ${active.opponent_id}` : "");
      $("pkOppScore").textContent = os.toLocaleString("zh-CN");

      const smvp = $("pkSelfMvp");
      if (active.self_mvp?.nickname) {
        smvp.textContent = `MVP: ${active.self_mvp.nickname}${active.self_mvp.score > 0 ? ` · ${formatCompact(active.self_mvp.score)}` : ""}`;
        smvp.classList.remove("hidden");
      } else {
        smvp.classList.add("hidden");
      }
      const omvp = $("pkOppMvp");
      if (active.opponent_mvp?.nickname) {
        omvp.textContent = `MVP: ${active.opponent_mvp.nickname}${active.opponent_mvp.score > 0 ? ` · ${formatCompact(active.opponent_mvp.score)}` : ""}`;
        omvp.classList.remove("hidden");
      } else {
        omvp.classList.add("hidden");
      }

      const selfPct = Math.max(4, Math.min(96, Number(active.self_pct ?? 50)));
      const oppPct = Number((100 - selfPct).toFixed(1));
      $("pkBarSelf").style.width = `${ss === 0 && os === 0 ? 50 : selfPct}%`;
      $("pkBarOpp").style.width = `${ss === 0 && os === 0 ? 50 : oppPct}%`;
      $("pkBarSelfPct").textContent = `${Number(active.self_pct ?? 50).toFixed(1)}%`;
      $("pkBarOppPct").textContent = `${Number(active.opponent_pct ?? 50).toFixed(1)}%`;
      $("pkBarTheme").textContent = active.theme || "";

      const chips = $("pkMultiChips");
      const parts = active.participants || [];
      if (parts.length > 2) {
        const isTeam = String(active.mode_label || "").includes("团战");
        chips.innerHTML = parts
          .map((p) => {
            const isSelfSide = p.team_side === "self" || (!p.team_side && p.is_self);
            const sideTag = isTeam ? (isSelfSide ? "[我方] " : "[对方] ") : "";
            return `<span class="pk-pchip ${isSelfSide ? "self pk-chip-self" : "pk-chip-opp"}">${sideTag}${escapeHtml(p.nickname)}<strong>${Number(p.score || 0).toLocaleString("zh-CN")}</strong></span>`;
          })
          .join("");
        chips.classList.remove("hidden");
      } else {
        chips.classList.add("hidden");
      }
    }

    if (showTable) {
      const pkSig = `${state.activeRoomId}|${matches.length}|${matches[0]?.battle_id || ""}|${matches[0]?.self_score || 0}|${matches[0]?.opponent_score || 0}|${matches[0]?.status || ""}|${matches[0]?.contributor_count || 0}`;
      if (pkSig !== state._sigs.pk) {
        state._sigs.pk = pkSig;
        $("pkHistoryBody").innerHTML = renderPkRowsHtml(matches, "暂无 PK 场次记录（连麦开打 PK 后每场将自动分开记录在此）");
        wirePkDeleteButtons($("pkHistoryBody"), (res) => {
          state._sigs.pk = "";
          if (res.pk && state.active) { state.active.pk = res.pk; renderPkDashboard(res.pk); }
        });
      }
    }
  }

  function renderStats(st) {
    const curExact = Number(st.current_viewers || 0);
    const totExact = Number(st.total_viewers || 0);
    const likesExact = Number(st.total_likes || 0);

    $("kpiCurrentViewers").textContent = curExact > 0 ? curExact.toLocaleString("zh-CN") : (st.current_viewers_str || "0");
    $("kpiPeakViewers").textContent = Number(st.peak_viewers || 0).toLocaleString("zh-CN");

    $("kpiTotalViewers").textContent = st.total_viewers_str || formatCompact(totExact);
    $("kpiMemberCount").textContent = `+${formatCompact(st.session_views_delta || 0)}`;

    const inferredWave = Number(st.inferred_total_soundwave ?? st.total_diamonds ?? 0);
    const gifterCount = Number(st.gifter_count || 0);
    const sessionGifterCount = Number(st.session_gifter_count || 0);
    const rankPaidCount = Number(st.ranklist_paid_count || 0);
    const activePlat = getRoomPlatform(state.active);
    const unitLabel = activePlat === "twitch" ? "Bits" : (activePlat === "youtube" ? "SC" : (activePlat === "tiktok" ? "币" : "音浪"));
    $("kpiDiamonds").textContent = st.inferred_total_soundwave_str || formatCompact(inferredWave);
    $("kpiDiamonds").title = activePlat === "douyin"
      ? (
        `综合精准总音浪：${inferredWave.toLocaleString("zh-CN")}（${st.ranklist_source_label || "实时统计"}）\n` +
        `官方房间音浪：${Number(st.room_fan_ticket || 0).toLocaleString("zh-CN")} | 贡献榜累加：${Number(st.ranklist_soundwave_sum || 0).toLocaleString("zh-CN")} | 本场实时新增：${Number(st.total_diamonds || 0).toLocaleString("zh-CN")}\n` +
        `精准送礼人数（去重）：${gifterCount} 人（榜单付费 ${rankPaidCount} 人 · 本场实时 ${sessionGifterCount} 人 · 礼物 ${Number(st.gift_units || 0)} 件）`
      )
      : `本场打赏统计：${inferredWave.toLocaleString("zh-CN")} ${unitLabel} · 打赏人数 ${gifterCount} 人`;
    $("kpiSoundwaveSubLabel").textContent = `打赏 ${gifterCount.toLocaleString("zh-CN")} 人`;
    $("kpiGiftUnits").textContent = activePlat === "douyin"
      ? (st.inferred_rmb_str || `¥${(inferredWave / 10).toFixed(1)}`)
      : (activePlat === "twitch" ? `${formatCompact(inferredWave)} Bits` : (activePlat === "youtube" ? `${Number(st.gift_units || 0)} 条 SC` : `${formatCompact(inferredWave)} 币`));

    const fcTotal = Number(st.fansclub_total_members || 0);
    const fcJoin = Number(st.fansclub_join_count || 0);
    const fcUpg = Number(st.fansclub_upgrade_count || 0);
    const fcLight = Number(st.fansclub_light_count || 0);
    const fcEvents = Number(st.fansclub_count || 0);
    const fcActive = Number(st.fansclub_active_seen || 0);
    $("kpiFansLabel").textContent = activePlat === "twitch"
      ? "频道订阅 (Sub)"
      : (activePlat === "youtube" ? "频道会员" : (st.fansclub_name ? `粉丝团·${st.fansclub_name}` : "粉丝团全景"));
    $("kpiFansMain").textContent = fcTotal > 0 ? (st.fansclub_total_members_str || formatCompact(fcTotal)) : formatCompact(fcEvents);
    $("kpiFansMain").title = fcTotal > 0
      ? `粉丝团总人数：${fcTotal.toLocaleString("zh-CN")} 人（本场去重入团 ${fcJoin} · 升级 ${fcUpg} · 点亮 ${fcLight}）`
      : `本场去重粉丝团/订阅互动：${fcEvents.toLocaleString("zh-CN")}（新增 ${fcJoin} · 升级 ${fcUpg} · 点亮 ${fcLight}）`;
    $("kpiFansBreakdown").textContent = `入${fcJoin}·升${fcUpg}·亮${fcLight}`;
    $("kpiFansActive").textContent = `活${formatCompact(fcActive)}`;

    $("kpiDanmuRate").textContent = Number(st.danmu_per_min || 0).toFixed(1);
    $("kpiChatCount").textContent = `${formatCompact(st.chat_count || 0)} 条`;
    $("kpiTotalLikes").textContent = st.total_likes_str || formatCompact(likesExact);
    $("kpiSessionLikes").textContent = `+${formatCompact(st.session_likes || 0)}`;

    $("roomUptime").textContent = formatDuration(st.uptime_sec || 0);
    $("throughputPill").textContent = `${Number(st.events_per_sec || 0).toFixed(1)} msg/s`;

    $("cnt-chat").textContent = formatCompact(st.chat_count || 0);
    $("cnt-gift").textContent = formatCompact(st.gift_count || 0);
    $("cnt-like").textContent = formatCompact(st.session_likes || 0);
    $("cnt-member").textContent = formatCompact(st.member_count || 0);
    $("cnt-fansclub").textContent = formatCompact(fcEvents);
    $("cnt-social").textContent = formatCompact(st.social_count || 0);

    const focusTotal = Number(st.gift_count || 0) + fcEvents;
    if ($("tabGiftFocusCnt")) $("tabGiftFocusCnt").textContent = formatCompact(focusTotal);
    if ($("giftFocusMeta")) {
      $("giftFocusMeta").textContent = `打赏 ${formatCompact(st.gift_units || 0)} 次 · 新增 ${formatCompact(st.total_diamonds || 0)} ${unitLabel} · 粉丝/会员 ${formatCompact(fcEvents)} 条`;
    }

    const gifters = (st.top_gifters || []).filter((g) => Number(g.score ?? g.diamonds ?? 0) > 0);
    const rkCount = gifters.length;
    $("rankCountBadge").textContent = `当场 ${gifterCount}人`;
    $("rankCountBadge").title = `当场直播去重打赏人数：${gifterCount} 人`;
    if ($("mwbRankCnt")) $("mwbRankCnt").textContent = formatCompact(gifterCount);
    if ($("mwbFeedCnt")) $("mwbFeedCnt").textContent = formatCompact(Number(st.chat_count || 0) + Number(st.gift_count || 0));
    const tipEl = $("rankHiddenTip");
    tipEl.classList.toggle("hidden", !st.ranklist_score_hidden);
    if (st.ranklist_score_hidden) {
      tipEl.textContent = activePlat === "tiktok"
        ? "TikTok 在线贡献榜需登录态 · 点此扫码配置 TikTok Cookie"
        : "当前隐藏贡献分 · 点此扫码或配置抖音登录 Cookie 解锁";
    }

    const rkSig = `${state.activeRoomId}|${st.ranklist_score_hidden ? 1 : 0}|` + gifters.slice(0, 30).map((g) => `${g.user_id || g.nickname}:${g.score ?? g.diamonds ?? 0}`).join(",");
    if (rkSig !== state._sigs.rank) {
      state._sigs.rank = rkSig;
      const gl = $("gifterList");
      const prevGlScroll = gl.scrollTop;
      if (!gifters.length) {
        gl.innerHTML = `<div class="empty-mini">当场直播暂未产生送礼贡献</div>`;
      } else {
        gl.innerHTML = gifters
          .slice(0, 30)
          .map((g, idx) => {
            const rankNo = g.display_rank || g.rank || idx + 1;
            const sc = Number(g.score ?? g.diamonds ?? 0);
            const unitTxt = activePlat === "tiktok" ? "币" : (activePlat === "twitch" ? "Bits" : (activePlat === "youtube" ? "SC" : "音浪"));
            const scLabel = `${formatCompact(sc)} ${unitTxt}`;
            const rmbHint = activePlat === "douyin" && sc > 0 ? `<span class="gifter-rmb">¥${(sc / 10).toFixed(1)}</span>` : "";
            const lvBadge = Number(g.pay_level || 0) > 0 ? `<span class="u-badge u-pay">Lv.${g.pay_level}</span>` : "";
            return `
            <div class="gifter-item">
              <div class="gifter-left">
                <span class="gifter-rank r${rankNo <= 3 ? rankNo : ""}">${rankNo}</span>
                ${lvBadge}
                <span class="gifter-name" title="${escapeHtml(g.nickname)}">${escapeHtml(g.nickname)}</span>
              </div>
              <div class="gifter-right">
                <span class="gifter-val">${escapeHtml(scLabel)}</span>
                ${rmbHint}
              </div>
            </div>`;
          })
          .join("");
        if (prevGlScroll > 0) gl.scrollTop = prevGlScroll;
      }
    }

    const tr = st.trend || [];
    const trSig = `${state.activeRoomId}|${state.trendCollapsed ? 1 : 0}|${tr.length}|${tr.length ? tr[tr.length - 1].ts : 0}`;
    if (state.activeView === "monitor" && !state.trendCollapsed && trSig !== state._sigs.trend) {
      state._sigs.trend = trSig;
      drawLiveChart();
    }
  }

  function renderOverviewGrid() {
    const grid = $("overviewGrid");
    const rooms = state.rooms || [];
    if (!rooms.length) {
      grid.innerHTML = `<div class="cl-card empty-mini" style="grid-column:1/-1">暂未添加直播间，可在顶部输入房间号添加监控</div>`;
      return;
    }
    grid.innerHTML = rooms
      .map((r) => {
        const st = r.stats || {};
        const name = r.task?.alias || r.room?.anchor_name || r.live_id;
        const isRec = Boolean(r.recording?.recording);
        const isFin = Boolean(r.recording?.finalizing);
        const plat = getRoomPlatform(r);
        const ytNeedCk = Boolean(plat === "youtube" && !isRec && !isFin && !r.has_stream && r.status === "connected" && r.stream_hint);
        const recDisabled = isFin || (!isRec && !r.has_stream && !ytNeedCk);
        const recBtnText = isFin ? "封装中" : (isRec ? "停录" : "录制");
        const recTag = isRec ? `<span class="rec-live-pill">● REC ${formatDuration(r.recording.duration_sec)}</span>` : "";
        const pkTag = r.pk?.active
          ? `<span class="rt-pk">⚔ PK ${formatCompact(r.pk.self_score)}:${formatCompact(r.pk.opponent_score)}</span>`
          : r.pk?.total_matches > 0
            ? `<span class="pill-muted">PK ${r.pk.total_matches}场 (${r.pk.wins || 0}胜${r.pk.losses || 0}负)</span>`
            : "";
        const platTag = platformBadgeHtml(r, false);
        const ecomTag = r.ecom?.has_cart
          ? `<span class="rt-ecom">${r.ecom.is_local_life ? "🎟" : "🛒"} ${r.ecom.session_gmv > 0 ? formatYuan(r.ecom.session_gmv) : `${r.ecom.cart_total || 0}品`}</span>`
          : "";
        return `
        <div class="cl-card ov-card" data-jump="${escapeHtml(r.live_id)}">
          <div class="section-head" style="margin-bottom:6px">
            <div class="head-inline">
              <span class="rt-dot st-${escapeHtml(r.status || "idle")}"></span>
              ${platTag}
              <strong>${escapeHtml(name)}</strong>
              ${pkTag}
              ${ecomTag}
            </div>
            ${recTag || `<span class="badge badge-neutral">${escapeHtml(STATUS_LABELS[r.status] || r.status)}</span>`}
          </div>
          <div class="sub-text">${escapeHtml(r.status_message || "")}</div>
          <div class="ov-metrics">
            <div class="ov-m"><span>当前在线</span><strong>${escapeHtml(st.current_viewers_str || "0")}</strong></div>
            <div class="ov-m"><span>精准音浪</span><strong class="text-accent">${escapeHtml(st.inferred_total_soundwave_str || "0")}</strong></div>
            <div class="ov-m"><span>送礼人数</span><strong>${Number(st.gifter_count || 0)} 人</strong></div>
            <div class="ov-m"><span>弹幕速率</span><strong>${Number(st.danmu_per_min || 0).toFixed(1)}/分</strong></div>
          </div>
          <div class="ov-foot">
            <span class="sub-text mono-text">房间: ${escapeHtml(r.live_id)} · ${formatDuration(st.uptime_sec || 0)}</span>
            <div class="ov-actions">
              <button class="btn ${r.running ? "btn-secondary" : "btn-primary"} btn-xxs" data-ov-toggle="${escapeHtml(r.live_id)}" data-running="${r.running ? "1" : "0"}">${r.running ? "停止" : "启动"}</button>
              <button class="btn ${isRec ? "btn-danger-active" : "btn-outline-danger"} btn-xxs" data-ov-rec="${escapeHtml(r.live_id)}" data-rec="${isRec ? "1" : "0"}" ${recDisabled ? "disabled" : ""} ${ytNeedCk ? `title="${escapeHtml(r.stream_hint)}"` : ""}>${recBtnText}</button>
              <button class="btn btn-outline-danger btn-xxs" data-ov-del="${escapeHtml(r.live_id)}" data-ov-name="${escapeHtml(name)}" title="删除房间及全部数据">删除</button>
            </div>
          </div>
        </div>`;
      })
      .join("");
    grid.querySelectorAll("[data-jump]").forEach((el) => {
      el.onclick = (e) => {
        if (e.target.closest("[data-ov-toggle]") || e.target.closest("[data-ov-rec]") || e.target.closest("[data-ov-del]")) return;
        selectRoom(el.dataset.jump);
      };
    });
    grid.querySelectorAll("[data-ov-del]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        openDeleteRoomModal(btn.dataset.ovDel, btn.dataset.ovName || btn.dataset.ovDel);
      };
    });
    grid.querySelectorAll("[data-ov-toggle]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        const lid = btn.dataset.ovToggle;
        const isRun = btn.dataset.running === "1";
        try {
          if (isRun) { await apiPost(`/api/rooms/${encodeURIComponent(lid)}/stop`, { disarm_schedule: false }); showToast(`已停止监控 ${lid}`); }
          else { await apiPost(`/api/rooms/${encodeURIComponent(lid)}/start`); showToast(`已启动监控 ${lid}`, "success"); }
        } catch (err) { showToast(err.message, "error"); }
      };
    });
    grid.querySelectorAll("[data-ov-rec]").forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        await toggleRoomRecording(btn.dataset.ovRec, btn.dataset.rec === "1");
      };
    });
  }

  // ---------- Live Feed Rendering ----------

  function isEventVisible(ev) {
    if (ev.type !== "system" && state.config.switches?.[ev.type] === false) return false;
    if (state.activeTab === "gift") {
      if (state.giftSubFilter === "gift" && ev.type !== "gift") return false;
      else if (state.giftSubFilter === "fansclub" && ev.type !== "fansclub") return false;
      else if (ev.type !== "gift" && ev.type !== "fansclub") return false;
    } else if (state.activeTab !== "all" && ev.type !== state.activeTab) {
      return false;
    }
    const kw = state.searchKeyword.trim().toLowerCase();
    if (kw) {
      const nick = (ev.user?.nickname || "").toLowerCase();
      const txt = (ev.content || "").toLowerCase();
      if (!nick.includes(kw) && !txt.includes(kw)) return false;
    }
    return true;
  }

  function buildEventRow(ev) {
    const row = document.createElement("div");
    row.className = "ev-row";
    const u = ev.user || {};
    const badges = [];
    if (ev.type !== "system" && ev.type !== "stats" && ev.type !== "pk" && ev.type !== "ecom") {
      if (u.pay_level > 0) badges.push(`<span class="u-badge u-pay">Lv.${u.pay_level}</span>`);
      if (u.fans_level > 0) badges.push(`<span class="u-badge">${escapeHtml(u.fans_club_name || "团")}·${u.fans_level}</span>`);
    }
    const showNick = ev.type !== "system" && ev.type !== "stats" && ev.type !== "pk" && ev.type !== "ecom" && u.nickname && u.nickname !== "系统";
    const nickHtml = showNick ? `<span class="ev-nick">${escapeHtml(u.nickname)}</span>` : "";
    row.innerHTML = `
      <span class="ev-time">${escapeHtml(ev.time || "")}</span>
      <span class="ev-tag tag-${escapeHtml(ev.type)}">${escapeHtml(TYPE_LABELS[ev.type] || ev.type)}</span>
      <div class="ev-body">${badges.join("")}${nickHtml}<span>${escapeHtml(ev.content || "")}</span></div>`;
    return row;
  }

  function rebuildFeeds() {
    const mf = $("mainFeed");
    $("giftFocusBar").classList.toggle("hidden", state.activeTab !== "gift");
    mf.innerHTML = "";
    let mCount = 0;
    const mFrag = document.createDocumentFragment();
    for (const ev of state.events) {
      if (isEventVisible(ev)) { mFrag.appendChild(buildEventRow(ev)); mCount++; }
    }
    if (!mCount) {
      const emptyTitle = state.activeTab === "gift" ? "暂无礼物或粉丝团动态" : state.activeTab === "pk" ? "暂无 PK 战况播报" : "等待实时数据流";
      const emptyDesc = state.activeTab === "gift"
        ? "收到高价值礼物、连击或粉丝团入团/升级/点亮动态时将自动聚合展示于此。"
        : state.activeTab === "pk"
          ? "主播连麦开打 PK、进入惩罚或结算比分时将在此实时播报。"
          : "直播间开播并连接成功后，弹幕、礼物、PK 战况与系统状态将在此实时呈现。";
      mf.innerHTML = `<div class="empty-state"><h4>${emptyTitle}</h4><p>${emptyDesc}</p></div>`;
    } else {
      mf.appendChild(mFrag);
      mf.scrollTop = mf.scrollHeight;
    }
  }

  function scheduleFeedFlush() {
    if (state.rafScheduled) return;
    state.rafScheduled = true;
    requestAnimationFrame(() => {
      state.rafScheduled = false;
      const batch = state.pendingEvents.splice(0, 120);
      if (!batch.length) return;
      state.events.push(...batch);
      if (state.events.length > 600) state.events.splice(0, state.events.length - 600);

      const mf = $("mainFeed");
      const mFrag = document.createDocumentFragment();
      let addedMain = 0;

      for (const ev of batch) {
        if (isEventVisible(ev)) { mFrag.appendChild(buildEventRow(ev)); addedMain++; }
      }
      if (addedMain) {
        const nearBottom = (mf.scrollHeight - mf.scrollTop - mf.clientHeight) < 100;
        mf.querySelector(".empty-state")?.remove();
        mf.appendChild(mFrag);
        while (mf.children.length > 350) mf.firstChild.remove();
        if (!state.paused && nearBottom) mf.scrollTop = mf.scrollHeight;
        else {
          state.unreadWhilePaused += addedMain;
          $("jumpBottomBtn").textContent = `有 ${state.unreadWhilePaused} 条新消息 ↓`;
          $("jumpBottomBtn").classList.remove("hidden");
        }
      }
    });
  }

  // ---------- Dual-Track Canvas Charts (Live & 7-Day History) ----------

  function drawDualChart(canvasId, points, keyA, keyB, colorA, colorB, emptyMsg, markers) {
    const canvas = $(canvasId);
    if (!canvas) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(rect.width * dpr);
    canvas.height = Math.round(rect.height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    const W = rect.width;
    const H = rect.height;
    ctx.clearRect(0, 0, W, H);

    const muted = getComputedStyle(document.documentElement).getPropertyValue("--text-muted").trim() || "#8A867C";
    const border = getComputedStyle(document.documentElement).getPropertyValue("--border").trim() || "#E6E3DA";

    if (!points || points.length < 2) {
      ctx.fillStyle = muted;
      ctx.font = "12.5px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(emptyMsg || "等待采样数据...", W / 2, H / 2 + 4);
      return;
    }

    const pad = { l: 44, r: 44, t: 16, b: 24 };
    const cw = W - pad.l - pad.r;
    const ch = H - pad.t - pad.b;

    const maxA = Math.max(10, ...points.map((p) => Number(p[keyA] || 0))) * 1.12;
    const maxB = Math.max(10, ...points.map((p) => Number(p[keyB] || 0))) * 1.12;

    // Subtle horizontal grid
    ctx.strokeStyle = border;
    ctx.lineWidth = 1;
    for (let i = 0; i <= 3; i++) {
      const y = pad.t + (ch / 3) * i;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(W - pad.r, y);
      ctx.stroke();
    }

    const plotLine = (key, maxVal, color, fillAlpha) => {
      ctx.beginPath();
      points.forEach((p, idx) => {
        const x = pad.l + (cw * idx) / (points.length - 1);
        const y = pad.t + ch - (Math.min(maxVal, Number(p[key] || 0)) / maxVal) * ch;
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.stroke();

      if (fillAlpha > 0) {
        ctx.lineTo(pad.l + cw, pad.t + ch);
        ctx.lineTo(pad.l, pad.t + ch);
        ctx.closePath();
        ctx.globalAlpha = fillAlpha;
        ctx.fillStyle = color;
        ctx.fill();
        ctx.globalAlpha = 1;
      }
    };

    plotLine(keyB, maxB, colorB, 0.08);
    plotLine(keyA, maxA, colorA, 0.14);

    // P1.3 Operational Rhythm Event Markers overlaid on live trend curve
    if (Array.isArray(markers) && markers.length && points[0].ts && points[points.length - 1].ts) {
      const t0 = Number(points[0].ts);
      const t1 = Number(points[points.length - 1].ts);
      const span = Math.max(1, t1 - t0);
      const kindColor = {
        explain_switch: "#D97757",
        lottery_start: "#E09F3E",
        lottery_draw: "#2F7D5B",
        pk_start: "#C44536",
        rank_change: "#7C5CBF",
        viewer_spike: "#2E8B8B",
        gmv_burst: "#2F7D5B",
        big_gift: "#C44536",
      };
      markers.forEach((mk) => {
        const mt = Number(mk.ts || 0);
        if (mt < t0 || mt > t1) return;
        const x = pad.l + ((mt - t0) / span) * cw;
        const c = kindColor[mk.kind] || "#D97757";
        ctx.save();
        ctx.strokeStyle = c;
        ctx.globalAlpha = 0.45;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(x, pad.t);
        ctx.lineTo(x, pad.t + ch);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
        ctx.fillStyle = c;
        ctx.beginPath();
        ctx.arc(x, pad.t + 5, 3.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      });
    }

    // Axis labels
    ctx.fillStyle = muted;
    ctx.font = "11px monospace";
    ctx.textAlign = "left";
    ctx.fillText(formatCompact(maxA), 4, pad.t + 8);
    ctx.fillText("0", 4, pad.t + ch);
    ctx.textAlign = "right";
    ctx.fillText(formatCompact(maxB), W - 4, pad.t + 8);

    // Time ticks
    ctx.textAlign = "center";
    const step = Math.max(1, Math.floor(points.length / 4));
    for (let i = 0; i < points.length; i += step) {
      const x = pad.l + (cw * i) / (points.length - 1);
      ctx.fillText(points[i].label || "", x, H - 6);
    }
  }

  function drawLiveChart() {
    const pts = state.active?.stats?.trend || [];
    const mks = state.active?.analytics?.timeline_events || [];
    const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#D97757";
    const teal = getComputedStyle(document.documentElement).getPropertyValue("--teal").trim() || "#2F7D73";
    drawDualChart("trendCanvas", pts, "viewers", "danmu_rate", accent, teal, "直播间连接后自动绘制实时在线与弹幕趋势曲线", mks);
  }

  function drawHistoryChart() {
    const pts = state.historyData?.points || [];
    const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#D97757";
    const teal = getComputedStyle(document.documentElement).getPropertyValue("--teal").trim() || "#2F7D73";
    drawDualChart("historyCanvas", pts, "viewers", "soundwave", accent, teal, "该直播间在所选时间范围内暂无持久化监控快照");
  }

  function bindChartTooltip(wellId, tooltipId, getPoints, formatFn) {
    const well = $(wellId);
    const tip = $(tooltipId);
    well.addEventListener("mousemove", (e) => {
      const pts = getPoints();
      if (!pts || pts.length < 2) { tip.classList.add("hidden"); return; }
      const rect = well.getBoundingClientRect();
      const relX = (e.clientX - rect.left - 44) / Math.max(1, rect.width - 88);
      const idx = Math.max(0, Math.min(pts.length - 1, Math.round(relX * (pts.length - 1))));
      tip.innerHTML = formatFn(pts[idx]);
      tip.classList.remove("hidden");
      const left = Math.min(rect.width - tip.offsetWidth - 8, Math.max(8, e.clientX - rect.left + 12));
      tip.style.left = `${left}px`;
      tip.style.top = `12px`;
    });
    well.addEventListener("mouseleave", () => tip.classList.add("hidden"));
  }

  // ---------- 7-Day History & Historical Rooms Management ----------

  async function deleteRoomHistoryData(lid, anchorName) {
    if (!lid) return;
    openDeleteRoomModal(lid, anchorName);
  }

  function renderHistoryRoomsTable() {
    const tbody = $("historyRoomsBody");
    const all = state.historyRooms || [];
    const currentLid = $("historyRoomSelect").value;
    const kw = (state.historyRoomSearch || "").trim().toLowerCase();
    const flt = state.historyRoomFilter || "all";

    const filtered = all.filter((r) => {
      if (flt === "with_data" && !(r.session_count > 0 || r.pk_count > 0 || r.snapshot_count > 0)) return false;
      if (flt === "with_pk" && !(r.pk_count > 0)) return false;
      if (flt === "archived" && r.is_saved) return false;
      if (kw) {
        const nm = String(r.anchor_name || "").toLowerCase();
        const lid = String(r.live_id || "").toLowerCase();
        if (!nm.includes(kw) && !lid.includes(kw)) return false;
      }
      return true;
    });

    if ($("historyRoomsCount")) $("historyRoomsCount").textContent = `共 ${all.length} 个`;
    const selObj = all.find((x) => x.live_id === currentLid);
    const selPill = $("historyDrawerSelectedPill");
    if (selPill) {
      if (selObj) {
        selPill.textContent = `当前：${selObj.anchor_name}`;
        selPill.classList.remove("hidden");
      } else {
        selPill.classList.add("hidden");
      }
    }
    if (!filtered.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-mini">暂无匹配的历史监控房间</td></tr>`;
      return;
    }

    tbody.innerHTML = filtered
      .map((r) => {
        const isSel = r.live_id === currentLid;
        const stBadge = r.is_running
          ? `<span class="badge badge-success">● 监控中</span>`
          : r.is_saved
            ? `<span class="badge badge-warm">已添加</span>`
            : `<span class="badge badge-neutral">历史房间</span>`;
        const remonBtn = !r.is_saved
          ? `<button class="btn btn-secondary btn-xs" data-hroom-remon="${escapeHtml(r.live_id)}">重新监控</button>`
          : "";
        const pkCell =
          r.pk_count > 0
            ? `<strong>${r.pk_count} 场</strong><div class="sub-text">${r.pk_wins || 0}胜 ${r.pk_losses || 0}负 ${r.pk_draws || 0}平</div>`
            : `<span class="sub-text">0 场</span>`;
        return `
        <tr class="${isSel ? "history-row-active" : ""}">
          <td>
            <div class="head-inline">${platformBadgeHtml(r, true)} <strong>${escapeHtml(r.anchor_name || r.live_id)}</strong></div>
            <div class="sub-text mono-text">${escapeHtml(r.live_id)}</div>
          </td>
          <td>${stBadge}</td>
          <td class="mono-text">
            ${r.session_count || 0} 场 / 共 ${r.total_sessions || 0} 场
            ${r.snapshot_count > 0 ? `<div class="sub-text">${r.snapshot_count} 条快照</div>` : ""}
          </td>
          <td class="mono-text">${pkCell}</td>
          <td class="mono-text" style="text-align:right">${formatCompact(r.max_peak_viewers || 0)}</td>
          <td class="mono-text text-accent" style="text-align:right">${formatCompact(r.max_soundwave || 0)}</td>
          <td class="mono-text">${escapeHtml(r.last_started_at || "-")}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn ${isSel ? "btn-primary" : "btn-secondary"} btn-xs" data-hroom-view="${escapeHtml(r.live_id)}">查看</button>
            ${remonBtn}
            <button class="btn btn-outline-danger btn-xs" data-hroom-del="${escapeHtml(r.live_id)}" data-hroom-name="${escapeHtml(r.anchor_name || r.live_id)}">删除房间</button>
          </td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll("[data-hroom-view]").forEach((btn) => {
      btn.onclick = async () => {
        $("historyRoomSelect").value = btn.dataset.hroomView;
        setHistoryDrawer(false);
        renderHistoryRoomsTable();
        await loadHistoryDetail();
      };
    });
    tbody.querySelectorAll("[data-hroom-remon]").forEach((btn) => {
      btn.onclick = async () => {
        const lid = btn.dataset.hroomRemon;
        try {
          const res = await apiPost("/api/rooms/add", { room: lid, auto_start: true });
          state.rooms = res.rooms || [];
          selectRoom(res.room.live_id);
          showToast(`已重新添加并启动监控：${lid}`, "success");
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });
    tbody.querySelectorAll("[data-hroom-del]").forEach((btn) => {
      btn.onclick = () => deleteRoomHistoryData(btn.dataset.hroomDel, btn.dataset.hroomName);
    });
  }

  async function loadHistoryRooms() {
    const days = $("historyDaysSelect").value || "7";
    try {
      const data = await apiGet(`/api/history/rooms?days=${days}`);
      state.historyRooms = data.rooms || [];
      const sel = $("historyRoomSelect");
      const prev = sel.value || state.activeRoomId;
      if (!state.historyRooms.length) {
        sel.innerHTML = `<option value="">暂无监控过的直播间</option>`;
        $("historyDeleteCurrentBtn").disabled = true;
        state.historyData = null;
        renderHistoryRoomsTable();
        renderHistoryDetail();
        return;
      }
      $("historyDeleteCurrentBtn").disabled = false;
      sel.innerHTML = state.historyRooms
        .map((r) => {
          const tag = r.is_saved ? "" : " [历史]";
          return `<option value="${escapeHtml(r.live_id)}">${escapeHtml(r.anchor_name)} (${escapeHtml(r.live_id)})${tag} · ${r.session_count}场</option>`;
        })
        .join("");
      if (state.historyRooms.some((r) => r.live_id === prev)) sel.value = prev;
      renderHistoryRoomsTable();
      await loadHistoryDetail();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function loadHistoryDetail() {
    const lid = $("historyRoomSelect").value;
    const days = $("historyDaysSelect").value || "7";
    if (!lid) { state.historyData = null; renderHistoryDetail(); return; }
    try {
      const data = await apiGet(`/api/history/rooms/${encodeURIComponent(lid)}?days=${days}`);
      state.historyData = data;
      renderHistoryDetail();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function setHistoryDrawer(open) {
    state.historyDrawerOpen = Boolean(open);
    $("historyRoomsCard").classList.toggle("open", state.historyDrawerOpen);
    $("historyDrawerBody").classList.toggle("hidden", !state.historyDrawerOpen);
    $("historyDrawerToggle").setAttribute("aria-expanded", String(state.historyDrawerOpen));
    $("historyDrawerHint").textContent = state.historyDrawerOpen ? "点击收起房间管理" : "点击展开管理房间与删除历史数据";
  }

  function switchHistorySubtab(tab) {
    state.historySubtab = tab || "daily";
    document.querySelectorAll("#historySubtabs .tab-pill").forEach((b) => b.classList.toggle("active", b.dataset.htab === state.historySubtab));
    $("htabPaneDaily").classList.toggle("hidden", state.historySubtab !== "daily");
    $("htabPaneSessions").classList.toggle("hidden", state.historySubtab !== "sessions");
    $("htabPanePk").classList.toggle("hidden", state.historySubtab !== "pk");
    $("htabPaneEcom").classList.toggle("hidden", state.historySubtab !== "ecom");
    $("historyPkActions").classList.toggle("hidden", state.historySubtab !== "pk");
    $("historyEcomActions").classList.toggle("hidden", state.historySubtab !== "ecom");
  }

  function renderHistoryDetail() {
    const d = state.historyData;
    const s = d?.summary || {};
    $("hkPeakViewers").textContent = formatCompact(s.peak_viewers || 0);
    $("hkSessions").textContent = `${s.session_count || 0} 场`;
    $("hkSessionDiamonds").textContent = formatCompact(s.total_session_diamonds || 0);
    $("hkSessionRmb").textContent = `¥${((s.total_session_diamonds || 0) / 10).toFixed(1)}`;
    $("hkMaxSoundwave").textContent = formatCompact(s.max_soundwave || 0);
    $("hkMaxRmb").textContent = `¥${((s.max_soundwave || 0) / 10).toFixed(1)}`;
    $("hkMaxGifters").textContent = String(s.max_gifters || 0);
    $("hkTotalChats").textContent = `${formatCompact(s.total_chats || 0)} 条`;
    $("hkPkCount").textContent = `${s.pk_count || 0} 场`;
    $("hkPkRecord").textContent = `${s.pk_wins || 0}胜 ${s.pk_losses || 0}负 ${s.pk_draws || 0}平`;
    $("hkPkWinRate").textContent = `胜率 ${Number(s.pk_win_rate || 0).toFixed(0)}%`;
    $("hkUptime").textContent = formatShortDur(s.total_uptime_sec || 0);
    $("hkDaysLabel").textContent = `近 ${s.days || 7} 天`;
    $("historyChartTitle").textContent = s.anchor_name ? `${s.anchor_name} · 近 ${s.days || 7} 天趋势` : "近一周趋势曲线";

    drawHistoryChart();

    const daily = d?.daily || [];
    $("historyDailyBody").innerHTML = daily.length
      ? daily
          .map(
            (r) => `
        <tr>
          <td class="mono-text">${escapeHtml(r.date)}</td>
          <td>${r.sessions}</td>
          <td class="mono-text">${formatCompact(r.peak_viewers)}</td>
          <td class="mono-text text-accent">${formatCompact(r.max_soundwave)}</td>
          <td class="mono-text">+${formatCompact(r.session_diamonds)}</td>
          <td class="mono-text">${r.max_gifters}人</td>
          <td class="mono-text">${formatCompact(r.chat_count)}</td>
          <td class="mono-text">${formatShortDur(r.uptime_sec)}</td>
        </tr>`
          )
          .join("")
      : `<tr><td colspan="8" class="empty-mini">暂无按日数据</td></tr>`;

    const sessions = d?.sessions || [];
    if ($("htabSessionsCnt")) $("htabSessionsCnt").textContent = String(sessions.length);
    $("historySessionsBody").innerHTML = sessions.length
      ? sessions
          .map(
            (r) => `
        <tr>
          <td class="mono-text">${escapeHtml(r.started_at)}</td>
          <td class="mono-text">${escapeHtml(r.ended_at)}</td>
          <td class="mono-text">${formatCompact(r.peak_viewers)}</td>
          <td class="mono-text text-accent">${formatCompact(r.total_soundwave)}</td>
          <td class="mono-text">+${formatCompact(r.session_diamonds)}</td>
          <td class="mono-text">${r.gifter_count}人</td>
          <td class="mono-text">${formatShortDur(r.uptime_sec)}</td>
          <td style="text-align:right">
            <button class="btn btn-outline-danger btn-xs" data-del-hsess="${r.id}">删除</button>
          </td>
        </tr>`
          )
          .join("")
      : `<tr><td colspan="8" class="empty-mini">暂无监控场次</td></tr>`;

    $("historySessionsBody").querySelectorAll("[data-del-hsess]").forEach((btn) => {
      btn.onclick = async () => {
        if (!confirm("确定删除该场次及其对应时间段快照吗？")) return;
        try {
          await apiDelete(`/api/history/sessions/${btn.dataset.delHsess}`);
          showToast("已删除该场次记录", "success");
          await loadHistoryRooms();
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });

    const pkBattles = d?.pk_battles || [];
    if ($("historyPkCount")) $("historyPkCount").textContent = String(pkBattles.length);
    if ($("hpkStatTotal")) $("hpkStatTotal").textContent = `${pkBattles.length} 场`;
    if ($("hpkStatRecord")) $("hpkStatRecord").textContent = `${s.pk_wins || 0}胜 ${s.pk_losses || 0}负 ${s.pk_draws || 0}平 (${Number(s.pk_win_rate || 0).toFixed(1)}%)`;
    if ($("hpkStatMax")) $("hpkStatMax").textContent = Number(s.pk_max_self_score || 0).toLocaleString("zh-CN");
    if ($("hpkStatSums")) $("hpkStatSums").textContent = `${formatCompact(s.pk_total_self_score || 0)} / ${formatCompact(s.pk_total_opp_score || 0)}`;
    if ($("historyPkBody")) {
      $("historyPkBody").innerHTML = renderPkRowsHtml(pkBattles, "该时间区间内暂无 PK 对阵记录");
      wirePkDeleteButtons($("historyPkBody"), async () => { await loadHistoryRooms(); });
    }

    const ecomProds = d?.ecom_products || [];
    if ($("historyEcomCount")) $("historyEcomCount").textContent = String(ecomProds.length);
    if ($("hecomStatCount")) $("hecomStatCount").textContent = `${ecomProds.length} 品`;
    if ($("hecomStatSales")) $("hecomStatSales").textContent = `+${Number(s.ecom_session_sales || 0).toLocaleString("zh-CN")} 件`;
    if ($("hecomStatGmv")) $("hecomStatGmv").textContent = formatYuan(s.ecom_session_gmv || 0);
    if ($("hecomStatTotalGmv")) $("hecomStatTotalGmv").textContent = formatYuan(s.ecom_total_gmv || 0);
    if ($("historyEcomBody")) {
      $("historyEcomBody").innerHTML = renderEcomProductsRowsHtml(ecomProds, "该时间区间内暂无小黄车卖货记录");
    }
  }

  // ---------- My Recordings View ----------

  async function loadRecordings() {
    try {
      const data = await apiGet("/api/recordings");
      if (typeof data.desktop_mode === "boolean") state.desktopMode = data.desktop_mode;
      if (data.storage) state.desktopStorage = data.storage;
      state.quota = data.quota;
      updateQuotaNavBadge();
      applyDesktopModeUI();
      renderRecordings(data.recordings || [], data.quota);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderRecordings(items, quota) {
    const desk = isDesktopMode();
    if (desk) {
      const totalMb = (Number(quota?.total_bytes || 0) / (1024 * 1024)).toFixed(2);
      if ($("desktopRecCountText")) {
        $("desktopRecCountText").textContent = `已录制 ${items.length} 个本地视频 · 共占用 ${totalMb} MB`;
      }
      renderDesktopStorageBanner();
    } else if (quota) {
      $("recTierPill").textContent = quota.tier_label || "普通会员";
      $("recTierPill").className = `tier-pill tier-${state.user?.role === "admin" ? "admin" : (quota.tier || "normal")}`;
      const limitStr = quota.unlimited ? "无限制" : `${quota.limit} 个`;
      $("recQuotaText").textContent = `已保存 ${quota.used} / ${limitStr} 录制视频`;
      $("recStorageText").textContent = `· 占用 ${(quota.total_bytes / (1024 * 1024)).toFixed(2)} MB`;
      $("recQuotaDesc").textContent = quota.allowed
        ? (quota.unlimited ? "当前会员等级不限制录制视频保存数量。" : `还可再保存 ${Math.max(0, quota.limit - quota.used)} 个视频；达到上限后删除旧视频即可继续录制。`)
        : quota.error;
      const pct = quota.unlimited ? 0 : Math.min(100, Math.round((quota.used / Math.max(1, quota.limit)) * 100));
      $("recQuotaBar").style.width = `${pct}%`;
      $("recQuotaBar").classList.toggle("full", !quota.allowed);
    }

    const tbody = $("recordingsTableBody");
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-mini">暂无录制视频，可在「实时监控」点击录制或开启定时自动录制</td></tr>`;
      return;
    }

    const defaultDir = String(state.desktopStorage?.save_dir || state.config?.recorder?.save_dir || "").toLowerCase();

    tbody.innerHTML = items
      .map((r) => {
        const isRec = r.status === "recording";
        const isOffline = Boolean(r.missing || r.status === "offline");
        const stBadge = isRec
          ? `<span class="badge badge-danger">● 录制中</span>`
          : isOffline
          ? `<span class="badge badge-warm" title="目标磁盘可能已拔出或文件被移动，重新连接硬盘后刷新即可恢复">⚠ 磁盘未挂载</span>`
          : `<span class="badge badge-success">已完成</span>`;
        const playBtn =
          !isRec && !isOffline && r.format === "mp4"
            ? `<button class="btn btn-secondary btn-xs" data-play="${r.id}" data-title="${escapeHtml(r.anchor_name)}" data-file="${escapeHtml(r.filename)}">${desk ? "▶ 预览/切片" : "播放"}</button>`
            : "";
        let actionBtns = "";
        if (desk) {
          actionBtns = isOffline
            ? `<span class="sub-text" style="font-size:11px">重连硬盘可恢复</span>`
            : !isRec
            ? `<button class="btn btn-primary btn-xs" data-ext-play="${r.id}" data-fpath="${escapeHtml(r.file_path || "")}" title="使用本机默认播放器（PotPlayer / VLC / 系统播放器）直接播放">🎬 本地播放</button>
               <button class="btn btn-secondary btn-xs" data-reveal="${r.id}" data-fpath="${escapeHtml(r.file_path || "")}" title="打开所在文件夹并高亮选中该视频文件">📂 定位文件</button>`
            : `<button class="btn btn-secondary btn-xs" data-reveal="${r.id}" data-fpath="${escapeHtml(r.file_path || "")}" title="打开正在写入的本地文件夹">📂 打开位置</button>`;
        } else {
          actionBtns = !isRec
            ? `<button class="btn btn-primary btn-xs" data-fast-dl="${r.id}" data-file="${escapeHtml(r.filename)}" data-size="${Number(r.size_bytes || 0)}" title="浏览器 8 线程并行直写硬盘（不支持的浏览器自动切高速单线）">⚡ 极速下载</button>
               <button class="btn btn-secondary btn-xs" data-direct-link="${r.id}" title="生成 24 小时免 Cookie 高速直链，粘贴到 IDM / Aria2 / 迅雷 16 线程下载">🔗 直链</button>`
            : `<a class="btn btn-secondary btn-xs" href="/api/recordings/${r.id}/download" download>下载</a>`;
        }
        const customDirHint = desk && r.parent_dir && r.parent_dir.toLowerCase() !== defaultDir
          ? `<div class="sub-text mono-text" style="font-size:11px;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(r.parent_dir)}">📁 ${escapeHtml(r.parent_dir)}</div>`
          : "";
        return `
        <tr>
          <td><div class="head-inline">${platformBadgeHtml(r.live_id, true)} <strong>${escapeHtml(r.anchor_name)}</strong></div><div class="sub-text mono-text">${escapeHtml(r.live_id)}</div></td>
          <td style="max-width:240px">
            <div class="mono-text" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(r.file_path || r.filename)}">${escapeHtml(r.filename)}</div>
            ${customDirHint}
          </td>
          <td><span class="badge badge-neutral">${escapeHtml((r.format || "mp4").toUpperCase())}</span> <span class="sub-text">${escapeHtml(r.quality || "")}</span></td>
          <td class="mono-text">${formatDuration(r.duration_sec)}</td>
          <td class="mono-text">${r.size_mb.toFixed(2)} MB</td>
          <td>${stBadge}</td>
          <td class="mono-text">${escapeHtml(r.started_at)}</td>
          <td style="text-align:right;white-space:nowrap">
            <div class="rec-actions-cell">
              ${playBtn}
              ${actionBtns}
              <button class="btn btn-outline-danger btn-xs" data-del-rec="${r.id}" ${isRec ? "disabled title='请先停止录制'" : ""}>删除</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll("[data-play]").forEach((btn) => {
      btn.onclick = () => {
        const id = btn.dataset.play;
        state.playingRecId = id;
        state.lastSavedClipPath = "";
        if ($("clipSavedNotice")) $("clipSavedNotice").classList.add("hidden");
        $("playerModalTitle").textContent = btn.dataset.title || "视频预览";
        $("playerModalMeta").textContent = btn.dataset.file || "";
        $("clipStartInput").value = "0";
        $("clipDurInput").value = "45";
        const v = $("videoPlayerEl");
        v.src = `/api/recordings/${id}/stream`;
        $("videoPlayerModal").classList.remove("hidden");
        v.play().catch(() => {});
        loadRecordingHighlights(id);
      };
    });

    tbody.querySelectorAll("[data-ext-play]").forEach((btn) => {
      btn.onclick = () => desktopOpenPath("play_recording", { rec_id: btn.dataset.extPlay, file_path: btn.dataset.fpath || "" });
    });

    tbody.querySelectorAll("[data-reveal]").forEach((btn) => {
      btn.onclick = () => desktopOpenPath("reveal_recording", { rec_id: btn.dataset.reveal, file_path: btn.dataset.fpath || "" });
    });

    tbody.querySelectorAll("[data-fast-dl]").forEach((btn) => {
      btn.onclick = () => {
        startFastMultiThreadDownload(
          btn.dataset.fastDl,
          btn.dataset.file || "recording.mp4",
          Number(btn.dataset.size || 0)
        );
      };
    });

    tbody.querySelectorAll("[data-direct-link]").forEach((btn) => {
      btn.onclick = () => openDirectLinkModal(btn.dataset.directLink);
    });

    tbody.querySelectorAll("[data-del-rec]").forEach((btn) => {
      btn.onclick = async () => {
        const msg = desk ? "确定永久删除本地磁盘上的该录制视频吗？" : "确定永久删除该录制视频并释放配额吗？";
        if (!confirm(msg)) return;
        try {
          await apiDelete(`/api/recordings/${btn.dataset.delRec}`);
          showToast(desk ? "已删除本地录制视频" : "已删除录制视频，配额已释放", "success");
          await loadRecordings();
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    });
  }

  async function loadRecordingHighlights(recId) {
    const wrap = $("playerHighlightsWrap");
    const box = $("playerHighlightChips");
    if (!wrap || !box) return;
    wrap.classList.add("hidden");
    box.innerHTML = "";
    try {
      const res = await apiGet(`/api/recordings/${encodeURIComponent(recId)}/highlights`);
      const items = res.highlights || [];
      if (!items.length) return;
      box.innerHTML = items.slice(0, 40).map((h) => {
        const dur = Number(h.duration_sec || 60);
        return `<button type="button" class="hl-chip" data-hl-off="${Number(h.offset_sec || 0)}" data-hl-dur="${dur}" title="${escapeHtml(h.detail || h.label)}">
          <span class="mono-text">${escapeHtml(formatDuration(h.offset_sec || 0))}</span>
          <span>${escapeHtml(h.label || h.kind)}</span>
        </button>`;
      }).join("");
      box.querySelectorAll("[data-hl-off]").forEach((chip) => {
        chip.onclick = () => {
          const off = Math.max(0, Number(chip.dataset.hlOff || 0));
          const dur = Math.min(600, Math.max(15, Number(chip.dataset.hlDur || 60)));
          const v = $("videoPlayerEl");
          if (v) {
            v.currentTime = off;
            v.play().catch(() => {});
          }
          if ($("clipStartInput")) $("clipStartInput").value = String(off);
          if ($("clipDurInput")) $("clipDurInput").value = String(dur);
          showToast(`已跳至 ${formatDuration(off)} 并填入切片起点`, "success");
        };
      });
      wrap.classList.remove("hidden");
    } catch (_) {}
  }

  async function openDirectLinkModal(recId) {
    try {
      const data = await apiGet(`/api/recordings/${encodeURIComponent(recId)}/direct_link`);
      const mb = (Number(data.size_bytes || 0) / (1024 * 1024)).toFixed(1);
      $("dlModalFileMeta").textContent = `${data.filename} · ${mb} MB · 免 Cookie 24 小时有效，支持 16 线程并行与断点续传`;
      $("dlDirectUrlInput").value = data.url || "";
      $("dlAria2Input").value = data.aria2c || "";
      $("directLinkModal").classList.remove("hidden");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function startFastMultiThreadDownload(recId, filename, knownSize) {
    if (state.fastDlAbort) {
      showToast("已有并行下载任务正在进行，请先等待或取消", "error");
      return;
    }
    let dlUrl = `/api/recordings/${encodeURIComponent(recId)}/download`;
    let totalSize = knownSize || 0;
    try {
      const info = await apiGet(`/api/recordings/${encodeURIComponent(recId)}/direct_link`);
      if (info.url) dlUrl = info.url;
      if (info.size_bytes) totalSize = Number(info.size_bytes);
      if (info.filename) filename = info.filename;
    } catch (_) {}

    // Fallback cleanly to native browser download on Safari / iOS / Firefox or small files (< 16 MB)
    if (typeof window.showSaveFilePicker !== "function" || totalSize < 16 * 1024 * 1024) {
      const a = document.createElement("a");
      a.href = dlUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      showToast("已启动高速直出下载（若需 16 线程下载请点「🔗 直链」粘贴至 IDM / Aria2 / 迅雷）", "success");
      return;
    }

    let fileHandle;
    try {
      fileHandle = await window.showSaveFilePicker({
        suggestedName: filename,
        types: [{ description: "Video File", accept: { "video/mp4": [".mp4", ".ts", ".flv"] } }],
      });
    } catch (err) {
      if (err && err.name === "AbortError") return;
      window.location.href = dlUrl;
      return;
    }

    const CHUNK_SIZE = 4 * 1024 * 1024; // 4 MB chunks
    const CONCURRENCY = 8;
    const totalChunks = Math.ceil(totalSize / CHUNK_SIZE);
    const ac = new AbortController();
    state.fastDlAbort = ac;

    const card = $("fastDlCard");
    card.classList.remove("hidden");
    $("fastDlBadge").textContent = `⚡ ${CONCURRENCY}线程并行极速下载`;
    $("fastDlName").textContent = filename;
    $("fastDlBar").style.width = "0%";
    $("fastDlSpeed").textContent = "启动中...";
    $("fastDlMeta").textContent = `0.0 MB / ${(totalSize / 1048576).toFixed(1)} MB · 共 ${totalChunks} 分片`;

    let writable = null;
    try {
      writable = await fileHandle.createWritable();
      let nextIdx = 0;
      let writeIdx = 0;
      let downloadedBytes = 0;
      const readyBuffers = new Map();
      const t0 = performance.now();

      const updateUi = () => {
        const elapsed = Math.max(0.25, (performance.now() - t0) / 1000);
        const speedMBs = downloadedBytes / 1048576 / elapsed;
        const pct = Math.min(100, (downloadedBytes / totalSize) * 100);
        const remSec = speedMBs > 0.01 ? Math.ceil((totalSize - downloadedBytes) / 1048576 / speedMBs) : 0;
        $("fastDlBar").style.width = `${pct.toFixed(1)}%`;
        $("fastDlSpeed").textContent = `${speedMBs.toFixed(2)} MB/s`;
        $("fastDlMeta").textContent = `${(downloadedBytes / 1048576).toFixed(1)} MB / ${(totalSize / 1048576).toFixed(1)} MB (${pct.toFixed(1)}%) · 预计剩余 ${formatDuration(remSec)}`;
      };

      let flushing = false;
      const flushOrdered = async () => {
        if (flushing) return;
        flushing = true;
        try {
          while (readyBuffers.has(writeIdx)) {
            const buf = readyBuffers.get(writeIdx);
            readyBuffers.delete(writeIdx);
            await writable.write(buf);
            writeIdx += 1;
          }
        } finally {
          flushing = false;
        }
      };

      const fetchChunkWithRetry = async (idx) => {
        const start = idx * CHUNK_SIZE;
        const end = Math.min(totalSize - 1, start + CHUNK_SIZE - 1);
        let lastErr = null;
        for (let attempt = 0; attempt < 4; attempt++) {
          if (ac.signal.aborted) throw new DOMException("Aborted", "AbortError");
          try {
            const resp = await fetch(dlUrl, {
              headers: { Range: `bytes=${start}-${end}` },
              signal: ac.signal,
            });
            if (resp.status !== 206 && resp.status !== 200) {
              throw new Error(`HTTP ${resp.status}`);
            }
            const ab = await resp.arrayBuffer();
            if (ab.byteLength !== (end - start + 1)) {
              throw new Error(`分片长度不匹配 (${ab.byteLength})`);
            }
            return ab;
          } catch (err) {
            if (ac.signal.aborted) throw err;
            lastErr = err;
            await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
          }
        }
        throw lastErr || new Error("分片下载失败");
      };

      const worker = async () => {
        while (!ac.signal.aborted) {
          // Backpressure: pause fetching ahead if write queue holds >= 12 chunks (48 MB) so RAM stays flat!
          while (readyBuffers.size >= CONCURRENCY + 4 && !ac.signal.aborted) {
            await flushOrdered();
            await new Promise((r) => setTimeout(r, 40));
          }
          const idx = nextIdx;
          if (idx >= totalChunks) break;
          nextIdx += 1;
          const buf = await fetchChunkWithRetry(idx);
          readyBuffers.set(idx, buf);
          downloadedBytes += buf.byteLength;
          updateUi();
          await flushOrdered();
        }
      };

      await Promise.all(Array.from({ length: Math.min(CONCURRENCY, totalChunks) }, () => worker()));
      await flushOrdered();
      await writable.close();
      writable = null;
      showToast(`极速下载完成：${filename}`, "success");
    } catch (err) {
      if (writable) {
        try { await writable.abort(); } catch (_) {}
      }
      if (err && err.name === "AbortError") {
        showToast("已取消并行下载");
      } else {
        showToast(`并行下载中断：${err?.message || err}`, "error");
      }
    } finally {
      state.fastDlAbort = null;
      card.classList.add("hidden");
    }
  }

  // ---------- Short-Video & Audience Portrait Analytics ----------

  function renderSvQuickAnchors() {
    const box = $("svQuickAnchors");
    if (!box) return;
    const rooms = (state.rooms || []).filter((r) => getRoomPlatform(r) === "douyin");
    if (!rooms.length) {
      box.innerHTML = `<span class="sub-text">暂无正在监控的抖音主播，可直接在上方输入达人名或视频链接</span>`;
      return;
    }
    box.innerHTML = rooms.map((r) => {
      const nm = r.room?.anchor_name || r.task?.alias || r.live_id;
      const su = r.room?.sec_uid || "";
      return `<button class="btn btn-secondary btn-xxs" data-sv-quick="${escapeHtml(nm)}" data-sv-sec="${escapeHtml(su)}">${escapeHtml(nm)}</button>`;
    }).join("");
    box.querySelectorAll("[data-sv-quick]").forEach((btn) => {
      btn.onclick = () => {
        setSvMode("creator");
        $("svQueryInput").value = btn.dataset.svQuick || "";
        runSvAnalysis({ query: btn.dataset.svQuick || "", sec_uid: btn.dataset.svSec || "" });
      };
    });
  }

  function setSvMode(mode) {
    state.svMode = mode === "video" ? "video" : "creator";
    document.querySelectorAll("#svModeTabs .sub-pill").forEach((b) => b.classList.toggle("active", b.dataset.svmode === state.svMode));
    $("svQueryInput").placeholder = state.svMode === "video"
      ? "粘贴抖音短视频链接（v.douyin.com / douyin.com/video/...）、分享文案或视频 ID..."
      : "输入达人昵称、抖音号或关键词（如：东方甄选、与辉同行）...";
  }

  async function runSvAnalysis(opts = {}) {
    const btn = $("svAnalyzeBtn");
    const raw = (opts.query ?? opts.input ?? $("svQueryInput").value ?? "").trim();
    const mode = opts.forceMode || state.svMode;
    if (!raw && !opts.sec_uid) {
      showToast(mode === "video" ? "请粘贴抖音短视频链接或视频 ID" : "请输入达人昵称或关键词", "error");
      return;
    }
    btn.disabled = true;
    btn.textContent = mode === "video" ? "正在采集评论与抽样画像..." : "正在检索达人与作品...";
    try {
      let res;
      if (mode === "video") {
        res = await apiPost("/api/shortvideo/analyze_video", {
          input: raw,
          video_meta: opts.video_meta || null,
          sample_profiles: 24,
        });
        state.svReport = res.report;
        renderSvVideoReport(res.report);
      } else {
        res = await apiPost("/api/shortvideo/analyze_creator", {
          query: raw,
          sec_uid: opts.sec_uid || "",
        });
        state.svReport = res.report;
        renderSvCreatorReport(res.report);
      }
      if (res.reports) {
        state.svReports = res.reports;
        renderSvReportsList();
      }
      showToast("短视频数据分析完成并已归档", "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "开始分析";
    }
  }

  function renderSvCreatorReport(rep) {
    if (!rep) return;
    $("svCreatorPane").classList.remove("hidden");
    $("svVideoPane").classList.add("hidden");
    const c = rep.creator || {};
    const s = rep.summary || {};

    $("svCreatorCard").innerHTML = `
      ${c.avatar ? `<img class="sv-avatar" src="${escapeHtml(c.avatar)}" alt="" />` : ""}
      <div style="flex:1;min-width:200px">
        <div class="head-inline">
          <h3 style="margin:0">${escapeHtml(c.nickname || rep.query || "检索结果")}</h3>
          ${c.unique_id ? `<span class="pill-muted mono-text">抖音号：${escapeHtml(c.unique_id)}</span>` : ""}
          ${c.enterprise_verify ? `<span class="badge badge-warm">${escapeHtml(c.enterprise_verify)}</span>` : ""}
          ${c.live_status === 1 ? `<span class="badge badge-danger">● 正在直播</span>` : ""}
        </div>
        <p class="sub-text" style="margin-top:4px">${escapeHtml(c.signature || "公开创作者档案与近期短视频聚合分析")}</p>
      </div>
      <div class="head-inline" style="gap:14px">
        <div><div class="sub-text">粉丝数</div><strong class="mono-text" style="font-size:17px">${formatCompact(c.follower_count || 0)}</strong></div>
        <div><div class="sub-text">总获赞</div><strong class="mono-text text-accent" style="font-size:17px">${formatCompact(c.total_favorited || 0)}</strong></div>
        <div><div class="sub-text">作品数</div><strong class="mono-text" style="font-size:17px">${Number(c.aweme_count || s.video_count || 0).toLocaleString("zh-CN")}</strong></div>
        <div><div class="sub-text">赞粉比</div><strong class="mono-text" style="font-size:17px">${Number(s.like_follower_ratio || 0).toFixed(1)}x</strong></div>
      </div>`;

    $("svCreatorKpis").innerHTML = `
      <div class="pk-stat-box"><span>样本视频数</span><strong>${s.video_count || 0} 条</strong></div>
      <div class="pk-stat-box"><span>平均点赞 / 评论</span><strong class="text-accent">${formatCompact(s.avg_digg || 0)} · ${formatCompact(s.avg_comment || 0)}</strong></div>
      <div class="pk-stat-box"><span>平均收藏 / 分享</span><strong>${formatCompact(s.avg_collect || 0)} · ${formatCompact(s.avg_share || 0)}</strong></div>
      <div class="pk-stat-box"><span>带货 / 广告视频</span><strong>${s.commerce_or_ad_count || 0} 条</strong></div>`;

    const hrs = rep.publish_hours || [];
    const pairs = [];
    for (let h = 0; h < 24; h += 2) {
      const a = hrs[h] || { count: 0, sum_digg: 0 };
      const b = hrs[h + 1] || { count: 0, sum_digg: 0 };
      pairs.push({ label: `${String(h).padStart(2, "0")}时`, count: (a.count || 0) + (b.count || 0), digg: (a.sum_digg || 0) + (b.sum_digg || 0) });
    }
    const maxCnt = Math.max(1, ...pairs.map((x) => x.count));
    $("svHoursBar").innerHTML = pairs.map((x) => {
      const ht = x.count > 0 ? Math.max(10, Math.round((x.count / maxCnt) * 68)) : 3;
      return `<div class="sv-hr-col" title="${x.label}：发布 ${x.count} 条，累计赞 ${formatCompact(x.digg)}"><span class="mono-text">${x.count || ""}</span><div class="sv-hr-bar" style="height:${ht}px;opacity:${x.count ? 1 : 0.18}"></div><span>${x.label}</span></div>`;
    }).join("");

    const tags = rep.top_hashtags || [];
    $("svHashtagCloud").innerHTML = !tags.length
      ? `<div class="empty-mini">暂无话题标签</div>`
      : tags.map((t, i) => `<span class="wchip ${i < 4 ? "hot" : ""}" title="均赞 ${formatCompact(t.avg_digg)}">#${escapeHtml(t.tag)}<small>${t.count}</small></span>`).join("");

    $("svDurBars").innerHTML = renderHbarRows(rep.duration_dist || [], "暂无时长分布");

    const vids = rep.videos || [];
    $("svWorksBody").innerHTML = !vids.length
      ? `<tr><td colspan="8" class="empty-mini">暂未检索到相关短视频，请更换关键词或配置登录态 Cookie</td></tr>`
      : vids.map((v, idx) => `
        <tr>
          <td style="max-width:300px">
            <div class="ecom-prod-cell">
              ${v.cover ? `<img class="ecom-thumb" src="${escapeHtml(safeImgUrl(v.cover))}" alt="" loading="lazy" />` : ""}
              <div style="min-width:0">
                <a href="${escapeHtml(v.video_url)}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none;font-weight:600;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(v.desc || v.aweme_id)}</a>
                <div class="sub-text">${escapeHtml(v.author_name || "")}${v.has_commerce || v.is_ads ? ` · <span class="text-accent">带货/广告</span>` : ""}${v.music_title ? ` · ♫ ${escapeHtml(v.music_title.slice(0, 14))}` : ""}</div>
              </div>
            </div>
          </td>
          <td class="mono-text" style="white-space:nowrap">${escapeHtml(v.create_str || "-")}</td>
          <td class="mono-text" style="text-align:right">${formatMinSec(v.duration_sec || 0)}</td>
          <td class="mono-text text-accent" style="text-align:right;font-weight:600">${formatCompact(v.digg_count || 0)}</td>
          <td class="mono-text" style="text-align:right">${formatCompact(v.comment_count || 0)}</td>
          <td class="mono-text" style="text-align:right">${formatCompact(v.collect_count || 0)}</td>
          <td class="mono-text" style="text-align:right">${formatCompact(v.share_count || 0)}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn btn-primary btn-xxs" data-sv-deep="${idx}">深度拆解</button>
          </td>
        </tr>`).join("");

    $("svWorksBody").querySelectorAll("[data-sv-deep]").forEach((btn) => {
      btn.onclick = () => {
        const v = vids[Number(btn.dataset.svDeep)];
        if (!v) return;
        setSvMode("video");
        $("svQueryInput").value = v.video_url || v.aweme_id;
        runSvAnalysis({ forceMode: "video", input: v.aweme_id, video_meta: v });
      };
    });
  }

  function renderSvVideoReport(rep) {
    if (!rep) return;
    $("svCreatorPane").classList.add("hidden");
    $("svVideoPane").classList.remove("hidden");
    const v = rep.video || {};
    const cs = rep.comments_summary || {};
    const pt = rep.portrait || {};

    $("svVideoHeadCard").innerHTML = `
      <div class="ecom-prod-cell" style="align-items:flex-start;gap:14px">
        ${v.cover ? `<img src="${escapeHtml(safeImgUrl(v.cover))}" style="width:74px;height:96px;border-radius:10px;object-fit:cover;flex-shrink:0" alt="" />` : ""}
        <div style="flex:1;min-width:200px">
          <div class="head-inline">
            <span class="badge badge-warm">短视频深度画像</span>
            <span class="mono-text sub-text">ID: ${escapeHtml(rep.aweme_id || v.aweme_id || "")}</span>
            ${v.author_name ? `<span class="badge badge-neutral">作者：${escapeHtml(v.author_name)}</span>` : ""}
            <a class="btn btn-ghost btn-xxs" href="${escapeHtml(v.video_url || `https://www.douyin.com/video/${rep.aweme_id}`)}" target="_blank" rel="noopener">打开原视频 ↗</a>
          </div>
          <h3 style="margin:6px 0 4px">${escapeHtml(v.desc || `抖音短视频 ${rep.aweme_id}`)}</h3>
          <div class="pk-stats-strip" style="margin:8px 0 0">
            <div class="pk-stat-box"><span>点赞数</span><strong class="text-accent">${formatCompact(v.digg_count || 0)}</strong></div>
            <div class="pk-stat-box"><span>评论数 (已采 ${cs.fetched_count || 0})</span><strong>${formatCompact(v.comment_count || cs.total_reported || 0)}</strong></div>
            <div class="pk-stat-box"><span>收藏 / 分享</span><strong>${formatCompact(v.collect_count || 0)} · ${formatCompact(v.share_count || 0)}</strong></div>
            <div class="pk-stat-box"><span>评论下单信号</span><strong class="pk-diff-pos">${cs.purchase_intent_count || 0} 条</strong></div>
          </div>
        </div>
      </div>`;

    $("svRegionSrc").textContent = `${pt.region_source || "真实 IP 属地"} (${pt.region_valid_total || 0})`;
    $("svRegionBars").innerHTML = renderHbarRows(pt.regions || [], "该视频暂无带地区标签的评论");

    const g = pt.gender || {};
    $("svSampleMeta").textContent = `抽样评论者 ${pt.sampled_profiles || 0} 人`;
    $("svGenderBar").innerHTML = g.known_total > 0
      ? `<div class="sb-f" style="width:${g.female_pct}%"></div><div class="sb-m" style="width:${g.male_pct}%"></div>`
      : `<div class="sb-f" style="width:50%;opacity:.25"></div><div class="sb-m" style="width:50%;opacity:.25"></div>`;
    $("svGenderLegend").innerHTML = `<span>女 ${Number(g.female_pct || 0).toFixed(1)}% (${g.female || 0})</span><span>男 ${Number(g.male_pct || 0).toFixed(1)}% (${g.male || 0})</span>`;
    $("svAvgAge").textContent = pt.age_valid_total > 0 ? `有效 ${pt.age_valid_total} 人 · 均龄 ${pt.avg_age} 岁` : "暂无公开年龄";
    $("svAgeBars").innerHTML = renderHbarRows((pt.ages || []).filter((x) => x.count > 0), "抽样用户未公开年龄");

    $("svTierBars").innerHTML = renderHbarRows(pt.follower_tiers || [], "暂无评论者抽样");
    const ap = pt.apple_signal || {};
    $("svAppleBox").innerHTML = `<strong>终端与系统信号</strong><div class="sub-text" style="margin-top:3px">Apple ID 绑定占比：<strong>${ap.pct || 0}%</strong> (${ap.bound || 0}/${ap.sampled || 0})<br/>${escapeHtml(ap.note || "")}</div>`;

    const sent = cs.sentiment || {};
    $("svSentBadge").textContent = `正向 ${sent.positive_pct || 0}% · 负向 ${sent.negative_pct || 0}%`;
    const words = cs.top_words || [];
    $("svCmtWords").innerHTML = !words.length
      ? `<div class="empty-mini">暂无高频评论词</div>`
      : words.map((w, i) => `<span class="wchip ${i < 5 ? "hot" : ""}">${escapeHtml(w.word)}<small>${w.count}</small></span>`).join("");

    const ps = cs.presale_samples || [];
    $("svPresaleList").innerHTML = !ps.length
      ? `<div class="empty-mini">未检测到明显购前提问评论</div>`
      : ps.map((x) => `<div class="mini-feed-item"><div class="mf-meta"><span class="badge badge-neutral">${escapeHtml(x.category)}</span><span>${escapeHtml(x.nickname)} · ${escapeHtml(x.ip || "")}</span></div><div>${escapeHtml(x.text)}</div></div>`).join("");

    const topC = cs.top_comments || [];
    $("svCmtCount").textContent = `已抓取 ${cs.fetched_count || 0} 条评论`;
    $("svTopComments").innerHTML = !topC.length
      ? `<div class="empty-mini">暂无评论数据</div>`
      : topC.map((c) => `<div class="mini-feed-item"><div class="mf-meta"><strong>${escapeHtml(c.nickname)} ${c.ip_label ? `(${escapeHtml(c.ip_label)})` : ""}</strong><span class="mono-text">👍 ${c.digg_count} · 💬 ${c.reply_count}</span></div><div>${escapeHtml(c.text)}</div></div>`).join("");

    const rels = rep.related_videos || [];
    $("svRelatedCard").classList.toggle("hidden", !rels.length);
    $("svRelatedBody").innerHTML = rels.map((rv, idx) => `
      <tr>
        <td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(rv.desc || rv.aweme_id)}</td>
        <td>${escapeHtml(rv.author_name || "-")}</td>
        <td class="mono-text text-accent" style="text-align:right">${formatCompact(rv.digg_count || 0)}</td>
        <td class="mono-text" style="text-align:right">${formatCompact(rv.comment_count || 0)}</td>
        <td style="text-align:right"><button class="btn btn-secondary btn-xxs" data-sv-rel="${idx}">拆解</button></td>
      </tr>`).join("");
    $("svRelatedBody").querySelectorAll("[data-sv-rel]").forEach((btn) => {
      btn.onclick = () => {
        const rv = rels[Number(btn.dataset.svRel)];
        if (rv) runSvAnalysis({ forceMode: "video", input: rv.aweme_id, video_meta: rv });
      };
    });
  }

  async function loadSvReports() {
    try {
      const res = await apiGet("/api/shortvideo/reports");
      state.svReports = res.reports || [];
      renderSvReportsList();
    } catch (_) {}
  }

  function renderSvReportsList() {
    const tbody = $("svReportsBody");
    if (!tbody) return;
    const list = state.svReports || [];
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="4" class="empty-mini">暂无历史分析报告</td></tr>`;
      return;
    }
    tbody.innerHTML = list.map((r) => `
      <tr>
        <td><span class="badge ${r.mode === "video" ? "badge-warm" : "badge-neutral"}">${r.mode === "video" ? "单视频画像" : "达人作品"}</span></td>
        <td><strong>${escapeHtml(r.title)}</strong></td>
        <td class="mono-text">${escapeHtml(r.created_at)}</td>
        <td style="text-align:right;white-space:nowrap">
          <button class="btn btn-secondary btn-xxs" data-sv-open="${r.id}">查看</button>
          <button class="btn btn-outline-danger btn-xxs" data-sv-del="${r.id}">删除</button>
        </td>
      </tr>`).join("");
    tbody.querySelectorAll("[data-sv-open]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const res = await apiGet(`/api/shortvideo/reports/${btn.dataset.svOpen}`);
          state.svReport = res.report;
          if (res.mode === "video") renderSvVideoReport(res.report);
          else renderSvCreatorReport(res.report);
        } catch (err) { showToast(err.message, "error"); }
      };
    });
    tbody.querySelectorAll("[data-sv-del]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const res = await apiDelete(`/api/shortvideo/reports/${btn.dataset.svDel}`);
          state.svReports = res.reports || [];
          renderSvReportsList();
          showToast("已删除该分析报告");
        } catch (err) { showToast(err.message, "error"); }
      };
    });
  }

  // ---------- Douyin Real-Time Hot Boards (热点榜 / 上升榜 / 视频热度榜) ----------

  function hbRankBadgeHtml(rank, isPinned) {
    if (isPinned || rank === 0) return `<span class="hb-rank-num rpin">置顶</span>`;
    const cls = rank === 1 ? "r1" : rank === 2 ? "r2" : rank === 3 ? "r3" : "";
    return `<span class="hb-rank-num ${cls}">${rank}</span>`;
  }

  function hbWordLabelHtml(lbl) {
    if (!lbl) return "";
    const cls = lbl === "新" || lbl === "首发" ? "new" : lbl === "热" || lbl === "荐" ? "warm" : "";
    return `<span class="hb-badge-tag ${cls}">${escapeHtml(lbl)}</span>`;
  }

  async function loadHotBoard(forceRefresh = false) {
    const tab = state.hbTab || "hot_search";
    const btn = $("hbRefreshBtn");
    if (btn) { btn.disabled = true; btn.textContent = "加载中..."; }
    try {
      if (tab === "hot_search") {
        const res = await apiGet(`/api/boards/hot_search?sub=${encodeURIComponent(state.hbHotSub)}&refresh=${forceRefresh ? 1 : 0}`);
        state.hbData.hot_search = res;
        if ($("hbUpdatedAt")) $("hbUpdatedAt").textContent = `更新于 ${res.updated_at || "-"}`;
        if ($("hbHotActiveTime")) $("hbHotActiveTime").textContent = res.active_time ? `官方榜单时间：${res.active_time}` : "";
      } else if (tab === "rising") {
        const res = await apiGet(`/api/boards/rising?refresh=${forceRefresh ? 1 : 0}`);
        state.hbData.rising = res;
        if ($("hbUpdatedAt")) $("hbUpdatedAt").textContent = `更新于 ${res.updated_at || "-"}`;
      } else if (tab === "hot_videos") {
        const res = await apiGet(`/api/boards/hot_videos?channel=${encodeURIComponent(state.hbVideoCh)}&mode=hot&refresh=${forceRefresh ? 1 : 0}`);
        state.hbData.hot_videos = res;
        if ($("hbUpdatedAt")) $("hbUpdatedAt").textContent = `更新于 ${res.updated_at || "-"}`;
      }
      renderHotBoard();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "刷新榜单"; }
    }
  }

  function renderVideoBoardRows(tbodyEl, items, metricKey, emptyMsg) {
    const kw = (state.hbSearch || "").trim().toLowerCase();
    const list = (items || []).filter((v) => {
      if (!kw) return true;
      return `${v.desc || ""} ${v.author_name || ""} ${(v.hashtags || []).join(" ")}`.toLowerCase().includes(kw);
    });
    if (!list.length) {
      tbodyEl.innerHTML = `<tr><td colspan="8" class="empty-mini">${escapeHtml(emptyMsg || "暂无匹配的视频榜单数据")}</td></tr>`;
      return;
    }
    tbodyEl.innerHTML = list.map((v, idx) => `
      <tr>
        <td>${hbRankBadgeHtml(v.rank || (idx + 1), false)}</td>
        <td style="max-width:340px">
          <div class="ecom-prod-cell">
            ${v.cover ? `<img class="ecom-thumb" src="${escapeHtml(safeImgUrl(v.cover))}" alt="" loading="lazy" />` : ""}
            <div style="min-width:0">
              <a href="${escapeHtml(v.video_url)}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none;font-weight:600;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(v.desc)}">${escapeHtml(v.desc || v.aweme_id)}</a>
              <div class="sub-text">
                <strong>${escapeHtml(v.author_name || "抖音作者")}</strong>
                ${v.channel_label ? ` · <span class="badge badge-neutral" style="padding:0 5px;font-size:10px">${escapeHtml(v.channel_label)}</span>` : ""}
                ${v.duration_sec > 0 ? ` · ${formatMinSec(v.duration_sec)}` : ""}
              </div>
            </div>
          </div>
        </td>
        <td class="mono-text" style="white-space:nowrap">${escapeHtml(v.age_label || v.create_str || "-")}</td>
        <td class="mono-text text-accent" style="text-align:right;font-weight:700">${formatCompact(v[metricKey] || 0)}</td>
        <td class="mono-text" style="text-align:right">${formatCompact(v.digg_count || 0)}</td>
        <td class="mono-text" style="text-align:right">${formatCompact(v.comment_count || 0)}</td>
        <td class="mono-text" style="text-align:right">${formatCompact(v.collect_count || 0)} / ${formatCompact(v.share_count || 0)}</td>
        <td style="text-align:right;white-space:nowrap">
          <a class="btn btn-ghost btn-xxs" href="${escapeHtml(v.video_url)}" target="_blank" rel="noopener">原视频 ↗</a>
          <button class="btn btn-primary btn-xxs" data-hb-deep-idx="${idx}">深度拆解</button>
        </td>
      </tr>`).join("");

    tbodyEl.querySelectorAll("[data-hb-deep-idx]").forEach((btn) => {
      btn.onclick = () => {
        const v = list[Number(btn.dataset.hbDeepIdx)];
        if (!v) return;
        switchView("shortvideo");
        setSvMode("video");
        $("svQueryInput").value = v.video_url || v.aweme_id;
        runSvAnalysis({ forceMode: "video", input: v.aweme_id, video_meta: v });
      };
    });
  }

  function renderHotBoard() {
    const tab = state.hbTab || "hot_search";
    $("hbHotSearchSubs").classList.toggle("hidden", tab !== "hot_search");
    $("hbRisingSubs").classList.toggle("hidden", tab !== "rising");
    $("hbVideoSubs").classList.toggle("hidden", tab !== "hot_videos");
    $("hbPaneHotSearch").classList.toggle("hidden", tab !== "hot_search");
    $("hbPaneRising").classList.toggle("hidden", tab !== "rising");
    $("hbPaneHotVideos").classList.toggle("hidden", tab !== "hot_videos");

    const kw = (state.hbSearch || "").trim().toLowerCase();

    if (tab === "hot_search") {
      const items = (state.hbData.hot_search?.items || []).filter((x) => !kw || (x.word || "").toLowerCase().includes(kw));
      const tbody = $("hbHotSearchBody");
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty-mini">暂无匹配的热点词条</td></tr>`;
        return;
      }
      tbody.innerHTML = items.map((x) => `
        <tr>
          <td>${hbRankBadgeHtml(x.rank, x.is_top_pinned)}</td>
          <td>
            <div class="ecom-prod-cell">
              ${x.cover ? `<img class="ecom-thumb" src="${escapeHtml(safeImgUrl(x.cover))}" alt="" loading="lazy" />` : ""}
              <div style="min-width:0">
                <a href="${escapeHtml(x.search_url)}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none;font-weight:600">${escapeHtml(x.word)}</a>
                ${hbWordLabelHtml(x.label_text)}
              </div>
            </div>
          </td>
          <td class="mono-text text-accent" style="text-align:right;font-weight:700">${x.hot_value > 0 ? formatCompact(x.hot_value) : "-"}</td>
          <td class="mono-text" style="text-align:right">${x.view_count > 0 ? formatCompact(x.view_count) : "-"}</td>
          <td class="mono-text" style="text-align:right">${x.video_count > 0 ? x.video_count + " 条" : "-"}</td>
          <td class="mono-text">${escapeHtml(x.event_time_str || "-")}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn btn-secondary btn-xxs" data-hb-search-word="${escapeHtml(x.word)}">搜热点视频</button>
            ${x.group_id ? `<button class="btn btn-primary btn-xxs" data-hb-gid="${escapeHtml(x.group_id)}" data-hb-gword="${escapeHtml(x.word)}">拆解代表视频</button>` : ""}
          </td>
        </tr>`).join("");
      wireHotWordActions(tbody);
    } else if (tab === "rising") {
      const rmode = state.hbRisingMode || "words";
      $("hbRisingWordsWrap").classList.toggle("hidden", rmode !== "words");
      $("hbRisingVideosWrap").classList.toggle("hidden", rmode !== "videos");
      if (rmode === "words") {
        const items = (state.hbData.rising?.trending_words || []).filter((x) => !kw || (x.word || "").toLowerCase().includes(kw));
        const tbody = $("hbRisingWordsBody");
        if (!items.length) {
          tbody.innerHTML = `<tr><td colspan="5" class="empty-mini">暂无匹配的官方上升热点</td></tr>`;
          return;
        }
        tbody.innerHTML = items.map((x) => `
          <tr>
            <td>${hbRankBadgeHtml(x.rank, false)}</td>
            <td>
              <div class="ecom-prod-cell">
                ${x.cover ? `<img class="ecom-thumb" src="${escapeHtml(safeImgUrl(x.cover))}" alt="" loading="lazy" />` : ""}
                <div style="min-width:0">
                  <a href="${escapeHtml(x.search_url)}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none;font-weight:600">${escapeHtml(x.word)}</a>
                  <span class="hb-badge-tag new">上升中</span>
                  ${hbWordLabelHtml(x.label_text)}
                </div>
              </div>
            </td>
            <td class="mono-text" style="text-align:right">${x.video_count > 0 ? x.video_count + " 条" : "-"}</td>
            <td class="mono-text">${escapeHtml(x.event_time_str || "-")}</td>
            <td style="text-align:right;white-space:nowrap">
              <button class="btn btn-secondary btn-xxs" data-hb-search-word="${escapeHtml(x.word)}">搜热点视频</button>
              ${x.group_id ? `<button class="btn btn-primary btn-xxs" data-hb-gid="${escapeHtml(x.group_id)}" data-hb-gword="${escapeHtml(x.word)}">拆解代表视频</button>` : ""}
            </td>
          </tr>`).join("");
        wireHotWordActions(tbody);
      } else {
        renderVideoBoardRows($("hbRisingVideosBody"), state.hbData.rising?.rising_videos || [], "velocity_score", "暂无匹配的飙升视频");
      }
    } else if (tab === "hot_videos") {
      renderVideoBoardRows($("hbHotVideosBody"), state.hbData.hot_videos?.items || [], "heat_score", "暂无匹配的热门视频");
    }
  }

  function wireHotWordActions(tbody) {
    tbody.querySelectorAll("[data-hb-search-word]").forEach((btn) => {
      btn.onclick = () => {
        const w = btn.dataset.hbSearchWord || "";
        if (!w) return;
        switchView("shortvideo");
        setSvMode("creator");
        $("svQueryInput").value = w;
        runSvAnalysis({ query: w });
      };
    });
    tbody.querySelectorAll("[data-hb-gid]").forEach((btn) => {
      btn.onclick = () => {
        const gid = btn.dataset.hbGid || "";
        const gw = btn.dataset.hbGword || "";
        if (!gid) return;
        switchView("shortvideo");
        setSvMode("video");
        $("svQueryInput").value = `https://www.douyin.com/video/${gid}`;
        runSvAnalysis({ forceMode: "video", input: gid, video_meta: { aweme_id: gid, desc: gw, video_url: `https://www.douyin.com/video/${gid}` } });
      };
    });
  }

  // ---------- Multi-Dimensional Douyin Product Rankings (商品榜单) ----------

  async function loadProductBoard(forceRefresh = false) {
    const tab = state.pbTab || "hot_24h";
    const btn = $("pbRefreshBtn");
    if (btn) { btn.disabled = true; btn.textContent = "拉取中..."; }
    try {
      let url = "";
      const refQ = forceRefresh ? "1" : "0";
      if (tab === "hot_24h") {
        url = `/api/product_boards/hot_24h?category=${encodeURIComponent(state.pbCat)}&price_band=${encodeURIComponent(state.pbPriceBand)}&sort=hot&refresh=${refQ}`;
      } else if (tab === "sales") {
        url = `/api/product_boards/sales?category=${encodeURIComponent(state.pbCat)}&price_band=${encodeURIComponent(state.pbPriceBand)}&sort=${encodeURIComponent(state.pbSalesSort)}&refresh=${refQ}`;
      } else if (tab === "search") {
        url = `/api/product_boards/search?category=${encodeURIComponent(state.pbSearchCat)}&keyword=${encodeURIComponent(state.pbSearchSeed)}&refresh=${refQ}`;
      } else if (tab === "live_ecom") {
        url = `/api/product_boards/live_ecom?refresh=${refQ}`;
      } else {
        url = `/api/product_boards/seeding?refresh=${refQ}`;
      }
      const res = await apiGet(url);
      state.pbData[tab] = res;
      renderProductBoard();
    } catch (err) {
      showToast(`加载商品榜单失败: ${err.message}`, "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "刷新榜单"; }
    }
  }

  function renderProductBoard() {
    const tab = state.pbTab || "hot_24h";
    const data = state.pbData[tab];
    const isProdTable = tab === "hot_24h" || tab === "sales";

    $("pbProductFilters").classList.toggle("hidden", !isProdTable);
    $("pbSalesSortRow").classList.toggle("hidden", tab !== "sales");
    $("pbSearchFilters").classList.toggle("hidden", tab !== "search");

    $("pbPaneProducts").classList.toggle("hidden", !isProdTable);
    $("pbPaneSearch").classList.toggle("hidden", tab !== "search");
    $("pbPaneLiveEcom").classList.toggle("hidden", tab !== "live_ecom");
    $("pbPaneSeeding").classList.toggle("hidden", tab !== "seeding");

    if (!data) return;
    $("pbUpdatedAt").textContent = `更新 ${data.updated_at || "--:--:--"}`;

    const needLogin = Boolean(data.need_login_for_live_scan || data.need_login);
    $("pbLoginBanner").classList.toggle("hidden", !(needLogin && (isProdTable || tab === "live_ecom")));

    const kw = (state.pbFilter || "").trim().toLowerCase();
    const rkCls = (rk) => (rk === 1 ? "r1" : rk === 2 ? "r2" : rk === 3 ? "r3" : "");

    // 1. 24h Hot-Selling & Sales Products Table (Strictly Douyin Site-Wide)
    if (isProdTable) {
      const s = data.summary || {};
      const scanHint = s.last_scan_at ? ` · 最近采集 ${s.last_scan_at}` : "";
      const scannedTxt = s.scanned_rooms > 0 ? `（最近扫描 ${s.scanned_rooms} 间，命中 ${s.hit_rooms || 0} 间在讲）` : "";
      const sortLabel = { sales: "峰值销量", gmv: "估算 GMV", high_price: "高客单 (¥199+)", explain: "高频主推" }[state.pbSalesSort] || "峰值销量";
      $("pbSourceNote").textContent = tab === "hot_24h"
        ? `纯抖音全站排行（不含个人监控房间）· 抖音官方「带货总榜 TOP 100」近 24h 滚动实采（库内 ${s.catalog_24h_count || 0} 品${scannedTxt}，每 10 分钟自动采集${scanHint}）。注：抖音网页端未开放商城全站 24h 销量总榜接口，本榜以官方 TOP 100 带货榜实时商品卡销量聚合为准。`
        : `纯抖音全站排行（不含个人监控房间）· 抖音官方「带货总榜 TOP 100」近 7 天滚动实采库（共 ${s.catalog_7d_count || 0} 品${scanHint}）· 当前排序：${sortLabel}`;
      $("pbKpiStrip").innerHTML = `
        <div class="pk-stat-box"><span>当前上榜商品</span><strong>${formatCompact(s.total_products || 0)} 品</strong></div>
        <div class="pk-stat-box"><span>平均客单价</span><strong class="text-accent">${s.avg_price > 0 ? "¥" + Number(s.avg_price).toFixed(1) : "-"}</strong></div>
        <div class="pk-stat-box"><span>上榜热卖总件数</span><strong>${formatCompact(s.sum_sales_24h || 0)} 件</strong></div>
        <div class="pk-stat-box"><span>估算总 GMV</span><strong class="pk-diff-pos">${s.sum_est_gmv > 0 ? "¥" + formatCompact(Math.round(s.sum_est_gmv)) : "-"}</strong></div>
      `;

      let rows = data.items || [];
      if (kw) {
        rows = rows.filter((p) =>
          (p.title || "").toLowerCase().includes(kw)
          || (p.anchor_name || "").toLowerCase().includes(kw)
          || (p.category_label || "").toLowerCase().includes(kw)
          || (p.product_id || "").includes(kw)
        );
      }
      const tbody = $("pbProductsBody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="8" class="empty-mini">当前筛选条件下暂无全站实采商品（请确认已配置有效抖音登录态 Cookie 后点击右上角「刷新榜单」，系统也会每 10 分钟自动滚动采集官方带货总榜 TOP 100）</td></tr>`;
        return;
      }
      tbody.innerHTML = rows.map((p, i) => {
        const rk = p.rank || i + 1;
        const thumb = p.cover
          ? `<img class="pb-thumb" src="${escapeHtml(safeImgUrl(p.cover))}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'" />`
          : `<div class="pb-thumb" style="display:flex;align-items:center;justify-content:center;font-size:16px">🛍️</div>`;
        const tagsHtml = [
          `<span class="pb-tag">${escapeHtml(p.category_label || "综合好物")}</span>`,
          p.is_explaining ? `<span class="pb-tag live">正在讲解</span>` : "",
          p.room_count > 1 ? `<span class="pb-tag accent">${p.room_count} 直播间同卖</span>` : "",
          p.explain_count > 1 ? `<span class="pb-tag teal">捕 ${p.explain_count} 轮</span>` : "",
          ...(p.benefit_tags || []).slice(0, 2).map((t) => `<span class="pb-tag good">${escapeHtml(t)}</span>`),
        ].filter(Boolean).join("");
        const origHtml = p.regular_price > p.price && p.price > 0
          ? `<span class="pb-price-orig">¥${Number(p.regular_price).toFixed(0)}</span>` : "";
        const discHtml = p.discount_label ? `<span class="pb-disc-badge">${escapeHtml(p.discount_label)}</span>` : "";
        const gmvTxt = p.total_est_gmv > 0 ? `¥${formatCompact(Math.round(p.total_est_gmv))}` : (p.gmv_24h > 0 ? `¥${formatCompact(Math.round(p.gmv_24h))}` : "-");
        const rankBadge = p.anchor_rank > 0
          ? `<span class="pb-tag accent" style="margin-right:4px">带货榜 #${p.anchor_rank}</span>`
          : "";
        const scoreTxt = p.anchor_score_str ? `热度 ${escapeHtml(p.anchor_score_str)}` : "";
        const metaLine = [scoreTxt, p.updated_at ? escapeHtml(p.updated_at) : ""].filter(Boolean).join(" · ");
        return `
          <tr>
            <td><span class="hb-rank-num ${rkCls(rk)}">${rk}</span></td>
            <td>
              <div class="pb-prod-cell">
                ${thumb}
                <div>
                  <div class="pb-prod-title" title="${escapeHtml(p.title)}">${escapeHtml(p.title)}</div>
                  <div class="pb-meta-tags">${tagsHtml}</div>
                </div>
              </div>
            </td>
            <td style="text-align:right;white-space:nowrap">
              <span class="pb-price-main">${p.price > 0 ? "¥" + Number(p.price).toFixed(2) : "-"}</span>${origHtml}${discHtml}
            </td>
            <td style="text-align:right" class="mono-text">
              <strong>${p.sales_24h > 0 ? formatCompact(p.sales_24h) : "-"}</strong>
            </td>
            <td style="text-align:right" class="mono-text">${p.sales_total > 0 ? formatCompact(p.sales_total) : "-"}</td>
            <td style="text-align:right" class="mono-text"><strong>${gmvTxt}</strong></td>
            <td>
              <div style="font-size:12.5px;font-weight:600;max-width:210px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(p.anchor_name || "-")}">${escapeHtml(p.anchor_name || "-")}</div>
              <div class="sub-text" style="font-size:11px;margin-top:2px">${rankBadge}${metaLine || escapeHtml(p.source_label || "")}</div>
            </td>
            <td style="text-align:right;white-space:nowrap">
              <button class="btn btn-primary btn-xxs" data-pb-analyze-idx="${i}">深度分析</button>
              ${p.detail_url ? `<a class="btn btn-ghost btn-xxs" href="${escapeHtml(p.detail_url)}" target="_blank" rel="noopener">详情</a>` : ""}
            </td>
          </tr>`;
      }).join("");

      tbody.querySelectorAll("[data-pb-analyze-idx]").forEach((btn) => {
        btn.onclick = () => {
          const item = rows[Number(btn.dataset.pbAnalyzeIdx)];
          if (!item) return;
          const q = item.product_id || item.detail_url || item.title;
          switchView("product");
          $("prodQueryInput").value = q;
          runProductAnalysis({ input: q, product_meta: item });
        };
      });
      return;
    }

    // 2. Official Douyin Product Search Board
    if (tab === "search") {
      $("pbSourceNote").textContent = data.source_note || "数据实时采自抖音官方搜索电商模型。";
      let rows = data.items || [];
      if (kw) {
        rows = rows.filter((x) =>
          (x.keyword || "").toLowerCase().includes(kw) || (x.category_label || "").toLowerCase().includes(kw)
        );
      }
      const avgEcpm = rows.length ? (rows.reduce((a, b) => a + Number(b.ecpm_score || 0), 0) / rows.length) : 0;
      const maxCvr = rows.length ? Math.max(...rows.map((x) => Number(x.ecom_cvr_index || 0))) : 0;
      const topWord = rows[0]?.keyword || "-";
      $("pbKpiStrip").innerHTML = `
        <div class="pk-stat-box"><span>实时商品热搜词</span><strong>${rows.length} 个</strong></div>
        <div class="pk-stat-box"><span>当前榜首热词</span><strong class="text-accent">${escapeHtml(topWord)}</strong></div>
        <div class="pk-stat-box"><span>峰值电商转化指数</span><strong>${maxCvr.toFixed(1)}</strong></div>
        <div class="pk-stat-box"><span>平均商业价值 eCPM</span><strong>${avgEcpm.toFixed(1)}</strong></div>
      `;

      const tbody = $("pbSearchBody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="8" class="empty-mini">暂无匹配的商品搜索热词</td></tr>`;
        return;
      }
      tbody.innerHTML = rows.map((x, i) => {
        const rk = x.rank || i + 1;
        const tags = [
          `<span class="pb-tag">${escapeHtml(x.category_label || "综合好物")}</span>`,
          ...(x.intent_tags || []).map((t) => {
            const c = t.includes("高转化") ? "accent" : t.includes("商品卡") ? "teal" : t.includes("直播") ? "live" : "good";
            return `<span class="pb-tag ${c}">${escapeHtml(t)}</span>`;
          }),
        ].join("");
        return `
          <tr>
            <td><span class="hb-rank-num ${rkCls(rk)}">${rk}</span></td>
            <td>
              <div style="font-weight:700;font-size:13.5px">${escapeHtml(x.keyword)}</div>
              <div class="pb-meta-tags">${tags}</div>
            </td>
            <td style="text-align:right" class="mono-text"><strong class="text-accent">${Number(x.composite_score || 0).toFixed(1)}</strong></td>
            <td style="text-align:right" class="mono-text">${Number(x.ecom_cvr_index || 0).toFixed(2)}</td>
            <td style="text-align:right" class="mono-text">${Number(x.ecpm_score || 0).toFixed(1)}</td>
            <td style="text-align:right" class="mono-text">
              <div>${Number(x.ecom_shw_index || 0).toFixed(1)}</div>
              <div class="sub-text" style="font-size:10.5px">卡 ${Number(x.shw_good_index || 0).toFixed(1)} / 播 ${Number(x.shw_live_index || 0).toFixed(1)}</div>
            </td>
            <td style="text-align:right" class="mono-text">${Number(x.rough_score || 0).toFixed(1)}</td>
            <td style="text-align:right;white-space:nowrap">
              <button class="btn btn-primary btn-xxs" data-pbs-prod="${escapeHtml(x.keyword)}">商品分析</button>
              <button class="btn btn-secondary btn-xxs" data-pbs-sv="${escapeHtml(x.keyword)}">短视频</button>
              <a class="btn btn-ghost btn-xxs" href="${escapeHtml(x.search_url)}" target="_blank" rel="noopener">搜同款</a>
            </td>
          </tr>`;
      }).join("");

      tbody.querySelectorAll("[data-pbs-prod]").forEach((btn) => {
        btn.onclick = () => {
          const w = btn.dataset.pbsProd || "";
          switchView("product");
          $("prodQueryInput").value = w;
          runProductAnalysis({ input: w });
        };
      });
      tbody.querySelectorAll("[data-pbs-sv]").forEach((btn) => {
        btn.onclick = () => {
          const w = btn.dataset.pbsSv || "";
          switchView("shortvideo");
          setSvMode("creator");
          $("svQueryInput").value = w;
          runSvAnalysis({ query: w });
        };
      });
      return;
    }

    // 3. Official Site-Wide Live E-Commerce Rooms Board (带货总榜 TOP 100)
    if (tab === "live_ecom") {
      $("pbSourceNote").textContent = data.source_note || "同步自抖音官方「带货总榜 TOP 100」。";
      let rows = data.items || [];
      if (kw) {
        rows = rows.filter((r) =>
          (r.anchor_name || "").toLowerCase().includes(kw)
          || (r.display_id || "").toLowerCase().includes(kw)
          || (r.top_product_title || "").toLowerCase().includes(kw)
          || (r.category_label || "").toLowerCase().includes(kw)
        );
      }
      const millionCnt = rows.filter((r) => Number(r.score_num || 0) >= 1000000 || String(r.score_str || "").includes("100万+")).length;
      const withProd = rows.filter((r) => Boolean(r.top_product_title)).length;
      const topAnchor = rows[0]?.anchor_name || "-";
      $("pbKpiStrip").innerHTML = `
        <div class="pk-stat-box"><span>官方带货榜上榜</span><strong>${rows.length} 场</strong></div>
        <div class="pk-stat-box"><span>100万+ 爆款间</span><strong class="text-accent">${millionCnt} 场</strong></div>
        <div class="pk-stat-box"><span>当前榜首主播</span><strong style="font-size:14px">${escapeHtml(topAnchor)}</strong></div>
        <div class="pk-stat-box"><span>已抓到在讲商品</span><strong>${withProd} 场</strong></div>
      `;

      const tbody = $("pbLiveEcomBody");
      if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="8" class="empty-mini">暂未获取到抖音官方带货总榜数据，请点击右上角「刷新榜单」重试</td></tr>`;
        return;
      }
      tbody.innerHTML = rows.map((r, i) => {
        const rk = r.rank || i + 1;
        const av = r.avatar
          ? `<img class="pb-avatar" src="${escapeHtml(r.avatar)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'" />`
          : `<div class="pb-avatar" style="display:flex;align-items:center;justify-content:center">📺</div>`;
        const prodCell = r.top_product_title
          ? `<div style="display:flex;align-items:center;gap:6px;max-width:290px">
               ${r.top_product_explaining ? `<span class="pb-tag live" style="flex-shrink:0">讲解</span>` : ""}
               <span style="font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(r.top_product_title)}">${escapeHtml(r.top_product_title)}</span>
             </div>`
          : `<span class="sub-text">${data.need_login ? "登录抖音可直读在讲商品" : "当前未弹窗讲解"}</span>`;
        return `
          <tr>
            <td><span class="hb-rank-num ${rkCls(rk)}">${rk}</span></td>
            <td>
              <div class="pb-prod-cell">
                ${av}
                <div>
                  <div style="font-weight:700;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(r.anchor_name)}">${escapeHtml(r.anchor_name)}</div>
                  <div class="sub-text" style="font-size:11px">${r.display_id ? "抖音号 " + escapeHtml(r.display_id) : "官方带货榜在播"}</div>
                </div>
              </div>
            </td>
            <td><span class="pb-tag">${escapeHtml(r.category_label || "综合好物")}</span></td>
            <td style="text-align:right" class="mono-text"><strong class="text-accent">${escapeHtml(r.score_str || "-")}</strong></td>
            <td>${prodCell}</td>
            <td style="text-align:right;white-space:nowrap" class="mono-text">${r.top_product_price > 0 ? "¥" + Number(r.top_product_price).toFixed(2) : "-"}</td>
            <td style="text-align:right" class="mono-text"><strong>${r.top_product_sales > 0 ? formatCompact(r.top_product_sales) : "-"}</strong></td>
            <td style="text-align:right;white-space:nowrap">
              ${r.web_rid ? `<button class="btn btn-primary btn-xxs" data-pb-mon="${escapeHtml(r.web_rid)}" data-pb-mon-name="${escapeHtml(r.anchor_name)}">+ 加入监控</button>` : `<button class="btn btn-secondary btn-xxs" data-pb-sv-anchor="${escapeHtml(r.anchor_name)}">查主播</button>`}
              <a class="btn btn-ghost btn-xxs" href="${escapeHtml(r.room_url)}" target="_blank" rel="noopener">打开</a>
            </td>
          </tr>`;
      }).join("");

      tbody.querySelectorAll("[data-pb-mon]").forEach((btn) => {
        btn.onclick = async () => {
          const wrid = btn.dataset.pbMon || "";
          const aname = btn.dataset.pbMonName || wrid;
          if (!wrid) return;
          btn.disabled = true;
          try {
            const res = await apiPost("/api/rooms/add", { live_id: wrid, auto_start: true });
            state.rooms = res.rooms || state.rooms;
            renderRoomTabs();
            showToast(`已将「${aname}」加入实时监控！`, "success");
            selectRoom(res.room?.live_id || res.live_id || wrid);
          } catch (err) {
            showToast(err.message, "error");
            btn.disabled = false;
          }
        };
      });
      tbody.querySelectorAll("[data-pb-sv-anchor]").forEach((btn) => {
        btn.onclick = () => {
          const aname = btn.dataset.pbSvAnchor || "";
          switchView("shortvideo");
          setSvMode("creator");
          $("svQueryInput").value = aname;
          runSvAnalysis({ query: aname });
        };
      });
      return;
    }

    // 4. Official Seeding Words Board
    $("pbSourceNote").textContent = data.source_note || "抖音官方种草热词榜。";
    let rows = data.items || [];
    if (kw) {
      rows = rows.filter((x) => (x.word || "").toLowerCase().includes(kw) || (x.category_label || "").toLowerCase().includes(kw));
    }
    const topHot = rows[0]?.hot_value || 0;
    $("pbKpiStrip").innerHTML = `
      <div class="pk-stat-box"><span>官方种草热词</span><strong>${rows.length} 条</strong></div>
      <div class="pk-stat-box"><span>当前榜首词条</span><strong class="text-accent">${escapeHtml(rows[0]?.word || "-")}</strong></div>
      <div class="pk-stat-box"><span>最高官方热度</span><strong>${formatCompact(topHot)}</strong></div>
      <div class="pk-stat-box"><span>榜单更新时间</span><strong>${escapeHtml(data.active_time || data.updated_at || "-")}</strong></div>
    `;
    const tbody = $("pbSeedingBody");
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-mini">暂无种草榜词条</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((x, i) => {
      const rk = x.rank || i + 1;
      const badge = x.label_text ? `<span class="hb-badge-tag ${x.label_text === "新" ? "new" : x.label_text === "荐" ? "warm" : ""}">${escapeHtml(x.label_text)}</span>` : "";
      return `
        <tr>
          <td><span class="hb-rank-num ${rkCls(rk)}">${rk}</span></td>
          <td>
            <div style="font-weight:700">${escapeHtml(x.word)}${badge}</div>
            <div class="pb-meta-tags"><span class="pb-tag">${escapeHtml(x.category_label || "种草趋势")}</span></div>
          </td>
          <td style="text-align:right" class="mono-text"><strong class="text-accent">${formatCompact(x.hot_value || 0)}</strong></td>
          <td style="text-align:right" class="mono-text">${formatCompact(x.view_count || 0)}</td>
          <td style="text-align:right" class="mono-text">${formatCompact(x.video_count || 0)}</td>
          <td class="mono-text sub-text">${escapeHtml(x.event_time_str || "-")}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn btn-primary btn-xxs" data-pbseed-prod="${escapeHtml(x.word)}">商品分析</button>
            <button class="btn btn-secondary btn-xxs" data-pbseed-sv="${escapeHtml(x.word)}">短视频</button>
            <a class="btn btn-ghost btn-xxs" href="${escapeHtml(x.search_url)}" target="_blank" rel="noopener">搜同款</a>
          </td>
        </tr>`;
    }).join("");

    tbody.querySelectorAll("[data-pbseed-prod]").forEach((btn) => {
      btn.onclick = () => {
        const w = btn.dataset.pbseedProd || "";
        switchView("product");
        $("prodQueryInput").value = w;
        runProductAnalysis({ input: w });
      };
    });
    tbody.querySelectorAll("[data-pbseed-sv]").forEach((btn) => {
      btn.onclick = () => {
        const w = btn.dataset.pbseedSv || "";
        switchView("shortvideo");
        setSvMode("creator");
        $("svQueryInput").value = w;
        runSvAnalysis({ query: w });
      };
    });
  }

  // ---------- Product Link Analyzer (商品链接分析) ----------

  async function loadProductReports() {
    try {
      const res = await apiGet("/api/product/reports");
      state.prodReports = res.reports || [];
      renderProductReportsList();
    } catch (_) {}
  }

  async function runProductAnalysis(opts = {}) {
    const input = (opts.input ?? $("prodQueryInput").value ?? "").trim();
    if (!input) { showToast("请输入抖音商品链接、商品 ID 或关键词", "error"); return; }
    const btn = $("prodAnalyzeBtn");
    btn.disabled = true;
    btn.textContent = "解析分析中...";
    try {
      const res = await apiPost("/api/product/analyze", {
        input,
        product_meta: opts.product_meta || null,
      });
      state.prodReport = res.report;
      state.prodReports = res.reports || state.prodReports;
      renderProductReport(res.report);
      renderProductReportsList();
      showToast("商品链接分析完成！", "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "开始分析";
    }
  }

  function renderProductReport(rep) {
    if (!rep || !rep.product) return;
    $("prodResultPane").classList.remove("hidden");
    const p = rep.product;
    const ps = rep.promotion_stats || {};
    const srcs = (p.sources_used || []).map((s) => `<span class="badge badge-neutral">${escapeHtml(s)}</span>`).join(" ");
    const btags = [...(p.benefit_tags || []), ...(p.sell_points || [])].slice(0, 6).map((t) => `<span class="ptag">${escapeHtml(t)}</span>`).join("");

    $("prodHeroCard").innerHTML = `
      ${p.cover ? `<img class="prod-cover-lg" src="${escapeHtml(safeImgUrl(p.cover))}" alt="" referrerpolicy="no-referrer" />` : `<div class="prod-cover-lg"></div>`}
      <div class="prod-hero-info">
        <div class="prod-hero-title">${escapeHtml(p.title || "-")}</div>
        ${p.elastic_title ? `<div class="sub-text">${escapeHtml(p.elastic_title)}</div>` : ""}
        <div class="prod-price-row">
          <span class="prod-price-main">${p.price > 0 ? "¥" + Number(p.price).toFixed(2) : "价格待登录或直播间同步"}</span>
          ${p.regular_price > p.price && p.regular_price > 0 ? `<span class="ecom-reg-price">原价 ¥${Number(p.regular_price).toFixed(2)}</span>` : ""}
          ${p.discount_zhe > 0 ? `<span class="badge badge-warm">${p.discount_zhe} 折</span>` : ""}
          ${p.sales_total > 0 ? `<span class="badge badge-success">监测累计已售 ${Number(p.sales_total).toLocaleString("zh-CN")} 件</span>` : ""}
          ${p.est_total_gmv > 0 ? `<span class="badge badge-warm">估算 GMV ${formatYuan(p.est_total_gmv)}</span>` : ""}
        </div>
        <div class="head-inline" style="flex-wrap:wrap">
          ${p.product_id ? `<span class="pill-muted mono-text">商品 ID: ${escapeHtml(p.product_id)}</span>` : ""}
          ${p.shop_name ? `<span class="badge badge-neutral">店铺: ${escapeHtml(p.shop_name)}${p.shop_score > 0 ? ` (${p.shop_score})` : ""}</span>` : ""}
          ${p.detail_url ? `<a class="btn btn-secondary btn-xxs" href="${escapeHtml(p.detail_url)}" target="_blank" rel="noopener">打开原商品页 ↗</a>` : ""}
        </div>
        ${btags ? `<div class="promo-tags-row">${btags}</div>` : ""}
        <div class="head-inline" style="flex-wrap:wrap;margin-top:2px"><span class="sub-text">数据来源：</span>${srcs || '<span class="sub-text">官方公开接口</span>'}</div>
        ${p.need_login_for_meta ? `<div class="sub-text" style="color:var(--accent)">提示：未配置有效抖音登录 Cookie 时，部分商品实时售价/店铺口碑接口会被平台拦截；配置 Cookie 或从监控中的直播间小黄车点击「🔍 商品分析」可呈现完整价格与销量。</div>` : ""}
      </div>`;

    $("prodKpiStrip").innerHTML = `
      <div class="pk-stat-box"><span>关联带货/推广视频</span><strong>${ps.video_count || 0} 条</strong></div>
      <div class="pk-stat-box"><span>参与推广达人数</span><strong>${ps.creator_count || 0} 位</strong></div>
      <div class="pk-stat-box"><span>推广视频总赞 / 均赞</span><strong class="text-accent">${formatCompact(ps.total_digg || 0)} / ${formatCompact(ps.avg_digg || 0)}</strong></div>
      <div class="pk-stat-box"><span>评论 / 收藏 / 分享</span><strong>${formatCompact(ps.total_comment || 0)} / ${formatCompact(ps.total_collect || 0)} / ${formatCompact(ps.total_share || 0)}</strong></div>`;

    // Live-room historical monitoring match
    const lh = rep.live_history || [];
    $("prodLiveHistoryCard").classList.toggle("hidden", !lh.length);
    if (lh.length) {
      $("prodLiveHistoryBody").innerHTML = lh.map((x) => `
        <tr>
          <td class="mono-text"><strong>${escapeHtml(x.live_id)}</strong></td>
          <td class="mono-text text-accent" style="text-align:right">${x.price > 0 ? "¥" + Number(x.price).toFixed(2) : "-"}</td>
          <td class="mono-text" style="text-align:right">${x.sales_total > 0 ? x.sales_total.toLocaleString("zh-CN") + " 件" : "-"}</td>
          <td class="mono-text pk-diff-pos" style="text-align:right">+${Number(x.session_sales_delta || 0).toLocaleString("zh-CN")}</td>
          <td class="mono-text text-accent" style="text-align:right">${x.session_gmv > 0 ? formatYuan(x.session_gmv) : "-"}</td>
          <td class="mono-text" style="text-align:right">${x.explain_count || 0} 次</td>
          <td class="mono-text">${escapeHtml(x.updated_at || "-")}</td>
        </tr>`).join("");
    }

    // Official HD Detail Images Gallery
    const imgs = p.detail_images || [];
    $("prodGalleryCard").classList.toggle("hidden", !imgs.length);
    if (imgs.length) {
      $("prodGalleryMeta").textContent = `共抓取 ${imgs.length} 张官方详情高清图（点击新窗口看大图）`;
      $("prodImgGallery").innerHTML = imgs.map((u) => `
        <a class="prod-img-thumb" href="${escapeHtml(safeImgUrl(u))}" target="_blank" rel="noopener">
          <img src="${escapeHtml(safeImgUrl(u))}" alt="" loading="lazy" referrerpolicy="no-referrer" />
        </a>`).join("");
    }

    // Top Creators, Keywords, Hashtags
    const creators = rep.top_creators || [];
    $("prodCreatorsList").innerHTML = !creators.length
      ? `<div class="empty-mini">暂无推广达人数据</div>`
      : creators.map((c, i) => `
        <div class="mini-feed-item">
          <div class="mf-meta"><strong>#${i + 1} ${escapeHtml(c.author_name)}</strong><span class="mono-text text-accent">👍 ${formatCompact(c.total_digg)}</span></div>
          <div class="sub-text">推广视频 ${c.video_count} 条 · 评论 ${formatCompact(c.total_comment)}${c.followers > 0 ? ` · 粉丝 ${formatCompact(c.followers)}` : ""}</div>
        </div>`).join("");

    const kws = rep.hot_keywords || [];
    $("prodKeywordsCloud").innerHTML = !kws.length
      ? `<div class="empty-mini">暂无卖点热词</div>`
      : kws.map((w, i) => `<span class="wchip ${i < 5 ? "hot" : ""}">${escapeHtml(w.word)}<small>${w.count}</small></span>`).join("");

    const hts = rep.hashtags || [];
    $("prodHashtagsCloud").innerHTML = !hts.length
      ? `<div class="empty-mini">暂无关联话题标签</div>`
      : hts.map((h, i) => `<span class="wchip ${i < 4 ? "hot" : ""}">#${escapeHtml(h.tag)}<small>${h.count}</small></span>`).join("");

    // Related Carry-Goods Videos
    const vids = rep.related_videos || [];
    const tbody = $("prodRelatedVideosBody");
    if (!vids.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-mini">暂未匹配到关联推广短视频</td></tr>`;
    } else {
      tbody.innerHTML = vids.map((v, idx) => `
        <tr>
          <td style="max-width:340px">
            <div class="ecom-prod-cell">
              ${v.cover ? `<img class="ecom-thumb" src="${escapeHtml(safeImgUrl(v.cover))}" alt="" loading="lazy" />` : ""}
              <div style="min-width:0">
                <a href="${escapeHtml(v.video_url)}" target="_blank" rel="noopener" style="color:inherit;text-decoration:none;font-weight:600;display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(v.desc)}">${escapeHtml(v.desc || v.aweme_id)}</a>
                <div class="sub-text"><span class="badge badge-neutral" style="padding:0 5px;font-size:10px">${escapeHtml(v.source_tag || "关联视频")}</span> · ${escapeHtml(v.create_str || "-")}</div>
              </div>
            </div>
          </td>
          <td><strong>${escapeHtml(v.author_name || "达人")}</strong></td>
          <td class="mono-text text-accent" style="text-align:right;font-weight:600">${formatCompact(v.digg_count || 0)}</td>
          <td class="mono-text" style="text-align:right">${formatCompact(v.comment_count || 0)}</td>
          <td class="mono-text" style="text-align:right">${formatCompact(v.collect_count || 0)} / ${formatCompact(v.share_count || 0)}</td>
          <td style="text-align:right;white-space:nowrap">
            <a class="btn btn-ghost btn-xxs" href="${escapeHtml(v.video_url)}" target="_blank" rel="noopener">原视频 ↗</a>
            <button class="btn btn-primary btn-xxs" data-prod-vid-idx="${idx}">深度拆解</button>
          </td>
        </tr>`).join("");
      tbody.querySelectorAll("[data-prod-vid-idx]").forEach((btn) => {
        btn.onclick = () => {
          const v = vids[Number(btn.dataset.prodVidIdx)];
          if (!v) return;
          switchView("shortvideo");
          setSvMode("video");
          $("svQueryInput").value = v.video_url || v.aweme_id;
          runSvAnalysis({ forceMode: "video", input: v.aweme_id, video_meta: v });
        };
      });
    }
  }

  function renderProductReportsList() {
    const tbody = $("prodReportsBody");
    if (!tbody) return;
    const list = state.prodReports || [];
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="4" class="empty-mini">暂无历史商品分析报告</td></tr>`;
      return;
    }
    tbody.innerHTML = list.map((r) => `
      <tr>
        <td><strong>${escapeHtml(r.title)}</strong></td>
        <td class="mono-text sub-text">${escapeHtml(r.query_key)}</td>
        <td class="mono-text">${escapeHtml(r.created_at)}</td>
        <td style="text-align:right;white-space:nowrap">
          <button class="btn btn-secondary btn-xxs" data-prod-open="${r.id}">查看</button>
          <button class="btn btn-outline-danger btn-xxs" data-prod-del="${r.id}">删除</button>
        </td>
      </tr>`).join("");
    tbody.querySelectorAll("[data-prod-open]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const res = await apiGet(`/api/product/reports/${btn.dataset.prodOpen}`);
          state.prodReport = res.report;
          renderProductReport(res.report);
        } catch (err) { showToast(err.message, "error"); }
      };
    });
    tbody.querySelectorAll("[data-prod-del]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const res = await apiDelete(`/api/product/reports/${btn.dataset.prodDel}`);
          state.prodReports = res.reports || [];
          renderProductReportsList();
          showToast("已删除该商品分析报告");
        } catch (err) { showToast(err.message, "error"); }
      };
    });
  }

  // ---------- Admin Dashboard ----------

  async function loadAdminAll() {
    if (state.user?.role !== "admin") return;
    try {
      const [ov, us, inv] = await Promise.all([
        apiGet("/api/admin/overview"),
        apiGet("/api/admin/users"),
        apiGet("/api/admin/invites"),
      ]);
      const s = ov.stats || {};
      $("admUsers").textContent = `${s.total_users || 0} / ${s.active_users || 0}`;
      $("admMonitors").textContent = String(s.active_monitors || 0);
      $("admRecActive").textContent = String(s.active_recordings || 0);
      $("admStorage").textContent = `${Number(s.total_storage_mb || 0).toFixed(1)} MB`;
      $("admInvites").textContent = String(s.available_invites || 0);

      state.adminUsers = us.users || [];
      state.adminInvites = inv.invites || [];
      renderAdminUsers();
      renderAdminInvites();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderAdminUsers() {
    const kw = ($("adminUserSearch").value || "").trim().toLowerCase();
    const list = state.adminUsers.filter((u) => !kw || u.username.toLowerCase().includes(kw));
    const tbody = $("adminUsersBody");
    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="9" class="empty-mini">暂无匹配用户</td></tr>`;
      return;
    }
    tbody.innerHTML = list
      .map((u) => {
        const isSelf = u.id === state.user?.id;
        return `
        <tr>
          <td class="mono-text">#${u.id}</td>
          <td><strong>${escapeHtml(u.username)}</strong></td>
          <td><span class="badge ${u.role === "admin" ? "badge-warm" : "badge-neutral"}">${u.role === "admin" ? "管理员" : "用户"}</span></td>
          <td>
            <select class="input-sm" data-user-tier="${u.id}" ${u.role === "admin" ? "disabled" : ""}>
              <option value="normal" ${u.tier === "normal" ? "selected" : ""}>普通会员 (1录制)</option>
              <option value="pro" ${u.tier === "pro" ? "selected" : ""}>专业会员 (10录制)</option>
              <option value="vip" ${u.tier === "vip" ? "selected" : ""}>尊享会员 (无限)</option>
            </select>
          </td>
          <td><span class="badge ${u.is_active ? "badge-success" : "badge-danger"}">${u.is_active ? "正常" : "已禁用"}</span></td>
          <td class="mono-text">${u.saved_rooms_count} / ${u.running_monitors}</td>
          <td class="mono-text">${u.recording_count}个 (${u.storage_mb}MB)</td>
          <td class="mono-text">${escapeHtml(u.last_login_at)}</td>
          <td style="text-align:right;white-space:nowrap">
            ${u.role !== "admin" ? `<button class="btn btn-primary btn-xs" data-save-tier="${u.id}">保存等级</button>` : ""}
            ${!isSelf ? `<button class="btn btn-secondary btn-xs" data-toggle-user="${u.id}" data-active="${u.is_active ? "1" : "0"}">${u.is_active ? "禁用" : "启用"}</button>` : ""}
            <button class="btn btn-secondary btn-xs" data-reset-pwd="${u.id}" data-uname="${escapeHtml(u.username)}">改密</button>
            ${!isSelf ? `<button class="btn btn-outline-danger btn-xs" data-del-user="${u.id}" data-uname="${escapeHtml(u.username)}">删除</button>` : ""}
          </td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll("[data-save-tier]").forEach((btn) => {
      btn.onclick = async () => {
        const uid = btn.dataset.saveTier;
        const tier = tbody.querySelector(`[data-user-tier="${uid}"]`).value;
        try {
          await apiPost(`/api/admin/users/${uid}/update`, { tier });
          showToast("会员等级已更新", "success");
          await loadAdminAll();
        } catch (err) { showToast(err.message, "error"); }
      };
    });

    tbody.querySelectorAll("[data-toggle-user]").forEach((btn) => {
      btn.onclick = async () => {
        const uid = btn.dataset.toggleUser;
        const nextActive = btn.dataset.active !== "1";
        try {
          await apiPost(`/api/admin/users/${uid}/update`, { is_active: nextActive });
          showToast(nextActive ? "账号已启用" : "账号已禁用并停止其后台任务", "success");
          await loadAdminAll();
        } catch (err) { showToast(err.message, "error"); }
      };
    });

    tbody.querySelectorAll("[data-reset-pwd]").forEach((btn) => {
      btn.onclick = async () => {
        const np = prompt(`请输入用户「${btn.dataset.uname}」的新密码（至少6位）：`);
        if (!np) return;
        try {
          await apiPost(`/api/admin/users/${btn.dataset.resetPwd}/reset_password`, { new_password: np });
          showToast("密码已重置", "success");
        } catch (err) { showToast(err.message, "error"); }
      };
    });

    tbody.querySelectorAll("[data-del-user]").forEach((btn) => {
      btn.onclick = async () => {
        if (!confirm(`确定永久删除用户「${btn.dataset.uname}」及其全部监控配置、历史数据和录制视频吗？`)) return;
        try {
          await apiDelete(`/api/admin/users/${btn.dataset.delUser}`);
          showToast("用户已删除", "success");
          await loadAdminAll();
        } catch (err) { showToast(err.message, "error"); }
      };
    });
  }

  function renderAdminInvites() {
    const tbody = $("adminInvitesBody");
    if (!state.adminInvites.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-mini">暂无邀请码，点击上方按钮生成</td></tr>`;
      return;
    }
    tbody.innerHTML = state.adminInvites
      .map((inv) => {
        const exhausted = inv.max_uses > 0 && inv.used_count >= inv.max_uses;
        const usable = inv.is_active && !inv.expired && !exhausted;
        const stBadge = usable
          ? `<span class="badge badge-success">可用</span>`
          : inv.expired
            ? `<span class="badge badge-neutral">已过期</span>`
            : exhausted
              ? `<span class="badge badge-neutral">已用完</span>`
              : `<span class="badge badge-danger">已停用</span>`;
        return `
        <tr>
          <td><span class="code-chip">${escapeHtml(inv.code)}</span></td>
          <td><span class="tier-pill tier-${escapeHtml(inv.grant_tier)}">${escapeHtml(inv.grant_tier_label)}</span></td>
          <td class="mono-text">${inv.used_count} / ${inv.max_uses}</td>
          <td>${escapeHtml(inv.note || "-")}</td>
          <td class="mono-text">${escapeHtml(inv.expires_at)}</td>
          <td>${stBadge}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn btn-secondary btn-xs" data-copy-code="${escapeHtml(inv.code)}">复制</button>
            <button class="btn btn-secondary btn-xs" data-toggle-inv="${inv.id}" data-active="${inv.is_active ? "1" : "0"}">${inv.is_active ? "停用" : "启用"}</button>
            <button class="btn btn-outline-danger btn-xs" data-del-inv="${inv.id}">删除</button>
          </td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll("[data-copy-code]").forEach((btn) => {
      btn.onclick = () => {
        navigator.clipboard?.writeText(btn.dataset.copyCode).then(() => showToast(`已复制邀请码 ${btn.dataset.copyCode}`, "success"));
      };
    });
    tbody.querySelectorAll("[data-toggle-inv]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiPost(`/api/admin/invites/${btn.dataset.toggleInv}/toggle`, { is_active: btn.dataset.active !== "1" });
          await loadAdminAll();
        } catch (err) { showToast(err.message, "error"); }
      };
    });
    tbody.querySelectorAll("[data-del-inv]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiDelete(`/api/admin/invites/${btn.dataset.delInv}`);
          await loadAdminAll();
        } catch (err) { showToast(err.message, "error"); }
      };
    });
  }

  // ---------- Ranklist Detail Modal ----------

  async function loadFullRanklist(refresh = false) {
    if (!state.activeRoomId) return;
    try {
      const data = await apiGet(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/ranklist?refresh=${refresh ? "1" : "0"}`);
      state.ranklistData = data.ranklist;
      renderRankModalTable();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderRankModalTable() {
    const rk = state.ranklistData || {};
    const plat = getRoomPlatform(state.active);
    const isDy = plat === "douyin";
    const unitTxt = plat === "twitch" ? "Bits" : (plat === "youtube" ? "SC" : (plat === "tiktok" ? "币" : "音浪"));
    $("rmRankSum").textContent = `${Number(rk.ranklist_soundwave_sum || 0).toLocaleString("zh-CN")} / +${Number(rk.session_diamonds || 0).toLocaleString("zh-CN")}`;
    $("rmInferredTotal").textContent = isDy
      ? `${Number(rk.inferred_total_soundwave || 0).toLocaleString("zh-CN")} (${rk.inferred_rmb_str || "¥0.0"})`
      : `${Number(rk.inferred_total_soundwave || 0).toLocaleString("zh-CN")} ${unitTxt}`;
    $("rmMeta").textContent = `打赏 ${rk.gifter_count || 0} 人 (实时 ${rk.session_gifter_count || 0}) · ${rk.updated_at || "--:--:--"}`;
    $("rankModalSource").textContent = isDy
      ? `数据来源：${rk.source_label || "直播间在线贡献榜"}（已排除 0 音浪观众；1 贡献值 = 1 音浪，10 音浪 = ¥1）`
      : `数据来源：${rk.source_label || "本场实时打赏统计"}（单位：${unitTxt}，已排除 0 贡献观众）`;
    $("rankUnlockCookieBtn").classList.toggle("hidden", !rk.score_hidden);

    const kw = (state.rankSearch || "").trim().toLowerCase();
    const items = (rk.items || []).filter(
      (it) => Number(it.score || 0) > 0 && (!kw || String(it.nickname || "").toLowerCase().includes(kw) || String(it.display_id || "").toLowerCase().includes(kw))
    );
    const tbody = $("rankTableBody");
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-mini">当场直播暂无打赏贡献记录</td></tr>`;
      return;
    }
    tbody.innerHTML = items
      .map((it) => {
        const sc = Number(it.score || 0);
        const pct = Number(it.share_pct || 0);
        const idLbl = isDy ? "抖音号: " : "ID: ";
        return `
        <tr>
          <td><span class="gifter-rank r${it.display_rank <= 3 ? it.display_rank : ""}">${it.display_rank}</span></td>
          <td><strong>${escapeHtml(it.nickname)}</strong>${it.display_id ? `<div class="sub-text mono-text">${idLbl}${escapeHtml(it.display_id)}</div>` : ""}</td>
          <td>${it.pay_level > 0 ? `<span class="u-badge u-pay">Lv.${it.pay_level}</span>` : "-"}</td>
          <td class="mono-text text-accent" style="text-align:right">${sc > 0 ? sc.toLocaleString("zh-CN") : rk.score_hidden ? "隐藏" : "0"}</td>
          <td class="mono-text">${sc > 0 ? pct.toFixed(1) + "%" : "-"}</td>
          <td class="mono-text" style="text-align:right">${isDy && sc > 0 ? "¥" + (sc / 10).toFixed(1) : "-"}</td>
        </tr>`;
      })
      .join("");
  }

  // ---------- Modals & Actions Wiring ----------

  function openRoomTaskModal(editExisting = false) {
    state.editingRoomId = editExisting && state.active ? state.active.live_id : "";
    const t = editExisting && state.active ? state.active.task || {} : {};
    $("roomTaskModalTitle").textContent = state.editingRoomId ? `编辑房间 ${state.editingRoomId} 监控与定时规则` : "添加直播间定时监控与录制任务";
    $("taskRoomInput").value = state.editingRoomId || $("roomInput").value.trim();
    $("taskRoomInput").disabled = Boolean(state.editingRoomId);
    $("taskAliasInput").value = t.alias || "";
    $("taskSchedEnabled").checked = Boolean(t.schedule_enabled);
    $("taskSchedStart").value = t.schedule_start || "20:00";
    $("taskSchedEnd").value = t.schedule_end || "";
    $("taskSchedDaily").checked = t.schedule_daily !== false;
    $("taskOfflineMin").value = t.offline_stop_minutes ?? 30;
    $("taskAutoRecord").checked = Boolean(t.auto_record);
    $("taskRecQuality").value = t.record_quality || state.config.recorder?.quality || "FULL_HD1";
    $("taskRecFormat").value = t.record_format || state.config.recorder?.format || "mp4";
    if ($("taskSaveDirInput")) {
      $("taskSaveDirInput").value = t.record_save_dir || "";
    }
    applyDesktopModeUI();
    $("roomTaskModal").classList.remove("hidden");
  }

  async function checkFfmpegUI() {
    try {
      const res = await apiGet("/api/ffmpeg/check");
      const ff = res.ffmpeg || {};
      $("ffmpegDiagBox").textContent = ff.available
        ? `✅ FFmpeg 已就绪：${ff.path} (${ff.version})`
        : `⚠ ${ff.error || "未检测到 FFmpeg，点击下方「一键自动部署 FFmpeg」即可自动安装。"}`;
      if ($("recModalDeployFfmpegBtn")) {
        $("recModalDeployFfmpegBtn").classList.toggle("hidden", Boolean(ff.available));
      }
      if (state.config?.recorder) {
        state.config.recorder.ffmpeg_available = Boolean(ff.available);
        applyConfigUI();
      }
    } catch (err) {
      $("ffmpegDiagBox").textContent = err.message;
    }
  }

  // ---------- External Tools Detection & One-Click Auto-Deployment ----------

  function isDesktopBridge() {
    return Boolean(window.pywebview && window.pywebview.api);
  }

  function hasAnyRunningToolJob() {
    return Object.values(state.toolsJobs || {}).some((j) => j && j.running);
  }

  function stopToolsPolling() {
    if (state.toolsPollTimer) {
      clearTimeout(state.toolsPollTimer);
      state.toolsPollTimer = null;
    }
  }

  function startToolsPolling() {
    stopToolsPolling();
    const poll = async () => {
      if (!state.user) return;
      try {
        const res = await apiGet("/api/tools/jobs");
        const jobs = res.jobs || {};
        let finishedAny = false;
        Object.entries(jobs).forEach(([tid, j]) => {
          const prev = state.toolsJobs[tid];
          state.toolsJobs[tid] = j;
          if (prev && prev.running && !j.running) finishedAny = true;
        });
        if ($("toolsModal") && !$("toolsModal").classList.contains("hidden")) {
          renderToolsModal();
        }
        updateToolsIndicators();
        if (finishedAny) {
          await loadToolsStatus(true);
        }
        if (hasAnyRunningToolJob()) {
          state.toolsPollTimer = setTimeout(poll, 900);
        } else {
          state.toolsPollTimer = null;
        }
      } catch (_) {
        state.toolsPollTimer = null;
      }
    };
    state.toolsPollTimer = setTimeout(poll, 900);
  }

  function handleToolProgressEvent(job) {
    if (!job || !job.tool) return;
    const prev = state.toolsJobs[job.tool];
    state.toolsJobs[job.tool] = job;
    if ($("toolsModal") && !$("toolsModal").classList.contains("hidden")) {
      renderToolsModal();
    }
    updateToolsIndicators();
    if (job.done && (!prev || prev.running)) {
      if (job.ok) {
        showToast(job.message || `${job.tool} 部署完成！`, "success");
      } else if (job.error) {
        showToast(`${job.tool} 部署失败：${job.error}`, "error");
      }
      loadToolsStatus(true);
      if ($("recorderModal") && !$("recorderModal").classList.contains("hidden")) {
        checkFfmpegUI();
      }
    }
  }

  function handleDesktopCookieEvent(ev) {
    if (!ev) return;
    const stEl = $("desktopLoginStatus");
    const rawP = String(ev.platform || "").toLowerCase();
    const plat = rawP === "tiktok" ? "tiktok" : (rawP === "youtube" ? "youtube" : "douyin");
    const label = plat === "tiktok" ? "TikTok" : (plat === "youtube" ? "YouTube" : "抖音");
    const sameTab = state.cookieModalPlatform === plat;
    if (ev.status === "waiting") {
      if (stEl && sameTab) stEl.textContent = `已打开 ${label} 内置登录窗口，请在窗口中完成登录，登录成功后会自动抓取并保存...`;
    } else if (ev.status === "captured") {
      if (ev.config) {
        state.config = ev.config;
        applyConfigUI();
      }
      if (sameTab && $("cookieTextarea")) {
        $("cookieTextarea").value = ev.cookie || "";
      }
      if (stEl && sameTab) {
        stEl.textContent = ev.is_logged_in
          ? `✅ 已自动捕获【${label}】登录态 Cookie（共 ${ev.token_count || 0} 个字段）并保存生效！`
          : `已抓取【${label}】Cookie（共 ${ev.token_count || 0} 个字段，未检测到登录态）。`;
      }
      showToast(`已自动捕获并保存【${label}】Cookie！`, "success");
    } else if (ev.status === "closed") {
      if (stEl && sameTab) stEl.textContent = `${label} 内置登录窗口已关闭。如未捕获到，可重新打开窗口或在下方粘贴 cURL。`;
    }
  }

  async function loadToolsStatus(silent = false) {
    if (!state.user) return null;
    try {
      const res = await apiGet("/api/tools/status");
      state.toolsStatus = res;
      if (res.jobs) {
        state.toolsJobs = { ...state.toolsJobs, ...res.jobs };
      }
      if (state.config?.recorder && Array.isArray(res.tools)) {
        const ff = res.tools.find((t) => t.id === "ffmpeg");
        if (ff) {
          state.config.recorder.ffmpeg_available = Boolean(ff.available);
          applyConfigUI();
        }
      }
      updateToolsIndicators();
      if ($("toolsModal") && !$("toolsModal").classList.contains("hidden")) {
        renderToolsModal();
      }
      if (hasAnyRunningToolJob() && !state.toolsPollTimer) {
        startToolsPolling();
      }
      return res;
    } catch (err) {
      if (!silent) showToast(`检测工具环境失败：${err.message}`, "error");
      return null;
    }
  }

  function updateToolsIndicators() {
    const st = state.toolsStatus;
    if (!st) return;
    const tools = Array.isArray(st.tools) ? st.tools : [];
    const missingReq = Array.isArray(st.missing_required) ? st.missing_required : [];
    const missingOpt = Array.isArray(st.missing_optional) ? st.missing_optional : [];
    const running = hasAnyRunningToolJob();

    const led = $("toolsLed");
    if (led) {
      led.classList.toggle("ok", missingReq.length === 0 && !running);
      led.classList.toggle("warn", missingReq.length > 0 || running);
    }

    const banner = $("missingToolsBanner");
    if (banner) {
      const canDeploy = st.desktop_mode || state.user?.role === "admin";
      const showBanner = missingReq.length > 0 && !state.toolsBannerDismissed;
      banner.classList.toggle("hidden", !showBanner);
      if (showBanner) {
        const names = missingReq
          .map((id) => tools.find((t) => t.id === id)?.name || id)
          .join("、");
        const runningJob = Object.values(state.toolsJobs || {}).find((j) => j && j.running);
        $("missingToolsText").textContent = runningJob
          ? `正在自动部署 ${runningJob.tool.toUpperCase()}（${Math.round(runningJob.percent || 0)}%）：${runningJob.message || ""}`
          : `缺少必需组件：${names}。直播录制与视频切片功能暂不可用，${canDeploy ? "点击右侧即可一键自动部署。" : "请联系管理员部署。"}`;
        const deployBtn = $("bannerDeployAllBtn");
        if (deployBtn) {
          deployBtn.classList.toggle("hidden", !canDeploy);
          deployBtn.disabled = running;
          deployBtn.textContent = running ? "⏳ 正在部署..." : "⚡ 一键自动部署";
        }
      }
    }

    const deployAllBtn = $("deployAllToolsBtn");
    if (deployAllBtn) {
      const deployableMissing = tools.filter((t) => !t.available && t.deployable);
      const canDeploy = st.desktop_mode || state.user?.role === "admin";
      deployAllBtn.classList.toggle("hidden", !canDeploy || deployableMissing.length === 0);
      deployAllBtn.disabled = running;
      deployAllBtn.textContent = running
        ? "⏳ 正在自动部署..."
        : `⚡ 一键部署全部缺失 (${deployableMissing.length})`;
    }
    if ($("openDataDirBtn")) {
      $("openDataDirBtn").classList.toggle("hidden", !isDesktopMode());
    }
  }

  function renderToolsModal() {
    const st = state.toolsStatus;
    const container = $("toolsListContainer");
    if (!container) return;
    if (!st) {
      container.innerHTML = `<div class="empty-mini">正在检测本机工具运行环境...</div>`;
      return;
    }
    if ($("toolsDataDirText")) $("toolsDataDirText").textContent = st.data_dir || "-";
    if ($("toolsDirText")) $("toolsDirText").textContent = st.tools_dir || "-";

    const canDeploy = Boolean(st.desktop_mode || state.user?.role === "admin");
    const tools = Array.isArray(st.tools) ? st.tools : [];
    container.innerHTML = tools
      .map((t) => {
        const job = state.toolsJobs[t.id] || t.job || null;
        const isRunning = Boolean(job && job.running);
        const cardCls = t.available ? "tool-ok" : (t.required ? "tool-missing-req" : "");
        const statusBadge = isRunning
          ? `<span class="badge badge-warm">部署中 ${Math.round(job.percent || 0)}%</span>`
          : t.available
          ? `<span class="badge badge-success">✅ 已就绪</span>`
          : t.required
          ? `<span class="badge badge-danger">⚠ 缺失（必需）</span>`
          : `<span class="badge badge-neutral">未安装（可选）</span>`;

        let actionHtml = "";
        if (t.deployable && canDeploy) {
          if (isRunning) {
            actionHtml = `<button type="button" class="btn btn-secondary btn-xs" disabled>⏳ 正在部署...</button>`;
          } else if (!t.available) {
            actionHtml = `<button type="button" class="btn btn-primary btn-xs" data-deploy-tool="${escapeHtml(t.id)}">⚡ 一键部署${t.est_size ? ` (${escapeHtml(t.est_size)})` : ""}</button>`;
          } else {
            actionHtml = `<button type="button" class="btn btn-ghost btn-xs" data-deploy-tool="${escapeHtml(t.id)}">🔄 重新部署</button>`;
          }
        } else if (!t.available && t.deployable && !canDeploy) {
          actionHtml = `<span class="sub-text">需管理员操作</span>`;
        }

        let progHtml = "";
        if (job && (job.running || job.error || (job.done && job.message))) {
          const pct = Math.max(0, Math.min(100, Number(job.percent || 0)));
          const fillCls = job.running ? "" : (job.ok ? "done-ok" : "done-err");
          const speedStr = job.running && job.speed_mbs > 0 ? ` · ${Number(job.speed_mbs).toFixed(2)} MB/s` : "";
          const sizeStr = job.running && job.total_mb > 0
            ? ` (${Number(job.downloaded_mb || 0).toFixed(1)} / ${Number(job.total_mb).toFixed(1)} MB)`
            : "";
          progHtml = `
            <div class="tool-progress-wrap">
              <div class="tool-progress-head">
                <span>${escapeHtml(job.error ? `❌ ${job.error}` : (job.message || ""))}</span>
                <span class="mono-text">${Math.round(pct)}%${escapeHtml(sizeStr)}${escapeHtml(speedStr)}</span>
              </div>
              <div class="tool-progress-track">
                <div class="tool-progress-fill ${fillCls}" style="width:${pct}%"></div>
              </div>
            </div>`;
        }

        return `
          <div class="tool-card ${cardCls}">
            <div class="tool-card-head">
              <div class="tool-card-title-col">
                <div class="tool-card-title-row">
                  <strong>${escapeHtml(t.name)}</strong>
                  <span class="pill-muted">${escapeHtml(t.category || "")}</span>
                  ${statusBadge}
                </div>
                <div class="tool-card-desc">${escapeHtml(t.desc || "")}</div>
              </div>
              <div>${actionHtml}</div>
            </div>
            <div class="tool-card-meta">
              <span>状态：<code>${escapeHtml(t.version || "-")}</code>${t.extra ? ` · ${escapeHtml(t.extra)}` : ""}</span>
              ${t.path ? `<span>路径：<code>${escapeHtml(t.path)}</code></span>` : ""}
            </div>
            ${!t.available && t.impact ? `<div class="tool-impact-warn">影响：${escapeHtml(t.impact)}</div>` : ""}
            ${progHtml}
          </div>`;
      })
      .join("");

    container.querySelectorAll("[data-deploy-tool]").forEach((btn) => {
      btn.onclick = () => deployTool(btn.dataset.deployTool);
    });
    updateToolsIndicators();
  }

  function openToolsModal(noticeText = "") {
    const modal = $("toolsModal");
    if (!modal) return;
    const notice = $("toolsModalNotice");
    if (notice) {
      if (noticeText) {
        notice.textContent = noticeText;
        notice.classList.remove("hidden");
      } else {
        notice.classList.add("hidden");
      }
    }
    modal.classList.remove("hidden");
    closeMobileSidebar();
    renderToolsModal();
    loadToolsStatus(false);
  }

  function closeToolsModal() {
    if ($("toolsModal")) $("toolsModal").classList.add("hidden");
  }

  async function deployTool(toolId) {
    try {
      const res = await apiPost("/api/tools/deploy", { tool: toolId });
      if (res.already_ready) {
        showToast(res.message || "所有可部署工具均已就绪！", "success");
        await loadToolsStatus(true);
        return;
      }
      if (res.job && res.job.tool) {
        state.toolsJobs[res.job.tool] = res.job;
      }
      showToast(res.message || `已启动一键自动部署：${toolId}`, "info");
      renderToolsModal();
      updateToolsIndicators();
      startToolsPolling();
    } catch (err) {
      showToast(err.message || "启动自动部署失败", "error");
    }
  }

  async function toggleRoomRecording(roomId, currentlyRecording) {
    const lid = String(roomId || "").trim();
    if (!lid) return;
    if (!currentlyRecording && state.config?.recorder?.ffmpeg_available === false) {
      openToolsModal("开始直播录制前需要部署 FFmpeg 音视频引擎，点击下方即可一键自动安装（约 85 MB，国内镜像加速）。");
      return;
    }
    try {
      if (currentlyRecording) {
        const res = await apiPost(`/api/rooms/${encodeURIComponent(lid)}/record/stop`);
        if (res.quota) { state.quota = res.quota; updateQuotaNavBadge(); }
        showToast("已停止并保存录制视频", "success");
      } else {
        const recBody = {};
        const askDir = Boolean(isDesktopMode() && state.config?.recorder?.ask_dir_before_record);
        if (askDir) {
          const roomObj = state.rooms.find((r) => r.live_id === lid) || state.active;
          const initDir = roomObj?.task?.record_save_dir || state.config?.recorder?.save_dir || "";
          const chosen = await pickLocalFolder(false, initDir);
          if (chosen === null) return;
          if (chosen) recBody.save_dir = chosen;
        }
        const res = await apiPost(`/api/rooms/${encodeURIComponent(lid)}/record/start`, recBody);
        if (res.quota) { state.quota = res.quota; updateQuotaNavBadge(); }
        const savedTo = res.file ? `（保存至 ${res.file}）` : "";
        showToast(`已开始 FFmpeg 无损录制${savedTo}`, "success");
      }
    } catch (err) {
      if (err.data?.missing_tool === "ffmpeg" || String(err.message || "").includes("未检测到 FFmpeg")) {
        openToolsModal("未检测到 FFmpeg，无法开始录制。点击下方按钮即可一键自动部署，部署完成后立即可用。");
      } else if (err.data?.need_youtube_cookie || String(err.message || "").includes("Cookie → YouTube")) {
        showToast(err.message, "error");
        if (typeof openCookieModalFn === "function") openCookieModalFn("youtube");
      } else {
        showToast(err.message, "error");
      }
    }
  }

  function wireEvents() {
    // Auth tabs & forms
    document.querySelectorAll("[data-auth-tab]").forEach((btn) => {
      btn.onclick = () => {
        const mode = btn.dataset.authTab;
        $("tabLogin").classList.toggle("active", mode === "login");
        $("tabRegister").classList.toggle("active", mode === "register");
        $("loginForm").classList.toggle("hidden", mode !== "login");
        $("registerForm").classList.toggle("hidden", mode !== "register");
        $("loginError").classList.add("hidden");
        $("registerError").classList.add("hidden");
      };
    });

    $("loginForm").onsubmit = async (e) => {
      e.preventDefault();
      $("loginError").classList.add("hidden");
      try {
        const res = await apiPost("/api/auth/login", {
          username: $("loginUsername").value.trim(),
          password: $("loginPassword").value,
        });
        if (typeof res.desktop_mode === "boolean") state.desktopMode = res.desktop_mode;
        if (typeof res.cloud_auth === "boolean") state.cloudAuth = res.cloud_auth;
        enterAppShell(res.user, res.quota);
        showToast(`欢迎回来，${res.user.username}`, "success");
      } catch (err) {
        $("loginError").textContent = err.message;
        $("loginError").classList.remove("hidden");
      }
    };

    $("registerForm").onsubmit = async (e) => {
      e.preventDefault();
      $("registerError").classList.add("hidden");
      const p1 = $("regPassword").value;
      const p2 = $("regPassword2").value;
      if (p1 !== p2) {
        $("registerError").textContent = "两次输入的密码不一致";
        $("registerError").classList.remove("hidden");
        return;
      }
      try {
        const res = await apiPost("/api/auth/register", {
          invite_code: $("regInviteCode").value.trim(),
          username: $("regUsername").value.trim(),
          password: p1,
        });
        if (typeof res.desktop_mode === "boolean") state.desktopMode = res.desktop_mode;
        if (typeof res.cloud_auth === "boolean") state.cloudAuth = res.cloud_auth;
        enterAppShell(res.user, res.quota);
        showToast(`注册成功！当前等级：${res.user.tier_label}`, "success");
      } catch (err) {
        $("registerError").textContent = err.message;
        $("registerError").classList.remove("hidden");
      }
    };

    // Sidebar & Mobile Bottom Dock navigation
    document.querySelectorAll(".cl-nav-item[data-view], .mbn-item[data-view]").forEach((btn) => {
      btn.onclick = () => switchView(btn.dataset.view);
    });
    // Single delegated listener on room deck so clicks are NEVER lost during ticks!
    $("roomTabsList").onclick = (e) => {
      const delBtn = e.target.closest("[data-remove]");
      if (delBtn) {
        e.stopPropagation();
        openDeleteRoomModal(delBtn.dataset.remove, delBtn.dataset.removeName || delBtn.dataset.remove);
        return;
      }
      const tab = e.target.closest(".room-tab[data-rid]");
      if (tab) selectRoom(tab.dataset.rid);
    };
    document.querySelectorAll("#roomPlatformFilter .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.roomPlatformFilter = btn.dataset.rplat || "all";
        document.querySelectorAll("#roomPlatformFilter .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        state._sigs.rooms = "";
        renderRoomTabs();
      };
    });
    if ($("roomFilterInput")) {
      $("roomFilterInput").oninput = () => {
        state.roomFilterKeyword = $("roomFilterInput").value;
        state._sigs.rooms = "";
        renderRoomTabs();
      };
    }
    if ($("roomDeckToggleBtn")) {
      $("roomDeckToggleBtn").onclick = () => {
        state.roomsCollapsed = !state.roomsCollapsed;
        state._sigs.rooms = "";
        renderRoomTabs();
      };
    }
    // Delegated clicks on BOTH live & 7-day history Ecom table rows (inline price edit + jump to Product Link Analyzer)
    const bindEcomTableHandler = (tbodyEl, getTargetRoomId, onUpdated) => {
      if (!tbodyEl) return;
      tbodyEl.onclick = async (e) => {
        const editBtn = e.target.closest("[data-edit-price-pid]");
        if (editBtn) {
          e.stopPropagation();
          const lid = getTargetRoomId();
          if (!lid) return;
          const pid = editBtn.dataset.editPricePid || "";
          const cur = Number(editBtn.dataset.editPriceCur || 0);
          const reg = Number(editBtn.dataset.editPriceReg || 0);
          const title = editBtn.dataset.editPriceTitle || pid;
          const defVal = cur > 0 ? (reg > cur ? `${cur}/${reg}` : String(cur)) : "";
          const raw = prompt(`请输入「${title.slice(0, 26)}」的真实单价（元）：\n支持格式：29.9 或 29.9/38（现价/原价），填 0 清除`, defVal);
          if (raw === null) return;
          const parts = raw.trim().replace("¥", "").replace("￥", "").split(/[\/／,，\s]+/).filter(Boolean);
          const newPrice = parts[0] ? Number(parts[0]) : 0;
          const newReg = parts[1] ? Number(parts[1]) : 0;
          if (Number.isNaN(newPrice) || newPrice < 0 || Number.isNaN(newReg) || newReg < 0) {
            showToast("请输入有效的数字价格（例如 29.9）", "error");
            return;
          }
          try {
            const res = await apiPost(`/api/rooms/${encodeURIComponent(lid)}/ecom/${encodeURIComponent(pid)}/price`, {
              price: newPrice,
              regular_price: newReg,
            });
            await onUpdated(res);
            showToast(newPrice > 0 ? `已保存单价 ¥${newPrice.toFixed(2)}，GMV 已自动重算` : "已清除单价", "success");
          } catch (err) { showToast(err.message, "error"); }
          return;
        }
        const btn = e.target.closest("[data-prod-analyze]");
        if (!btn) return;
        const inp = btn.dataset.prodAnalyze || "";
        switchView("product");
        $("prodQueryInput").value = inp;
        runProductAnalysis({
          input: inp,
          product_meta: {
            product_id: btn.dataset.prodPid || "",
            promotion_id: btn.dataset.prodPid || "",
            title: btn.dataset.prodTitle || "",
            price: Number(btn.dataset.prodPrice || 0),
            regular_price: Number(btn.dataset.prodReg || 0),
            sales_total: Number(btn.dataset.prodSales || 0),
            cover: btn.dataset.prodCover || "",
          },
        });
      };
    };
    bindEcomTableHandler(
      $("ecomProductsBody"),
      () => state.activeRoomId,
      async (res) => {
        if (res.ecom && state.active) {
          state.active.ecom = res.ecom;
          state._sigs.ecom = "";
          renderEcomDashboard(res.ecom);
        }
      }
    );
    bindEcomTableHandler(
      $("historyEcomBody"),
      () => $("historyRoomSelect")?.value || "",
      async () => { await loadHistoryDetail(); }
    );
    $("backToMonitorBtn").onclick = () => switchView("monitor");
    $("openSidebarBtn").onclick = () => { $("clSidebar").classList.add("open"); $("sidebarBackdrop").classList.remove("hidden"); };
    $("closeSidebarBtn").onclick = closeMobileSidebar;
    $("sidebarBackdrop").onclick = closeMobileSidebar;

    // Logout & Theme
    $("logoutBtn").onclick = async () => {
      await fetch("/api/auth/logout", { method: "POST" });
      enterAuthScreen();
      showToast("已退出登录");
    };
    $("themeBtn").onclick = async () => {
      const next = state.config.theme === "dark" ? "light" : "dark";
      try {
        const res = await apiPost("/api/config", { theme: next });
        state.config = res.config;
        applyConfigUI();
        drawLiveChart();
        if (state.activeView === "history") drawHistoryChart();
      } catch (_) {}
    };

    // Recent dropdown & quick add
    $("recentToggleBtn").onclick = (e) => {
      e.stopPropagation();
      $("recentDropdown").classList.toggle("hidden");
    };
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".input-with-drop")) $("recentDropdown").classList.add("hidden");
    });

    const quickAdd = async () => {
      const raw = $("roomInput").value.trim();
      if (!raw) { showToast("请输入抖音 / TikTok / YouTube / Twitch 直播链接或频道", "error"); return; }
      const btn = $("quickAddBtn");
      btn.disabled = true;
      btn.textContent = "添加中...";
      try {
        const res = await apiPost("/api/rooms/add", { room: raw, auto_start: true });
        $("roomInput").value = "";
        state.rooms = res.rooms || [];
        state.activeRoomId = res.room.live_id;
        saveRoomId(state.activeRoomId);
        state.active = res.room;
        state.events = [];
        resetRenderSigs();
        renderRoomTabs();
        renderActiveRoom();
        rebuildFeeds();
        if (state.ws && state.ws.readyState === WebSocket.OPEN) {
          state.ws.send(JSON.stringify({ action: "select_room", room_id: res.room.live_id }));
        }
        if (state.activeView !== "monitor") switchView("monitor");
        showToast(`已添加并启动监控：${res.room.room?.anchor_name || res.room.live_id}`, "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "添加监控";
      }
    };
    $("quickAddBtn").onclick = quickAdd;
    $("roomInput").addEventListener("keydown", (e) => { if (e.key === "Enter") quickAdd(); });
    $("scheduleAddBtn").onclick = () => openRoomTaskModal(false);
    $("roomEditTaskBtn").onclick = () => openRoomTaskModal(true);
    $("roomDeleteBtn").onclick = () => {
      if (!state.activeRoomId) return;
      const nm = state.active?.task?.alias || state.active?.room?.anchor_name || state.activeRoomId;
      openDeleteRoomModal(state.activeRoomId, nm);
    };

    // Delete Room Confirmation Modal
    const closeDeleteRoom = () => {
      $("deleteRoomModal").classList.add("hidden");
      state.deletingRoom = null;
    };
    $("closeDeleteRoomModalBtn").onclick = closeDeleteRoom;
    $("cancelDeleteRoomBtn").onclick = closeDeleteRoom;
    $("confirmDeleteRoomBtn").onclick = executeDeleteRoom;

    // Active room controls
    $("roomStartStopBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      const running = Boolean(state.active?.running);
      try {
        if (running) {
          await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/stop`, { disarm_schedule: false });
          showToast("已停止当前监控");
        } else {
          await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/start`);
          showToast("已启动直播间监控", "success");
        }
      } catch (err) { showToast(err.message, "error"); }
    };

    $("roomRecordBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      await toggleRoomRecording(state.activeRoomId, Boolean(state.active?.recording?.recording));
    };

    // Room Task Modal
    const closeTask = () => $("roomTaskModal").classList.add("hidden");
    $("closeRoomTaskModalBtn").onclick = closeTask;
    $("cancelRoomTaskBtn").onclick = closeTask;
    if ($("taskPickSaveDirBtn")) {
      $("taskPickSaveDirBtn").onclick = async () => {
        try {
          const chosen = await pickLocalFolder(false, $("taskSaveDirInput")?.value.trim() || "");
          if (chosen !== null && $("taskSaveDirInput")) $("taskSaveDirInput").value = chosen;
        } catch (err) { showToast(err.message, "error"); }
      };
    }
    if ($("taskClearSaveDirBtn")) {
      $("taskClearSaveDirBtn").onclick = () => {
        if ($("taskSaveDirInput")) $("taskSaveDirInput").value = "";
      };
    }
    $("saveRoomTaskBtn").onclick = async () => {
      const payload = {
        alias: $("taskAliasInput").value.trim(),
        schedule_enabled: $("taskSchedEnabled").checked,
        schedule_start: $("taskSchedStart").value || "20:00",
        schedule_end: $("taskSchedEnd").value || "",
        schedule_daily: $("taskSchedDaily").checked,
        offline_stop_minutes: Number($("taskOfflineMin").value || 30),
        auto_record: $("taskAutoRecord").checked,
        record_quality: $("taskRecQuality").value,
        record_format: $("taskRecFormat").value,
      };
      if (isDesktopMode() && $("taskSaveDirInput")) {
        payload.record_save_dir = $("taskSaveDirInput").value.trim();
      }
      try {
        if (state.editingRoomId) {
          await apiPost(`/api/rooms/${encodeURIComponent(state.editingRoomId)}/update`, payload);
          showToast("定时与录制规则已更新", "success");
        } else {
          const raw = $("taskRoomInput").value.trim();
          if (!raw) { showToast("请输入直播间号或链接", "error"); return; }
          const res = await apiPost("/api/rooms/add", { room: raw, auto_start: !payload.schedule_enabled, ...payload });
          selectRoom(res.room.live_id);
          const schedTip = isDesktopMode()
            ? "已创建定时监控任务（最小化窗口后台照常运行）"
            : "已创建定时监控任务（关闭网页照常运行）";
          showToast(payload.schedule_enabled ? schedTip : "已添加并启动监控", "success");
        }
        closeTask();
      } catch (err) { showToast(err.message, "error"); }
    };

    // Live feed controls & Gift Focus sub-tabs
    document.querySelectorAll("#filterTabs .tab-pill").forEach((btn) => {
      btn.onclick = () => {
        state.activeTab = btn.dataset.tab;
        document.querySelectorAll("#filterTabs .tab-pill").forEach((b) => b.classList.toggle("active", b === btn));
        rebuildFeeds();
      };
    });
    document.querySelectorAll("#giftSubtabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.giftSubFilter = btn.dataset.giftSub || "all";
        document.querySelectorAll("#giftSubtabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        rebuildFeeds();
      };
    });

    // Collapsible Sidebar Switches & Live Trend Chart
    $("toggleSidebarSwitchesBtn").onclick = () => {
      state.sidebarSwitchesCollapsed = !state.sidebarSwitchesCollapsed;
      $("sidebarSwitchesBody").classList.toggle("hidden", state.sidebarSwitchesCollapsed);
      $("toggleSidebarSwitchesBtn").classList.toggle("collapsed", state.sidebarSwitchesCollapsed);
    };
    $("toggleTrendBtn").onclick = () => {
      state.trendCollapsed = !state.trendCollapsed;
      $("chartWell").classList.toggle("hidden", state.trendCollapsed);
      $("toggleTrendBtn").textContent = state.trendCollapsed ? "展开 ▾" : "收起 ▴";
      if (!state.trendCollapsed) drawLiveChart();
    };

    // PK Dashboard controls
    const togglePkTable = () => {
      state.pkHistoryOpen = !state.pkHistoryOpen;
      renderPkDashboard(state.active?.pk || null);
    };
    $("togglePkHistoryBtn").onclick = togglePkTable;
    $("pkIdleStrip").onclick = togglePkTable;
    $("resolvePkNamesBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      try {
        showToast("正在联网补全 PK 对手真实抖音昵称...");
        const res = await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/pk_resolve_names`);
        if (res.pk && state.active) { state.active.pk = res.pk; renderPkDashboard(res.pk); }
        showToast(res.resolved > 0 ? `已成功补全 ${res.resolved} 场 PK 对手真实昵称` : "所有 PK 对手昵称均已是最新", "success");
      } catch (err) { showToast(err.message, "error"); }
    };
    $("exportPkBtn").onclick = () => {
      if (!state.activeRoomId) { showToast("请先选择一个直播间", "error"); return; }
      triggerDownloadUrl(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export_pk.csv`);
    };
    $("clearPkBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      if (!confirm("确定清空当前直播间已记录的历史 PK 战绩吗？（正在进行中的 PK 不会受影响）")) return;
      try {
        const res = await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/pk_clear`);
        if (state.active) state.active.pk = res.pk;
        renderPkDashboard(res.pk);
        showToast("已清空该房间的历史 PK 记录", "success");
      } catch (err) { showToast(err.message, "error"); }
    };
    $("historyExportPkBtn").onclick = () => {
      const lid = $("historyRoomSelect").value;
      if (lid) triggerDownloadUrl(`/api/rooms/${encodeURIComponent(lid)}/export_pk.csv`);
    };
    $("historyResolvePkBtn").onclick = async () => {
      const lid = $("historyRoomSelect").value;
      if (!lid) return;
      try {
        showToast("正在联网补全该房间 PK 对手真实抖音昵称...");
        const res = await apiPost(`/api/rooms/${encodeURIComponent(lid)}/pk_resolve_names`);
        showToast(res.resolved > 0 ? `已成功补全 ${res.resolved} 场对手真实昵称` : "所有 PK 对手昵称均已完整", "success");
        await loadHistoryDetail();
      } catch (err) { showToast(err.message, "error"); }
    };

    // E-Commerce (小黄车) Dashboard controls
    $("toggleEcomListBtn").onclick = () => {
      state.ecomListOpen = !state.ecomListOpen;
      renderEcomDashboard(state.active?.ecom || null);
    };
    $("refreshEcomBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      try {
        showToast("正在同步直播间小黄车商品与实时销量...");
        const res = await apiGet(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/ecom?refresh=1`);
        if (state.active && res.ecom) { state.active.ecom = res.ecom; renderEcomDashboard(res.ecom); }
        showToast(`小黄车同步完成（共 ${res.ecom?.cart_total || 0} 件商品）`, "success");
      } catch (err) { showToast(err.message, "error"); }
    };
    $("exportEcomBtn").onclick = () => {
      if (!state.activeRoomId) { showToast("请先选择一个直播间", "error"); return; }
      triggerDownloadUrl(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export_ecom.csv`);
    };
    $("clearEcomBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      if (!confirm("确定清空当前房间已记录的小黄车商品卖货记录吗？")) return;
      try {
        const res = await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/ecom_clear`);
        if (state.active) state.active.ecom = res.ecom;
        renderEcomDashboard(res.ecom);
        showToast("已清空该房间小黄车记录", "success");
      } catch (err) { showToast(err.message, "error"); }
    };
    $("historyExportEcomBtn").onclick = () => {
      const lid = $("historyRoomSelect").value;
      if (lid) triggerDownloadUrl(`/api/rooms/${encodeURIComponent(lid)}/export_ecom.csv`);
    };
    document.querySelectorAll("#ecomFilterTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.ecomFilter = btn.dataset.efilter || "all";
        document.querySelectorAll("#ecomFilterTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        renderEcomDashboard(state.active?.ecom || null);
      };
    });
    $("ecomSearchInput").oninput = () => {
      state.ecomSearch = $("ecomSearchInput").value;
      renderEcomDashboard(state.active?.ecom || null);
    };
    $("searchInput").oninput = () => { state.searchKeyword = $("searchInput").value; rebuildFeeds(); };
    $("pauseBtn").onclick = () => {
      state.paused = !state.paused;
      $("pauseBtn").textContent = state.paused ? "恢复滚动" : "暂停滚动";
      if (!state.paused) {
        state.unreadWhilePaused = 0;
        $("jumpBottomBtn").classList.add("hidden");
        $("mainFeed").scrollTop = $("mainFeed").scrollHeight;
      }
    };
    $("jumpBottomBtn").onclick = () => {
      state.paused = false;
      state.unreadWhilePaused = 0;
      $("pauseBtn").textContent = "暂停滚动";
      $("jumpBottomBtn").classList.add("hidden");
      $("mainFeed").scrollTop = $("mainFeed").scrollHeight;
    };
    $("exportBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      if (isDesktopBridge() && window.pywebview.api.save_csv_dialog) {
        try {
          const r = await window.pywebview.api.save_csv_dialog(state.activeRoomId);
          if (r?.ok) showToast(`已导出 ${r.count || 0} 条记录至 ${r.path}`, "success");
          else if (!r?.cancelled) showToast(r?.error || "导出失败", "error");
        } catch (err) { showToast(err.message, "error"); }
        return;
      }
      triggerDownloadUrl(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export.csv`);
    };
    $("clearBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      await apiPost(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/clear`);
      state.events = [];
      rebuildFeeds();
    };

    // Switches & Options
    document.querySelectorAll("[data-switch]").forEach((el) => {
      el.onchange = async () => {
        const res = await apiPost("/api/switches", { switches: { [el.dataset.switch]: el.checked } });
        state.config = res.config;
        rebuildFeeds();
      };
    });
    document.querySelectorAll("[data-option]").forEach((el) => {
      el.onchange = async () => {
        const res = await apiPost("/api/switches", { options: { [el.dataset.option]: el.checked } });
        state.config = res.config;
        applyConfigUI();
      };
    });
    $("enableAllBtn").onclick = async () => {
      const res = await apiPost("/api/switches", { switches: { chat: true, gift: true, like: true, member: true, fansclub: true, pk: true, ecom: true, stats: true, social: true } });
      state.config = res.config;
      applyConfigUI();
      rebuildFeeds();
    };
    $("focusCoreBtn").onclick = async () => {
      const res = await apiPost("/api/switches", { switches: { chat: true, gift: true, like: false, member: false, fansclub: true, pk: true, ecom: true, stats: true, social: false } });
      state.config = res.config;
      applyConfigUI();
      rebuildFeeds();
    };

    // Ranklist modal
    const openRank = () => { $("rankModal").classList.remove("hidden"); loadFullRanklist(false); };
    $("kpiSoundwaveCard").onclick = openRank;
    $("openRankModalBtn").onclick = openRank;
    $("refreshRankBtn").onclick = () => loadFullRanklist(true);
    $("rankModalRefreshBtn").onclick = () => loadFullRanklist(true);
    $("closeRankModalBtn").onclick = () => $("rankModal").classList.add("hidden");
    $("rankSearchInput").oninput = () => { state.rankSearch = $("rankSearchInput").value; renderRankModalTable(); };
    $("exportRankCsvBtn").onclick = async () => {
      if (!state.activeRoomId) return;
      if (isDesktopBridge() && window.pywebview.api.save_ranklist_csv_dialog) {
        try {
          const r = await window.pywebview.api.save_ranklist_csv_dialog(state.activeRoomId);
          if (r?.ok) showToast(`已导出 ${r.count || 0} 位榜单明细至 ${r.path}`, "success");
          else if (!r?.cancelled) showToast(r?.error || "导出失败", "error");
        } catch (err) { showToast(err.message, "error"); }
        return;
      }
      triggerDownloadUrl(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export_ranklist.csv`);
    };
    // Dual-Platform Isolated Cookie & Mobile QR Login Modal
    const stopQrTimers = () => {
      if (state.qrPollTimer) { clearTimeout(state.qrPollTimer); state.qrPollTimer = null; }
      if (state.qrCountdownTimer) { clearInterval(state.qrCountdownTimer); state.qrCountdownTimer = null; }
    };

    const resetQrBox = (plat) => {
      stopQrTimers();
      const isTT = plat === "tiktok";
      const label = isTT ? "TikTok" : "抖音";
      $("qrCodeImg").classList.add("hidden");
      $("qrCodeImg").removeAttribute("src");
      $("qrPlaceholder").classList.remove("hidden");
      $("qrPlaceholder").innerHTML = `
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM18 18h3v3h-3zM14 20h2M20 14v2"/></svg>
        <span>点击生成${label}二维码</span>`;
      $("qrOverlay").classList.add("hidden");
      $("qrOverlay").className = "qr-overlay hidden";
      $("qrCountdown").classList.add("hidden");
      $("qrCancelBtn").classList.add("hidden");
      $("qrStartBtn").disabled = false;
      $("qrStartBtn").textContent = `生成${label}扫码二维码`;
      $("qrCardTitle").textContent = isTT
        ? "📱 手机「自带相机」扫码一键登录 TikTok"
        : "📱 手机「抖音 App」扫码一键登录";
      $("qrStatusText").className = "qr-status-text";
      $("qrStatusText").textContent = isTT
        ? "与 TikTok 官网一致：请直接用手机「系统自带相机」扫描二维码 → 点击弹出横幅跳转 TikTok App → 点「是 / 确认登录」即可（无需进加好友扫一扫）。"
        : "点击「生成抖音扫码二维码」，打开手机抖音 App 扫一扫确认登录，系统将自动同步 live.douyin.com 完整登录态并保存到抖音独立槽位。";
    };

    const cancelActiveQrSession = async (silent = true) => {
      const sid = state.qrSessionId;
      state.qrSessionId = "";
      state.qrPlatform = "";
      stopQrTimers();
      if (sid) {
        try { await apiPost(`/api/cookie/qr/cancel/${encodeURIComponent(sid)}`); } catch (_) {}
      }
      if (!silent) {
        resetQrBox(state.cookieModalPlatform);
        showToast("已取消本次扫码登录", "info");
      }
    };

    const setCookieModalPlatform = (plat) => {
      const target = plat === "tiktok" ? "tiktok" : (plat === "youtube" ? "youtube" : "douyin");
      if (state.qrSessionId) {
        cancelActiveQrSession(true);
      }
      state.cookieModalPlatform = target;
      const isTT = target === "tiktok";
      const isYT = target === "youtube";
      const lbl = isTT ? "TikTok" : (isYT ? "YouTube" : "抖音");

      document.querySelectorAll("#cookiePlatformTabs .ck-plat-tab").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.ckplat === target);
      });

      const banner = $("ckPlatformBanner");
      banner.className = `ck-platform-banner ${isTT ? "ck-banner-tiktok" : (isYT ? "ck-banner-youtube" : "ck-banner-douyin")}`;
      $("ckBannerTitle").textContent = isYT
        ? "当前正在配置：【YouTube】Cookie（独立隔离 · 用于解锁云服务器/受限流录制）"
        : (isTT
          ? "当前正在配置：【TikTok (国际版)】Cookie（与抖音完全隔离）"
          : "当前正在配置：【抖音 (国内版)】Cookie（与 TikTok 完全隔离）");
      $("ckBannerDesc").textContent = isYT
        ? "本地家用网络一般免 Cookie 即可录制 YouTube 直播；如在云服务器或遇到 YouTube 要求登录验证，配置此 Cookie 即可直接无损录制（支持 cURL / Netscape cookies.txt）。"
        : (isTT
          ? "独立存储于 tiktok_cookie 槽位，绝不影响抖音。公开弹幕/礼物/录制可免 Cookie，登录后可解锁在线贡献榜与更高并发稳定性。"
          : "独立存储于 cookie 槽位，绝不影响 TikTok。登录态可解锁直播间隐藏贡献分、小黄车完整商品与短视频受众画像分析。");

      $("ckManualHint").innerHTML = isYT
        ? `<strong>快速导入 YouTube Cookie（5 秒完成）：</strong><br/>`
          + `• <strong>方式 A（浏览器 F12 复制 cURL · 推荐）</strong>：打开 <a href="https://www.youtube.com/" target="_blank" rel="noopener">www.youtube.com</a> 登录谷歌账号后刷新，按 <code>F12</code> → <strong>网络 (Network)</strong> → 右键任意 <code>www.youtube.com</code> 请求 → <strong>复制为 cURL (bash)</strong> → 整段粘贴保存；<br/>`
          + `• <strong>方式 B（cookies.txt 导出）</strong>：使用浏览器插件 <em>Get cookies.txt LOCALLY</em> 导出 YouTube <code>cookies.txt</code> 全文粘贴保存（需含 <code>SAPISID</code> / <code>__Secure-3PAPISID</code>）。`
        : (isTT
          ? `<strong>推荐：在您本人电脑浏览器完成登录后 5 秒导入 TikTok Cookie：</strong><br/>`
            + `• <strong>方式 A（完整 Cookie · 推荐，含区域 IDC）</strong>：在 <a href="https://www.tiktok.com/login" target="_blank" rel="noopener">www.tiktok.com</a> 登录（含短信/密码验证）后刷新，按 <code>F12</code> → <strong>网络 (Network)</strong> → 右键任意 <code>www.tiktok.com</code> 请求 → <strong>复制为 cURL (bash)</strong> → 整段粘贴保存；<br/>`
            + `• <strong>方式 B（仅复制 1 个值 / JSON）</strong>：按 <code>F12</code> → <strong>应用 (Application)</strong> → <strong>Cookie</strong> → <code>https://www.tiktok.com</code> → 复制 <code>sessionid</code> 的值直接粘贴（同时支持 Cookie-Editor JSON；误贴抖音会自动拦截）。`
          : `<strong>备选手动方式（复制抖音 cURL）：</strong><br/>1. 浏览器打开 <a href="https://live.douyin.com/" target="_blank" rel="noopener">live.douyin.com</a> 登录抖音；<br/>2. 按 <code>F12</code> → <strong>网络 (Network)</strong> → 刷新 → 右键任意 <code>live.douyin.com</code> 请求 → <strong>复制为 cURL (bash)</strong>（勿用 <code>document.cookie</code>，读不到 HttpOnly <code>sessionid</code>）；<br/>3. 整段粘贴到下方保存（若误贴其他平台 Cookie 会自动拦截，防止混淆）。`);

      $("openDouyinWebBtn").textContent = isYT ? "打开 YouTube 网页版" : (isTT ? "打开 TikTok 网页版" : "打开抖音网页版");
      $("autoGuestCookieBtn").classList.toggle("hidden", isTT || isYT);
      $("ckTextareaLabel").textContent = isYT
        ? "手动粘贴【YouTube】cURL 命令 / Netscape cookies.txt / Cookie 请求头"
        : `手动粘贴【${lbl}】cURL 命令 / Cookie-Editor JSON / Cookie 请求头`;
      $("cookieTextarea").value = isYT
        ? (state.config?.youtube_cookie || "")
        : (isTT ? (state.config?.tiktok_cookie || "") : (state.config?.cookie || ""));
      $("saveCookieBtn").textContent = `保存【${lbl}】Cookie`;
      $("testCookieBtn").textContent = `检测【${lbl}】登录态`;
      $("clearPlatformCookieBtn").textContent = `清空 ${lbl} Cookie`;
      $("cookieDiag").classList.add("hidden");
      $("autoCookieStatus").classList.add("hidden");

      const hasDesktopLogin = Boolean(isDesktopBridge() && window.pywebview.api.auto_fetch_cookie_login);
      if ($("desktopLoginCard")) {
        $("desktopLoginCard").classList.toggle("hidden", !hasDesktopLogin);
        if (hasDesktopLogin) {
          $("desktopLoginTitle").textContent = `🖥️ 桌面端内置窗口登录【${lbl}】（推荐 · 自动捕获 Cookie）`;
          $("desktopOpenLoginBtn").textContent = `打开 ${lbl} 内置登录窗口`;
          $("desktopLoginStatus").textContent = isYT
            ? "点击打开 YouTube 官方网页窗口完成谷歌登录，系统将自动捕获完整登录态 Cookie 并保存。"
            : `点击打开 ${lbl} 官方网页窗口完成登录，系统将自动捕获完整 HttpOnly sessionid 并保存，无需安装 Playwright。`;
        }
      }
      // Hide cloud Playwright QR card in desktop mode or on YouTube tab (YouTube uses Google login / cURL)
      if ($("qrLoginCard")) {
        $("qrLoginCard").classList.toggle("hidden", isDesktopMode() || isYT);
      }

      if (!isYT) resetQrBox(target);
      applyConfigUI();
    };

    const openCookieModal = (plat) => {
      let target = plat;
      if (target !== "tiktok" && target !== "douyin" && target !== "youtube") {
        const curP = getRoomPlatform(state.active);
        target = (curP === "tiktok" || curP === "youtube") ? curP : "douyin";
      }
      $("cookieModal").classList.remove("hidden");
      setCookieModalPlatform(target);
      closeMobileSidebar();
    };
    openCookieModalFn = openCookieModal;
    setCookieModalPlatformFn = setCookieModalPlatform;

    const closeCookieModal = () => {
      cancelActiveQrSession(true);
      $("cookieModal").classList.add("hidden");
    };

    const renderQrState = (sess) => {
      if (!sess) return;
      const st = sess.status || "starting";
      const isTT = (sess.platform || state.cookieModalPlatform) === "tiktok";
      const label = isTT ? "TikTok" : "抖音";

      if (sess.qr_image) {
        $("qrCodeImg").src = sess.qr_image;
        $("qrCodeImg").classList.remove("hidden");
        $("qrPlaceholder").classList.add("hidden");
      }

      if (typeof sess.remain_sec === "number") {
        state.qrRemainSec = Math.max(0, Math.floor(sess.remain_sec));
        $("qrCountdown").textContent = `有效 ${state.qrRemainSec}s`;
        $("qrCountdown").classList.toggle("hidden", state.qrRemainSec <= 0 || ["confirmed", "expired", "captcha", "error", "cancelled"].includes(st));
      }

      const stEl = $("qrStatusText");
      stEl.textContent = sess.message || "";
      stEl.className = `qr-status-text ${st === "confirmed" ? "ok" : (["captcha", "error", "expired"].includes(st) ? "err" : "")}`;

      const ov = $("qrOverlay");
      if (st === "scanned") {
        ov.textContent = (sess.message || "").includes("已确认")
          ? "已确认 · 正在同步登录态..."
          : "已扫码 · 请在手机点「确认 / 是」";
        ov.className = "qr-overlay warn";
      } else if (st === "confirmed") {
        ov.textContent = `✅ ${label} 登录成功并已保存`;
        ov.className = "qr-overlay ok";
      } else if (st === "expired") {
        ov.textContent = "二维码已过期 · 请刷新";
        ov.className = "qr-overlay";
      } else if (st === "captcha") {
        ov.textContent = (sess.message || "").includes("2135") ? "需二次验证 · 请用下方导入" : "触发安全验证 · 请改用下方导入";
        ov.className = "qr-overlay warn";
        if ($("cookieTextarea")) {
          $("cookieTextarea").focus({ preventScroll: false });
        }
      } else if (st === "error") {
        ov.textContent = "获取失败 · 可重试或粘贴 cURL";
        ov.className = "qr-overlay";
      } else if (st === "cancelled") {
        ov.textContent = "已取消";
        ov.className = "qr-overlay";
      } else {
        ov.className = "qr-overlay hidden";
      }

      if (["confirmed", "expired", "captcha", "error", "cancelled"].includes(st)) {
        stopQrTimers();
        state.qrSessionId = "";
        state.qrPlatform = "";
        $("qrCancelBtn").classList.add("hidden");
        $("qrStartBtn").disabled = false;
        $("qrStartBtn").textContent = st === "confirmed" ? `重新扫码更新${label}` : `刷新${label}二维码`;
      }
    };

    const pollQrStatus = async (sid) => {
      if (!sid || state.qrSessionId !== sid) return;
      try {
        const res = await apiGet(`/api/cookie/qr/status/${encodeURIComponent(sid)}`);
        if (state.qrSessionId !== sid) return;
        const sess = res.session;
        renderQrState(sess);
        if (sess?.status === "confirmed") {
          if (res.config) {
            state.config = res.config;
            applyConfigUI();
            const isTT = sess.platform === "tiktok";
            if (state.cookieModalPlatform === sess.platform) {
              $("cookieTextarea").value = isTT ? (res.config.tiktok_cookie || "") : (res.config.cookie || "");
            }
          }
          showToast(sess.message || "扫码登录成功并已自动保存！", "success");
          if (state.activeRoomId) {
            const activeIsTT = isTikTokRoom(state.active);
            if ((sess.platform === "tiktok" && activeIsTT) || (sess.platform === "douyin" && !activeIsTT)) {
              setTimeout(() => loadFullRanklist(true), 1000);
            }
          }
          return;
        }
        if (["expired", "captcha", "error", "cancelled"].includes(sess?.status)) {
          return;
        }
        state.qrPollTimer = setTimeout(() => pollQrStatus(sid), 1800);
      } catch (err) {
        if (state.qrSessionId === sid) {
          stopQrTimers();
          state.qrSessionId = "";
          $("qrStatusText").className = "qr-status-text err";
          $("qrStatusText").textContent = `状态轮询失败：${err.message}`;
          $("qrStartBtn").disabled = false;
          $("qrCancelBtn").classList.add("hidden");
        }
      }
    };

    $("qrStartBtn").onclick = async () => {
      const plat = state.cookieModalPlatform;
      const label = plat === "tiktok" ? "TikTok" : "抖音";
      await cancelActiveQrSession(true);
      $("qrStartBtn").disabled = true;
      $("qrStartBtn").textContent = `正在获取${label}二维码...`;
      $("qrCancelBtn").classList.remove("hidden");
      $("qrOverlay").className = "qr-overlay hidden";
      $("qrCodeImg").classList.add("hidden");
      $("qrPlaceholder").classList.remove("hidden");
      $("qrPlaceholder").innerHTML = `<span>正在连接${label}官方<br/>生成二维码...</span>`;
      $("qrStatusText").className = "qr-status-text";
      $("qrStatusText").textContent = `正在启动隔离云端浏览器向 ${label} 官方请求登录二维码（约需 4-8 秒）...`;

      try {
        const res = await apiPost("/api/cookie/qr/start", { platform: plat });
        if (state.cookieModalPlatform !== plat) {
          if (res.session?.session_id) apiPost(`/api/cookie/qr/cancel/${encodeURIComponent(res.session.session_id)}`).catch(() => {});
          return;
        }
        const sess = res.session;
        state.qrSessionId = sess.session_id;
        state.qrPlatform = plat;
        $("qrStartBtn").disabled = false;
        $("qrStartBtn").textContent = `刷新${label}二维码`;
        renderQrState(sess);

        if (!["confirmed", "expired", "captcha", "error", "cancelled"].includes(sess.status)) {
          state.qrCountdownTimer = setInterval(() => {
            if (state.qrRemainSec > 0) {
              state.qrRemainSec -= 1;
              $("qrCountdown").textContent = `有效 ${state.qrRemainSec}s`;
            }
          }, 1000);
          state.qrPollTimer = setTimeout(() => pollQrStatus(sess.session_id), 1600);
        }
      } catch (err) {
        $("qrStartBtn").disabled = false;
        $("qrStartBtn").textContent = `重试生成${label}二维码`;
        $("qrCancelBtn").classList.add("hidden");
        $("qrStatusText").className = "qr-status-text err";
        $("qrStatusText").textContent = `生成二维码失败：${err.message}`;
      }
    };

    $("qrCancelBtn").onclick = () => cancelActiveQrSession(false);

    document.querySelectorAll("#cookiePlatformTabs .ck-plat-tab").forEach((btn) => {
      btn.onclick = () => setCookieModalPlatform(btn.dataset.ckplat);
    });

    $("rankHiddenTip").onclick = () => openCookieModal(isTikTokRoom(state.active) ? "tiktok" : "douyin");
    $("ecomLoginTip").onclick = () => openCookieModal("douyin");
    $("rankUnlockCookieBtn").onclick = () => { $("rankModal").classList.add("hidden"); openCookieModal(isTikTokRoom(state.active) ? "tiktok" : "douyin"); };
    $("cookieBtn").onclick = () => openCookieModal();
    $("closeCookieModalBtn").onclick = closeCookieModal;
    if ($("desktopOpenLoginBtn")) {
      $("desktopOpenLoginBtn").onclick = async () => {
        if (!isDesktopBridge() || !window.pywebview.api.auto_fetch_cookie_login) {
          showToast("当前非桌面端环境，请使用下方扫码或 cURL 导入", "error");
          return;
        }
        const plat = state.cookieModalPlatform;
        const lbl = plat === "tiktok" ? "TikTok" : (plat === "youtube" ? "YouTube" : "抖音");
        $("desktopLoginStatus").textContent = `正在打开 ${lbl} 内置登录窗口...`;
        try {
          const res = await window.pywebview.api.auto_fetch_cookie_login(state.activeRoomId || "", plat);
          if (!res?.ok) throw new Error(res?.error || "打开内置登录窗口失败");
          $("desktopLoginStatus").textContent = `已打开 ${lbl} 登录窗口，登录成功后将自动抓取保存；如已登录也可点右侧「立即抓取」。`;
        } catch (err) {
          $("desktopLoginStatus").textContent = `打开失败：${err.message}`;
          showToast(err.message, "error");
        }
      };
    }
    if ($("desktopCaptureNowBtn")) {
      $("desktopCaptureNowBtn").onclick = async () => {
        if (!isDesktopBridge() || !window.pywebview.api.capture_login_window_now) return;
        try {
          const res = await window.pywebview.api.capture_login_window_now(state.cookieModalPlatform);
          if (!res?.ok) throw new Error(res?.error || "捕获失败");
          handleDesktopCookieEvent(res);
        } catch (err) {
          showToast(err.message, "error");
        }
      };
    }
    $("openDouyinWebBtn").onclick = () => {
      const url = state.cookieModalPlatform === "tiktok"
        ? "https://www.tiktok.com/login"
        : (state.cookieModalPlatform === "youtube" ? "https://www.youtube.com/" : "https://live.douyin.com/");
      window.open(url, "_blank");
    };
    $("autoGuestCookieBtn").onclick = async () => {
      if (state.cookieModalPlatform !== "douyin") return;
      $("autoCookieStatus").textContent = "正在直连 live.douyin.com 获取抖音游客 Cookie...";
      $("autoCookieStatus").classList.remove("hidden");
      try {
        const res = await apiPost("/api/auto_guest_cookie");
        if (res.config) { state.config = res.config; applyConfigUI(); $("cookieTextarea").value = res.config.cookie || ""; }
        $("autoCookieStatus").textContent = `已成功获取并保存抖音游客 Cookie（${res.result?.token_count || 0} 个字段，不影响其他平台）`;
        showToast("已刷新抖音游客 Cookie", "success");
      } catch (err) { $("autoCookieStatus").textContent = err.message; }
    };
    $("clearPlatformCookieBtn").onclick = async () => {
      const plat = state.cookieModalPlatform;
      const label = plat === "tiktok" ? "TikTok" : (plat === "youtube" ? "YouTube" : "抖音");
      if (!confirm(`确定清空已保存的【${label}】Cookie 吗？（其他平台的 Cookie 不会受任何影响）`)) return;
      try {
        const payload = plat === "tiktok" ? { tiktok_cookie: "" } : (plat === "youtube" ? { youtube_cookie: "" } : { cookie: "" });
        const res = await apiPost("/api/config", payload);
        state.config = res.config;
        applyConfigUI();
        $("cookieTextarea").value = "";
        $("cookieDiag").textContent = `已清空【${label}】Cookie`;
        $("cookieDiag").classList.remove("hidden");
        showToast(`已清空【${label}】Cookie`, "info");
      } catch (err) { showToast(err.message, "error"); }
    };
    $("testCookieBtn").onclick = async () => {
      const plat = state.cookieModalPlatform;
      const label = plat === "tiktok" ? "TikTok" : (plat === "youtube" ? "YouTube" : "抖音");
      $("cookieDiag").textContent = `正在解析并检测【${label}】登录态与平台归属...`;
      $("cookieDiag").classList.remove("hidden");
      try {
        const res = await apiPost("/api/validate_cookie", {
          platform: plat,
          cookie: $("cookieTextarea").value.trim(),
          test_network: true,
        });
        const r = res.result || {};
        if (r.normalized_cookie && !r.wrong_platform) $("cookieTextarea").value = r.normalized_cookie;
        $("cookieDiag").textContent = r.message || (r.ok ? `${label} Cookie 检测通过` : `${label} Cookie 检测异常`);
      } catch (err) { $("cookieDiag").textContent = err.message; }
    };
    $("saveCookieBtn").onclick = async () => {
      const plat = state.cookieModalPlatform;
      const isTT = plat === "tiktok";
      const isYT = plat === "youtube";
      const label = isTT ? "TikTok" : (isYT ? "YouTube" : "抖音");
      const val = $("cookieTextarea").value.trim();
      try {
        const payload = isTT ? { tiktok_cookie: val } : (isYT ? { youtube_cookie: val } : { cookie: val });
        const res = await apiPost("/api/config", payload);
        state.config = res.config;
        applyConfigUI();
        const diag = (isTT ? res.tiktok_cookie_diag : (isYT ? res.youtube_cookie_diag : res.cookie_diag)) || {};
        const savedVal = isTT ? (res.config?.tiktok_cookie || "") : (isYT ? (res.config?.youtube_cookie || "") : (res.config?.cookie || ""));
        $("cookieTextarea").value = savedVal;
        if (!val) {
          showToast(`已清空【${label}】Cookie`, "info");
          return;
        }
        if (!savedVal) {
          const msg = diag.message || `保存【${label}】Cookie 失败：服务端未写入数据，请刷新页面后重试`;
          $("cookieDiag").textContent = msg;
          $("cookieDiag").classList.remove("hidden");
          showToast(msg, "error");
          return;
        }
        if (diag.has_login) {
          closeCookieModal();
          showToast(`✅ 已保存【${label}】登录态 Cookie，正在热重载对应平台房间...`, "success");
          if (state.activeRoomId && !isYT && getRoomPlatform(state.active) === plat) {
            setTimeout(() => loadFullRanklist(true), 800);
          }
        } else {
          $("cookieDiag").textContent = diag.message || `已保存【${label}】Cookie，但未检测到完整登录态`;
          $("cookieDiag").classList.remove("hidden");
          showToast(`已保存【${label}】Cookie，但未检测到完整登录态`, "error");
        }
      } catch (err) {
        $("cookieDiag").textContent = err.message;
        $("cookieDiag").classList.remove("hidden");
        showToast(err.message, "error");
      }
    };

    // Recorder preferences modal
    $("recorderCfgBtn").onclick = () => {
      const rec = state.config.recorder || {};
      $("recDefaultQuality").value = rec.quality || "FULL_HD1";
      $("recDefaultFormat").value = rec.format || "mp4";
      if ($("recSaveDirInput")) $("recSaveDirInput").value = rec.save_dir || "";
      if ($("recAskDirCheck")) $("recAskDirCheck").checked = Boolean(rec.ask_dir_before_record);
      if ($("recFfmpegPathInput")) $("recFfmpegPathInput").value = rec.ffmpeg_path || "";
      applyDesktopModeUI();
      $("recorderModal").classList.remove("hidden");
      closeMobileSidebar();
      checkFfmpegUI();
    };
    $("closeRecorderModalBtn").onclick = () => $("recorderModal").classList.add("hidden");
    $("recheckFfmpegBtn").onclick = checkFfmpegUI;
    if ($("recPickSaveDirBtn")) {
      $("recPickSaveDirBtn").onclick = async () => {
        try {
          const chosen = await pickLocalFolder(false, $("recSaveDirInput")?.value.trim() || "");
          if (chosen !== null && $("recSaveDirInput")) $("recSaveDirInput").value = chosen;
        } catch (err) { showToast(err.message, "error"); }
      };
    }
    if ($("recOpenSaveDirBtn")) {
      $("recOpenSaveDirBtn").onclick = () => desktopOpenPath("open_recordings_dir", { folder: $("recSaveDirInput")?.value.trim() || "" });
    }
    if ($("recPickFfmpegBtn")) {
      $("recPickFfmpegBtn").onclick = async () => {
        if (!isDesktopBridge() || !window.pywebview.api.pick_ffmpeg_exe) {
          showToast("请直接粘贴本机 ffmpeg.exe 路径，或使用「一键部署 FFmpeg」", "info");
          return;
        }
        try {
          const res = await window.pywebview.api.pick_ffmpeg_exe();
          if (res?.cancelled) return;
          if (!res?.ok) throw new Error(res?.error || "选择 FFmpeg 失败");
          if (res.config) { state.config = res.config; applyConfigUI(); }
          if ($("recFfmpegPathInput")) $("recFfmpegPathInput").value = res.path || "";
          await checkFfmpegUI();
          showToast("已设置自定义 FFmpeg 路径", "success");
        } catch (err) { showToast(err.message, "error"); }
      };
    }
    if ($("recClearFfmpegBtn")) {
      $("recClearFfmpegBtn").onclick = () => {
        if ($("recFfmpegPathInput")) $("recFfmpegPathInput").value = "";
      };
    }
    if ($("recModalDeployFfmpegBtn")) {
      $("recModalDeployFfmpegBtn").onclick = () => {
        $("recorderModal").classList.add("hidden");
        openToolsModal("正在一键自动部署 FFmpeg 音视频录制引擎...");
        deployTool("ffmpeg");
      };
    }
    $("saveRecorderBtn").onclick = async () => {
      try {
        const recPatch = {
          quality: $("recDefaultQuality").value,
          format: $("recDefaultFormat").value,
        };
        if (isDesktopMode()) {
          if ($("recSaveDirInput")) recPatch.save_dir = $("recSaveDirInput").value.trim();
          if ($("recAskDirCheck")) recPatch.ask_dir_before_record = $("recAskDirCheck").checked;
          if ($("recFfmpegPathInput")) recPatch.ffmpeg_path = $("recFfmpegPathInput").value.trim();
        }
        const res = await apiPost("/api/config", { recorder: recPatch });
        state.config = res.config;
        if (isDesktopMode() && res.config?.recorder) {
          state.desktopStorage = {
            ...(state.desktopStorage || {}),
            save_dir: res.config.recorder.save_dir,
            disk_free_gb: res.config.recorder.disk_free_gb,
            disk_total_gb: res.config.recorder.disk_total_gb,
            ask_dir_before_record: Boolean(res.config.recorder.ask_dir_before_record),
          };
        }
        applyConfigUI();
        renderDesktopStorageBanner();
        $("recorderModal").classList.add("hidden");
        showToast("录制偏好已保存", "success");
      } catch (err) { showToast(err.message, "error"); }
    };

    // Desktop Sidebar Quick Actions & Recordings Folder Controls
    if ($("desktopPinBtn")) {
      $("desktopPinBtn").onclick = async () => {
        if (!isDesktopBridge() || !window.pywebview.api.toggle_on_top) return;
        const next = !state.onTop;
        try {
          const res = await window.pywebview.api.toggle_on_top(next);
          if (res?.ok) {
            state.onTop = next;
            $("desktopPinBtn").classList.toggle("pin-active", next);
            $("desktopPinBtn").textContent = next ? "📌 已置顶" : "📌 置顶";
            showToast(next ? "窗口已置顶" : "已取消窗口置顶");
          }
        } catch (err) { showToast(err.message, "error"); }
      };
    }
    if ($("desktopOpenRecFootBtn")) {
      $("desktopOpenRecFootBtn").onclick = () => desktopOpenPath("open_recordings_dir");
    }
    if ($("desktopPickSaveDirBtn")) {
      $("desktopPickSaveDirBtn").onclick = async () => {
        try {
          const chosen = await pickLocalFolder(true, state.desktopStorage?.save_dir || "");
          if (chosen) {
            showToast(`已切换录制保存文件夹：${chosen}`, "success");
            await loadRecordings();
          }
        } catch (err) { showToast(err.message, "error"); }
      };
    }
    if ($("desktopOpenSaveDirBtn")) {
      $("desktopOpenSaveDirBtn").onclick = () => desktopOpenPath("open_recordings_dir");
    }
    if ($("desktopAskDirToggle")) {
      $("desktopAskDirToggle").onchange = async () => {
        const checked = $("desktopAskDirToggle").checked;
        try {
          const res = await apiPost("/api/config", { recorder: { ask_dir_before_record: checked } });
          state.config = res.config;
          state.desktopStorage = { ...(state.desktopStorage || {}), ask_dir_before_record: checked };
          showToast(checked ? "已开启：每次手动开录前先弹出选择文件夹" : "已关闭：自动保存到默认文件夹", "success");
        } catch (err) {
          $("desktopAskDirToggle").checked = !checked;
          showToast(err.message, "error");
        }
      };
    }

    // External Tools Auto-Deploy Center controls
    if ($("toolsBtn")) $("toolsBtn").onclick = () => openToolsModal("");
    if ($("closeToolsModalBtn")) $("closeToolsModalBtn").onclick = closeToolsModal;
    if ($("refreshToolsBtn")) $("refreshToolsBtn").onclick = () => loadToolsStatus(false);
    if ($("deployAllToolsBtn")) $("deployAllToolsBtn").onclick = () => deployTool("all_missing");
    if ($("bannerOpenToolsBtn")) $("bannerOpenToolsBtn").onclick = () => openToolsModal("");
    if ($("bannerDeployAllBtn")) {
      $("bannerDeployAllBtn").onclick = () => {
        openToolsModal("已启动缺失工具的一键自动部署，请稍候...");
        deployTool("all_missing");
      };
    }
    if ($("bannerCloseToolsBtn")) {
      $("bannerCloseToolsBtn").onclick = () => {
        state.toolsBannerDismissed = true;
        updateToolsIndicators();
      };
    }
    if ($("openDataDirBtn")) {
      $("openDataDirBtn").onclick = () => desktopOpenPath("open_data_dir");
    }

    // History view controls, Hamburger Drawer & Tabbed Analytics
    $("historyDrawerToggle").onclick = () => setHistoryDrawer(!state.historyDrawerOpen);
    document.querySelectorAll("#historySubtabs .tab-pill").forEach((btn) => {
      btn.onclick = () => switchHistorySubtab(btn.dataset.htab);
    });
    $("historyRoomSelect").onchange = () => { renderHistoryRoomsTable(); loadHistoryDetail(); };
    $("historyDaysSelect").onchange = loadHistoryRooms;
    $("historyRefreshBtn").onclick = loadHistoryRooms;
    $("historyExportBtn").onclick = () => {
      const lid = $("historyRoomSelect").value;
      const days = $("historyDaysSelect").value || "7";
      if (lid) triggerDownloadUrl(`/api/history/rooms/${encodeURIComponent(lid)}/export.csv?days=${days}`);
    };
    $("historyDeleteCurrentBtn").onclick = () => {
      const lid = $("historyRoomSelect").value;
      if (!lid) return;
      const r = state.historyRooms.find((x) => x.live_id === lid);
      deleteRoomHistoryData(lid, r?.anchor_name || lid);
    };
    document.querySelectorAll("#historyRoomFilterTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.historyRoomFilter = btn.dataset.hfilter || "all";
        document.querySelectorAll("#historyRoomFilterTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        renderHistoryRoomsTable();
      };
    });
    $("historyRoomSearch").oninput = () => {
      state.historyRoomSearch = $("historyRoomSearch").value;
      renderHistoryRoomsTable();
    };

    // Monitor Workbench Tabs & Live PK Quick Jump
    document.querySelectorAll("#monitorWorkbenchBar .mwb-tab[data-mwb]").forEach((btn) => {
      btn.onclick = () => setMonitorTab(btn.dataset.mwb);
    });
    if ($("pkQuickBanner")) {
      $("pkQuickBanner").onclick = () => setMonitorTab("pk");
    }
    if ($("openPkQueryJumpBtn")) {
      $("openPkQueryJumpBtn").onclick = () => {
        switchView("pkquery");
        if (state.activeRoomId && $("pkqRoomSelect")) {
          const optExists = [...$("pkqRoomSelect").options].some((o) => o.value === state.activeRoomId);
          if (optExists) $("pkqRoomSelect").value = state.activeRoomId;
        }
      };
    }
    if ($("pkLiveDetailBtn")) {
      $("pkLiveDetailBtn").onclick = () => {
        const act = state.active?.pk?.active;
        if (!act) { showToast("当前暂无进行中的 PK", "error"); return; }
        openPkBattleDetail({
          pkId: Number(act.id || 0),
          liveId: state.activeRoomId || act.live_id || "",
          battleId: act.battle_id || "",
        });
      };
    }
    // Single-Match PK Contributor Detail Modal controls
    if ($("closePkDetailModalBtn")) {
      $("closePkDetailModalBtn").onclick = () => $("pkDetailModal").classList.add("hidden");
    }
    document.querySelectorAll("#pkDetailSideTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.pkDetailSide = btn.dataset.pkdside || "self";
        renderPkDetailModal();
      };
    });
    if ($("pkDetailSearchInput")) {
      $("pkDetailSearchInput").oninput = () => {
        state.pkDetailSearch = $("pkDetailSearchInput").value;
        renderPkDetailModal();
      };
    }
    if ($("pkDetailExportBtn")) {
      $("pkDetailExportBtn").onclick = () => {
        const pkId = Number(state.pkDetailData?.battle?.id || 0);
        if (!pkId) { showToast("本场 PK 尚未入库完成，请稍后导出", "error"); return; }
        triggerDownloadUrl(`/api/pk_battles/${encodeURIComponent(pkId)}/export.csv`);
      };
    }
    // Multi-Dimensional PK Data Query Center controls
    if ($("pkqSearchBtn")) $("pkqSearchBtn").onclick = loadPkQuery;
    if ($("pkQueryRefreshBtn")) $("pkQueryRefreshBtn").onclick = loadPkQuery;
    if ($("pkqResetBtn")) {
      $("pkqResetBtn").onclick = () => {
        $("pkqRoomSelect").value = "all";
        $("pkqDaysSelect").value = "30";
        $("pkqResultSelect").value = "";
        $("pkqMinScoreSelect").value = "0";
        $("pkqOpponentInput").value = "";
        $("pkqContributorInput").value = "";
        loadPkQuery();
      };
    }
    ["pkqRoomSelect", "pkqDaysSelect", "pkqResultSelect", "pkqMinScoreSelect"].forEach((id) => {
      if ($(id)) $(id).onchange = loadPkQuery;
    });
    ["pkqOpponentInput", "pkqContributorInput"].forEach((id) => {
      if ($(id)) $(id).addEventListener("keydown", (e) => { if (e.key === "Enter") loadPkQuery(); });
    });
    document.querySelectorAll("#pkqModeTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.pkqTab = btn.dataset.pkqtab || "battles";
        renderPkQuery();
      };
    });
    if ($("pkQueryExportBtn")) {
      $("pkQueryExportBtn").onclick = () => {
        const p = buildPkQueryParams();
        p.set("mode", state.pkqTab === "contributors" ? "contributors" : "battles");
        triggerDownloadUrl(`/api/pk/export.csv?${p.toString()}`);
      };
    }
    // Recordings fast download cancel & Direct Link Modal copy buttons
    if ($("fastDlCancelBtn")) {
      $("fastDlCancelBtn").onclick = () => {
        if (state.fastDlAbort) state.fastDlAbort.abort();
      };
    }
    if ($("closeDirectLinkModalBtn")) {
      $("closeDirectLinkModalBtn").onclick = () => $("directLinkModal").classList.add("hidden");
    }
    if ($("copyDlUrlBtn")) {
      $("copyDlUrlBtn").onclick = async () => {
        try {
          await navigator.clipboard.writeText($("dlDirectUrlInput").value);
          showToast("已复制 24 小时高速直链，可直接粘贴至 IDM / 迅雷 / Motrix", "success");
        } catch (_) {
          $("dlDirectUrlInput").select();
          document.execCommand("copy");
          showToast("已复制高速直链", "success");
        }
      };
    }
    if ($("copyDlAria2Btn")) {
      $("copyDlAria2Btn").onclick = async () => {
        try {
          await navigator.clipboard.writeText($("dlAria2Input").value);
          showToast("已复制 Aria2 16 线程下载命令", "success");
        } catch (_) {
          $("dlAria2Input").select();
          document.execCommand("copy");
          showToast("已复制 Aria2 命令", "success");
        }
      };
    }

    // Recordings view & video player
    $("refreshRecordingsBtn").onclick = loadRecordings;
    const closePlayer = () => {
      const v = $("videoPlayerEl");
      v.pause();
      v.removeAttribute("src");
      v.load();
      $("videoPlayerModal").classList.add("hidden");
    };
    $("closePlayerModalBtn").onclick = closePlayer;

    // Active room quick jump to Short-Video Analytics
    $("roomSvJumpBtn").onclick = () => {
      if (!state.active) return;
      const nm = state.active.room?.anchor_name || state.active.task?.alias || "";
      const su = state.active.room?.sec_uid || "";
      switchView("shortvideo");
      setSvMode("creator");
      $("svQueryInput").value = nm;
      runSvAnalysis({ query: nm, sec_uid: su });
    };

    // Deep Insights Card controls (P0+P1+P2)
    $("toggleInsightsBtn").onclick = () => {
      state.insightsOpen = !state.insightsOpen;
      renderDeepInsights(state.active?.analytics || null);
    };
    document.querySelectorAll("#insightTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.insightTab = btn.dataset.itab || "portrait";
        state.insightsOpen = true;
        document.querySelectorAll("#insightTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        renderDeepInsights(state.active?.analytics || null);
      };
    });
    $("exportAnalyticsBtn").onclick = () => {
      if (!state.activeRoomId) { showToast("请先选择一个直播间", "error"); return; }
      triggerDownloadUrl(`/api/rooms/${encodeURIComponent(state.activeRoomId)}/export_analytics.csv`);
    };

    // Short-Video Analytics View controls
    document.querySelectorAll("#svModeTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => setSvMode(btn.dataset.svmode);
    });
    $("svAnalyzeBtn").onclick = () => runSvAnalysis();
    $("svQueryInput").addEventListener("keydown", (e) => { if (e.key === "Enter") runSvAnalysis(); });
    $("svRefreshReportsBtn").onclick = loadSvReports;

    // Douyin Real-Time Hot Boards controls
    document.querySelectorAll("#hbMainTabs .tab-pill").forEach((btn) => {
      btn.onclick = () => {
        state.hbTab = btn.dataset.hbtab || "hot_search";
        document.querySelectorAll("#hbMainTabs .tab-pill").forEach((b) => b.classList.toggle("active", b === btn));
        if (!state.hbData[state.hbTab]) loadHotBoard(false);
        else renderHotBoard();
      };
    });
    document.querySelectorAll("#hbHotSubTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.hbHotSub = btn.dataset.hbsub || "total";
        document.querySelectorAll("#hbHotSubTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        loadHotBoard(false);
      };
    });
    document.querySelectorAll("#hbRisingModeTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.hbRisingMode = btn.dataset.hbrising || "words";
        document.querySelectorAll("#hbRisingModeTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        renderHotBoard();
      };
    });
    document.querySelectorAll("#hbVideoChTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.hbVideoCh = btn.dataset.hbch || "all";
        document.querySelectorAll("#hbVideoChTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        loadHotBoard(false);
      };
    });
    $("hbRefreshBtn").onclick = () => loadHotBoard(true);
    $("hbSearchInput").oninput = () => {
      state.hbSearch = $("hbSearchInput").value;
      renderHotBoard();
    };

    // Product Boards controls
    document.querySelectorAll("#pbMainTabs .tab-pill").forEach((btn) => {
      btn.onclick = () => {
        state.pbTab = btn.dataset.pbtab || "hot_24h";
        document.querySelectorAll("#pbMainTabs .tab-pill").forEach((b) => b.classList.toggle("active", b === btn));
        if (state.pbTab === "hot_24h" || state.pbTab === "sales" || !state.pbData[state.pbTab]) loadProductBoard(false);
        else renderProductBoard();
      };
    });
    document.querySelectorAll("#pbCatTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.pbCat = btn.dataset.pbcat || "all";
        document.querySelectorAll("#pbCatTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        loadProductBoard(false);
      };
    });
    if ($("pbPriceBand")) {
      $("pbPriceBand").onchange = () => {
        state.pbPriceBand = $("pbPriceBand").value || "all";
        loadProductBoard(false);
      };
    }
    document.querySelectorAll("#pbSalesSortTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.pbSalesSort = btn.dataset.pbsort || "sales";
        document.querySelectorAll("#pbSalesSortTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        loadProductBoard(false);
      };
    });
    document.querySelectorAll("#pbSearchCatTabs .sub-pill").forEach((btn) => {
      btn.onclick = () => {
        state.pbSearchCat = btn.dataset.pbscat || "all";
        state.pbSearchSeed = "";
        if ($("pbSearchSeedInput")) $("pbSearchSeedInput").value = "";
        document.querySelectorAll("#pbSearchCatTabs .sub-pill").forEach((b) => b.classList.toggle("active", b === btn));
        loadProductBoard(false);
      };
    });
    if ($("pbSearchSeedBtn")) {
      const doSeedSearch = () => {
        state.pbSearchSeed = ($("pbSearchSeedInput")?.value || "").trim();
        loadProductBoard(true);
      };
      $("pbSearchSeedBtn").onclick = doSeedSearch;
      if ($("pbSearchSeedInput")) $("pbSearchSeedInput").addEventListener("keydown", (e) => { if (e.key === "Enter") doSeedSearch(); });
    }
    if ($("pbFilterInput")) {
      $("pbFilterInput").oninput = () => {
        state.pbFilter = $("pbFilterInput").value;
        renderProductBoard();
      };
    }
    if ($("pbRefreshBtn")) $("pbRefreshBtn").onclick = () => {
      if (state.pbTab === "hot_24h" || state.pbTab === "sales" || state.pbTab === "live_ecom") {
        state.pbData.hot_24h = null;
        state.pbData.sales = null;
        state.pbData.live_ecom = null;
      }
      loadProductBoard(true);
    };
    if ($("pbExportBtn")) {
      $("pbExportBtn").onclick = () => {
        const b = state.pbTab || "hot_24h";
        const cat = b === "search" ? state.pbSearchCat : state.pbCat;
        const url = `/api/product_boards/export.csv?board=${encodeURIComponent(b)}&category=${encodeURIComponent(cat)}&price_band=${encodeURIComponent(state.pbPriceBand)}&sort=${encodeURIComponent(state.pbSalesSort)}&keyword=${encodeURIComponent(state.pbSearchSeed)}`;
        triggerDownloadUrl(url);
      };
    }
    if ($("pbOpenCookieBtn")) $("pbOpenCookieBtn").onclick = () => openCookieModal("douyin");
    if ($("jumpToProductBoardsBtn")) $("jumpToProductBoardsBtn").onclick = () => switchView("productboards");

    // Product Link Analyzer controls
    if ($("prodAnalyzeBtn")) $("prodAnalyzeBtn").onclick = () => runProductAnalysis();
    if ($("prodQueryInput")) $("prodQueryInput").addEventListener("keydown", (e) => { if (e.key === "Enter") runProductAnalysis(); });
    if ($("prodRefreshReportsBtn")) $("prodRefreshReportsBtn").onclick = loadProductReports;

    // Video Player Lossless FFmpeg Clip controls
    $("clipUseCurrentBtn").onclick = () => {
      const v = $("videoPlayerEl");
      $("clipStartInput").value = String(Math.max(0, Math.floor(v.currentTime || 0)));
    };
    $("clipExportBtn").onclick = async () => {
      if (!state.playingRecId) return;
      if (state.config?.recorder?.ffmpeg_available === false) {
        openToolsModal("无损切片导出需要 FFmpeg，点击下方即可一键自动部署。");
        return;
      }
      const desk = isDesktopMode();
      const startSec = Math.max(0, Number($("clipStartInput").value || 0));
      const durSec = Math.max(3, Math.min(600, Number($("clipDurInput").value || 45)));
      const btn = $("clipExportBtn");
      btn.disabled = true;
      btn.textContent = "FFmpeg 无损切片中...";
      try {
        const resp = await fetch(`/api/recordings/${state.playingRecId}/clip`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ start_sec: startSec, duration_sec: durSec, save_local: desk }),
        });
        if (!resp.ok) {
          const errJ = await resp.json().catch(() => ({}));
          if (resp.status === 401 && errJ.auth_required) {
            enterAuthScreen();
            throw new Error("登录态已失效，请重新登录");
          }
          if (errJ.missing_tool === "ffmpeg") {
            openToolsModal("未检测到 FFmpeg，无法执行无损切片。点击下方按钮即可一键自动部署。");
            return;
          }
          throw new Error(errJ.error || "FFmpeg 切片导出失败");
        }
        if (desk) {
          const info = await resp.json();
          state.lastSavedClipPath = info.file_path || "";
          if ($("clipSavedText")) {
            $("clipSavedText").textContent = `✅ 已无损保存至本地：${info.filename} (${info.size_mb || 0} MB)`;
          }
          if ($("clipSavedNotice")) $("clipSavedNotice").classList.remove("hidden");
          showToast(`切片已保存到本地目录：${info.filename}`, "success");
          return;
        }
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `clip_${state.playingRecId}_${Math.floor(startSec)}s_${Math.floor(durSec)}s.mp4`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 4000);
        showToast("高光片段无损切片导出成功！", "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = desk ? "无损切片保存到本地 MP4" : "无损导出切片 MP4";
      }
    };
    if ($("clipRevealSavedBtn")) {
      $("clipRevealSavedBtn").onclick = () => {
        if (state.lastSavedClipPath) desktopOpenPath("reveal_clip", { file_path: state.lastSavedClipPath });
      };
    }
    if ($("clipPlaySavedBtn")) {
      $("clipPlaySavedBtn").onclick = () => {
        if (state.lastSavedClipPath) desktopOpenPath("play_clip", { file_path: state.lastSavedClipPath });
      };
    }

    // Change password modal
    const closePwd = () => $("passwordModal").classList.add("hidden");
    $("changePwdBtn").onclick = () => {
      $("oldPwdInput").value = "";
      $("newPwdInput").value = "";
      $("newPwdInput2").value = "";
      $("passwordModal").classList.remove("hidden");
      closeMobileSidebar();
    };
    $("closePasswordModalBtn").onclick = closePwd;
    $("cancelPasswordBtn").onclick = closePwd;
    $("savePasswordBtn").onclick = async () => {
      const p1 = $("newPwdInput").value;
      if (p1 !== $("newPwdInput2").value) { showToast("两次输入的新密码不一致", "error"); return; }
      try {
        await apiPost("/api/auth/password", { old_password: $("oldPwdInput").value, new_password: p1 });
        closePwd();
        showToast("密码修改成功", "success");
      } catch (err) { showToast(err.message, "error"); }
    };

    // Admin controls
    $("adminRefreshBtn").onclick = loadAdminAll;
    $("adminUserSearch").oninput = renderAdminUsers;
    document.querySelectorAll("[data-admin-tab]").forEach((btn) => {
      btn.onclick = () => {
        const t = btn.dataset.adminTab;
        document.querySelectorAll("[data-admin-tab]").forEach((b) => b.classList.toggle("active", b === btn));
        $("adminUsersPanel").classList.toggle("hidden", t !== "users");
        $("adminInvitesPanel").classList.toggle("hidden", t !== "invites");
      };
    });
    $("createInvitesBtn").onclick = async () => {
      try {
        const res = await apiPost("/api/admin/invites/create", {
          count: Number($("invCount").value || 1),
          max_uses: Number($("invMaxUses").value || 1),
          grant_tier: $("invGrantTier").value,
          expires_days: Number($("invExpDays").value || 0),
          note: $("invNote").value.trim(),
        });
        state.adminInvites = res.invites || [];
        renderAdminInvites();
        $("invNote").value = "";
        showToast(`已成功生成 ${(res.created || []).length} 个邀请码`, "success");
      } catch (err) { showToast(err.message, "error"); }
    };

    // Chart tooltips & resize
    bindChartTooltip("chartWell", "chartTooltip", () => state.active?.stats?.trend || [], (p) =>
      `时间：${p.label}<br/>在线：${Number(p.viewers || 0).toLocaleString("zh-CN")} 人<br/>弹幕：${p.danmu_rate} 条/分`
    );
    bindChartTooltip("historyChartWell", "historyTooltip", () => state.historyData?.points || [], (p) =>
      `时间：${p.label}<br/>在线：${Number(p.viewers || 0).toLocaleString("zh-CN")} 人<br/>总音浪：${Number(p.soundwave || 0).toLocaleString("zh-CN")}<br/>送礼人数：${p.gifter_count} 人`
    );
    window.addEventListener("resize", () => {
      if (state.activeView === "monitor") {
        applyMonitorTabUI();
        if (state.monitorTab === "insights") drawLiveChart();
      }
      if (state.activeView === "history") drawHistoryChart();
    });
  }

  window.addEventListener("pywebviewready", () => {
    applyDesktopModeUI();
    renderUserProfile();
    if ($("cookieModal") && !$("cookieModal").classList.contains("hidden") && typeof setCookieModalPlatformFn === "function") {
      setCookieModalPlatformFn(state.cookieModalPlatform || "douyin");
    }
  });

  wireEvents();
  applyMonitorTabUI();
  bootstrapAuth();
})();
