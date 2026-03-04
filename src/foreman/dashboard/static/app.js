const POLL_INTERVAL = 3000;
const SEARCH_DEBOUNCE_MS = 300;
const TERMINAL_STATUSES = new Set(['completed', 'error', 'timeout']);

// Last successful API response cache key — used to skip redundant re-renders.
let _lastSessionsCacheKey = '';

// --- Helpers ---

function timeAgo(isoStr) {
  if (!isoStr) return '';
  const d = new Date(isoStr);
  const now = new Date();
  const secs = Math.floor((now - d) / 1000);
  if (secs < 60) return 'just now';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return mins + 'm ago';
  const hours = Math.floor(mins / 60);
  if (hours < 24) return hours + 'h ago';
  return Math.floor(hours / 24) + 'd ago';
}

function formatDuration(secs) {
  if (!secs || secs <= 0) return '';
  const m = Math.floor(secs / 60);
  if (m < 60) return m + 'm';
  const h = Math.floor(m / 60);
  return h + 'h';
}

function formatRuntimeLeft(secs) {
  if (secs === null || secs === undefined) return '';
  if (secs <= 0) return '0m left';
  const m = Math.floor(secs / 60);
  if (m < 60) return m + 'm left';
  const h = Math.floor(m / 60);
  return h + 'h left';
}

function formatCost(usd) {
  if (!usd) return '';
  return '$' + usd.toFixed(2);
}

function escapeHtml(str) {
  const div = document.createElement('div');
  div.textContent = str;
  return div.innerHTML;
}

function sortSessions(sessions, sortValue, isCompleted) {
  const [field, dir] = sortValue === 'default'
    ? (isCompleted ? ['end', 'desc'] : ['start', 'asc'])
    : sortValue.split('-');
  const mul = dir === 'asc' ? 1 : -1;
  const accessor =
    field === 'start' ? s => s.started_at || '' :
    field === 'end'   ? s => s.last_event_ts || '' :
    field === 'cost'  ? s => s.total_cost_usd || 0 :
    null;
  if (!accessor) return;
  sessions.sort((a, b) => {
    const va = accessor(a), vb = accessor(b);
    if (va < vb) return -1 * mul;
    if (va > vb) return 1 * mul;
    return 0;
  });
}

function integrationColor(str) {
  // Deterministic pastel color from string hash
  let h = 0;
  for (let i = 0; i < str.length; i++) h = ((h << 5) - h + str.charCodeAt(i)) | 0;
  const hue = ((h % 360) + 360) % 360;
  return `background:hsl(${hue},45%,90%);color:hsl(${hue},50%,30%);border:1px solid hsl(${hue},40%,80%)`;
}

function integrationBadge(session) {
  const intg = session.integration || '';
  if (!intg) return '';
  return '<span class="badge" style="' + integrationColor(intg) + '">' + escapeHtml(intg) + '</span>';
}

function topicLink(session) {
  const key = session.key || [];
  if (key.length >= 2) {
    const label = '<span class="topic-part">' + escapeHtml(key[0]) + '</span> &gt; <span class="topic-part">' + escapeHtml(key[1]) + '</span>';

    return label;
  }
  if (key.length === 1) return escapeHtml(key[0]);
  return session.name;
}

function toolTimeAgo(isoStr) {
  if (!isoStr) return '';
  const d = new Date(isoStr);
  const now = new Date();
  const secs = Math.floor((now - d) / 1000);
  if (secs < 1) return 'now';
  if (secs < 60) return secs + 's ago';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return mins + 'm ago';
  return Math.floor(mins / 60) + 'h ago';
}

function exactTime(isoStr) {
  if (!isoStr) return '';
  return new Date(isoStr).toLocaleString();
}

function updateStatusDot(healthy) {
  const dot = document.getElementById('status-dot');
  if (!dot) return;
  dot.classList.remove('healthy', 'down');
  dot.classList.add(healthy ? 'healthy' : 'down');
}

// --- Render Functions ---


function renderMRs(mrs) {
  if (!mrs || mrs.length === 0) return '';
  const items = mrs.map(mr => {
    const title = mr.title || mr.project + ' !' + mr.iid;
    if (!mr.url) return `<div class="mr-item">${escapeHtml(title)}</div>`;
    return `<div class="mr-item">
      <a href="${escapeHtml(mr.url)}" target="_blank" rel="noopener">${escapeHtml(title)}</a>
    </div>`;
  }).join('');
  return `
    <div class="mr-label">Merge Requests</div>
    <div class="mr-list">${items}</div>
  `;
}

