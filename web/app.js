/* web/app.js - YM HUB 화면 (BOA·tgup과 같은 위쪽 바 + 왼쪽 사이드 메뉴)
   대시보드: 업데이트 관리 / 실행 기록 / 서버별 크론
   설정:     서버 / 앱 / 그룹 / 일반 설정 / .env 직접 고치기 - 고친 값은 [검사]로 확인하고 [저장]하면 .env 에 쓰고 바로 다시 읽는다
             서버는 [접속 확인], 앱은 [버전 확인]으로 저장 전 값 그대로 시험해 볼 수 있다 */
(function () {
  'use strict';
  var $ = function (s, el) { return (el || document).querySelector(s); };
  var $$ = function (s, el) { return Array.prototype.slice.call((el || document).querySelectorAll(s)); };
  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); };
  var fmt = function (t) { return t ? new Date(t * 1000).toLocaleTimeString('ko-KR', { hour12: false }) : ''; };
  var fmtDay = function (t) { return t ? new Date(t * 1000).toLocaleString('ko-KR', { hour12: false }) : ''; };
  var THEMES = [['dark', '어둡게'], ['light', '밝게'], ['black', '검정'], ['navy', '남색'], ['auto', '시스템 따라']];
  var ACCENTS = [['amber', '호박'], ['blue', '파랑'], ['green', '초록'], ['purple', '보라'], ['red', '빨강'], ['pink', '분홍'], ['teal', '청록']];
  var page = 'apps', timer = null, INFO = {};

  // ── 공용 ──
  function api(path, body) {
    var opt = body === undefined ? { credentials: 'same-origin' } : { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-YAU': '1' }, body: JSON.stringify(body) };
    return fetch(path, opt).then(function (r) {
      if (r.status === 401 && path.indexOf('api/auth/') < 0) { location.href = 'login'; throw new Error('로그인이 필요합니다'); }
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(d.error || 'HTTP ' + r.status);
        return d;
      });
    });
  }
  function toast(msg, kind) {
    var t = document.createElement('div');
    t.className = 'shell-toast' + (kind ? ' ' + kind : '');
    t.setAttribute('role', 'status');
    t.textContent = msg;
    document.body.appendChild(t);
    setTimeout(function () { t.remove(); }, kind === 'error' ? 6000 : 3000);
  }
  function modal(title, html, wide, foot) {
    var wrap = document.createElement('div');
    wrap.className = 'modal';
    wrap.innerHTML = '<div class="modal-card' + (wide ? ' wide' : '') + '" role="dialog" aria-label="' + esc(title) + '"><div class="modal-head"><h3>' + esc(title) +
      '</h3><button type="button" class="icon-btn" data-close title="닫기" aria-label="닫기"><i class="fa-solid fa-xmark"></i></button></div>' +
      '<div class="modal-body">' + html + '</div>' + (foot ? '<div class="modal-foot ed-foot">' + foot + '</div>' : '') + '</div>';
    function close() { wrap.remove(); document.removeEventListener('keydown', onKey); }
    function onKey(ev) { if (ev.key === 'Escape') close(); }
    wrap.addEventListener('mousedown', function (e) { if (e.target === wrap) close(); });
    $('[data-close]', wrap).onclick = close;
    document.body.appendChild(wrap);
    document.addEventListener('keydown', onKey);
    return { el: wrap, close: close };
  }
  function stat(html) { $('#stat').innerHTML = html || ''; }
  function done() { stat('<span class="okmark"><i class="fa-solid fa-check"></i> 조회 완료</span> ' + fmt(Date.now() / 1000)); }
  function head(title, sub, actions) {
    return '<div class="page-head"><div><h1>' + esc(title) + '</h1>' + (sub ? '<p class="muted">' + sub + '</p>' : '') + '</div>' +
      '<div class="page-acts">' + (actions || '') + '</div></div>';
  }
  function busy(btn, on) { if (!btn) return; btn.disabled = on; btn.classList.toggle('is-busy', on); }

  // ── 화면 틀: 사이드 메뉴 ──
  var PAGES = {};
  function route() {
    var p = decodeURIComponent((location.hash || '').slice(1)) || 'apps';
    if (!PAGES[p]) p = 'apps';
    page = p;
    clearTimeout(timer);
    $$('#nav .nav-link[data-page]').forEach(function (a) {
      var on = a.getAttribute('data-page') === p;
      a.classList.toggle('active', on);
      if (on) { a.setAttribute('aria-current', 'page'); $('#crumb').textContent = a.textContent.trim(); } else a.removeAttribute('aria-current');
    });
    document.body.classList.remove('nav-open');
    stat('');
    window.scrollTo(0, 0);
    PAGES[p]();
  }
  window.addEventListener('hashchange', route);
  $('#menuBtn').onclick = function () { document.body.classList.toggle('nav-open'); };
  $('#scrim').onclick = function () { document.body.classList.remove('nav-open'); };
  $('#logoutBtn').onclick = function () { api('api/auth/logout', {}).then(function () { location.href = 'login'; }); };
  $('#themeLink').onclick = function (e) { e.preventDefault(); openTheme(); };
  $('#acctBtn').onclick = openAccount;

  function readTheme() { try { return JSON.parse(localStorage.getItem('yau_theme') || '{}') || {}; } catch (e) { return {}; } }
  function openTheme() {
    var t = readTheme();
    var opts = function (list, cur) { return list.map(function (x) { return '<option value="' + x[0] + '"' + (x[0] === cur ? ' selected' : '') + '>' + x[1] + '</option>'; }).join(''); };
    var m = modal('화면', '<div class="form-grid"><label class="fld"><span class="fld-l">테마</span><select class="input" id="thSel">' + opts(THEMES, t.theme || 'dark') +
      '</select></label><label class="fld"><span class="fld-l">강조색</span><select class="input" id="acSel">' + opts(ACCENTS, t.accent || 'amber') + '</select></label></div>' +
      '<p class="muted small">이 브라우저에만 저장됩니다.</p>');
    function save() {
      t = { theme: $('#thSel', m.el).value, accent: $('#acSel', m.el).value };
      try { localStorage.setItem('yau_theme', JSON.stringify(t)); } catch (e) { /* 무시 */ }
      document.documentElement.setAttribute('data-theme', t.theme);
      document.documentElement.setAttribute('data-accent', t.accent);
    }
    $('#thSel', m.el).onchange = save;
    $('#acSel', m.el).onchange = save;
  }
  function openAccount() {
    var m = modal('계정 (아이디 · 비밀번호)', '<div class="form-grid one">' +
      '<label class="fld"><span class="fld-l">아이디</span><input class="input" id="acUser" autocomplete="username" value="' + esc(INFO.user || '') + '"></label>' +
      '<label class="fld"><span class="fld-l">지금 비밀번호</span><input class="input" id="acCur" type="password" autocomplete="current-password"></label>' +
      '<label class="fld"><span class="fld-l">새 비밀번호</span><input class="input" id="acNew" type="password" autocomplete="new-password" placeholder="바꾸지 않으면 비워 두기 (8자 이상)"></label>' +
      '<label class="fld"><span class="fld-l">새 비밀번호 확인</span><input class="input" id="acNew2" type="password" autocomplete="new-password"></label></div>' +
      '<p class="muted small">비밀번호는 .env 의 YAU_PASSWORD_HASH 에 해시로 저장됩니다. 바꾸면 다른 기기의 로그인은 풀립니다.</p>' +
      '<div class="check-out" id="acOut"></div><div class="form-foot"><button type="button" class="btn btn-accent" id="acSave"><i class="fa-solid fa-floppy-disk"></i> 바꾸기</button></div>');
    $('#acSave', m.el).onclick = function () {
      var nw = $('#acNew', m.el).value;
      if (nw && nw !== $('#acNew2', m.el).value) { $('#acOut', m.el).innerHTML = checkHtml({ ok: false, errors: ['새 비밀번호 확인이 다릅니다'] }); return; }
      busy(this, true);
      var btn = this;
      api('api/auth/account', { username: $('#acUser', m.el).value.trim(), current: $('#acCur', m.el).value, new: nw })
        .then(function () { m.close(); toast('계정을 바꿨습니다', 'success'); loadInfo(); })
        .catch(function (e) { $('#acOut', m.el).innerHTML = checkHtml({ ok: false, errors: [e.message] }); })
        .then(function () { busy(btn, false); });
    };
  }
  function loadInfo() {
    return api('api/info').then(function (d) {
      INFO = d;
      $('#ver').textContent = d.version || '';
      $('#whoName').textContent = d.user || '';
      $('#avatar').textContent = (d.user || 'A').charAt(0).toUpperCase();
    }).catch(function () { /* 401이면 로그인 화면으로 */ });
  }

  // ── 대시보드: 업데이트 관리 ──
  var APPS = [], GROUPS = [], running = [], F = { g: 'all', q: '', only: false };
  var ORDER = { update: 0, dirty: 1, error: 2, latest: 3 };
  var BADGE = { latest: ['b-latest', '최신 버전'], update: ['b-update', '업데이트 가능'], error: ['b-error', '확인 실패'], dirty: ['b-dirty', '로컬 수정 있음'], run: ['b-run', '업데이트 중...'] };
  function card(a) {
    var st = running.indexOf(a.id) >= 0 ? 'run' : a.state, b = BADGE[st] || BADGE.error;
    var patch = a.current_patch || a.latest_patch ? '현재 패치 ' + esc(a.current_patch || '?') + ' · 원격 패치 ' + esc(a.latest_patch || '?') : '';
    var note = a.ok ? [a.type === 'git' || a.type === 'boplugin' ? esc(a.note) : patch, a.type !== 'git' && a.type !== 'boplugin' ? esc(a.note) : '',
      a.dirty && a.dirty.length ? '로컬 수정: ' + esc(a.dirty.join(', ')) : '',
      a.service ? '<span class="' + (a.service_state === 'active' ? 'ok-text' : 'bad-text') + '"><i class="fa-solid fa-gear"></i> systemd ' + esc(a.service) + ': ' + esc(a.service_state || '?') + '</span>' : '']
      .filter(Boolean).join('<br>') : esc(a.error);
    var can = st === 'update' || st === 'dirty' || (a.ok && a.type === 'cmd' && st !== 'run' && (!a.latest || a.latest === '?'));
    var act = st === 'run' ? '<button class="btn" disabled>업데이트 중...</button>' : can
      ? '<button class="btn btn-accent" data-up="' + esc(a.id) + '" data-force="' + (st === 'dirty' ? 1 : 0) + '">' + (st === 'dirty' ? '강제 업데이트' : '업데이트') + '</button>'
      : '<button class="btn" disabled>' + (a.ok ? '최신 버전입니다' : '확인 실패') + '</button>';
    var open = a.url ? '<a class="btn" href="' + esc(a.url) + '" target="_blank" rel="noopener">' + (/github\.com/.test(a.url) ? 'GitHub' : esc(a.name.split(' (')[0]) + ' 열기') + ' <i class="fa-solid fa-arrow-up-right-from-square"></i></a>' : '';
    return '<div class="card"><div class="ch"><h2>' + esc(a.name) + '</h2><span class="badge ' + b[0] + '">' + b[1] + '</span></div>' +
      '<div class="host"><i class="fa-solid fa-server"></i> ' + esc(a.host_label) + (a.dir ? ' · <code>' + esc(a.dir) + '</code>' : '') + '</div>' +
      '<div class="vs"><div class="v"><small>현재 버전</small><b>' + esc(a.current || '?') + '</b></div><div class="v"><small>최신 버전 / 원격</small><b>' + esc(a.latest || '?') + '</b></div></div>' +
      '<div class="note ' + (a.ok ? '' : 'err') + '">' + note + '</div><div class="acts">' + act + open +
      '<a class="btn btn-ghost" href="#appcfg" data-edit-app="' + esc(a.id) + '" title="이 앱 설정"><i class="fa-solid fa-pen"></i> 설정</a></div></div>';
  }
  function renderApps() {
    var body = $('#appsBody');
    if (!body) return;
    var q = F.q.toLowerCase();
    var cnt = function (g) { return APPS.filter(function (a) { return g === 'all' || a.group === g; }); };
    var upd = function (l) { return l.filter(function (a) { return a.state === 'update'; }).length; };
    var chips = [{ id: 'all', name: '전체' }].concat(GROUPS).filter(function (g) { return g.id === 'all' || cnt(g.id).length; }).map(function (g) {
      var l = cnt(g.id), u = upd(l);
      return '<button class="chip ' + (F.g === g.id ? 'on' : '') + '" data-g="' + esc(g.id) + '">' + esc(g.name) + ' ' + l.length + (u ? '<b>↑' + u + '</b>' : '') + '</button>';
    }).join('');
    $('#filters').innerHTML = chips + '<input type="search" class="input" id="q" placeholder="이름·경로·저장소 검색" value="' + esc(F.q) + '">' +
      '<label class="chk"><input type="checkbox" id="only" ' + (F.only ? 'checked' : '') + '>업데이트 가능만</label>';
    var secs = GROUPS.filter(function (g) { return F.g === 'all' || F.g === g.id; }).map(function (g) {
      var all = APPS.filter(function (a) { return a.group === g.id; });
      if (!all.length) return '';
      var l = all.filter(function (a) { return (!F.only || a.state === 'update') && (!q || [a.name, a.id, a.dir, a.repo, a.host_label].join(' ').toLowerCase().indexOf(q) >= 0); })
        .sort(function (x, y) { return ((ORDER[x.state] == null ? 9 : ORDER[x.state]) - (ORDER[y.state] == null ? 9 : ORDER[y.state])) || x.name.localeCompare(y.name); });
      var u = upd(all);
      return '<div class="sec"><div class="sech"><h3>' + esc(g.name) + '<small>' + all.length + '개 · 업데이트 가능 ' + u + '</small></h3>' +
        (u ? '<button class="btn btn-accent" data-upg="' + esc(g.id) + '" data-n="' + u + '" data-post="' + (g.post ? 1 : 0) + '">업데이트 가능 ' + u + '개 모두 업데이트</button>' : '') + '</div>' +
        '<div class="grid">' + (l.map(card).join('') || '<p class="muted">조건에 맞는 앱이 없습니다.</p>') + '</div></div>';
    }).join('');
    body.innerHTML = secs || '<div class="empty"><p>아직 관리하는 앱이 없습니다.</p><p><a class="btn btn-accent" href="#hosts"><i class="fa-solid fa-server"></i> 서버 더하기</a> ' +
      '<a class="btn" href="#appcfg"><i class="fa-solid fa-cubes"></i> 앱 더하기</a></p><p class="muted small">서버에 저장소를 찾을 폴더(SCAN)를 적으면 그 아래 GitHub 저장소를 자동으로 모읍니다.</p></div>';
    var qi = $('#q');
    qi.oninput = function () { F.q = qi.value; var p = qi.selectionStart; renderApps(); var n = $('#q'); n.focus(); n.setSelectionRange(p, p); };
    $('#only').onchange = function (e) { F.only = e.target.checked; renderApps(); };
  }
  function loadApps(force) {
    stat('조회 중...');
    return api('api/apps' + (force ? '?force=1' : '')).then(function (d) {
      if (page !== 'apps') return;
      running = d.running || []; APPS = d.apps; GROUPS = d.groups || [];
      var se = Object.keys(d.scan_errors || {});
      $('#scanwarn').innerHTML = se.length ? '<div class="warn"><i class="fa-solid fa-triangle-exclamation"></i> 자동 수집 실패: ' +
        se.map(function (k) { return esc(k) + ' - ' + esc(d.scan_errors[k]); }).join('<br>') + ' <a href="#hosts">서버 설정 보기</a></div>' : '';
      renderApps();
      stat('<span class="okmark"><i class="fa-solid fa-check"></i> 조회 완료</span> ' + fmt(d.now) + ' · 서버 상태 ' + d.status_cache_sec + '초 / 업데이트 버전 ' + Math.round(d.cache_sec / 60) + '분 캐시');
      if (running.length) poll();
    }).catch(function (e) { stat('조회 실패: ' + esc(e.message)); });
  }
  function poll() {
    clearTimeout(timer);
    timer = setTimeout(function () {
      api('api/jobs').then(function (d) {
        if (d.jobs.some(function (j) { return j.state === 'running'; })) return poll();
        if (page === 'apps') loadApps(false);
        if (page === 'jobs') PAGES.jobs();
      }).catch(poll);
    }, 2500);
  }
  PAGES.apps = function () {
    $('#page').innerHTML = head('업데이트 관리', '서버 앱의 현재 버전과 최신 버전, 버튼 하나로 업데이트',
      '<button class="btn" id="refresh"><i class="fa-solid fa-rotate"></i> 새로고침</button>') +
      '<div class="filters" id="filters"></div><div id="scanwarn"></div><div id="appsBody"><p class="muted">불러오는 중...</p></div>';
    $('#refresh').onclick = function () { loadApps(true); };
    loadApps(false);
  };
  document.addEventListener('click', function (e) {
    var c = e.target.closest('[data-g]');
    if (c) { F.g = c.dataset.g; renderApps(); return; }
    var ed = e.target.closest('[data-edit-app]');
    if (ed) { e.preventDefault(); location.hash = 'appcfg'; setTimeout(function () { editApp(ed.dataset.editApp); }, 300); return; }
    var b = e.target.closest('[data-upg]');
    if (b) {
      var g = b.dataset.upg, gn = (GROUPS.filter(function (x) { return x.id === g; })[0] || {}).name || g;
      if (!confirm(gn + '에서 업데이트 가능한 ' + b.dataset.n + '개를 모두 업데이트할까요?' + (b.dataset.post === '1' ? '\n(서버마다 차례로 업데이트한 뒤 마무리 명령을 한 번만 실행합니다)' : ''))) return;
      api('api/update_group', { group: g }).then(function (d) {
        toast(d.apps ? d.apps + '개 업데이트를 시작했습니다 (실행 기록에서 진행 확인)' : '업데이트할 앱이 없습니다', 'success'); loadApps(false); poll();
      }).catch(function (err) { toast('실패: ' + err.message, 'error'); });
      return;
    }
    var u = e.target.closest('[data-up]');
    if (u) {
      var id = u.dataset.up, force = u.dataset.force === '1';
      if (!confirm(id + ' 을(를) ' + (force ? '로컬 수정을 무시하고 ' : '') + '업데이트할까요?')) return;
      api('api/update', { app: id, force: force }).then(function () { running.push(id); loadApps(false); poll(); })
        .catch(function (err) { toast('업데이트 실패: ' + err.message, 'error'); });
    }
  });

  // ── 대시보드: 실행 기록 ──
  PAGES.jobs = function () {
    if (!$('#jobsBody')) {
      $('#page').innerHTML = head('실행 기록', '최근 업데이트 작업과 실시간 기록', '<button class="btn" id="refresh"><i class="fa-solid fa-rotate"></i> 새로고침</button>') + '<div id="jobsBody"></div>';
      $('#refresh').onclick = PAGES.jobs;
    }
    api('api/jobs').then(function (d) {
      if (page !== 'jobs') return;
      $('#jobsBody').innerHTML = d.jobs.length ? d.jobs.map(function (j) {
        return '<div class="card"><div class="ch"><h2>' + esc(j.name) + ' <span class="muted small">' + esc(j.host) + ' · ' + esc(j.by) + '</span></h2>' +
          '<span class="badge ' + (j.state === 'running' ? 'b-run' : j.ok ? 'b-latest' : 'b-error') + '">' + (j.state === 'running' ? '진행 중' : j.ok ? '완료' : '실패') + '</span></div>' +
          '<div class="host">' + fmtDay(j.started) + (j.ended ? ' ~ ' + fmt(j.ended) : '') + ' · ' + esc(j.before || '?') + ' → ' + esc(j.after || '?') + '</div><pre>' + esc(j.log.join('\n')) + '</pre></div>';
      }).join('') : '<div class="empty"><p>아직 업데이트 기록이 없습니다.</p></div>';
      done();
      if (d.jobs.some(function (j) { return j.state === 'running'; })) poll();
    }).catch(function (e) { stat('조회 실패: ' + esc(e.message)); });
  };

  // ── 대시보드: 서버별 크론 ──
  PAGES.cron = function () {
    $('#page').innerHTML = head('서버별 크론', '서버마다 crontab 에 들어갈 줄과 지금 들어 있는 줄 비교 (자동 업데이트 시각은 [설정 > 서버]에서)',
      '<button class="btn" id="refresh"><i class="fa-solid fa-rotate"></i> 새로고침</button><button class="btn btn-accent" data-cron=""><i class="fa-solid fa-download"></i> 모든 서버 크론 넣기</button>') +
      '<div id="cronBody"><p class="muted">crontab 읽는 중...</p></div>';
    $('#refresh').onclick = PAGES.cron;
    stat('crontab 읽는 중...');
    api('api/cron').then(function (d) {
      if (page !== 'cron') return;
      var hosts = d.hosts.map(function (h) {
        return '<tr><td><b>' + esc(h.name) + '</b></td><td>' + esc(h.addr) + '</td><td>' + (h.remote ? esc(h.ssh) : '이 관리 서버') + '</td><td><code>' + esc(h.cron || '-') + '</code></td><td>' +
          h.cron_extra.length + '줄</td><td class="right"><button class="btn" data-cron="' + esc(h.id) + '">이 서버 크론 넣기</button></td></tr>';
      }).join('');
      var plan = d.plan.map(function (p) {
        return '<div class="card"><div class="ch"><h2>' + esc(p.title) + '</h2><span class="badge ' + (p.error ? 'b-error' : p.same ? 'b-latest' : 'b-update') + '">' +
          (p.error ? '읽기 실패' : p.same ? '설정과 같음' : '다름 - 넣기 필요') + '</span></div><div class="host">crontab: ' + esc(p.target) + '</div>' +
          (p.error ? '<div class="note err">' + esc(p.error) + '</div>' : '') + '<small class="muted">설정</small><pre>' + esc(p.lines.join('\n') || '(없음)') + '</pre>' +
          (p.same || p.error ? '' : '<small class="muted">지금 crontab</small><pre>' + esc((p.installed || ['(없음)']).join('\n')) + '</pre>') + '</div>';
      }).join('');
      $('#cronBody').innerHTML = '<div class="card"><table class="tbl"><tr><th>서버</th><th>IP</th><th>접속</th><th>자동 업데이트 시각</th><th>그 서버 추가 줄</th><th></th></tr>' +
        (hosts || '<tr><td colspan="6" class="muted">서버가 없습니다 - <a href="#hosts">서버 더하기</a></td></tr>') + '</table></div>' + plan;
      done();
    }).catch(function (e) { stat('조회 실패: ' + esc(e.message)); });
  };
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-cron]');
    if (!b) return;
    var h = b.dataset.cron;
    if (!confirm((h ? h + ' 서버의' : '모든 서버의') + ' crontab에 설정대로 넣을까요? (ym_auto_updater 표시 사이만 바뀝니다)')) return;
    api('api/cron/install', { host: h || null }).then(function (d) {
      var ch = d.done.filter(function (x) { return x.changed; });
      toast(ch.length ? '넣었습니다: ' + ch.map(function (x) { return x.target + ' ' + x.tag + ' ' + x.lines + '줄'; }).join(', ')
        : '이미 설정과 같아 바꿀 것이 없습니다' + (d.done.every(function (x) { return !x.lines; }) ? ' (넣을 줄 없음 - [설정 › 서버]에서 자동 업데이트 시각이나 추가 줄을 적으세요)' : ''), 'success');
      PAGES.cron();
    }).catch(function (err) { toast('실패: ' + err.message, 'error'); });
  });

  // ── 설정: 공용 (폼 만들기 · 바뀐 값 모으기 · 검사 결과) ──
  var CONF = null;
  function loadConf() { return api('api/config').then(function (d) { CONF = d; return d; }); }
  function isLocked(key) { return CONF && CONF.locked.indexOf(key) >= 0; }
  function boolLabel(v) { return v === '1' ? '켜기' : '끄기'; }
  function fieldHtml(f, val, ctx) {
    ctx = ctx || {};
    var key = (ctx.prefix || '') + f.k, locked = isLocked(key), dis = locked ? ' disabled' : '';
    var found = ctx.found && ctx.found[f.k];
    var ph = found ? '찾은 값: ' + found : (f.ph || '');
    var input;
    val = val == null ? '' : String(val);
    if (f.kind === 'bool') {
      var def = found || f.ph || '0';
      input = '<select class="input" data-k="' + f.k + '"' + dis + '><option value="">기본 (' + boolLabel(def === '1' ? '1' : '0') + ')</option>' +
        '<option value="1"' + (val === '1' ? ' selected' : '') + '>켜기</option><option value="0"' + (val !== '' && val !== '1' ? ' selected' : '') + '>끄기</option></select>';
    } else if (f.kind === 'select' || f.kind === 'host' || f.kind === 'group') {
      var opts = f.kind === 'select' ? f.options : f.kind === 'host'
        ? (CONF.hosts.map(function (h) { return [h.id, h.id + (h.label && h.label !== h.id ? ' · ' + h.label : '')]; }))
        : CONF.groups.map(function (g) { return [g.id, g.label + ' (' + g.id + ')']; });
      if (val && !opts.some(function (o) { return o[0] === val; })) opts = opts.concat([[val, val]]);
      var defTxt = found ? '찾은 값 (' + found + ')' : f.kind === 'host' ? '이 서버' : f.ph ? '기본 (' + f.ph + ')' : '기본';
      input = '<select class="input" data-k="' + f.k + '"' + dis + '><option value="">' + esc(defTxt) + '</option>' + opts.map(function (o) {
        return '<option value="' + esc(o[0]) + '"' + (o[0] === val ? ' selected' : '') + '>' + esc(o[1]) + '</option>';
      }).join('') + '</select>';
    } else if (f.kind === 'lines') {
      var lines = val ? val.split(f.sep).map(function (x) { return x.trim(); }).filter(Boolean).join('\n') : '';
      input = '<textarea class="input mono" rows="3" data-k="' + f.k + '" placeholder="' + esc(ph) + '"' + dis + '>' + esc(lines) + '</textarea>';
    } else if (f.kind === 'secret') {
      var isSet = !!ctx.secretSet;
      input = '<div class="secret-row"><input class="input mono" type="password" autocomplete="new-password" data-k="' + f.k + '" placeholder="' +
        (isSet ? '저장되어 있음 - 바꿀 때만 입력' : '비어 있음') + '"' + dis + '>' +
        (f.gen && !locked ? '<button type="button" class="btn" data-gen="' + f.k + '" title="새 토큰 만들기"><i class="fa-solid fa-wand-magic-sparkles"></i></button>' : '') +
        '<button type="button" class="btn" data-peek title="보이기"><i class="fa-solid fa-eye"></i></button>' +
        (isSet && !locked ? '<label class="chk small"><input type="checkbox" data-clear="' + f.k + '">지우기</label>' : '') + '</div>';
    } else {
      input = '<input class="input' + (f.kind === 'regex' || f.kind === 'cron' || /CMD|POST|PRE|DIR|URL|KEY/.test(f.k) ? ' mono' : '') + '" type="' + (f.kind === 'int' ? 'number' : 'text') + '" data-k="' + f.k +
        '" value="' + esc(val) + '" placeholder="' + esc(ph) + '"' + (f.min != null ? ' min="' + f.min + '"' : '') + (f.max != null ? ' max="' + f.max + '"' : '') + dis + ' spellcheck="false">';
    }
    var types = f.types ? ' data-types="' + f.types.join(' ') + '"' : '';
    return '<label class="fld' + (f.kind === 'lines' || /CMD|POST|PRE|URL|REGEX|EXTRA/.test(f.k) ? ' wide' : '') + '"' + types + '><span class="fld-l">' + esc(f.label) +
      (f.restart ? ' <em>재시작 필요</em>' : '') + (locked ? ' <em class="lock"><i class="fa-solid fa-lock"></i> 환경 변수로 잠김</em>' : '') +
      ' <code class="key">' + esc(key) + '</code></span>' + input + (f.help ? '<small>' + esc(f.help) + '</small>' : '') + '</label>';
  }
  function collect(box, fields, orig) {
    var out = {};
    fields.forEach(function (f) {
      var el = $('[data-k="' + f.k + '"]', box);
      if (!el || el.disabled) return;
      var fld = el.closest('.fld');
      if (fld && fld.hidden) return;
      var v;
      if (f.kind === 'secret') {
        var clr = $('[data-clear="' + f.k + '"]', box);
        if (clr && clr.checked) v = '';
        else if (el.value) v = el.value.trim();
        else return;
        out[f.k] = v;
        return;
      }
      v = f.kind === 'lines' ? el.value.split('\n').map(function (x) { return x.trim(); }).filter(Boolean).join(f.sep) : el.value.trim();
      if (v !== ((orig || {})[f.k] || '')) out[f.k] = v;
    });
    return out;
  }
  function checkHtml(r, okText) {
    var h = '';
    if (r.errors && r.errors.length) h += '<div class="chk-box bad"><b><i class="fa-solid fa-circle-xmark"></i> 고쳐야 할 곳</b><ul>' + r.errors.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join('') + '</ul></div>';
    else if (r.ok) h += '<div class="chk-box good"><b><i class="fa-solid fa-circle-check"></i> ' + esc(okText || '문제 없습니다') + '</b>' +
      (r.summary ? '<span class="muted small"> · 서버 ' + r.summary.hosts + '개 · 직접 등록한 앱 ' + r.summary.apps + '개 · 그룹 ' + r.summary.groups + '개</span>' : '') +
      (r.changed && r.changed.length ? '<div class="muted small">바뀌는 설정: ' + r.changed.map(esc).join(', ') + '</div>' : '') + '</div>';
    if (r.warnings && r.warnings.length) h += '<div class="chk-box warn-box"><b><i class="fa-solid fa-triangle-exclamation"></i> 확인해 보세요</b><ul>' + r.warnings.map(function (x) { return '<li>' + esc(x) + '</li>'; }).join('') + '</ul></div>';
    if (r.restart && r.restart.length && r.saved) h += '<div class="chk-box warn-box"><b><i class="fa-solid fa-power-off"></i> ' + r.restart.join(', ') + ' 는 다시 시작해야 바뀝니다</b> <code>sudo systemctl restart ym-auto-updater</code></div>';
    return h;
  }
  function wireSecrets(box) {
    $$('[data-peek]', box).forEach(function (b) {
      b.onclick = function () { var i = b.parentNode.querySelector('input'); i.type = i.type === 'password' ? 'text' : 'password'; };
    });
    $$('[data-gen]', box).forEach(function (b) {
      b.onclick = function () {
        var a = new Uint8Array(24); crypto.getRandomValues(a);
        var i = b.parentNode.querySelector('input');
        i.value = Array.prototype.map.call(a, function (x) { return ('0' + x.toString(16)).slice(-2); }).join('');
        i.type = 'text';
      };
    });
  }
  function noWriteWarn() {
    return CONF && !CONF.writable ? '<div class="warn"><i class="fa-solid fa-lock"></i> ' + esc(CONF.env_path || '.env') + ' 에 쓸 수 없습니다 (권한). 저장하려면 이 프로그램을 .env 주인으로 실행하세요.</div>' : '';
  }
  // 저장 / 검사: op 하나를 보내고 결과를 out 에 그린다
  function saveOp(payload, out, btn, dry) {
    busy(btn, true);
    payload.dry = !!dry;
    return api('api/config/save', payload).then(function (r) {
      out.innerHTML = checkHtml(r, dry ? '검사 통과 - 저장할 수 있습니다' : r.saved ? '저장했습니다' : '바뀐 값이 없습니다');
      if (!dry && r.ok && r.saved) toast('저장했습니다 - 바로 적용됩니다', 'success');
      return r;
    }).catch(function (e) { out.innerHTML = checkHtml({ ok: false, errors: [e.message] }); return { ok: false }; })
      .then(function (r) { busy(btn, false); return r; });
  }
  // 서버·앱·그룹 편집 창
  function editor(opt) {
    // opt: {title, kind: host|app|group, item, schema, isNew, prefix(id), found, testLabel, test(box, values, out), extraNote}
    var item = opt.item || { id: '', values: {} };
    var html = (opt.extraNote ? '<div class="note-box">' + opt.extraNote + '</div>' : '') + noWriteWarn() +
      (opt.isNew ? '<label class="fld"><span class="fld-l">이름 (id) - 영문·숫자·_ 만, 나중에 바꿀 수 없음</span><input class="input mono" id="edId" spellcheck="false" autocomplete="off"></label>' : '') +
      '<div class="form-grid">' + opt.schema.filter(function (f) { return !f.discovered_only || opt.discovered; }).map(function (f) {
        return fieldHtml(f, item.values[f.k], { prefix: opt.prefixFor(item.id || '<id>'), found: opt.found });
      }).join('') + '</div>';
    var foot = '<div class="check-out" id="edOut"></div><div class="form-foot">' + (opt.isNew || opt.noDelete ? '' : '<button type="button" class="btn btn-danger" id="edDel"><i class="fa-solid fa-trash"></i> ' + esc(opt.deleteLabel || '삭제') + '</button>') +
      '<span class="shell-gap"></span>' + (opt.test ? '<button type="button" class="btn" id="edTest"><i class="fa-solid fa-plug-circle-check"></i> ' + esc(opt.testLabel) + '</button>' : '') +
      '<button type="button" class="btn" id="edCheck"><i class="fa-solid fa-list-check"></i> 검사</button>' +
      '<button type="button" class="btn btn-accent" id="edSave"><i class="fa-solid fa-floppy-disk"></i> 저장</button></div>';
    var m = modal(opt.title, html, true, foot), box = m.el, out = $('#edOut', box);
    wireSecrets(box);
    function id() { return opt.isNew ? $('#edId', box).value.trim() : item.id; }
    function payload() { return { op: opt.kind, id: id(), values: collect(box, opt.schema, item.values), discovered: !!opt.discovered }; }
    function needId() { if (!/^[A-Za-z0-9_]+$/.test(id())) { out.innerHTML = checkHtml({ ok: false, errors: ['이름(id)은 영문·숫자·_ 만 씁니다'] }); return true; } return false; }
    var typeSel = $('[data-k="TYPE"]', box);
    function showTypes() {
      if (!typeSel) return;
      var t = typeSel.value || (opt.found && opt.found.TYPE) || 'git';
      $$('.fld[data-types]', box).forEach(function (el) { el.hidden = el.getAttribute('data-types').split(' ').indexOf(t) < 0; });
    }
    if (typeSel) { typeSel.addEventListener('change', showTypes); showTypes(); }
    $('#edCheck', box).onclick = function () { if (!needId()) saveOp(payload(), out, this, true); };
    $('#edSave', box).onclick = function () {
      if (needId()) return;
      saveOp(payload(), out, this, false).then(function (r) { if (r.ok && r.saved) { setTimeout(m.close, 900); opt.after(); } });
    };
    if (opt.test) $('#edTest', box).onclick = function () {
      if (needId()) return;
      var btn = this; busy(btn, true);
      out.innerHTML = '<div class="chk-box"><i class="fa-solid fa-spinner fa-spin"></i> 확인 중...</div>';
      api(opt.test, { id: id(), values: collect(box, opt.schema, {}) }).then(function (r) { out.innerHTML = opt.testHtml(r); })
        .catch(function (e) { out.innerHTML = checkHtml({ ok: false, errors: [e.message] }); }).then(function () { busy(btn, false); });
    };
    var del = $('#edDel', box);
    if (del) del.onclick = function () {
      if (!confirm(opt.deleteConfirm || (item.id + ' 을(를) 지울까요? (.env 에서 이 항목의 설정 줄을 지웁니다)'))) return;
      busy(del, true);
      api('api/config/save', { op: opt.kind + '_delete', id: item.id }).then(function (r) {
        if (r.ok) { toast('지웠습니다', 'success'); m.close(); opt.after(); } else out.innerHTML = checkHtml(r);
      }).catch(function (e) { out.innerHTML = checkHtml({ ok: false, errors: [e.message] }); }).then(function () { busy(del, false); });
    };
    if (opt.isNew) $('#edId', box).focus();
    return m;
  }
  function settingsShell(title, sub, actions) {
    $('#page').innerHTML = head(title, sub, actions) + '<div id="cfgBody"><p class="muted">불러오는 중...</p></div>';
    stat('불러오는 중...');
    return loadConf().then(function (d) { stat(''); return d; }).catch(function (e) { $('#cfgBody').innerHTML = '<div class="warn">' + esc(e.message) + '</div>'; throw e; });
  }

  // ── 설정: 서버 ──
  function hostTestHtml(r) {
    if (!r.ok) return checkHtml({ ok: false, errors: (r.errors || ['접속 실패']).map(function (x) { return (r.target ? r.target + ': ' : '') + x; }) });
    var tools = Object.keys(r.tools || {}).map(function (k) { return '<span class="pill ' + (r.tools[k] === 'ok' ? 'good' : 'bad') + '">' + esc(k) + '</span>'; }).join(' ');
    var dirs = Object.keys(r.dirs || {}).map(function (k) { return '<li><code>' + esc(k) + '</code> ' + (r.dirs[k] === 'ok' ? '<span class="ok-text">있음</span>' : '<span class="bad-text">없음</span>') + '</li>'; }).join('');
    return '<div class="chk-box good"><b><i class="fa-solid fa-circle-check"></i> 접속 성공</b> <span class="muted small">' + esc(r.target) + ' · ' + r.seconds + '초</span>' +
      '<div class="small">' + esc(r.who) + '</div><div class="small">도구: ' + tools + '</div>' + (dirs ? '<ul class="small">' + dirs + '</ul>' : '') + '</div>' +
      checkHtml({ warnings: r.warnings || [] });
  }
  function editHost(h, isNew) {
    editor({ title: isNew ? '서버 더하기' : '서버 · ' + h.id, kind: 'host', item: h, isNew: isNew, schema: CONF.schema.host,
      prefixFor: function (id) { return 'YAU_HOST_' + id + '_'; }, test: 'api/check/host', testLabel: '접속 확인', testHtml: hostTestHtml,
      extraNote: 'ssh 로 들어가는 서버는 이 관리 서버에서 <code>ssh user@ip</code> 가 비밀번호 없이 되어야 합니다 (<code>ssh-copy-id</code>). [접속 확인]은 저장 전 값으로 시험합니다.',
      after: PAGES.hosts });
  }
  PAGES.hosts = function () {
    settingsShell('서버', '관리할 서버(IP)와 ssh 접속, 자동 업데이트 시각, 저장소를 찾을 폴더',
      '<button class="btn btn-accent" id="addHost"><i class="fa-solid fa-plus"></i> 서버 더하기</button>').then(function (d) {
      $('#addHost').onclick = function () { editHost(null, true); };
      $('#cfgBody').innerHTML = noWriteWarn() + (d.hosts.length ? '<div class="grid">' + d.hosts.map(function (h) {
        var v = h.values;
        return '<div class="card"><div class="ch"><h2>' + esc(v.NAME || h.id) + ' <span class="muted small">' + esc(h.id) + '</span></h2>' +
          '<span class="badge ' + (v.SSH && v.SSH.toLowerCase() !== 'local' ? 'b-run' : 'b-latest') + '">' + (v.SSH && v.SSH.toLowerCase() !== 'local' ? 'ssh' : '이 서버') + '</span></div>' +
          '<dl class="kv"><dt>IP</dt><dd>' + esc(v.ADDR || '-') + '</dd><dt>접속</dt><dd><code>' + esc(v.SSH || 'local') + '</code>' + (v.SSH_PORT ? ':' + esc(v.SSH_PORT) : '') + '</dd>' +
          '<dt>자동 업데이트</dt><dd><code>' + esc(v.CRON || '안 함') + '</code></dd>' +
          '<dt>저장소 찾을 폴더</dt><dd>' + esc((v.SCAN || '-').split(',').join(', ')) + '</dd>' +
          (v.BO_PLUGINS ? '<dt>BookOasis 플러그인</dt><dd>' + esc(v.BO_PLUGINS) + '</dd>' : '') +
          (v.CRON_EXTRA ? '<dt>추가 크론</dt><dd>' + v.CRON_EXTRA.split('||').length + '줄</dd>' : '') + '</dl>' +
          (d.scan_errors[h.id] ? '<div class="note err">자동 수집 실패: ' + esc(d.scan_errors[h.id]) + '</div>' : '') +
          '<div class="acts"><button class="btn btn-accent" data-host="' + esc(h.id) + '"><i class="fa-solid fa-pen"></i> 고치기</button>' +
          '<button class="btn" data-host-test="' + esc(h.id) + '"><i class="fa-solid fa-plug-circle-check"></i> 접속 확인</button></div><div class="check-out" data-host-out="' + esc(h.id) + '"></div></div>';
      }).join('') + '</div>' : '<div class="empty"><p>아직 서버가 없습니다.</p><p class="muted small">이 관리 서버만 쓴다면 접속을 비워 두고(= local) 저장소를 찾을 폴더만 적으면 됩니다.</p></div>');
      $$('[data-host]').forEach(function (b) { b.onclick = function () { editHost(d.hosts.filter(function (x) { return x.id === b.dataset.host; })[0], false); }; });
      $$('[data-host-test]').forEach(function (b) {
        b.onclick = function () {
          var hid = b.dataset.hostTest, out = $('[data-host-out="' + hid + '"]');
          busy(b, true); out.innerHTML = '<div class="chk-box"><i class="fa-solid fa-spinner fa-spin"></i> 확인 중...</div>';
          api('api/check/host', { id: hid, values: {} }).then(function (r) { out.innerHTML = hostTestHtml(r); })
            .catch(function (e) { out.innerHTML = checkHtml({ ok: false, errors: [e.message] }); }).then(function () { busy(b, false); });
        };
      });
    });
  };

  // ── 설정: 앱 ──
  function appTestHtml(r) {
    if (!r.result) return checkHtml(r);
    var x = r.result, b = BADGE[x.state] || BADGE.error;
    return '<div class="chk-box ' + (r.ok ? 'good' : 'bad') + '"><b>' + (r.ok ? '<i class="fa-solid fa-circle-check"></i> 확인 성공' : '<i class="fa-solid fa-circle-xmark"></i> 확인 실패') +
      '</b> <span class="badge ' + b[0] + '">' + b[1] + '</span> <span class="muted small">' + r.seconds + '초</span>' +
      '<div class="vs mini"><div class="v"><small>현재 버전</small><b>' + esc(x.current || '?') + '</b></div><div class="v"><small>최신 버전 / 원격</small><b>' + esc(x.latest || '?') + '</b></div></div>' +
      (x.note ? '<div class="small muted">' + esc(x.note) + '</div>' : '') + (x.service ? '<div class="small">systemd ' + esc(x.service) + ': ' + esc(x.service_state || '?') + '</div>' : '') +
      (x.error ? '<div class="small bad-text">' + esc(x.error) + '</div>' : '') + '</div>';
  }
  function editApp(id) {
    var go = function () {
      var a = CONF.apps.filter(function (x) { return x.id === id; })[0];
      if (a) openApp(a, false);
    };
    if (CONF) go(); else loadConf().then(go);
  }
  function openApp(a, isNew) {
    var disc = a && a.kind !== 'static';
    editor({ title: isNew ? '앱 더하기' : '앱 · ' + (a.label || a.id), kind: 'app', item: a, isNew: isNew, schema: CONF.schema.app, discovered: disc,
      found: a && a.found, prefixFor: function (id) { return 'YAU_APP_' + id + '_'; }, test: 'api/check/app', testLabel: '버전 확인', testHtml: appTestHtml,
      deleteLabel: disc ? '덮어쓴 설정 지우기' : '삭제',
      deleteConfirm: disc ? (a.id + ' 에 덮어쓴 설정을 모두 지울까요? (자동으로 찾은 값으로 돌아갑니다)') : null,
      noDelete: disc && !Object.keys(a.values || {}).length,
      extraNote: disc ? (a.kind === 'orphan' ? '지금 자동 수집에서 찾지 못한 앱에 남아 있는 설정입니다. 필요 없으면 지우세요.'
        : '서버에서 <b>자동으로 찾은 앱</b>입니다. 비워 둔 칸은 찾은 값을 쓰고, 적은 칸만 .env 에 <code>YAU_APP_' + esc(a.id) + '_*</code> 로 덮어씁니다. 목록에서 빼려면 [숨기기]를 켜세요.')
        : '[버전 확인]은 저장 전 값으로 현재·최신 버전을 바로 읽어 봅니다. (git 은 fetch 도 합니다)',
      after: function () { CACHE_RESET(); PAGES.appcfg(); } });
  }
  function CACHE_RESET() { APPS = []; }
  PAGES.appcfg = function () {
    settingsShell('앱', '직접 등록한 앱과 서버에서 자동으로 찾은 앱의 설정',
      '<button class="btn btn-accent" id="addApp"><i class="fa-solid fa-plus"></i> 앱 더하기</button>').then(function (d) {
      $('#addApp').onclick = function () { openApp(null, true); };
      var row = function (a) {
        var v = a.values, f = a.found || {};
        var type = v.TYPE || f.TYPE || 'git';
        var tags = [(v.AUTO || f.AUTO) === '1' ? '<span class="pill good">자동</span>' : '', v.SKIP === '1' ? '<span class="pill bad">숨김</span>' : '',
          a.kind === 'discovered' && Object.keys(v).length ? '<span class="pill">덮어씀 ' + Object.keys(v).length + '</span>' : ''].join(' ');
        return '<tr><td><b>' + esc(v.NAME || a.label || a.id) + '</b><div class="muted small mono">' + esc(a.id) + '</div></td><td><span class="pill">' + esc(type) + '</span></td>' +
          '<td>' + esc(a.host_label || v.HOST || f.HOST || '이 서버') + '</td><td class="mono small">' + esc(v.DIR || f.DIR || v.UPDATE_CMD || '') + '</td><td>' + tags + '</td>' +
          '<td class="right"><button class="btn" data-app="' + esc(a.id) + '"><i class="fa-solid fa-pen"></i> 고치기</button></td></tr>';
      };
      var table = function (list, emptyText) {
        return list.length ? '<div class="card flush"><table class="tbl"><tr><th>앱</th><th>종류</th><th>서버</th><th>폴더 / 명령</th><th></th><th></th></tr>' + list.map(row).join('') + '</table></div>'
          : '<p class="muted">' + emptyText + '</p>';
      };
      var st = d.apps.filter(function (a) { return a.kind === 'static'; }), di = d.apps.filter(function (a) { return a.kind === 'discovered'; }),
        or = d.apps.filter(function (a) { return a.kind === 'orphan'; });
      var se = Object.keys(d.scan_errors || {});
      $('#cfgBody').innerHTML = noWriteWarn() +
        '<div class="sec"><div class="sech"><h3>직접 등록한 앱<small>' + st.length + '개 · YAU_APPS</small></h3></div>' + table(st, '없습니다 - 자동 수집으로 충분하면 비워 두어도 됩니다.') + '</div>' +
        '<div class="sec"><div class="sech"><h3>자동으로 찾은 앱<small>' + di.length + '개 · 서버의 저장소를 찾을 폴더 · BookOasis 플러그인 폴더</small></h3></div>' +
        (se.length ? '<div class="warn">자동 수집 실패: ' + se.map(function (k) { return esc(k) + ' - ' + esc(d.scan_errors[k]); }).join('<br>') + '</div>' : '') +
        table(di, '없습니다 - [서버]에서 저장소를 찾을 폴더(SCAN)나 BookOasis plugins 폴더를 적으면 여기에 나타납니다.') + '</div>' +
        (or.length ? '<div class="sec"><div class="sech"><h3>찾지 못한 앱에 남은 설정<small>' + or.length + '개</small></h3></div>' + table(or, '') + '</div>' : '');
      $$('[data-app]').forEach(function (b) { b.onclick = function () { openApp(d.apps.filter(function (x) { return x.id === b.dataset.app; })[0], false); }; });
    });
  };

  // ── 설정: 그룹 ──
  PAGES.groups = function () {
    settingsShell('그룹', '앱을 묶어 보여 주고 [모두 업데이트]를 그룹별로 - 그룹 마무리 명령은 서버마다 한 번만 실행',
      '<button class="btn btn-accent" id="addGroup"><i class="fa-solid fa-plus"></i> 그룹 더하기</button>').then(function (d) {
      var open = function (g, isNew) {
        editor({ title: isNew ? '그룹 더하기' : '그룹 · ' + g.label, kind: 'group', item: g, isNew: isNew, schema: CONF.schema.group, noDelete: g && g.builtin,
          prefixFor: function (id) { return 'YAU_GROUP_' + id + '_'; }, after: PAGES.groups,
          extraNote: '앱의 [그룹] 칸에 이 그룹 이름(id)을 적으면 이 그룹으로 묶입니다.' });
      };
      $('#addGroup').onclick = function () { open(null, true); };
      $('#cfgBody').innerHTML = noWriteWarn() + '<div class="card flush"><table class="tbl"><tr><th>그룹</th><th>systemd 기본</th><th>마무리 명령</th><th>자동 기본</th><th></th></tr>' +
        d.groups.map(function (g) {
          var v = g.values;
          return '<tr><td><b>' + esc(g.label) + '</b><div class="muted small mono">' + esc(g.id) + (g.builtin ? ' · 기본 그룹' : '') + '</div></td><td class="mono small">' + esc(v.SYSTEMD || (g.id === 'app' ? 'auto (기본)' : '-')) +
            '</td><td class="mono small">' + esc(v.POST || '-') + '</td><td>' + (v.AUTO === '1' ? '<span class="pill good">켜짐</span>' : '<span class="muted">꺼짐</span>') +
            '</td><td class="right"><button class="btn" data-group="' + esc(g.id) + '"><i class="fa-solid fa-pen"></i> 고치기</button></td></tr>';
        }).join('') + '</table></div>';
      $$('[data-group]').forEach(function (b) { b.onclick = function () { open(d.groups.filter(function (x) { return x.id === b.dataset.group; })[0], false); }; });
    });
  };

  // ── 설정: 일반 ──
  PAGES.general = function () {
    settingsShell('일반 설정', '화면 · 웹 서버 · 캐시 · 자동 수집 · 알림 · MCP').then(function (d) {
      var all = [];
      $('#cfgBody').innerHTML = noWriteWarn() + d.schema.general.map(function (sec, i) {
        all = all.concat(sec.fields);
        return '<div class="card"><div class="ch"><h2>' + esc(sec.title) + '</h2>' + (sec.title === '알림' ? '<button class="btn" id="notifyTest"><i class="fa-solid fa-paper-plane"></i> 알림 시험 보내기</button>' : '') + '</div>' +
          (sec.note ? '<p class="muted small">' + esc(sec.note) + '</p>' : '') + '<div class="form-grid">' + sec.fields.map(function (f) {
            return fieldHtml(f, d.general[f.k], { secretSet: d.secret_set.indexOf(f.k) >= 0 });
          }).join('') + '</div>' + (sec.title === '알림' ? '<div class="check-out" id="notifyOut"></div>' : '') + '</div>';
      }).join('') + '<div class="check-out" id="genOut"></div><div class="form-foot sticky"><span class="muted small">' + esc(d.env_path) + '</span><span class="shell-gap"></span>' +
        '<button class="btn" id="genCheck"><i class="fa-solid fa-list-check"></i> 검사</button><button class="btn btn-accent" id="genSave"><i class="fa-solid fa-floppy-disk"></i> 저장</button></div>';
      var box = $('#cfgBody'), out = $('#genOut');
      wireSecrets(box);
      var payload = function () { return { op: 'general', values: collect(box, all, d.general) }; };
      $('#genCheck').onclick = function () { saveOp(payload(), out, this, true); };
      $('#genSave').onclick = function () {
        saveOp(payload(), out, this, false).then(function (r) { if (r.ok && r.saved) loadConf().then(function () { loadInfo(); }); });
      };
      $('#notifyTest').onclick = function () {
        var b = this, o = $('#notifyOut'); busy(b, true);
        api('api/check/notify', {}).then(function (r) {
          o.innerHTML = '<div class="chk-box ' + (r.ok ? 'good' : 'bad') + '">' + Object.keys(r.result).map(function (k) { return '<div>' + esc(k) + ': ' + esc(r.result[k]) + '</div>'; }).join('') +
            '<div class="muted small">저장된 값으로 보냅니다 (고친 값은 먼저 저장하세요)</div></div>';
        }).catch(function (e) { o.innerHTML = checkHtml({ ok: false, errors: [e.message] }); }).then(function () { busy(b, false); });
      };
    });
  };

  // ── 설정: .env 직접 고치기 ──
  PAGES.raw = function () {
    $('#page').innerHTML = head('.env 직접 고치기', '터미널에서 고치던 .env 를 그대로 - [검사]로 확인하고 [저장]하면 바로 적용됩니다 (지금 파일은 .env.bak 으로 남김)') +
      '<div id="cfgBody"><p class="muted">불러오는 중...</p></div>';
    Promise.all([api('api/config/raw'), loadConf()]).then(function (res) {
      var d = res[0];
      $('#cfgBody').innerHTML = noWriteWarn() + '<div class="warn"><i class="fa-solid fa-eye"></i> 비밀번호 해시·토큰도 그대로 보입니다. 화면을 다른 사람과 나눌 때 조심하세요.</div>' +
        (d.locked.length ? '<div class="note-box">실제 환경 변수로 정해져 있어 .env 보다 먼저인 값: <code>' + d.locked.map(esc).join('</code> <code>') + '</code></div>' : '') +
        '<div class="card flush"><div class="raw-head"><code>' + esc(d.env_path) + '</code><a class="small" href="https://github.com/yume-script/ymhub/blob/main/env.example" target="_blank" rel="noopener">env.example (모든 항목 설명)</a></div>' +
        '<textarea class="input mono raw" id="rawText" spellcheck="false"></textarea></div><div class="check-out" id="rawOut"></div>' +
        '<div class="form-foot sticky"><button class="btn" id="rawReset"><i class="fa-solid fa-rotate-left"></i> 되돌리기</button><span class="shell-gap"></span>' +
        '<button class="btn" id="rawCheck"><i class="fa-solid fa-list-check"></i> 검사</button><button class="btn btn-accent" id="rawSave"><i class="fa-solid fa-floppy-disk"></i> 저장</button></div>';
      var ta = $('#rawText'), out = $('#rawOut');
      ta.value = d.text;
      $('#rawReset').onclick = function () { if (confirm('저장하지 않은 고침을 버릴까요?')) { ta.value = d.text; out.innerHTML = ''; } };
      $('#rawCheck').onclick = function () { saveOp({ op: 'raw', text: ta.value }, out, this, true); };
      $('#rawSave').onclick = function () {
        if (!confirm('.env 를 이 내용으로 바꿀까요?')) return;
        saveOp({ op: 'raw', text: ta.value }, out, this, false).then(function (r) { if (r.ok && r.saved) d.text = ta.value; });
      };
    }).catch(function (e) { $('#cfgBody').innerHTML = '<div class="warn">' + esc(e.message) + '</div>'; });
  };

  loadInfo();
  route();
})();
