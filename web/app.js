/* 云音乐 · Subsonic 音乐库 管理后台（单网盘模式 + 搜歌下载） */
(function () {
  'use strict';

  const PROV_LABEL = { quark: '夸克网盘', aliyun: '阿里云盘' };
  const PROV_SHORT = { quark: '夸克', aliyun: '阿里' };
  const VIEWS = ['overview', 'library', 'search', 'providers', 'settings'];
  const VIEW_TITLES = { overview: '概览', library: '曲库', search: '搜歌下载', providers: '网盘账号', settings: '设置' };
  const ALL_FORMATS = ['.flac', '.mp3', '.m4a', '.wav', '.ogg', '.opus', '.ape', '.wma'];

  const state = {
    token: localStorage.getItem('cms_token') || '',
    view: 'overview',
    status: null,
    config: null,
    formats: ['.flac', '.mp3'],
    // 曲库
    libMode: 'songs',
    libPage: 1,
    libPageSize: 50,
    libSearch: '',
    libFormat: '',
    libItems: [],
    libTotal: 0,
    libDetail: null,      // { kind: 'artist'|'album', id, name }
    folderPath: '',
    folderCrumbs: [],
    folderItems: [],
    // 播放器
    queue: [],
    queueIndex: -1,
    currentTrack: null,
    // 搜歌下载
    searchItems: [],
    searchSelected: new Set(),
    playlistTracks: [],
    playlistRaw: '',
    activeJobId: '',
    jobTimer: null,
    // 设置草稿
    rootDraft: { quark: [], aliyun: [] },
    // 扫码与弹窗
    modalCleanup: null,
  };

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const icon = (name, cls, extra) => (window.Icons && window.Icons.icon ? window.Icons.icon(name, cls || '', extra || '') : '');

  function esc(v) {
    return String(v === null || v === undefined ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function hydrateIcons(root) {
    $$('[data-icon]', root || document).forEach((el) => {
      const name = el.getAttribute('data-icon');
      el.innerHTML = icon(name) + (el.dataset.keepText ? el.textContent : '');
    });
    $$('[data-icon-slot]', root || document).forEach((el) => {
      el.innerHTML = icon(el.getAttribute('data-icon-slot'));
    });
  }

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (!n) return '0 GB';
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + ' GB';
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + ' MB';
    return (n / 1024).toFixed(0) + ' KB';
  }

  function fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    const m = Math.floor(s / 60);
    return m + ':' + String(s % 60).padStart(2, '0');
  }

  function fmtNum(n) { return Number(n || 0).toLocaleString('zh-CN'); }

  function withToken(url) {
    if (!url) return '';
    if (!state.token) return url;
    if (url.indexOf('token=') !== -1) return url;
    return url + (url.indexOf('?') === -1 ? '?' : '&') + 'token=' + encodeURIComponent(state.token);
  }

  function coverHtml(src, cls) {
    const safe = src ? withToken(src) : '';
    return '<div class="cover ' + (cls || '') + '" style="display:flex;align-items:center;justify-content:center;background:linear-gradient(135deg,rgba(96,130,255,.25),rgba(96,130,255,.06));border-radius:10px;overflow:hidden;color:var(--accent-text);position:relative">' +
      icon('music_notes') +
      (safe ? '<img src="' + esc(safe) + '" alt="" loading="lazy" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover" onerror="this.remove()">' : '') +
      '</div>';
  }

  function toast(msg, type) {
    const box = $('#toasts');
    if (!box) return;
    const kind = type === 'error' ? 'err' : (type === 'ok' || type === 'success' ? 'ok' : 'info');
    const ic = kind === 'ok' ? 'check_circle' : (kind === 'err' ? 'x_circle' : 'info');
    const el = document.createElement('div');
    el.className = 'toast ' + kind;
    el.innerHTML = icon(ic) + '<span>' + esc(msg) + '</span>';
    box.appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .25s'; setTimeout(() => el.remove(), 260); }, 3600);
  }

  function setLoading(btn, loading, label) {
    if (!btn) return;
    if (loading) {
      btn.dataset.origHtml = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = label || '处理中…';
    } else {
      btn.disabled = false;
      if (btn.dataset.origHtml) { btn.innerHTML = btn.dataset.origHtml; delete btn.dataset.origHtml; }
    }
  }

  // ---------------------------------------------------------------- API 封装
  async function api(path, opts) {
    opts = opts || {};
    const headers = { 'X-Admin-Token': state.token };
    if (opts.body !== undefined && !(opts.body instanceof FormData)) headers['Content-Type'] = 'application/json';
    const resp = await fetch(path, {
      method: opts.method || 'GET',
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    let data = null;
    try { data = await resp.json(); } catch (e) { data = {}; }
    if (resp.status === 401 && path !== '/api/login') {
      localStorage.removeItem('cms_token');
      state.token = '';
      showLogin('登录已过期，请重新登录');
      throw new Error((data && data.error) || '未登录');
    }
    if (!resp.ok && data && data.error) {
      const err = new Error(data.error);
      err.payload = data;
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  const apiGet = (p) => api(p);
  const apiPost = (p, body) => api(p, { method: 'POST', body: body || {} });

  // ---------------------------------------------------------------- 弹窗与确认框
  function openModal(title, html, onClose) {
    if (state.modalCleanup) { try { state.modalCleanup(); } catch (e) {} state.modalCleanup = null; }
    $('#modalTitle').textContent = title;
    $('#modalBody').innerHTML = html;
    $('#modal').hidden = false;
    hydrateIcons($('#modalBody'));
    state.modalCleanup = onClose || null;
  }

  function closeModal() {
    if (state.modalCleanup) {
      try { state.modalCleanup(); } catch (e) {}
      state.modalCleanup = null;
    }
    $('#modal').hidden = true;
    $('#modalBody').innerHTML = '';
  }

  function confirmDialog(title, text, okLabel) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (val) => { if (!done) { done = true; closeModal(); resolve(val); } };
      openModal(title,
        '<p>' + esc(text) + '</p>' +
        '<div class="modal-actions">' +
          '<button type="button" class="btn btn-secondary" id="cfCancel">取消</button>' +
          '<button type="button" class="btn btn-danger" id="cfOk">' + esc(okLabel || '确定') + '</button>' +
        '</div>',
        () => { if (!done) { done = true; resolve(false); } }
      );
      $('#cfCancel').onclick = () => finish(false);
      $('#cfOk').onclick = () => finish(true);
    });
  }

  // ---------------------------------------------------------------- 认证与主题
  function showLogin(msg) {
    $('#loginView').hidden = false;
    $('#appView').hidden = true;
    $('#player').hidden = true;
    if (msg) { $('#loginError').textContent = msg; $('#loginError').hidden = false; }
  }

  function showApp() {
    $('#loginView').hidden = true;
    $('#appView').hidden = false;
  }

  function applyTheme(t) {
    document.documentElement.setAttribute('data-theme', t);
    localStorage.setItem('cms_theme', t);
    const btn = $('#themeBtn');
    if (btn) btn.innerHTML = icon(t === 'dark' ? 'sun' : 'moon');
  }

  async function bootAuth() {
    const params = new URLSearchParams(location.search);
    const qt = params.get('token');
    if (qt) {
      state.token = qt;
      localStorage.setItem('cms_token', qt);
      params.delete('token');
      const qs = params.toString();
      history.replaceState({}, '', location.pathname + (qs ? '?' + qs : '') + location.hash);
    } else {
      state.token = localStorage.getItem('cms_token') || '';
    }
    if (!state.token) {
      try {
        const r = await fetch('/api/bootstrap').then((x) => x.json());
        if (r && r.ok && r.token) {
          state.token = r.token;
          localStorage.setItem('cms_token', r.token);
        }
      } catch (e) {}
    }
    if (!state.token) { showLogin(); return; }

    try {
      // 必须先保存初始状态再渲染路由，否则首次进 #search / #providers 时 state.status 为空会误报“尚未启用网盘”
      state.status = await apiGet('/api/status');
      showApp();
      routeFromHash();
      startStatusLoop();
    } catch (e) {
      if (e.status === 401) showLogin();
    }
  }

  // ---------------------------------------------------------------- 状态刷新与路由
  let statusTimer = null;
  function startStatusLoop() {
    if (statusTimer) clearInterval(statusTimer);
    refreshStatus(false);
    statusTimer = setInterval(() => {
      const scanning = state.status && state.status.scan && state.status.scan.running;
      refreshStatus(false, scanning);
    }, 5000);
    // 快速轮询（扫描中或下载中）
    setInterval(async () => {
      if (!state.status) return;
      const scanning = state.status.scan && state.status.scan.running;
      if (scanning || (state.status.search_job && state.status.search_job.running)) {
        await refreshStatus(false, true);
      }
    }, 2500);
  }

  async function refreshStatus(forceRefresh, fastOnly) {
    try {
      const d = await apiGet('/api/status' + (forceRefresh ? '?refresh=1' : ''));
      state.status = d;
      if (d.server && d.server.active_provider !== undefined) state.status.active_provider = d.server.active_provider;
      updateChrome();
      if (!fastOnly) renderCurrentViewLight();
      else {
        if (state.view === 'overview') renderScanCards();
        else if (state.view === 'search') syncSearchAvailability();
        updateTopbarPills();
      }
    } catch (e) {
      if (e.status !== 401) console.warn(e);
    }
  }

  function activeProvider() {
    if (!state.status) return '';
    const direct = state.status.active_provider || (state.status.server && state.status.server.active_provider);
    if (direct) return direct;
    // 兜底：从 providers 列表里找 active=true 的那个
    const provs = state.status.providers || {};
    for (const k of ['quark', 'aliyun']) {
      if (provs[k] && provs[k].active) return k;
    }
    return '';
  }

  // 仅同步「搜歌下载」页的空状态提示与进度卡片，不重建表单/下拉框/搜索结果（避免打断用户输入）
  function syncSearchAvailability() {
    const boxEmpty = $('#searchEmpty');
    const boxBody = $('#searchBody');
    if (!boxEmpty || !boxBody) return;
    const ap = activeProvider();
    boxEmpty.hidden = !!ap;
    boxBody.hidden = false;
    if (ap) {
      const sel = $('#dlProvider');
      if (sel && (!sel.options.length || sel.dataset.forActive !== ap)) {
        sel.dataset.forActive = ap;
        const provs = (state.status && state.status.providers) || {};
        const loggedKeys = ['quark', 'aliyun'].filter((k) => (provs[k] && (provs[k].configured || provs[k].ok)) && !(provs[k].error && provs[k].error.indexOf('未登录') !== -1));
        const keys = loggedKeys.length ? loggedKeys : ['quark', 'aliyun'];
        sel.innerHTML = keys.map((k) => '<option value="' + k + '" ' + (ap === k ? 'selected' : '') + '>' + esc(PROV_LABEL[k]) + '</option>').join('');
      }
      if (state.status && state.status.search_job && state.status.search_job.status === 'running') {
        if (!state.activeJobId && state.status.search_job.id) startJobPolling(state.status.search_job.id);
      }
    }
  }

  function updateChrome() {
    if (!state.status) return;
    const ap = activeProvider();
    const chip = $('#activeProviderChip');
    chip.hidden = false;
    chip.classList.toggle('is-empty', !ap);
    chip.innerHTML = icon(ap ? 'cloud' : 'warning_circle') + '<span class="lbl">' + (ap ? esc(PROV_LABEL[ap]) + ' · 展出中' : '未启用网盘') + '</span>';
    $('#sideMeta').textContent = ap ? '当前网盘：' + PROV_LABEL[ap] : '尚未启用网盘';
    updateTopbarPills();
  }

  function updateTopbarPills() {
    if (!state.status) return;
    const scan = state.status.scan || {};
    const job = state.status.search_job || {};
    const pill = $('#scanPill');
    const running = scan.running || job.status === 'running';
    pill.hidden = !running;
    if (running) {
      pill.className = 'pill is-running is-busy';
      pill.textContent = scan.running ? ('扫描中 ' + (scan.found || 0)) : ('下载中 ' + (job.done || 0) + '/' + (job.total || 0));
    }
  }

  function routeFromHash() {
    let h = (location.hash || '#overview').replace(/^#/, '').split('?')[0];
    if (VIEWS.indexOf(h) === -1) h = 'overview';
    state.view = h;
    $('#viewTitle').textContent = VIEW_TITLES[h];
    $$('#mainNav .nav-item').forEach((a) => a.classList.toggle('active', a.getAttribute('data-view') === h));
    VIEWS.forEach((v) => { $('#view-' + v).hidden = v !== h; });
    closeMobileSidebar();
    renderCurrentView();
  }

  function renderCurrentView() {
    if (state.view === 'overview') renderOverview();
    else if (state.view === 'library') renderLibrary();
    else if (state.view === 'search') renderSearchPage();
    else if (state.view === 'providers') renderProviders();
    else if (state.view === 'settings') loadAndRenderSettings();
  }

  function renderCurrentViewLight() {
    if (state.view === 'overview') renderOverview(false);
    else if (state.view === 'providers') renderProviders();
    else if (state.view === 'search') syncSearchAvailability();
  }

  // ---------------------------------------------------------------- 概览
  function renderOverview() {
    if (!state.status) return;
    const st = state.status;
    const ap = activeProvider();
    $('#ovEmpty').hidden = !!ap;
    $('#ovBody').hidden = false;
    $('#ovSource').innerHTML = ap
      ? '当前展出：<strong>' + esc(PROV_LABEL[ap]) + '</strong> · 单网盘模式（仅展出该网盘的音乐）'
      : '当前未启用网盘';

    const s = st.stats || {};
    const fmts = s.formats || {};
    const fmtSummary = Object.keys(fmts).filter((k) => fmts[k]).map((k) => k.toUpperCase() + ' ' + fmtNum(fmts[k])).join(' · ') || '暂无';
    $('#statGrid').innerHTML =
      statCard('music_notes', '音乐总数', fmtNum(s.tracks || 0), fmtSummary) +
      statCard('broadcast', '歌手', fmtNum(s.artists || 0), ap ? PROV_LABEL[ap] : '未启用') +
      statCard('stack', '专辑', fmtNum(s.albums || 0), '按专辑名与歌手聚合') +
      statCard('cloud', '音乐总大小', fmtBytes(s.total_bytes || 0).replace(' GB', '').replace(' MB', ''), fmtBytes(s.total_bytes || 0).indexOf('GB') >= 0 ? 'GB' : 'MB');

    // 修正第 4 个卡片显示（大字号数字 + 单位在副标）
    const totalGB = ((s.total_bytes || 0) / 1024 ** 3).toFixed(1);
    const statVals = $$('#statGrid .stat-value');
    if (statVals[3]) statVals[3].textContent = totalGB;
    const statSubs = $$('#statGrid .stat-sub');
    if (statSubs[3]) statSubs[3].textContent = 'GB（约 ' + fmtBytes(s.total_bytes || 0) + '）';
    const statSubs1 = statSubs[1];
    if (statSubs1) statSubs1.textContent = ap ? PROV_LABEL[ap] : '';

    // 连接地址
    const urls = (st.server && st.server.urls) || [];
    const preferred = urls.filter((u) => u.indexOf('127.0.0.1') === -1);
    const defaultUrl = preferred[0] || urls[0] || ('http://127.0.0.1:' + ((st.server && st.server.port) || 4533));
    $('#urlList').innerHTML = urls.map((u) => {
      const lan = u.indexOf('127.0.0.1') === -1;
      return '<div class="url-row" style="' + (lan ? 'border-color:var(--accent)' : '') + '">' +
        '<code>' + esc(u) + '</code>' +
        '<span class="muted" style="font-size:12px;white-space:nowrap">' + (lan ? '局域网 · 手机填这个' : '本机使用') + '</span>' +
        '<button class="icon-btn" type="button" data-copy="' + esc(u) + '" title="复制地址">' + icon('copy') + '</button>' +
      '</div>';
    }).join('');
    $('#paramAddr').textContent = defaultUrl;
    $('#paramPort').textContent = String((st.server && st.server.port) || 4533);
    $('#paramUser').textContent = (st.server && st.server.username) || 'admin';
    if (!$('#testPass').value) $('#testPass').placeholder = '默认 music123（可输入新密码测试）';

    if (!$('#playerGuides').dataset.ready) {
      $('#playerGuides').dataset.ready = '1';
      $('#playerGuides').innerHTML = [
        ['Symfonium（安卓）', ['添加服务器 → 选 Subsonic', '服务器填上方局域网地址', '填账号与密码，保存即可'], '支持歌词、缓存与均衡器'],
        ['Tempo / DSub（安卓）', ['服务器类型选 Subsonic', '地址填 http://局域网IP:4533', '输入 admin 与密码连接'], '免费开源，轻量流畅'],
        ['Amperfy / play:Sub（iOS）', ['服务器类型选 Subsonic', '地址填 http://局域网IP:4533', '保存后下拉刷新曲库'], 'iPhone / iPad 均适用'],
        ['Feishin（电脑端）', ['类型选 Subsonic', '地址填局域网或本机地址', '支持桌面歌词与专辑视图'], 'Windows / macOS / Linux'],
      ].map((g) => '<div class="player-guide card" style="padding:14px;box-shadow:none"><h5>' + icon('device_mobile') + esc(g[0]) + '</h5><ol>' + g[1].map((x) => '<li>' + esc(x) + '</li>').join('') + '</ol><p>' + esc(g[2]) + '</p></div>').join('');
    }
    renderScanCards();
  }

  function statCard(ic, label, val, sub) {
    return '<div class="stat"><div class="stat-label">' + icon(ic) + '<span>' + esc(label) + '</span></div>' +
      '<div class="stat-value">' + val + '</div><div class="stat-sub">' + esc(sub || '') + '</div></div>';
  }

  function renderScanCards() {
    if (!state.status) return;
    const scan = state.status.scan || {};
    const enr = state.status.enrich || {};
    $('#scanStartBtn').disabled = !!scan.running;
    $('#scanStopBtn').disabled = !scan.running;

    if (state.config && state.config.scan && state.config.scan.audio_formats) {
      state.formats = state.config.scan.audio_formats;
    }
    $('#fmtWhitelist').innerHTML = '<span class="muted" style="font-size:12px">当前只扫描展出以下格式：</span> ' +
      state.formats.map((f) => '<span class="badge ' + (f === '.flac' ? 'badge-flac' : (f === '.mp3' ? 'badge-mp3' : 'badge-accent')) + '" style="margin-left:4px">' + esc(f.slice(1).toUpperCase()) + '</span>').join('') +
      '<span class="muted" style="font-size:12px;margin-left:8px">其他文件（图片/歌词/视频等）一律不展示</span>';

    if (scan.running) {
      const pct = Math.min(100, scan.found ? Math.round(((scan.added || 0) + (scan.skipped || 0)) / Math.max(1, scan.found) * 100) : 20);
      $('#scanProgress').innerHTML =
        '<div class="progress"><i style="width:' + pct + '%"></i></div>' +
        '<div class="progress-meta"><span>正在扫描：' + esc(PROV_LABEL[scan.provider] || scan.provider || '') + ' ' + esc(scan.current_dir || '') + '</span>' +
        '<span>发现 ' + fmtNum(scan.found || 0) + ' · 新增 ' + fmtNum(scan.added || 0) + ' · 跳过 ' + fmtNum(scan.skipped || 0) + '</span></div>';
    } else {
      const lr = scan.last_result || {};
      let msg = '尚未扫描';
      if (lr.duration_sec !== undefined) {
        msg = '上次扫描耗时 ' + lr.duration_sec + 's：收录 ' + fmtNum((lr.added || 0) + (lr.skipped || 0)) + ' 首，新增 ' + (lr.added || 0) + '，跳过 ' + (lr.skipped || 0);
      }
      $('#scanProgress').innerHTML = '<div class="muted">' + esc(msg) + '</div>' +
        (scan.error ? '<div class="prov-error" style="margin-top:8px">' + esc(scan.error) + '</div>' : '') +
        ((scan.errors && scan.errors.length) ? '<details class="fold"><summary>错误明细（' + scan.errors.length + '）</summary><ul style="margin:8px 0 0;padding-left:18px;font-size:12px;color:var(--text-2)">' + scan.errors.map((e) => '<li>' + esc(e) + '</li>').join('') + '</ul></details>' : '');
    }

    $('#enrichProgress').innerHTML =
      '<div class="muted">封面/歌词补全：已完成 ' + fmtNum(enr.enriched || 0) + ' 首 · 已有封面 ' + fmtNum(enr.total_covers || 0) + ' 首 · 待处理 ' + fmtNum(enr.pending || 0) + ' 首' +
      (enr.busy ? '（后台补全中…）' : '') + '</div>';
  }

  async function testConnection() {
    const btn = $('#testBtn');
    const addr = $('#paramAddr').textContent.trim().replace(/\/+$/, '');
    const user = $('#paramUser').textContent.trim() || 'admin';
    const pass = $('#testPass').value || 'music123';
    const box = $('#testResult');
    setLoading(btn, true, '测试中…');
    try {
      const r = await fetch(addr + '/rest/ping.view?u=' + encodeURIComponent(user) + '&p=' + encodeURIComponent(pass) + '&f=json').then((x) => x.json());
      const sub = (r && r['subsonic-response']) || {};
      if (sub.status === 'ok') {
        box.className = 'test-result ok';
        box.textContent = '连接成功！Subsonic 服务响应正常（版本 ' + (sub.version || '') + '），播放器可以直接填写以上参数。';
      } else {
        box.className = 'test-result err';
        box.textContent = '连接失败：' + ((sub.error && sub.error.message) || '密码不正确或服务未开启');
      }
    } catch (e) {
      box.className = 'test-result err';
      box.textContent = '无法访问 ' + addr + '，请确认服务正在运行且防火墙已放行。';
    }
    box.hidden = false;
    setLoading(btn, false);
  }

  // ---------------------------------------------------------------- 曲库
  async function renderLibrary() {
    // 填充格式筛选
    const fmtSel = $('#libFormat');
    if (fmtSel.dataset.count !== String(state.formats.length)) {
      fmtSel.dataset.count = String(state.formats.length);
      fmtSel.innerHTML = '<option value="">全部格式</option>' + state.formats.map((f) => '<option value="' + esc(f.slice(1)) + '">' + esc(f.slice(1).toUpperCase()) + '</option>').join('');
      fmtSel.value = state.libFormat;
    }
    try {
      if (state.libMode === 'songs') {
        const q = new URLSearchParams({ page: String(state.libPage), page_size: String(state.libPageSize), sort: 'title' });
        if (state.libSearch) q.set('q', state.libSearch);
        if (state.libFormat) q.set('format', state.libFormat);
        const d = await apiGet('/api/tracks?' + q.toString());
        state.libItems = d.items || [];
        state.libTotal = d.total || 0;
        renderSongsTable();
        return;
      }
      if (state.libMode === 'artists') {
        if (state.libDetail) { await renderArtistDetail(); return; }
        const d = await apiGet('/api/artists');
        let items = d.items || [];
        if (state.libSearch) items = items.filter((x) => (x.name || '').toLowerCase().includes(state.libSearch.toLowerCase()));
        $('#libPager').innerHTML = '<span class="muted">共 ' + items.length + ' 位歌手（当前展出网盘）</span>';
        $('#libBody').innerHTML = items.length
          ? '<div class="tile-grid">' + items.map((a) => {
              const hue = Math.abs(hashCode(a.name || '')) % 360;
              return '<div class="tile" data-artist-id="' + esc(a.id) + '" data-artist-name="' + esc(a.name) + '" style="cursor:pointer">' +
                '<div class="cover" style="border-radius:50%;aspect-ratio:1;display:flex;align-items:center;justify-content:center;font-size:30px;font-weight:600;color:#fff;background:linear-gradient(135deg,hsl(' + hue + ',55%,48%),hsl(' + ((hue + 40) % 360) + ',60%,34%));overflow:hidden;position:relative">' +
                  esc((a.name || '?').slice(0, 1)) +
                  (a.cover_id ? '<img src="' + esc(withToken('/api/cover/' + a.cover_id)) + '" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover" onerror="this.remove()">' : '') +
                '</div><div class="t" style="align-items:center;text-align:center"><strong>' + esc(a.name) + '</strong><small>' + (a.album_count || 0) + ' 张专辑 · ' + (a.song_count || 0) + ' 首</small></div></div>';
            }).join('') + '</div>'
          : emptyBox('没有找到歌手', '可尝试清空搜索词或先扫描音乐。');
        return;
      }
      if (state.libMode === 'albums') {
        if (state.libDetail) { await renderAlbumDetail(); return; }
        const q = new URLSearchParams({ page: '1', page_size: '200' });
        if (state.libSearch) q.set('q', state.libSearch);
        const d = await apiGet('/api/albums?' + q.toString());
        const items = d.items || [];
        $('#libPager').innerHTML = '<span class="muted">共 ' + fmtNum(d.total || items.length) + ' 张专辑</span>';
        $('#libBody').innerHTML = items.length
          ? '<div class="tile-grid">' + items.map((a) => '<div class="tile" data-album-id="' + esc(a.id) + '" data-album-name="' + esc(a.name) + '" style="cursor:pointer">' +
              coverHtml(a.cover_id ? '/api/cover/' + a.cover_id : '', '') +
              '<div class="t"><strong>' + esc(a.name) + '</strong><small>' + esc(a.artist || '') + ' · ' + (a.song_count || 0) + ' 首</small></div></div>').join('') + '</div>'
          : emptyBox('没有找到专辑', '可先扫描当前网盘的音乐。');
        return;
      }
      // folders
      await renderFolders();
    } catch (e) {
      $('#libBody').innerHTML = emptyBox('加载失败', e.message || '请稍后重试');
    }
  }

  function hashCode(s) { let h = 0; for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0; return h; }

  function emptyBox(title, sub) {
    return '<div class="empty-state"><h3>' + esc(title) + '</h3><p>' + esc(sub || '') + '</p></div>';
  }

  function renderSongsTable() {
    const items = state.libItems;
    const head = '<div class="table-wrap"><table style="width:100%;border-collapse:collapse;font-size:13px">' +
      '<thead><tr style="text-align:left;color:var(--text-2);border-bottom:1px solid var(--border)">' +
      '<th style="padding:10px 12px;width:42px">#</th><th style="padding:10px 12px">歌曲</th><th style="padding:10px 12px">歌手</th><th style="padding:10px 12px">专辑</th>' +
      '<th style="padding:10px 12px">格式</th><th style="padding:10px 12px">时长</th><th style="padding:10px 12px">大小</th><th style="padding:10px 12px;width:64px"></th></tr></thead><tbody>';
    if (!items.length) {
      $('#libBody').innerHTML = emptyBox('曲库暂无音乐', activeProvider() ? '点击概览页「扫描当前网盘音乐」拉取当前网盘的音乐。' : '当前未启用网盘，请到「网盘账号」启用一个网盘。');
      $('#libPager').innerHTML = '';
      return;
    }
    const rows = items.map((t, i) => {
      const ext = (t.ext || '.' + (t.suffix || '')).replace(/^\./, '').toLowerCase();
      const isFlac = ext === 'flac';
      const active = state.currentTrack && state.currentTrack.id === t.id;
      return '<tr data-track-id="' + esc(t.id) + '" style="border-bottom:1px solid var(--border);cursor:pointer;' + (active ? 'background:var(--accent-soft)' : '') + '">' +
        '<td style="padding:9px 12px;color:var(--text-3)">' + ((state.libPage - 1) * state.libPageSize + i + 1) + '</td>' +
        '<td style="padding:9px 12px"><div class="cell-track">' + coverHtml(t.cover_id ? '/api/cover/' + t.id : (t.cover_url || ''), 'cover-sm') +
          '<div class="t"><strong style="' + (active ? 'color:var(--accent-text)' : '') + '">' + esc(t.title || t.name) + '</strong><small>' + esc(t.path || '') + '</small></div></div></td>' +
        '<td style="padding:9px 12px">' + esc(t.artist || '') + '</td>' +
        '<td style="padding:9px 12px;color:var(--text-2)">' + esc(t.album || '') + '</td>' +
        '<td style="padding:9px 12px"><span class="badge ' + (isFlac ? 'badge-flac' : 'badge-mp3') + '">' + esc(ext.toUpperCase()) + '</span></td>' +
        '<td style="padding:9px 12px;color:var(--text-2)">' + fmtDur(t.duration) + '</td>' +
        '<td style="padding:9px 12px;color:var(--text-2)">' + fmtBytes(t.size || 0) + '</td>' +
        '<td style="padding:9px 12px"><button class="icon-btn" type="button" data-play-idx="' + i + '" title="播放">' + icon('play') + '</button></td></tr>';
    }).join('');
    $('#libBody').innerHTML = head + rows + '</tbody></table></div>';

    const totalPages = Math.max(1, Math.ceil(state.libTotal / state.libPageSize));
    $('#libPager').innerHTML =
      '<button class="btn btn-secondary btn-sm" type="button" data-page="' + (state.libPage - 1) + '" ' + (state.libPage <= 1 ? 'disabled' : '') + '>上一页</button>' +
      '<span>第 ' + state.libPage + ' / ' + totalPages + ' 页 · 共 ' + fmtNum(state.libTotal) + ' 首</span>' +
      '<button class="btn btn-secondary btn-sm" type="button" data-page="' + (state.libPage + 1) + '" ' + (state.libPage >= totalPages ? 'disabled' : '') + '>下一页</button>';
  }

  async function renderArtistDetail() {
    const d = await apiGet('/api/tracks?artist=' + encodeURIComponent(state.libDetail.name) + '&page_size=200');
    $('#libBody').innerHTML = detailHeader(state.libDetail.name) + '';
    renderDetailTracks(d.items || []);
  }

  async function renderAlbumDetail() {
    const d = await apiGet('/api/tracks?album_id=' + encodeURIComponent(state.libDetail.id) + '&page_size=200');
    renderDetailTracks(d.items || [], state.libDetail.name);
  }

  function detailHeader(title) {
    return '<div class="section-head" style="margin-bottom:12px"><div style="display:flex;align-items:center;gap:12px">' +
      '<button class="btn btn-secondary btn-sm" type="button" data-back-list="1">' + icon('arrow_left') + '返回</button>' +
      '<h3>' + esc(title) + '</h3></div>' +
      '<button class="btn btn-primary btn-sm" type="button" data-play-all="1">' + icon('play') + '播放全部</button></div>';
  }

  function renderDetailTracks(items, titleOverride) {
    const prev = $('#libDetailWrap');
    if (prev) prev.remove();
    const wrap = document.createElement('div');
    wrap.id = 'libDetailWrap';
    const rows = items.map((t, i) =>
      '<tr data-track-id="' + esc(t.id) + '" style="border-bottom:1px solid var(--border);cursor:pointer">' +
        '<td style="padding:9px 12px;color:var(--text-3);width:40px">' + (i + 1) + '</td>' +
        '<td style="padding:9px 12px"><strong>' + esc(t.title) + '</strong></td>' +
        '<td style="padding:9px 12px">' + esc(t.artist) + '</td>' +
        '<td style="padding:9px 12px"><span class="badge badge-mp3">' + esc(String(t.ext || '').replace('.', '').toUpperCase()) + '</span></td>' +
        '<td style="padding:9px 12px;color:var(--text-2)">' + fmtDur(t.duration) + '</td>' +
        '<td style="padding:9px 12px"><button class="icon-btn" type="button" data-detail-play="' + i + '">' + icon('play') + '</button></td></tr>').join('');
    wrap.innerHTML = detailHeader(titleOverride || state.libDetail.name) +
      '<div class="table-wrap"><table style="width:100%;border-collapse:collapse;font-size:13px"><tbody>' + rows + '</tbody></table></div>';
    state.detailTracks = items;
    $('#libBody').appendChild(wrap);
  }

  async function renderFolders() {
    const p = state.folderPath || '';
    const d = await apiGet('/api/folders?path=' + encodeURIComponent(p) + '&provider=' + encodeURIComponent(activeProvider() || ''));
    let items = d.items || [];
    items = items.filter((it) => it.kind === 'dir' || state.formats.includes(String(it.ext || ('.' + it.suffix)).toLowerCase()));
    state.folderItems = items;
    $('#libPager').innerHTML = '';
    // 面包屑
    const parts = p.split('/').filter(Boolean);
    let crumbHtml = '<span data-crumb-path="" style="cursor:pointer;color:var(--accent-text)">根目录</span>';
    let acc = '';
    parts.forEach((seg, idx) => {
      acc += '/' + seg;
      crumbHtml += '<span class="muted" style="margin:0 6px">/</span>' + (idx === parts.length - 1
        ? '<span>' + esc(seg) + '</span>'
        : '<span data-crumb-path="' + esc(acc) + '" style="cursor:pointer;color:var(--accent-text)">' + esc(seg) + '</span>');
    });
    const dirs = items.filter((x) => x.kind === 'dir');
    const tracks = items.filter((x) => x.kind !== 'dir');
    $('#libBody').innerHTML =
      '<div style="font-size:13px">' + crumbHtml + '</div>' +
      (dirs.length ? '<div class="tile-grid">' + dirs.map((x) =>
        '<div class="tile" data-folder-path="' + esc(x.path) + '" style="cursor:pointer;align-items:flex-start">' +
          '<div style="color:var(--accent-text)">' + icon('folder', '', ' style="width:32px;height:32px"') + '</div>' +
          '<div class="t"><strong>' + esc(x.name) + '</strong><small>' + (x.track_count || 0) + ' 首音乐</small></div></div>').join('') + '</div>' : '') +
      (tracks.length ? '<div class="table-wrap"><table style="width:100%;border-collapse:collapse;font-size:13px"><tbody>' +
        tracks.map((t, i) => '<tr data-track-id="' + esc(t.id) + '" data-folder-track="' + i + '" style="border-bottom:1px solid var(--border);cursor:pointer">' +
          '<td style="padding:9px 12px;width:36px">' + icon('play') + '</td><td style="padding:9px 12px"><strong>' + esc(t.title || t.name) + '</strong></td>' +
          '<td style="padding:9px 12px">' + esc(t.artist || '') + '</td><td style="padding:9px 12px;color:var(--text-2)">' + esc(t.album || '') + '</td></tr>').join('') +
        '</tbody></table></div>' : (!dirs.length ? emptyBox('此目录下暂无音乐', '') : ''));
  }

  // ---------------------------------------------------------------- 播放器
  function playFromList(list, index) {
    if (!list || !list.length || index < 0 || index >= list.length) return;
    state.queue = list.slice();
    state.queueIndex = index;
    const t = state.queue[index];
    state.currentTrack = t;
    const audio = $('#audioEl');
    audio.src = withToken('/stream/' + encodeURIComponent(t.id));
    audio.play().catch(() => {});
    $('#player').hidden = false;
    $('#playerTitle').textContent = t.title || t.name || '';
    $('#playerArtist').textContent = t.artist || '';
    $('#playerFmt').textContent = String(t.ext || '.' + t.suffix).replace('.', '').toUpperCase();
    $('#playerCover').innerHTML = coverHtml(t.cover_id ? '/api/cover/' + t.id : '', 'cover-sm');
    $('#playBtn').innerHTML = icon('pause');
  }

  function initPlayerEvents() {
    const audio = $('#audioEl');
    audio.addEventListener('ended', () => {
      if (state.queueIndex + 1 < state.queue.length) playFromList(state.queue, state.queueIndex + 1);
    });
    audio.addEventListener('play', () => { $('#playBtn').innerHTML = icon('pause'); });
    audio.addEventListener('pause', () => { $('#playBtn').innerHTML = icon('play'); });
    audio.addEventListener('error', () => { if (audio.src) toast('播放失败，可能是网盘直链暂时不可用', 'error'); });
    $('#playBtn').onclick = () => { if (audio.paused) audio.play(); else audio.pause(); };
    $('#prevBtn').onclick = () => { if (state.queueIndex > 0) playFromList(state.queue, state.queueIndex - 1); };
    $('#nextBtn').onclick = () => { if (state.queueIndex + 1 < state.queue.length) playFromList(state.queue, state.queueIndex + 1); };
  }

  // ---------------------------------------------------------------- 网盘账号（单网盘切换 + 退出登录）
  function renderProviders() {
    if (!state.status) return;
    const provs = state.status.providers || {};
    const ap = activeProvider();
    const stTracks = (state.status.stats && state.status.stats.tracks) || 0;
    $('#provGrid').innerHTML = ['quark', 'aliyun'].map((k) => {
      const p = provs[k] || {};
      const isActive = p.active || ap === k;
      const loggedIn = !!(p.ok || p.configured) && p.configured !== false && !(p.error && /未登录/.test(p.error)) && (p.configured || p.ok);
      // 以更准确的 configured 判断本地凭证是否存在
      const hasCred = p.configured !== undefined ? p.configured : p.ok;
      const logged = hasCred && !(p.error && p.error.indexOf('未登录') !== -1);
      let badge = '<span class="badge badge-danger">未登录</span>';
      if (logged && isActive) badge = '<span class="badge badge-ok">正在使用 · 当前展出中</span>';
      else if (logged) badge = '<span class="badge badge-accent">已登录（未启用）</span>';

      const sub = logged ? ('账号：' + esc(p.nickname || '已连接')) : (p.error ? esc(p.error) : '尚未登录');
      let actions = '';
      if (!logged) {
        actions = '<button class="btn btn-primary btn-sm" type="button" data-qr="' + k + '">' + icon('qr_code') + '手机扫码登录</button>' +
          '<details class="fold" style="width:100%;border:0;padding-top:4px;margin-top:4px"><summary style="font-size:13px;color:var(--text-2)">手动填写' + (k === 'quark' ? ' Cookie' : ' refresh_token') + '</summary>' +
            '<textarea class="textarea" id="manual-' + k + '" rows="3" style="width:100%;margin-top:8px" placeholder="' + (k === 'quark' ? '粘贴浏览器登录 pan.quark.cn 后的 Cookie 字符串' : '粘贴阿里云盘 refresh_token') + '"></textarea>' +
            '<div style="margin-top:8px"><button class="btn btn-secondary btn-sm" type="button" data-save-cred="' + k + '">保存并登录</button></div></details>';
      } else if (isActive) {
        actions = '<span class="muted" style="font-size:13px">此网盘正在对外提供音乐服务</span>' +
          '<button class="btn btn-secondary btn-sm" type="button" data-prov-scan="1">' + icon('arrow_clockwise') + '扫描此网盘</button>' +
          '<button class="btn btn-secondary btn-sm" type="button" data-qr="' + k + '">' + icon('qr_code') + '扫码换号</button>' +
          '<button class="btn btn-danger-ghost btn-sm" type="button" data-logout-prov="' + k + '">' + icon('sign_out') + '退出登录</button>';
      } else {
        actions = '<button class="btn btn-primary btn-sm" type="button" data-switch-prov="' + k + '">' + icon('swap') + '设为当前网盘</button>' +
          '<button class="btn btn-secondary btn-sm" type="button" data-qr="' + k + '">' + icon('qr_code') + '扫码登录</button>' +
          '<button class="btn btn-danger-ghost btn-sm" type="button" data-logout-prov="' + k + '">' + icon('sign_out') + '退出登录</button>';
      }

      return '<div class="prov-card ' + (isActive && logged ? 'is-active' : '') + '" style="display:flex;flex-direction:column;gap:14px">' +
        '<div class="prov-card-top">' +
          '<div class="prov-logo ' + k + '">' + icon('cloud') + '</div>' +
          '<div class="t"><h3>' + PROV_LABEL[k] + '</h3><p>' + sub + '</p><div style="margin-top:8px">' + badge + '</div></div>' +
        '</div>' +
        '<div class="prov-stats">' +
          '<div><span>收录音乐</span><b>' + (logged && isActive ? fmtNum(stTracks) : '—') + '</b></div>' +
          '<div><span>当前状态</span><b style="font-size:14px;font-family:inherit">' + (logged ? (isActive ? '展出中' : '待机备用') : '未登录') + '</b></div>' +
        '</div>' +
        (p.error && logged ? '' : (!logged && p.error && p.error !== '未登录' ? '<div class="prov-error">' + esc(p.error) + '</div>' : '')) +
        '<div class="prov-actions">' + actions + '</div>' +
      '</div>';
    }).join('');
  }

  async function switchProvider(target, btn) {
    const label = PROV_LABEL[target] || target;
    setLoading(btn, true, '切换中…');
    try {
      await apiPost('/api/providers/switch', { provider: target });
      toast('已切换到' + label + '，正在同步当前网盘音乐…', 'ok');
      await apiPost('/api/scan/start', {}).catch(() => {});
      await refreshStatus(true);
      await loadConfigCache();
      state.libDetail = null;
      state.libPage = 1;
      if (state.view === 'library') await renderLibrary();
    } catch (e) {
      toast(e.message || '切换失败', 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  async function logoutProvider(target, btn) {
    const label = PROV_LABEL[target] || target;
    const isAct = target === activeProvider();
    const ok = await confirmDialog(
      '退出登录 ' + label,
      '确定退出登录' + label + '吗？本地保存的登录凭证（Cookie / Token）将被删除，之后需要重新扫码才能使用。' +
      (isAct ? '\n\n注意：该网盘正是当前正在使用的网盘！退出后它的音乐将从曲库中隐藏，直到你重新登录或切换到另一个网盘。' : ''),
      '确定退出登录'
    );
    if (!ok) return;
    setLoading(btn, true, '退出中…');
    try {
      await apiPost('/api/providers/logout', { provider: target });
      toast('已退出登录 ' + label, 'ok');
      await refreshStatus(true);
      if (state.view === 'library') await renderLibrary();
    } catch (e) {
      toast(e.message || '退出登录失败', 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  function openQrModal(provider) {
    const label = PROV_LABEL[provider];
    let timer = null;
    const cleanup = () => { if (timer) { clearInterval(timer); timer = null; } };
    openModal(label + ' · 手机扫码登录',
      '<div class="qr-box" id="qrBox" style="display:flex;align-items:center;justify-content:center">' + icon('qr_code') + '</div>' +
      '<ol class="qr-steps">' +
        '<li>打开手机上的「' + (provider === 'quark' ? '夸克' : '阿里云盘') + '」App</li>' +
        '<li>使用扫一扫扫描上方二维码并确认' + (provider === 'quark' ? '登录' : '授权') + '</li>' +
        '<li>成功后系统会自动启用该网盘并开始扫描音乐</li>' +
      '</ol>' +
      '<div class="qr-status" id="qrStatus">正在获取二维码…</div>' +
      '<div class="modal-actions" style="justify-content:space-between"><button type="button" class="btn btn-secondary btn-sm" id="qrRetry">刷新二维码</button><button type="button" class="btn btn-ghost btn-sm" id="qrManualBtn">改用手动填写凭证</button></div>',
      cleanup
    );

    async function startQr() {
      cleanup();
      const box = $('#qrBox');
      const stEl = $('#qrStatus');
      box.innerHTML = icon('arrow_clockwise');
      stEl.className = 'qr-status';
      stEl.textContent = '正在获取二维码…';
      try {
        const d = await apiPost('/api/providers/' + provider + '/qr/start', {});
        if (!d.session_id || !d.qr_url) throw new Error(d.error || '获取二维码失败');
        box.innerHTML = '';
        if (provider === 'quark') {
          new QRCode(box, { text: d.qr_url, width: 220, height: 220, correctLevel: QRCode.CorrectLevel.M });
        } else {
          // 通过主服务同源代理拉取二维码图片，避免部署在服务器/公网时跨域或远程防盗链导致图片加载失败「一片空白没反应」
          const img = document.createElement('img');
          img.alt = '阿里云盘二维码';
          img.style.width = '220px';
          img.style.height = '220px';
          img.src = '/api/qr/image?u=' + encodeURIComponent(d.qr_url) + '&token=' + encodeURIComponent(state.token);
          img.onerror = function () {
            // 备用：直接尝试原始远程 URL
            if (!this.dataset.fallback) {
              this.dataset.fallback = '1';
              this.src = d.qr_url;
            } else {
              stEl.className = 'qr-status err';
              stEl.textContent = '二维码图片加载失败：请检查服务器能否访问 openapi.alipan.com，或点击下方「手动填写凭证」';
            }
          };
          box.appendChild(img);
        }
        stEl.textContent = '等待手机扫码…（扫码后请在手机上点确认登录）';
        let pollFails = 0;
        let waited = 0;
        timer = setInterval(async () => {
          waited += 2;
          try {
            const s = await apiGet('/api/providers/qr/status?session_id=' + encodeURIComponent(d.session_id));
            pollFails = 0;
            if (s.status === 'success') {
              cleanup();
              stEl.className = 'qr-status ok';
              stEl.textContent = '登录成功！已切换到 ' + label + '，正在后台同步曲库…';
              toast(label + '登录成功，已设为当前网盘并开始扫描', 'ok');
              try { await refreshStatus(true); } catch (re) {}
              setTimeout(() => {
                closeModal();
                if (state.view !== 'providers') location.hash = '#providers';
                refreshStatus(false).catch(() => {});
              }, 900);
            } else if (s.status === 'error') {
              cleanup();
              stEl.className = 'qr-status err';
              stEl.textContent = (s.error || '二维码已过期，请点击下方「刷新二维码」') + '（可点下方刷新二维码重试）';
            } else {
              const secs = Math.floor(waited / 60);
              stEl.textContent = secs > 0
                ? ('等待手机确认…（已等待 ' + secs + ' 分钟，若二维码失效请点刷新）')
                : '等待手机扫码…（扫码后请在手机上点确认登录）';
            }
          } catch (e) {
            pollFails++;
            // 不再静默吞掉异常：连续 3 次请求失败（如后台未登录 401、服务重启 404）立刻在弹窗明确告知用户
            if (e && e.status === 401) {
              pollFails = 99;
            }
            if (pollFails >= 3) {
              cleanup();
              stEl.className = 'qr-status err';
              stEl.textContent = '状态查询中断：' + (e && e.message ? e.message : '网络或服务连接异常') +
                (e && e.status === 401 ? '（请先在弹窗提示中登录管理后台，或刷新页面重新登录后台账号）' : '（请刷新页面或点击「刷新二维码」）');
            }
          }
        }, 2000);
      } catch (e) {
        stEl.className = 'qr-status err';
        stEl.textContent = e.message || '获取二维码失败，请重试';
      }
    }
    $('#qrRetry').onclick = startQr;
    $('#qrManualBtn').onclick = () => { closeModal(); toast('请在' + label + '卡片下方展开「手动填写凭证」粘贴登录信息', 'info'); };
    startQr();
  }

  async function saveManualCred(kind, btn) {
    const val = ($('#manual-' + kind) || {}).value || '';
    if (!val.trim()) { toast('请先粘贴凭证内容', 'error'); return; }
    setLoading(btn, true, '验证中…');
    try {
      const body = kind === 'quark' ? { cookie: val.trim() } : { refresh_token: val.trim() };
      const d = await apiPost('/api/providers/' + kind + '/save', body);
      const info = (d && d[kind]) || d;
      if (info.ok === false) throw new Error(info.error || '凭证验证失败');
      toast('登录成功：' + (info.nickname || PROV_LABEL[kind]) + '，已设为当前网盘', 'ok');
      await refreshStatus(true);
      await apiPost('/api/scan/start', {}).catch(() => {});
    } catch (e) {
      toast('保存失败：' + (e.message || '未知错误'), 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  // ---------------------------------------------------------------- 搜歌下载（网页内搜索 + 歌单导入）
  async function renderSearchPage() {
    const ap = activeProvider();
    $('#searchEmpty').hidden = !!ap;
    $('#searchBody').hidden = false;
    const sel = $('#dlProvider');
    // 只列出已登录的网盘供选择（默认当前激活网盘）
    const provs = (state.status && state.status.providers) || {};
    const loggedKeys = ['quark', 'aliyun'].filter((k) => (provs[k] && (provs[k].configured || provs[k].ok)) && !(provs[k].error && provs[k].error.indexOf('未登录') !== -1));
    const opts = (loggedKeys.length ? loggedKeys : ['quark', 'aliyun']).map((k) =>
      '<option value="' + k + '" ' + ((ap || 'aliyun') === k ? 'selected' : '') + '>' + PROV_LABEL[k] + '</option>');
    sel.innerHTML = opts.join('');
    if (!state.dlDirInitialized) {
      state.dlDirInitialized = true;
      $('#dlDir').value = (state.config && state.config.importer && state.config.importer.target_root) || '/音乐/歌单';
    }
    renderSearchResults();
    renderPlaylistPreview();
    // 若页面上有正在运行的任务，恢复进度显示
    if (!state.activeJobId) {
      try {
        const j = await apiGet('/api/import/jobs');
        const running = (j.jobs || []).find((x) => x.status === 'running');
        if (running) startJobPolling(running.id);
        else if ((j.jobs || [])[0]) renderJobCard(j.jobs[0]);
      } catch (e) {}
    }
  }

  async function doSearchMusic() {
    const q = ($('#dlQuery').value || '').trim();
    if (!q) { toast('请输入歌名或歌手进行搜索', 'error'); return; }
    const btn = $('#dlSearchBtn');
    setLoading(btn, true, '搜索中…');
    try {
      const d = await apiGet('/api/search?q=' + encodeURIComponent(q) + '&limit=20');
      state.searchItems = d.items || [];
      state.searchSelected.clear();
      if (!d.ok && d.error) toast(d.error, 'error');
      renderSearchResults();
    } catch (e) {
      toast('搜索失败：' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  function renderSearchResults() {
    const items = state.searchItems || [];
    $('#resultHead').hidden = items.length === 0;
    $('#dlCount').textContent = '共找到 ' + items.length + ' 个候选（已勾选 ' + state.searchSelected.size + ' 首）';
    updateDlButtons();
    if (!items.length) {
      $('#dlResult').innerHTML = '<div class="muted" style="padding:18px;color:var(--text-2);font-size:13px">输入歌名（或「歌手 - 歌名」）后点击搜索，可查看音质并下载到网盘。</div>';
      return;
    }
    const rows = items.map((it) => {
      const isFlac = it.ext === 'flac';
      return '<tr style="border-top:1px solid var(--border)">' +
        '<td style="padding:10px 12px;width:36px"><input type="checkbox" class="dl-check" value="' + esc(it.cid) + '" ' + (state.searchSelected.has(it.cid) ? 'checked' : '') + ' style="accent-color:var(--accent)"></td>' +
        '<td style="padding:10px 12px"><strong>' + esc(it.title) + '</strong><div class="muted" style="font-size:12px;margin:2px 0 0">' + esc(it.album || '') + '</div></td>' +
        '<td style="padding:10px 12px">' + esc(it.artist) + '</td>' +
        '<td style="padding:10px 12px"><span class="badge ' + (isFlac ? 'badge-flac' : 'badge-mp3') + '">' + esc(isFlac ? 'FLAC' : (it.quality || 'MP3').toUpperCase()) + '</span></td>' +
        '<td style="padding:10px 12px;color:var(--text-2)">' + fmtDur(it.duration) + '</td>' +
        '<td style="padding:10px 12px;color:var(--text-2)">' + esc(it.source || '') + '</td>' +
        '<td style="padding:10px 12px;white-space:nowrap">' +
          '<button class="btn btn-primary btn-sm" type="button" data-dl-one="' + esc(it.cid) + '">下载</button> ' +
          '<button class="btn btn-secondary btn-sm" type="button" data-dl-dry="' + esc(it.cid) + '">预演</button></td>' +
      '</tr>';
    }).join('');
    $('#dlResult').innerHTML = '<table style="width:100%;border-collapse:collapse;font-size:13px;min-width:760px">' +
      '<thead><tr style="text-align:left;color:var(--text-2)"><th style="padding:10px 12px"></th><th style="padding:10px 12px">歌名</th><th style="padding:10px 12px">歌手</th>' +
      '<th style="padding:10px 12px">音质</th><th style="padding:10px 12px">时长</th><th style="padding:10px 12px">音源</th><th style="padding:10px 12px">操作</th></tr></thead>' +
      '<tbody>' + rows + '</tbody></table>';
  }

  function updateDlButtons() {
    const n = state.searchSelected.size;
    $('#dlDryBtn').disabled = n === 0;
    $('#dlBatchBtn').disabled = n === 0;
    $('#dlCount').textContent = '共找到 ' + (state.searchItems || []).length + ' 个候选（已勾选 ' + n + ' 首）';
  }

  async function startDownload(cids, dryRun, btn) {
    if (!cids.length) { toast('请先勾选要下载的歌曲', 'error'); return; }
    const provider = $('#dlProvider').value || activeProvider() || 'aliyun';
    const target_dir = ($('#dlDir').value || '').trim() || undefined;
    setLoading(btn, true, dryRun ? '预演中…' : '提交中…');
    try {
      const d = await apiPost('/api/import/start', { candidate_ids: cids, provider, target_dir, dry_run: !!dryRun, force: false });
      if (d.ok === false) {
        toast(d.error || '启动失败', 'error');
      } else {
        toast(dryRun ? '已开始预演下载（不会写入网盘）' : '已开始下载并上传到网盘', 'ok');
        startJobPolling(d.job_id);
      }
    } catch (e) {
      toast('启动失败：' + e.message, 'error');
    } finally {
      setLoading(btn, false);
      updateDlButtons();
    }
  }

  function startJobPolling(jobId) {
    if (!jobId) return;
    state.activeJobId = jobId;
    if (state.jobTimer) clearInterval(state.jobTimer);
    const tick = async () => {
      try {
        const d = await apiGet('/api/import/jobs/' + jobId);
        const job = d.job;
        if (!job) return;
        renderJobCard(job);
        if (job.status !== 'running') {
          if (state.jobTimer) { clearInterval(state.jobTimer); state.jobTimer = null; }
          state.activeJobId = '';
          if (job.imported > 0 && !job.dry_run) {
            toast('导入完成：成功 ' + job.imported + ' 首，正在同步曲库…', 'ok');
            refreshStatus(false);
            // 后台增量扫描约需 30-40 秒，扫描结束后自动刷新曲库列表并提示完成
            let tries = 0;
            const waitScan = setInterval(async () => {
              tries++;
              try {
                const s = await apiGet('/api/status');
                state.status = s;
                updateChrome();
                if (!(s.scan && s.scan.running)) {
                  clearInterval(waitScan);
                  state.formats = (state.config && state.config.scan && state.config.scan.audio_formats) || state.formats;
                  toast('新歌曲已同步到曲库，可在「曲库」页搜索试听', 'ok');
                  if (state.view === 'library') renderLibrary();
                  if (state.view === 'overview') renderOverview(false);
                }
              } catch (e) {}
              if (tries > 60) clearInterval(waitScan);
            }, 4000);
          } else {
            toast('任务结束：成功 ' + job.imported + ' / 跳过 ' + job.skipped + ' / 失败 ' + job.failed, 'info');
          }
        }
      } catch (e) {
        if (state.jobTimer) { clearInterval(state.jobTimer); state.jobTimer = null; }
      }
    };
    tick();
    state.jobTimer = setInterval(tick, 2000);
  }

  function renderJobCard(job) {
    const box = $('#importProgress');
    if (!box) return;
    if (!job) { box.hidden = true; return; }
    box.hidden = false;
    const pct = job.total ? Math.min(100, Math.round((job.done || 0) / job.total * 100)) : 0;
    const running = job.status === 'running';
    let statusText = running ? '正在导入…' : (job.status === 'done' ? '导入完成' : '导入出错');
    box.innerHTML = '<div class="card" style="border-color:var(--accent)">' +
      '<div class="card-head" style="margin-bottom:8px"><h3 style="font-size:15px">' + icon('download_simple') + ' 下载导入任务 · ' + esc(statusText) + '</h3>' +
      '<span class="muted">' + (job.dry_run ? '预演模式（不写网盘）' : '上传到 ' + esc(PROV_LABEL[job.provider] || job.provider || '')) + '</span></div>' +
      '<div class="progress"><i style="width:' + (running ? Math.max(4, pct) : pct) + '%"></i></div>' +
      (running && job.current ? '<div class="muted" style="font-size:12px;margin-top:4px">曲目：' + esc(job.current) + '</div>' : '') +
      '<div class="progress-meta"><span>' + (running ? '<span style="color:var(--accent-text)">● 进行中</span> ' + esc(job.stage || '正在连接音源下载音频…') : esc(job.error || (job.status === 'done' ? '后台已自动触发曲库增量扫描' : ''))) + '</span>' +
      '<span>已完成 ' + (job.done || 0) + '/' + (job.total || 0) + '（成功 ' + (job.imported || 0) + ' · 跳过 ' + (job.skipped || 0) + ' · 失败 ' + (job.failed || 0) + '）</span></div>' +
      (!running && (job.results || []).length ? '<details class="fold"><summary>查看逐首结果明细</summary><div style="margin-top:8px;max-height:220px;overflow:auto;font-size:12px">' +
        job.results.map((r) => {
          const t = r.track || {};
          const label = (t.artist ? t.artist + ' - ' : '') + (t.title || '');
          const ok = r.status === 'imported' || r.status === 'dry_run';
          const skip = r.status === 'skipped_existing';
          const col = ok ? 'var(--ok-text)' : (skip ? 'var(--text-3)' : 'var(--danger-text)');
          const tag = ok ? (r.status === 'dry_run' ? '预演通过' : '已上传') : (skip ? '已存在跳过' : '失败');
          return '<div style="padding:5px 0;border-bottom:1px solid var(--border)"><span style="color:' + col + ';font-weight:600">[' + tag + ']</span> ' + esc(label) +
            (r.reason && !skip ? ' <span class="muted">' + esc(r.reason.slice(0, 80)) + '</span>' : '') + '</div>';
        }).join('') + '</div></details>' : '') +
      '</div>';
  }

  async function parsePlaylist(btn) {
    const text = ($('#plText').value || '').trim();
    if (!text) { toast('请先粘贴歌单链接或歌单文本', 'error'); return; }
    setLoading(btn, true, '解析中…');
    try {
      const d = await apiPost('/api/playlist/parse', { playlist_text: text, order: 'artist_first' });
      if (!d.ok) throw new Error(d.error || '解析失败');
      state.playlistTracks = d.tracks || [];
      state.playlistRaw = text;
      state.playlistName = d.playlist_name || '';
      $('#plImportBtn').disabled = state.playlistTracks.length === 0;
      $('#plMeta').textContent = (state.playlistName ? '「' + state.playlistName + '」 ' : '') + '共解析出 ' + state.playlistTracks.length + ' 首歌曲';
      renderPlaylistPreview();
    } catch (e) {
      toast('解析失败：' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  function renderPlaylistPreview() {
    const tracks = state.playlistTracks || [];
    if (!tracks.length) { $('#plPreview').innerHTML = ''; return; }
    $('#plPreview').innerHTML = '<table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:12px">' +
      '<thead><tr style="text-align:left;color:var(--text-2)"><th style="padding:8px 10px;width:36px">#</th><th style="padding:8px 10px">歌手</th><th style="padding:8px 10px">歌名</th><th style="padding:8px 10px;width:60px"></th></tr></thead><tbody>' +
      tracks.slice(0, 300).map((t, i) => '<tr style="border-top:1px solid var(--border)"><td style="padding:7px 10px;color:var(--text-3)">' + (i + 1) + '</td><td style="padding:7px 10px">' + esc(t.artist || '') + '</td><td style="padding:7px 10px">' + esc(t.title || '') + '</td>' +
        '<td style="padding:7px 10px"><button class="icon-btn" type="button" data-rm-pl="' + i + '" title="移除">' + icon('x') + '</button></td></tr>').join('') +
      '</tbody></table>';
  }

  async function importPlaylist(btn) {
    if (!state.playlistTracks.length) { toast('请先解析歌单', 'error'); return; }
    const provider = $('#dlProvider').value || activeProvider() || 'aliyun';
    const target_dir = ($('#dlDir').value || '').trim() || undefined;
    const playlist_text = state.playlistTracks.map((t) => (t.artist ? t.artist + ' - ' : '') + t.title).join('\n');
    setLoading(btn, true, '提交中…');
    try {
      const d = await apiPost('/api/import/start', { playlist_text, provider, target_dir, dry_run: false, force: false });
      if (!d.ok) throw new Error(d.error || '启动失败');
      toast('已开始批量下载并上传歌单到 ' + PROV_LABEL[provider], 'ok');
      startJobPolling(d.job_id);
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (e) {
      toast('启动导入失败：' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  // ---------------------------------------------------------------- 设置
  let settingsLoaded = false;
  async function loadConfigCache() {
    try {
      const d = await apiGet('/api/config');
      if (d && d.config) {
        state.config = d.config;
        if (d.config.scan && d.config.scan.audio_formats) state.formats = d.config.scan.audio_formats;
      }
    } catch (e) {}
  }

  async function loadAndRenderSettings() {
    await loadConfigCache();
    const cfg = state.config || {};
    const sc = cfg.scan || {};
    const imp = cfg.importer || {};
    const en = cfg.enrich || {};
    state.rootDraft = {
      quark: (sc.roots && sc.roots.quark ? sc.roots.quark.slice() : ['/音乐']),
      aliyun: (sc.roots && sc.roots.aliyun ? sc.roots.aliyun.slice() : ['/音乐']),
    };
    const fmts = sc.audio_formats || ['.flac', '.mp3'];
    const switchHtml = (id, label, checked) =>
      '<label class="switch"><input type="checkbox" id="' + id + '" ' + (checked ? 'checked' : '') + '><i></i><span>' + esc(label) + '</span></label>';

    $('#settingsBody').innerHTML =
      // 格式白名单
      '<div class="card" style="grid-column:1/-1">' +
        '<div class="card-head"><div><h3>音频格式白名单</h3><p class="muted">只扫描和展出勾选的音乐格式；未勾选格式以及图片、歌词文本、视频、压缩包一律不展示。</p></div></div>' +
        '<div class="format-grid">' + ALL_FORMATS.map((f) =>
          '<label class="check fmt-opt" style="border:1px solid var(--border);padding:10px 12px;border-radius:10px"><input type="checkbox" name="fmtWhitelist" value="' + esc(f) + '" ' + (fmts.includes(f) ? 'checked' : '') + '><span><strong>' + esc(f.slice(1).toUpperCase()) + '</strong></span></label>').join('') +
        '</div>' +
        '<div class="scan-actions" style="margin-top:14px"><button class="btn btn-primary btn-sm" type="button" id="saveFmtBtn">保存格式设置</button><span class="muted" id="fmtTip">修改后建议到「概览」重新扫描一次当前网盘</span></div>' +
      '</div>' +

      // 扫描设置
      '<div class="card">' +
        '<div class="card-head"><div><h3>扫描行为与目录</h3><p class="muted">按网盘分别设置扫描的根目录（会自动确保路径以 / 开头）。</p></div></div>' +
        rootEditorHtml('quark', state.rootDraft.quark) +
        '<div style="margin:14px 0"></div>' +
        rootEditorHtml('aliyun', state.rootDraft.aliyun) +
        '<div class="field" style="margin-top:14px;max-width:240px"><span>自动扫描间隔（分钟，0 为关闭）</span><input type="number" min="0" id="autoScanMin" class="input" value="' + esc(sc.auto_scan_interval_minutes || 60) + '"></div>' +
        '<div style="display:flex;flex-direction:column;gap:10px;margin-top:14px">' +
          switchHtml('scanOnStartup', '启动服务时自动扫描一次', sc.scan_on_startup !== false) +
          switchHtml('readTags', '扫描时读取音频内嵌标签（封面/专辑/时长）', sc.read_tags !== false) +
        '</div>' +
        '<div class="scan-actions" style="margin-top:14px"><button class="btn btn-primary btn-sm" type="button" id="saveScanBtn">保存扫描设置</button></div>' +
      '</div>' +

      // 搜歌与补全
      '<div class="card">' +
        '<div class="card-head"><div><h3>搜歌下载与封面补全</h3><p class="muted">设置搜歌下载默认上传目录、默认网盘与封面歌词补全。</p></div></div>' +
        '<label class="field" style="margin-bottom:12px"><span>默认下载上传目录</span><input type="text" id="setImpDir" class="input" value="' + esc(imp.target_root || '/音乐/歌单') + '"></label>' +
        '<label class="field" style="margin-bottom:12px;max-width:240px"><span>搜歌默认上传到网盘</span><select id="setImpProv" class="select">' +
          '<option value="aliyun" ' + ((imp.storage_provider || 'aliyun') === 'aliyun' ? 'selected' : '') + '>阿里云盘</option>' +
          '<option value="quark" ' + (imp.storage_provider === 'quark' ? 'selected' : '') + '>夸克网盘</option>' +
        '</select></label>' +
        '<div style="display:flex;flex-direction:column;gap:10px">' +
          switchHtml('impExtras', '下载歌曲时一并下载同名歌词 (.lrc)', imp.download_extras !== false) +
          switchHtml('enrichCovers', '自动补全歌曲封面', en.fetch_covers !== false) +
          switchHtml('enrichLyrics', '自动补全 LRC 歌词', en.fetch_lyrics !== false) +
        '</div>' +
        '<div class="scan-actions" style="margin-top:14px"><button class="btn btn-primary btn-sm" type="button" id="saveImpBtn">保存下载与补全设置</button></div>' +
      '</div>' +

      // Subsonic 账号
      '<div class="card">' +
        '<div class="card-head"><div><h3>Subsonic 登录账号</h3><p class="muted">播放器连接时填写的用户名与密码。修改密码后播放器里也要同步修改。</p></div></div>' +
        '<label class="field" style="margin-bottom:12px"><span>用户名</span><input type="text" id="setSubUser" class="input" value="' + esc((cfg.server && cfg.server.username) || 'admin') + '"></label>' +
        '<label class="field" style="margin-bottom:12px"><span>新密码（留空则不修改密码）</span><input type="password" id="setSubPass" class="input" placeholder="留空则不修改" autocomplete="new-password"></label>' +
        '<div class="scan-actions"><button class="btn btn-primary btn-sm" type="button" id="saveAccBtn">保存账号设置</button>' +
        '<button class="btn btn-secondary btn-sm" type="button" id="themeBtn2">切换浅色 / 深色主题</button></div>' +
      '</div>';

    hydrateIcons($('#settingsBody'));

    $('#saveFmtBtn').onclick = async () => {
      const checked = $$('input[name="fmtWhitelist"]:checked').map((el) => el.value);
      if (!checked.length) { toast('至少需要勾选一种音频格式', 'error'); return; }
      await saveConfigPatch({ scan: { audio_formats: checked } }, '#saveFmtBtn', '格式白名单已保存，请到「概览」点击「扫描当前网盘音乐」刷新曲库');
      state.formats = checked;
    };
    $('#saveScanBtn').onclick = async () => {
      await saveConfigPatch({
        scan: {
          roots: { quark: state.rootDraft.quark, aliyun: state.rootDraft.aliyun },
          auto_scan_interval_minutes: parseInt($('#autoScanMin').value || '0', 10) || 0,
          scan_on_startup: $('#scanOnStartup').checked,
          read_tags: $('#readTags').checked,
        },
      }, '#saveScanBtn', '扫描设置已保存');
    };
    $('#saveImpBtn').onclick = async () => {
      await saveConfigPatch({
        importer: { target_root: $('#setImpDir').value.trim() || '/音乐/歌单', storage_provider: $('#setImpProv').value, download_extras: $('#impExtras').checked },
        enrich: { fetch_covers: $('#enrichCovers').checked, fetch_lyrics: $('#enrichLyrics').checked },
      }, '#saveImpBtn', '下载与补全设置已保存');
    };
    $('#saveAccBtn').onclick = async () => {
      const body = { server: { username: $('#setSubUser').value.trim() || 'admin', password: $('#setSubPass').value || '' } };
      await saveConfigPatch(body, '#saveAccBtn', 'Subsonic 账号设置已保存');
      $('#setSubPass').value = '';
    };
    $('#themeBtn2').onclick = toggleTheme;
  }

  function rootEditorHtml(key, roots) {
    return '<div>' +
      '<div class="muted" style="margin-bottom:6px;font-size:13px;color:var(--text);font-weight:500">' + PROV_LABEL[key] + '扫描根目录</div>' +
      '<div class="chips" id="chips-' + key + '">' + roots.map((r) =>
        '<span class="chip">' + esc(r) + '<button type="button" data-rm-root="' + key + '" data-root-val="' + esc(r) + '" title="删除">' + icon('x') + '</button></span>').join('') + '</div>' +
      '<div style="display:flex;gap:8px;margin-top:8px"><input type="text" class="input input-sm" id="rootInp-' + key + '" placeholder="/音乐 或 /（全盘）" style="flex:1">' +
      '<button class="btn btn-secondary btn-sm" type="button" data-add-root="' + key + '">添加目录</button></div>' +
    '</div>';
  }

  async function saveConfigPatch(patch, btnSel, msg) {
    const btn = btnSel ? $(btnSel) : null;
    setLoading(btn, true, '保存中…');
    try {
      const d = await apiPost('/api/config', patch);
      if (d.config) state.config = d.config;
      toast(msg || '设置已保存', 'ok');
    } catch (e) {
      toast('保存失败：' + e.message, 'error');
    } finally {
      setLoading(btn, false);
    }
  }

  // ---------------------------------------------------------------- 全局事件
  function toggleTheme() {
    const cur = document.documentElement.getAttribute('data-theme') || 'dark';
    applyTheme(cur === 'dark' ? 'light' : 'dark');
  }

  function closeMobileSidebar() {
    $('#sidebar').classList.remove('open');
    $('#sidebarBackdrop').hidden = true;
  }

  let libSearchTimer = null;

  function bindEvents() {
    // 登录表单
    $('#loginForm').onsubmit = async (e) => {
      e.preventDefault();
      const btn = $('#loginBtn');
      setLoading(btn, true, '登录中…');
      $('#loginError').hidden = true;
      try {
        const r = await apiPost('/api/login', { username: $('#loginUser').value.trim(), password: $('#loginPass').value });
        if (r.token) {
          state.token = r.token;
          localStorage.setItem('cms_token', r.token);
          try { state.status = await apiGet('/api/status'); } catch (err) {}
          showApp();
          routeFromHash();
          startStatusLoop();
          loadConfigCache();
        } else throw new Error('登录失败');
      } catch (err) {
        $('#loginError').textContent = err.message || '账号或密码错误';
        $('#loginError').hidden = false;
      } finally {
        setLoading(btn, false);
      }
    };
    $('#logoutBtn').onclick = () => { localStorage.removeItem('cms_token'); state.token = ''; showLogin(); };

    window.addEventListener('hashchange', routeFromHash);
    $('#themeBtn').onclick = toggleTheme;
    $('#menuBtn').onclick = () => {
      const open = $('#sidebar').classList.toggle('open');
      $('#sidebarBackdrop').hidden = !open;
    };
    $('#sidebarBackdrop').onclick = closeMobileSidebar;
    $('#refreshBtn').onclick = async () => {
      await refreshStatus(true);
      await loadConfigCache();
      renderCurrentView();
      toast('数据已刷新', 'ok');
    };

    $('#modalCloseBtn').onclick = closeModal;
    $$('[data-close="1"]').forEach((el) => { el.onclick = closeModal; });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });

    // 概览按钮
    $('#scanStartBtn').onclick = async () => {
      if (!activeProvider()) { toast('请先登录并启用一个网盘', 'error'); return; }
      await apiPost('/api/scan/start', {});
      toast('已开始扫描当前网盘的音乐', 'ok');
      refreshStatus(false);
    };
    $('#scanStopBtn').onclick = async () => { await apiPost('/api/scan/stop', {}); toast('已发送停止扫描指令', 'info'); refreshStatus(false); };
    $('#enrichBtn').onclick = async () => { await apiPost('/api/enrich/start', { limit: 100 }); toast('已开始补全封面与歌词', 'ok'); refreshStatus(false); };
    $('#testBtn').onclick = testConnection;

    // 曲库筛选与事件
    $$('#libTabs .seg-btn').forEach((btn) => {
      btn.onclick = () => {
        $$('#libTabs .seg-btn').forEach((b) => b.classList.remove('active'));
        btn.classList.add('active');
        state.libMode = btn.getAttribute('data-mode');
        state.libDetail = null;
        state.folderPath = '';
        state.libPage = 1;
        renderLibrary();
      };
    });
    $('#libSearch').addEventListener('input', (e) => {
      state.libSearch = e.target.value.trim();
      state.libPage = 1;
      clearTimeout(libSearchTimer);
      libSearchTimer = setTimeout(() => renderLibrary(), 350);
    });
    $('#libFormat').onchange = (e) => { state.libFormat = e.target.value; state.libPage = 1; renderLibrary(); };

    // 搜歌页事件
    $('#dlSearchBtn').onclick = doSearchMusic;
    $('#dlQuery').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearchMusic(); });
    $('#dlAll').onchange = (e) => {
      state.searchSelected.clear();
      if (e.target.checked) (state.searchItems || []).forEach((x) => state.searchSelected.add(x.cid));
      renderSearchResults();
    };
    $('#dlDryBtn').onclick = (e) => startDownload(Array.from(state.searchSelected), true, e.currentTarget);
    $('#dlBatchBtn').onclick = (e) => startDownload(Array.from(state.searchSelected), false, e.currentTarget);
    $('#plParseBtn').onclick = (e) => parsePlaylist(e.currentTarget);
    $('#plImportBtn').onclick = (e) => importPlaylist(e.currentTarget);

    // 统一事件代理
    document.addEventListener('click', async (e) => {
      const jump = e.target.closest('[data-jump]');
      if (jump) { location.hash = jump.getAttribute('data-jump'); return; }
      const copyBtn = e.target.closest('[data-copy]');
      if (copyBtn) {
        const txt = copyBtn.getAttribute('data-copy');
        try { await navigator.clipboard.writeText(txt); toast('已复制：' + txt, 'ok'); }
        catch (err) { toast('复制失败，请手动选中复制', 'error'); }
        return;
      }
      // 曲库交互
      const pageBtn = e.target.closest('[data-page]');
      if (pageBtn && !pageBtn.disabled) { state.libPage = parseInt(pageBtn.getAttribute('data-page'), 10) || 1; renderLibrary(); return; }

      const playIdx = e.target.closest('[data-play-idx]');
      if (playIdx) { e.stopPropagation(); playFromList(state.libItems, parseInt(playIdx.getAttribute('data-play-idx'), 10)); return; }

      const trRow = e.target.closest('tr[data-track-id]');
      if (trRow && state.view === 'library') {
        const tid = trRow.getAttribute('data-track-id');
        if (state.libDetail && state.detailTracks) {
          const idx = state.detailTracks.findIndex((x) => x.id === tid);
          if (idx >= 0) playFromList(state.detailTracks, idx);
        } else {
          const idx = state.libItems.findIndex((x) => x.id === tid);
          if (idx >= 0) playFromList(state.libItems, idx);
        }
        return;
      }
      const fTrack = e.target.closest('[data-folder-track]');
      if (fTrack) {
        const tracks = (state.folderItems || []).filter((x) => x.kind !== 'dir');
        playFromList(tracks, parseInt(fTrack.getAttribute('data-folder-track'), 10));
        return;
      }
      const artistTile = e.target.closest('[data-artist-id]');
      if (artistTile) { state.libDetail = { kind: 'artist', id: artistTile.getAttribute('data-artist-id'), name: artistTile.getAttribute('data-artist-name') }; renderLibrary(); return; }
      const albumTile = e.target.closest('[data-album-id]');
      if (albumTile) { state.libDetail = { kind: 'album', id: albumTile.getAttribute('data-album-id'), name: albumTile.getAttribute('data-album-name') }; renderLibrary(); return; }
      if (e.target.closest('[data-back-list]')) { state.libDetail = null; renderLibrary(); return; }
      if (e.target.closest('[data-play-all]')) {
        const list = state.detailTracks || state.libItems;
        if (list.length) playFromList(list, 0);
        return;
      }
      const dPlay = e.target.closest('[data-detail-play]');
      if (dPlay && state.detailTracks) { playFromList(state.detailTracks, parseInt(dPlay.getAttribute('data-detail-play'), 10)); return; }

      const folderTile = e.target.closest('[data-folder-path]');
      if (folderTile) { state.folderPath = folderTile.getAttribute('data-folder-path'); renderLibrary(); return; }
      const crumb = e.target.closest('[data-crumb-path]');
      if (crumb) { state.folderPath = crumb.getAttribute('data-crumb-path'); renderLibrary(); return; }

      // 网盘账号操作
      const switchBtn = e.target.closest('[data-switch-prov]');
      if (switchBtn) { switchProvider(switchBtn.getAttribute('data-switch-prov'), switchBtn); return; }
      const logoutProvBtn = e.target.closest('[data-logout-prov]');
      if (logoutProvBtn) { logoutProvider(logoutProvBtn.getAttribute('data-logout-prov'), logoutProvBtn); return; }
      const qrBtn = e.target.closest('[data-qr]');
      if (qrBtn) { openQrModal(qrBtn.getAttribute('data-qr')); return; }
      const saveCred = e.target.closest('[data-save-cred]');
      if (saveCred) { saveManualCred(saveCred.getAttribute('data-save-cred'), saveCred); return; }
      if (e.target.closest('[data-prov-scan]')) { $('#scanStartBtn').click(); toast('已开始扫描当前网盘', 'ok'); return; }

      // 搜歌页交互
      const dlOne = e.target.closest('[data-dl-one]');
      if (dlOne) { startDownload([dlOne.getAttribute('data-dl-one')], false, dlOne); return; }
      const dlDry = e.target.closest('[data-dl-dry]');
      if (dlDry) { startDownload([dlDry.getAttribute('data-dl-dry')], true, dlDry); return; }
      const rmPl = e.target.closest('[data-rm-pl]');
      if (rmPl) {
        const idx = parseInt(rmPl.getAttribute('data-rm-pl'), 10);
        state.playlistTracks.splice(idx, 1);
        $('#plImportBtn').disabled = state.playlistTracks.length === 0;
        $('#plMeta').textContent = '共 ' + state.playlistTracks.length + ' 首歌曲';
        renderPlaylistPreview();
        return;
      }

      // 设置目录 chips
      const addRoot = e.target.closest('[data-add-root]');
      if (addRoot) {
        const k = addRoot.getAttribute('data-add-root');
        const inp = $('#rootInp-' + k);
        let v = (inp.value || '').trim().replace(/\\/g, '/');
        if (!v) return;
        if (!v.startsWith('/')) v = '/' + v;
        if (!state.rootDraft[k].includes(v)) state.rootDraft[k].push(v);
        inp.value = '';
        loadAndRenderSettings.__skipReload = true;
        // 局部重渲染 roots chips 而不重读接口，避免冲掉其他未保存字段
        $('#chips-' + k).innerHTML = state.rootDraft[k].map((r) =>
          '<span class="chip">' + esc(r) + '<button type="button" data-rm-root="' + k + '" data-root-val="' + esc(r) + '" title="删除">' + icon('x') + '</button></span>').join('');
        return;
      }
      const rmRoot = e.target.closest('[data-rm-root]');
      if (rmRoot) {
        const k = rmRoot.getAttribute('data-rm-root');
        const val = rmRoot.getAttribute('data-root-val');
        state.rootDraft[k] = state.rootDraft[k].filter((x) => x !== val);
        $('#chips-' + k).innerHTML = state.rootDraft[k].map((r) =>
          '<span class="chip">' + esc(r) + '<button type="button" data-rm-root="' + k + '" data-root-val="' + esc(r) + '" title="删除">' + icon('x') + '</button></span>').join('');
      }
    });

    document.addEventListener('change', (e) => {
      if (e.target && e.target.classList && e.target.classList.contains('dl-check')) {
        const cid = e.target.value;
        if (e.target.checked) state.searchSelected.add(cid);
        else state.searchSelected.delete(cid);
        $('#dlAll').checked = (state.searchItems || []).length > 0 && state.searchSelected.size === state.searchItems.length;
        updateDlButtons();
      }
    });
  }

  // ---------------------------------------------------------------- 启动
  async function init() {
    applyTheme(document.documentElement.getAttribute('data-theme') || 'dark');
    hydrateIcons(document);
    initPlayerEvents();
    bindEvents();
    await loadConfigCache();
    await bootAuth();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