function renderLiveActivity(session) {
  const tools = session.recent_tools || [];
  if (tools.length === 0) return '';
  const isActive = session.status === 'active';
  const steps = tools.map(t => {
    const isThought = t.name === 'Thought';
    const isCurrent = t.is_current;
    const iconClass = isThought ? 'thought' : isCurrent ? 'run' : 'done';
    const iconChar = isThought ? '\u25CB' : isCurrent ? '\u2699' : '\u2713';
    const stepClass = isThought ? 'thought' : isCurrent ? 'current' : '';
    const time = toolTimeAgo(t.ts);
    const label = isThought ? t.description : t.name + (t.detail ? ': ' + t.detail : (t.description ? ' \u2014 ' + t.description : ''));
    return `<div class="live-step ${stepClass}">
      <span class="step-icon ${iconClass}">${iconChar}</span>
      <span class="step-time">${time}</span>
      ${escapeHtml(label)}
    </div>`;
  }).join('');
  return `<div class="live-feed">${steps}</div>`;
}

function statusBadge(session) {
  if (session.status === 'waiting') return ' <span class="waiting-badge">QUESTION</span>';
  if (session.status === 'idle') return ' <span class="idle-badge">IDLE</span>';
  return '';
}

function renderSessionCard(session, isCompleted) {
  const pipClass = isCompleted ? 'done' : (session.status === 'idle' || session.status === 'waiting') ? 'idle' : 'active';
  const cardClass = isCompleted ? 'session-card completed' : 'session-card';
  const isParked = session.status === 'idle' || session.status === 'waiting';
  const taskLabel = isCompleted ? 'Final Result' : isParked ? 'Last Message' : 'Current Task';
  const taskText = isParked ? (session.last_agent_message || session.current_task || '') : (session.current_task || '');
  const endInfo = session.status === 'timeout'
    ? '<span style="color:#656d76">\ud83d\udd50 timed out</span>'
    : session.end_reason === 'error' || session.end_reason === 'crash'
    ? '<span style="color:#d1242f">\u203c\ufe0f crashed</span>'
    : session.status === 'completed'
    ? '<span style="color:#1a7f37">\u2705 user ended</span>'
    : '';

  return `
    <div class="${cardClass}">
      <div class="status-pip ${pipClass}"></div>
      <div class="session-info">
        <div class="session-name">${escapeHtml(session.name)} ${integrationBadge(session)}${statusBadge(session)}</div>
        <div class="session-topic">${topicLink(session)}</div>
        <div class="session-meta">
          <span>${escapeHtml(session.user || '')}</span><span class="sep">&middot;</span>
          <span>${isCompleted ? 'ran ' + formatDuration(session.duration_seconds) : 'started ' + timeAgo(session.started_at)}</span>
          ${!isCompleted && session.runtime_remaining_seconds != null ? '<span class="sep">&middot;</span><span>' + formatRuntimeLeft(session.runtime_remaining_seconds) + '</span>' : ''}
        </div>
        <div class="session-meta">
          ${session.total_cost_usd ? '<span class="cost">' + formatCost(session.total_cost_usd) + '</span>' : ''}
          ${session.num_turns ? '<span class="sep">&middot;</span><span>' + session.num_turns + (session.num_turns === 1 ? ' turn' : ' turns') + '</span>' : ''}
          ${endInfo ? '<span class="sep">&middot;</span>' + endInfo : ''}
        </div>
        ${!isCompleted && session.runtime_remaining_seconds != null && session.runtime_remaining_seconds < 900 ? '<div class="session-meta"><span class="expiring-badge">expiring soon</span></div>' : ''}
      </div>
      <div class="session-mrs">${renderMRs(session.merge_requests)}</div>
      <div class="session-task">
        <div class="task-label">${taskLabel}</div>
        <div class="task-text">${escapeHtml(taskText)}</div>
      </div>
      <div class="session-live">${renderLiveActivity(session)}</div>
    </div>
  `;
}

function renderDashboard(data) {
  const container = document.getElementById('dashboard-content');
  let html = '';

  // Idle section (includes both "waiting for answer" and truly idle sessions)
  const parked = [...data.waiting, ...data.idle];
  if (parked.length > 0) {
    html += `<div class="section-header">Idle <span class="count">${parked.length}</span></div>`;
    html += '<div class="sessions-grid">';
    parked.forEach(s => { html += renderSessionCard(s, false); });
    html += '</div>';
  }

  // Active sessions
  if (data.active.length > 0) {
    html += `<div class="section-header">Active <span class="count">${data.active.length}</span></div>`;
    html += '<div class="sessions-grid">';
    data.active.forEach(s => { html += renderSessionCard(s, false); });
    html += '</div>';
  }

  // Completed sessions
  if (data.completed.length > 0) {
    html += `<div class="section-header">Completed <span class="count">${data.completed.length}</span></div>`;
    html += '<div class="sessions-grid">';
    data.completed.forEach(s => { html += renderSessionCard(s, true); });
    html += '</div>';
  }

  const totalVisible = data.waiting.length + data.active.length + data.idle.length + data.completed.length;
  if (totalVisible === 0) {
    html = '<div class="empty-state"><div class="emoji">\ud83c\udf19</div>No sessions found for today.</div>';
  }

  container.innerHTML = html;

  // Update stats
  document.getElementById('stat-active').textContent = data.stats.active_count;
  document.getElementById('stat-waiting').textContent = data.stats.waiting_count;
  document.getElementById('stat-idle').textContent = data.stats.idle_count;
  document.getElementById('stat-completed').textContent = data.stats.completed_count;
  document.getElementById('stat-cost').textContent = formatCost(data.stats.total_cost_usd);

  // Backend is reachable — mark healthy
  updateStatusDot(true);

  // Update user filter dropdown (preserve selection)
  const userSelect = document.getElementById('filter-user');
  const currentUser = userSelect.value;
  const existingOptions = new Set(Array.from(userSelect.options).map(o => o.value));
  (data.users || []).forEach(u => {
    if (!existingOptions.has(u)) {
      const opt = document.createElement('option');
      opt.value = u;
      opt.textContent = u;
      userSelect.appendChild(opt);
    }
  });
  userSelect.value = currentUser;
}

// --- Data Fetching ---

async function fetchSessions() {
  const user = document.getElementById('filter-user').value;
  const status = document.getElementById('filter-status').value;
  const search = document.getElementById('filter-search').value;
  const sortBy = document.getElementById('filter-sort').value;

  let url = '/api/sessions?days=2';
  if (user) url += '&user=' + encodeURIComponent(user);
  if (status && status !== 'all') url += '&status=' + encodeURIComponent(status);

  try {
    const resp = await fetch(url);
    const text = await resp.text();

    // Skip re-render if server data hasn't changed since the last poll.
    // Only cache successful responses so repeated errors don't mask failures.
    // The search filter is applied client-side below, so we include it in
    // the cache key to ensure filter changes always trigger a re-render.
    if (resp.ok) {
      const cacheKey = text + '\n' + search + '\n' + sortBy;
      if (cacheKey === _lastSessionsCacheKey) {
        updateStatusDot(true);
        return;
      }
      _lastSessionsCacheKey = cacheKey;
    }

    const data = JSON.parse(text);
    data.idle = data.idle || [];

    // Client-side search filter
    if (search) {
      const q = search.toLowerCase();
      const filterFn = s =>
        (s.name || '').toLowerCase().includes(q) ||
        (s.current_task || '').toLowerCase().includes(q) ||
        (s.key || []).join(' ').toLowerCase().includes(q);
      data.waiting = data.waiting.filter(filterFn);
      data.active = data.active.filter(filterFn);
      data.idle = data.idle.filter(filterFn);
      data.completed = data.completed.filter(filterFn);
      // Recompute stats to match filtered results
      const all = [...data.waiting, ...data.active, ...data.idle, ...data.completed];
      data.stats.active_count = data.active.length;
      data.stats.waiting_count = data.waiting.length;
      data.stats.idle_count = data.idle.length;
      data.stats.completed_count = data.completed.length;
      data.stats.total_cost_usd = Math.round(
        all.reduce((sum, s) => sum + (s.total_cost_usd || 0), 0) * 100
      ) / 100;
    }

    // Apply sort order
    sortSessions(data.waiting, sortBy, false);
    sortSessions(data.active, sortBy, false);
    sortSessions(data.idle, sortBy, false);
    sortSessions(data.completed, sortBy, true);

    renderDashboard(data);
  } catch (err) {
    console.error('Failed to fetch sessions:', err);
    updateStatusDot(false);
  }
}

// --- Session Detail (Full-Page) ---

let _detailPollTimer = null;
let _detailTimelineLen = 0;

function _renderDetailBody(data) {
  const body = document.getElementById('detail-body');
  const title = document.getElementById('detail-title');
  const meta = document.getElementById('detail-meta');

  // Update header
  title.textContent = data.name;
  const metaParts = [];
  if (data.user) metaParts.push(escapeHtml(data.user));
  if (data.status) metaParts.push(escapeHtml(data.status));
  if (data.duration_seconds) metaParts.push('ran ' + formatDuration(data.duration_seconds));
  else if (data.started_at) metaParts.push('started ' + timeAgo(data.started_at));
  if (data.runtime_remaining_seconds != null) metaParts.push(formatRuntimeLeft(data.runtime_remaining_seconds));
  if (data.total_cost_usd) metaParts.push(formatCost(data.total_cost_usd));
  if (data.num_turns) metaParts.push(data.num_turns + (data.num_turns === 1 ? ' turn' : ' turns'));
  meta.innerHTML = metaParts.join(' <span class="sep">&middot;</span> ');

  // Render timeline
  const timeline = data.timeline || [];
  if (timeline.length === 0) {
    body.innerHTML = '<div class="empty-state">No timeline data available.</div>';
    _detailTimelineLen = 0;
    return;
  }

  // Check if new entries arrived
  const prevLen = _detailTimelineLen;
  _detailTimelineLen = timeline.length;
  const isAtBottom = (window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 80);
  const savedScrollY = window.scrollY;

  // Only re-render if content changed
  if (prevLen === timeline.length && prevLen > 0) return;

  // Save expanded UI state before re-render so we can restore it
  const expandedResults = new Set();
  body.querySelectorAll('.tool-call-group').forEach((group, idx) => {
    const toggle = group.querySelector('.tool-result-toggle');
    if (toggle && toggle.getAttribute('aria-expanded') === 'true') {
      expandedResults.add(idx);
    }
  });
  const expandedToolGroups = new Set();
  body.querySelectorAll('.tl-entry').forEach((entry, idx) => {
    const fullEl = entry.querySelector('.tool-text-full');
    if (fullEl && fullEl.style.display !== 'none') {
      expandedToolGroups.add(idx);
    }
  });
  const expandedTexts = new Set();
  body.querySelectorAll('.tl-entry').forEach((entry, idx) => {
    const textEl = entry.querySelector('.tl-text.truncated');
    // If the entry had a truncated class but it was removed, we can't detect it here.
    // Instead, check if there's NO .truncated class but there's no tl-expand button
    // (meaning user already expanded it).
    const btn = entry.querySelector('.tl-expand');
    const text = entry.querySelector('.tl-text');
    if (text && !text.classList.contains('truncated') && !btn && text.textContent.length > 500) {
      expandedTexts.add(idx);
    }
  });

  let html = '<div class="timeline">';
  // Collapse consecutive tool calls + results into groups
  let i = 0;
  while (i < timeline.length) {
    const entry = timeline[i];
    if (entry.kind === 'tool' || entry.kind === 'tool_result') {
      // Collect consecutive tool calls and their results
      const toolGroup = [];
      while (i < timeline.length && (timeline[i].kind === 'tool' || timeline[i].kind === 'tool_result')) {
        toolGroup.push(timeline[i]);
        i++;
      }
      const isLast = i >= timeline.length;
      html += renderToolGroup(toolGroup, isLast);
    } else {
      html += renderTimelineEntry(entry);
      i++;
    }
  }
  html += '</div>';
  body.innerHTML = html;

  // Attach expand handlers for tool group collapse (show all N tool calls)
  body.querySelectorAll('.tl-expand').forEach(btn => {
    btn.addEventListener('click', () => {
      // For tool groups: swap collapsed view with full view
      const fullEl = btn.previousElementSibling;
      if (fullEl && fullEl.classList.contains('tool-text-full')) {
        const collapsed = fullEl.previousElementSibling;
        collapsed.style.display = 'none';
        fullEl.style.display = '';
        btn.remove();
      } else {
        // For truncated text entries
        const textEl = btn.previousElementSibling;
        textEl.classList.remove('truncated');
        btn.remove();
      }
    });
  });

  // Attach toggle handlers for tool expand/collapse (full command + result)
  body.querySelectorAll('.tool-result-toggle').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopPropagation();
      const group = btn.closest('.tool-call-group');
      const resultEl = group.querySelector('.tool-result-line');
      const expanded = btn.getAttribute('aria-expanded') === 'true';
      if (expanded) {
        resultEl.style.display = 'none';
        btn.setAttribute('aria-expanded', 'false');
        btn.textContent = '\u25b6 expand';
      } else {
        resultEl.style.display = '';
        btn.setAttribute('aria-expanded', 'true');
        btn.textContent = '\u25bc expand';
      }
    });
  });

  // Restore expanded UI state after re-render
  body.querySelectorAll('.tool-call-group').forEach((group, idx) => {
    if (expandedResults.has(idx)) {
      const toggle = group.querySelector('.tool-result-toggle');
      const resultEl = group.querySelector('.tool-result-line');
      if (toggle && resultEl) {
        resultEl.style.display = '';
        toggle.setAttribute('aria-expanded', 'true');
        toggle.textContent = '\u25bc expand';
      }
    }
  });
  body.querySelectorAll('.tl-entry').forEach((entry, idx) => {
    if (expandedToolGroups.has(idx)) {
      const fullEl = entry.querySelector('.tool-text-full');
      const collapsed = entry.querySelector('.tl-text.tool-text');
      const btn = entry.querySelector('.tl-expand');
      if (fullEl && collapsed) {
        collapsed.style.display = 'none';
        fullEl.style.display = '';
        if (btn) btn.remove();
      }
    }
    if (expandedTexts.has(idx)) {
      const textEl = entry.querySelector('.tl-text.truncated');
      const btn = entry.querySelector('.tl-expand');
      if (textEl) textEl.classList.remove('truncated');
      if (btn) btn.remove();
    }
  });

  // Auto-scroll to bottom on first load, or if user was already near the bottom.
  // Otherwise restore the previous scroll position to avoid jarring jumps.
  if (prevLen === 0 || isAtBottom) {
    window.scrollTo(0, document.body.scrollHeight);
  } else {
    window.scrollTo(0, savedScrollY);
  }
}

function _fetchDetail(sessionName) {
  fetch('/api/session/' + encodeURIComponent(sessionName))
    .then(r => r.json())
    .then(data => {
      _renderDetailBody(data);
      // Stop polling once the session reaches a terminal state.
      if (TERMINAL_STATUSES.has(data.status)) {
        if (_detailPollTimer) { clearInterval(_detailPollTimer); _detailPollTimer = null; }
      }
    })
    .catch(err => console.debug('Detail poll failed:', err));
}

function _startDetailPolling(sessionName) {
  if (_detailPollTimer) clearInterval(_detailPollTimer);
  _detailPollTimer = setInterval(() => _fetchDetail(sessionName), POLL_INTERVAL);
}

function initDetailPage(sessionName) {
  // Hide dashboard, show detail view
  document.querySelector('.header').style.display = 'none';
  document.querySelector('.filters').style.display = 'none';
  document.getElementById('dashboard-content').style.display = 'none';
  document.getElementById('detail-page').style.display = 'flex';

  document.title = sessionName + ' — Foreman Dashboard';

  const body = document.getElementById('detail-body');
  body.innerHTML = '<div class="loading">Loading session details...</div>';
  _detailTimelineLen = 0;

  // Initial fetch
  fetch('/api/session/' + encodeURIComponent(sessionName))
    .then(r => r.json())
    .then(data => {
      _renderDetailBody(data);
      // Only start polling if the session is still live.
      if (!TERMINAL_STATUSES.has(data.status)) {
        _startDetailPolling(sessionName);
      }
    })
    .catch(err => {
      body.innerHTML = '<div class="empty-state">Failed to load session: ' + escapeHtml(err.message) + '</div>';
      // Start polling so the page recovers once the server is back.
      _startDetailPolling(sessionName);
    });
}

function navigateToSession(sessionName) {
  // Stop dashboard polling before starting detail view
  if (_dashboardPollTimer) { clearInterval(_dashboardPollTimer); _dashboardPollTimer = null; }
  history.pushState({ session: sessionName }, '', '/session/' + encodeURIComponent(sessionName));
  initDetailPage(sessionName);
}

function navigateToDashboard() {
  const hash = window.location.hash || '';
  history.pushState({}, '', '/' + hash);
  showDashboard();
}

function showDashboard() {
  // Stop detail polling
  if (_detailPollTimer) { clearInterval(_detailPollTimer); _detailPollTimer = null; }
  // Show dashboard, hide detail
  document.querySelector('.header').style.display = '';
  document.querySelector('.filters').style.display = '';
  document.getElementById('dashboard-content').style.display = '';
  document.getElementById('detail-page').style.display = 'none';
  document.title = 'Foreman Dashboard';
  // Scroll back to top so the dashboard isn't stuck at the bottom
  window.scrollTo(0, 0);
  // Force a fresh render on return (data may have changed while viewing detail).
  _lastSessionsCacheKey = '';
  // Restart dashboard polling
  fetchSessions();
  _dashboardPollTimer = setInterval(fetchSessions, POLL_INTERVAL);
}

function renderTimelineEntry(entry) {
  const iconClass = entry.kind;
  const iconChar = entry.kind === 'user' ? '\u{1f464}' : entry.kind === 'agent' ? '\u{1f916}' : entry.kind === 'thought' ? '\u25CB' : entry.kind === 'status' ? '\u26a0' : '\u2699';

  let headerText = '';
  if (entry.kind === 'user') {
    headerText = `<span class="tl-author">${escapeHtml(entry.author || 'User')}</span>`;
  } else if (entry.kind === 'agent') {
    headerText = '<span class="tl-author">Agent</span>';
  }
  headerText += ` <span title="${escapeHtml(exactTime(entry.ts))}">${toolTimeAgo(entry.ts)}</span>`;

  const content = entry.content || '';
  const needsTruncate = content.length > 500;
  const truncClass = needsTruncate ? ' truncated' : '';

  return `<div class="tl-entry">
    <div class="tl-icon ${iconClass}">${iconChar}</div>
    <div class="tl-content">
      <div class="tl-header">${headerText}</div>
      <div class="tl-text${truncClass}">${escapeHtml(content)}</div>
      ${needsTruncate ? '<button class="tl-expand">Show more</button>' : ''}
    </div>
  </div>`;
}

const TOOL_DETAIL_TRUNCATE = 160;

function renderToolCallLine(label, result, fullLabel) {
  // Render a single tool call line with a unified expand toggle.
  // fullLabel is shown inside the expand panel when the detail was truncated.
  const hasExpandable = fullLabel || result;
  let html = '<div class="tool-call-group">';
  html += '<div class="tool-line">\u2699 ' + escapeHtml(label);
  if (hasExpandable) {
    html += ' <button class="tool-result-toggle" aria-expanded="false">\u25b6 expand</button>';
  }
  html += '</div>';
  if (hasExpandable) {
    html += '<div class="tool-result-line" style="display:none">';
    if (fullLabel) {
      html += '<div class="tool-full-command">' + escapeHtml(fullLabel) + '</div>';
    }
    if (result) {
      if (fullLabel) html += '<div class="tool-result-separator"></div>';
      html += escapeHtml(result);
    }
    html += '</div>';
  }
  html += '</div>';
  return html;
}

function renderToolGroup(items, isLast) {
  // Separate tool calls from results
  const calls = items.filter(t => t.kind === 'tool');
  const callCount = calls.length;

  // Build pairs: tool call + its result (if any)
  const pairs = [];
  for (let j = 0; j < items.length; j++) {
    const item = items[j];
    if (item.kind === 'tool') {
      const detail = item.tool_detail || '';
      const truncated = detail.length > TOOL_DETAIL_TRUNCATE ? detail.substring(0, TOOL_DETAIL_TRUNCATE) : detail;
      const label = item.tool_name + (truncated ? ': ' + truncated : '');
      const fullLabel = truncated !== detail
        ? item.tool_name + ': ' + detail
        : '';
      let result = null;
      if (j + 1 < items.length && items[j + 1].kind === 'tool_result') {
        const raw = items[j + 1].content || '';
        result = raw.length > 2000 ? raw.substring(0, 1997) + '...' : raw;
        j++;
      }
      pairs.push({ label, result, fullLabel });
    } else if (item.kind === 'tool_result') {
      // Orphan result (no preceding tool call)
      const raw = item.content || '';
      const result = raw.length > 2000 ? raw.substring(0, 1997) + '...' : raw;
      pairs.push({ label: 'Result', result });
    }
  }

  // Render: collapse if many calls, but always expand the last group
  const collapsed = callCount > 3 && !isLast;

  let html = '';
  let fullHtml = '';
  for (let k = 0; k < pairs.length; k++) {
    const line = renderToolCallLine(pairs[k].label, pairs[k].result, pairs[k].fullLabel);
    fullHtml += line;
    if (!collapsed || k < 3) {
      html += line;
    }
  }

  const expandBtn = collapsed
    ? `<button class="tl-expand">Show all ${callCount} tool calls</button>`
    : '';

  return `<div class="tl-entry">
    <div class="tl-icon tool">\u2699</div>
    <div class="tl-content">
      <div class="tl-header"><span>${callCount} tool call${callCount > 1 ? 's' : ''}</span> <span title="${escapeHtml(exactTime(items[0].ts))}">${toolTimeAgo(items[0].ts)}</span></div>
      <div class="tl-text tool-text">${collapsed ? html : fullHtml}</div>
      ${collapsed ? '<div class="tl-text tool-text-full" style="display:none">' + fullHtml + '</div>' : ''}
      ${expandBtn}
    </div>
  </div>`;
}

// --- Init ---

let _dashboardPollTimer = null;

document.getElementById('filter-user').addEventListener('change', () => {
  const val = document.getElementById('filter-user').value;
  // Keep URL hash in sync with user filter
  if (val) {
    history.replaceState(null, '', '#' + encodeURIComponent(val));
  } else {
    history.replaceState(null, '', window.location.pathname);
  }
  fetchSessions();
});
document.getElementById('filter-status').addEventListener('change', fetchSessions);
document.getElementById('filter-sort').addEventListener('change', fetchSessions);

// Debounce the search input to avoid firing a request on every keystroke.
let _searchDebounceTimer = null;
document.getElementById('filter-search').addEventListener('input', () => {
  clearTimeout(_searchDebounceTimer);
  _searchDebounceTimer = setTimeout(fetchSessions, SEARCH_DEBOUNCE_MS);
});
document.getElementById('detail-back').addEventListener('click', e => { e.preventDefault(); navigateToDashboard(); });

// Delegate click on session cards
document.getElementById('dashboard-content').addEventListener('click', e => {
  const card = e.target.closest('.session-card');
  if (!card) return;
  // Don't intercept link clicks
  if (e.target.closest('a')) return;
  // Extract session name from the card's first text node
  const nameEl = card.querySelector('.session-name');
  if (nameEl) {
    const name = nameEl.textContent.trim().split(/\s+/)[0];
    if (name) navigateToSession(name);
  }
});

// Escape key: return to dashboard from detail view
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && document.getElementById('detail-page').style.display !== 'none') {
    navigateToDashboard();
  }
});

// Browser back/forward button support
window.addEventListener('popstate', e => {
  if (e.state && e.state.session) {
    initDetailPage(e.state.session);
    if (_dashboardPollTimer) { clearInterval(_dashboardPollTimer); _dashboardPollTimer = null; }
  } else {
    applyHashUser();
    showDashboard();
  }
});

// Pre-select user from URL hash (e.g., localhost:8080/#alice)
function applyHashUser() {
  const hash = decodeURIComponent(window.location.hash.slice(1));
  if (!hash) return;
  const userSelect = document.getElementById('filter-user');
  // Add the option if it doesn't exist yet (dropdown is populated later from API)
  const existingOptions = new Set(Array.from(userSelect.options).map(o => o.value));
  if (!existingOptions.has(hash)) {
    const opt = document.createElement('option');
    opt.value = hash;
    opt.textContent = hash;
    userSelect.appendChild(opt);
  }
  userSelect.value = hash;
}

window.addEventListener('hashchange', () => {
  applyHashUser();
  fetchSessions();
});

// Route on initial load
const sessionMatch = window.location.pathname.match(/^\/session\/([^/]+)/);
if (sessionMatch) {
  initDetailPage(decodeURIComponent(sessionMatch[1]));
} else {
  applyHashUser();
  fetchSessions();
  _dashboardPollTimer = setInterval(fetchSessions, POLL_INTERVAL);
}
