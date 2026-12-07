/* SprintOps AI — Frontend Application Logic (Vanilla JS) */
const API = ['127.0.0.1', 'localhost'].includes(location.hostname) && location.port === '8000' ? '' : 'http://127.0.0.1:8000';

let token = sessionStorage.getItem('token');
let user = null;
let projects = [];
let project = null;
let lastArch = null;
let lastArchSpec = '';
let lastSrs = null;
let lastArchId = null;
let lastArchStatus = null;
let archTab = 'overview';
let loadedTasks = [];
let loadedAlerts = [];
let loadedPrs = [];
let loadedRisk = null;
let loadedAgents = [];
let loadedAlloc = null;
let loadedActivity = [];
let lastReleaseId = null;
let agentTimer = null;
let currentView = 'overview';
let allocRoleFilter = 'ALL';
let allocTypeFilter = 'ALL';
let searchQuery = '';
let selectedUploadFile = null;

const $ = id => document.getElementById(id);

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'onclick') e.onclick = v;
    else if (k === 'onchange') e.onchange = v;
    else if (v !== undefined && v !== null) e.setAttribute(k, v);
  }
  for (const kid of kids) {
    if (kid === null || kid === undefined || kid === false) continue;
    e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return e;
}

function say(boxId, text, cls = 'info') {
  const box = $(boxId);
  if (!box) return;
  if (!text) { box.replaceChildren(); return; }
  box.replaceChildren(el('div', { class: 'msg ' + cls }, text));
}

function toast(message, kind = 'ok') {
  const stack = $('toastStack');
  if (!stack) return;
  const item = el('div', { class: 'toast ' + kind },
    el('span', {}, message),
    el('button', { class: 'btn-subtle btn-sm', type: 'button', onclick: () => item.remove() }, '✕')
  );
  stack.append(item);
  setTimeout(() => { if (item.parentNode) item.remove(); }, 4200);
}

/* ---------- Theme ---------- */
function setTheme(theme) {
  const next = theme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  document.querySelectorAll('.theme-toggle-btn').forEach(btn => {
    btn.textContent = next === 'dark' ? 'Light' : 'Dark';
    btn.setAttribute('aria-label', 'Switch to ' + (next === 'dark' ? 'light' : 'dark') + ' theme');
  });
  try { localStorage.setItem('sprintops-theme', next); } catch (e) {}
}
try { setTheme(localStorage.getItem('sprintops-theme') === 'light' ? 'light' : 'dark'); } catch (e) { setTheme('dark'); }
document.querySelectorAll('.theme-toggle-btn').forEach(btn => {
  btn.onclick = () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
});

/* ---------- API Helper ---------- */
async function api(path, opts = {}) {
  const sendAuth = opts.auth !== false;
  delete opts.auth;
  opts.headers = { ...(opts.headers || {}), ...(sendAuth && token ? { Authorization: 'Bearer ' + token } : {}) };
  let r;
  try { r = await fetch(API + path, opts); }
  catch (e) { throw new Error('Cannot reach backend at http://127.0.0.1:8000. Run python server.py and refresh.'); }
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) {
    if (r.status === 401 && token && sendAuth) doLogout();
    const detail = data && data.detail;
    const message = Array.isArray(detail)
      ? detail.map(item => typeof item === 'string' ? item : (item.msg || JSON.stringify(item))).join('; ')
      : (typeof detail === 'string' ? detail : (detail ? JSON.stringify(detail) : 'Request failed (' + r.status + ')'));
    throw new Error(message);
  }
  return data;
}

/* ---------- Modal Helper ---------- */
function openModal(title, bodyNode, footerButtons = []) {
  $('modalTitle').textContent = title;
  $('modalBody').replaceChildren(bodyNode);
  const foot = $('modalFooter');
  foot.replaceChildren();
  for (const btn of footerButtons) foot.append(btn);
  $('modalBackdrop').classList.remove('hide');
}
function closeModal() {
  $('modalBackdrop').classList.add('hide');
  $('modalBody').replaceChildren();
  $('modalFooter').replaceChildren();
}
$('modalCloseBtn').onclick = closeModal;
$('modalBackdrop').onclick = e => { if (e.target === $('modalBackdrop')) closeModal(); };
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !$('modalBackdrop').classList.contains('hide')) closeModal(); });

function confirmDialog(title, message, confirmLabel, confirmCls, onConfirm) {
  const body = el('p', { style: 'margin:0;color:var(--text-secondary);line-height:1.6' }, message);
  const cancelBtn = el('button', { class: 'btn-ghost', type: 'button', onclick: closeModal }, 'Cancel');
  const okBtn = el('button', {
    class: confirmCls || 'btn-primary', type: 'button',
    onclick: async () => { okBtn.disabled = true; try { await onConfirm(); closeModal(); } finally { okBtn.disabled = false; } }
  }, confirmLabel);
  openModal(title, body, [cancelBtn, okBtn]);
}

/* ---------- Navigation & Shell ---------- */
const VIEW_TITLES = {
  overview: 'Overview',
  projects: 'Projects & Team',
  tasks: 'My Tasks',
  'ai-workspace': 'AI Workspace',
  architecture: 'Architecture Viewer',
  allocation: 'Task Breakdown & Allocation',
  matching: 'Skill-Graph Matching',
  kanban: 'Kanban Board',
  risk: 'Predictive Risk Radar',
  agents: 'AI Agents & Health',
  release: 'Release Notes',
  skills: 'My Skills & Directory',
  settings: 'Settings & Administration',
};

function switchView(view) {
  currentView = view;
  document.querySelectorAll('.view').forEach(sec => sec.classList.toggle('hide', sec.id !== 'view-' + view));
  document.querySelectorAll('.nav-item[data-view]').forEach(btn => btn.classList.toggle('active', btn.dataset.view === view));
  $('viewTitle').textContent = VIEW_TITLES[view] || 'SprintOps AI';
  $('sidebar').classList.remove('mobile-open');
  $('sidebarOverlay').classList.remove('open');
  if (view === 'agents') loadHealth();
}

document.querySelectorAll('.nav-item[data-view]').forEach(btn => {
  btn.onclick = () => switchView(btn.dataset.view);
});
document.addEventListener('click', e => {
  const gotoBtn = e.target.closest('[data-goto]');
  if (gotoBtn) switchView(gotoBtn.dataset.goto);
});

$('collapseSidebarBtn').onclick = () => $('sidebar').classList.toggle('collapsed');
$('mobileMenuBtn').onclick = () => {
  $('sidebar').classList.add('mobile-open');
  $('sidebarOverlay').classList.add('open');
};
$('sidebarOverlay').onclick = () => {
  $('sidebar').classList.remove('mobile-open');
  $('sidebarOverlay').classList.remove('open');
};

$('globalSearch').oninput = e => {
  searchQuery = (e.target.value || '').trim().toLowerCase();
  renderProjectsList();
  renderMyTasks();
  renderTaskAllocationTable();
  renderBoard(loadedTasks);
};

$('notifBtn').onclick = () => {
  const openAlerts = loadedAlerts.filter(a => a.status === 'open').length;
  const unassigned = loadedTasks.filter(t => !t.assigned_to).length;
  if (openAlerts > 0) switchView('risk');
  else if (unassigned > 0) switchView('allocation');
  else toast('All clear — no open risk alerts or unassigned tasks.', 'ok');
};

/* ---------- Authentication ---------- */
function showAuth(which) {
  const registering = which === 'reg';
  $('loginForm').classList.toggle('hide', registering);
  $('regForm').classList.toggle('hide', !registering);
  $('tabLogin').setAttribute('aria-selected', String(!registering));
  $('tabReg').setAttribute('aria-selected', String(registering));
  $('authTitle').textContent = registering ? 'Create account' : 'Sign in';
  $('authSubtitle').textContent = registering ? 'Set up your team workspace account.' : 'Access your SprintOps AI workspace.';
  $('authMsg').replaceChildren();
}
function setAuthBusy(formId, busy, labelId, idleLabel, busyLabel) {
  const form = $(formId), button = form.querySelector('button[type="submit"]');
  button.disabled = busy;
  $(labelId).textContent = busy ? busyLabel : idleLabel;
}
$('tabLogin').onclick = () => showAuth('login');
$('tabReg').onclick = () => showAuth('reg');
$('authView').querySelectorAll('[data-password]').forEach(button => {
  button.onclick = () => {
    const input = $(button.dataset.password), reveal = input.type === 'password';
    input.type = reveal ? 'text' : 'password';
    button.textContent = reveal ? 'Hide' : 'Show';
  };
});

$('regForm').onsubmit = async e => {
  e.preventDefault();
  if ($('rPass').value !== $('rConfirm').value) {
    say('authMsg', 'Password confirmation does not match.', 'err');
    $('rConfirm').focus();
    return;
  }
  setAuthBusy('regForm', true, 'registerButtonLabel', 'Create account', 'Creating account...');
  say('authMsg', 'Creating your account...', 'warn');
  try {
    const d = await api('/api/auth/register', {
      auth: false, method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        full_name: $('rName').value, username: $('rUser').value, email: $('rEmail').value,
        password: $('rPass').value, role: $('rRole').value, expertise: $('rExp').value,
      }),
    });
    $('regForm').reset();
    showAuth('login');
    $('lUser').value = d.username;
    say('authMsg', 'Account created. Sign in with your username or email.', 'ok');
    $('lPass').focus();
  } catch (err) {
    say('authMsg', err.message, 'err');
  } finally {
    setAuthBusy('regForm', false, 'registerButtonLabel', 'Create account', 'Creating account...');
  }
};

$('loginForm').onsubmit = async e => {
  e.preventDefault();
  setAuthBusy('loginForm', true, 'loginButtonLabel', 'Sign in', 'Signing in...');
  say('authMsg', 'Verifying credentials...', 'warn');
  try {
    const d = await api('/api/auth/login', {
      auth: false, method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: $('lUser').value, password: $('lPass').value }),
    });
    token = d.token;
    sessionStorage.setItem('token', token);
    $('lPass').value = '';
    await boot();
  } catch (err) {
    say('authMsg', err.message, 'err');
  } finally {
    setAuthBusy('loginForm', false, 'loginButtonLabel', 'Sign in', 'Signing in...');
  }
};

async function doLogout() {
  try { if (token) await fetch(API + '/api/auth/logout', { method: 'POST', headers: { Authorization: 'Bearer ' + token } }); } catch (e) {}
  token = null; user = null; project = null; projects = [];
  sessionStorage.removeItem('token');
  $('appView').classList.add('hide');
  $('authView').classList.remove('hide');
}
$('logoutBtn').onclick = doLogout;

function isManager() { return user && ['project_manager', 'admin'].includes(user.role); }

async function boot() {
  if (!token) return;
  try { user = await api('/api/auth/me'); }
  catch (e) {
    token = null; user = null; sessionStorage.removeItem('token');
    $('appView').classList.add('hide'); $('authView').classList.remove('hide');
    say('authMsg', 'Session expired. Please sign in again.', 'err');
    return false;
  }
  $('authView').classList.add('hide');
  $('appView').classList.remove('hide');

  $('userAvatar').textContent = (user.avatar_initials || user.username.slice(0, 2)).toUpperCase();
  $('whoName').textContent = user.full_name || user.username;
  $('whoRole').textContent = user.role.replace('_', ' ');

  const mgr = isManager();
  const canSkill = ['developer', 'qa_tester', 'admin'].includes(user.role);
  document.querySelectorAll('.mgr-only').forEach(node => node.classList.toggle('hide', !mgr));
  document.querySelectorAll('.skill-only').forEach(node => node.classList.toggle('hide', !canSkill));
  $('adminCard').classList.toggle('hide', user.role !== 'admin');

  switchView(currentView);
  try {
    await loadProjects();
    if (project) await refreshProject();
    else renderEmptyProjectViews();
    await Promise.all([loadDb(), loadProfile(), loadDevelopers(), loadHealth()]);
    if (user.role === 'admin') await loadUsers();
    $('appMsg').replaceChildren();
  } catch (e) {
    say('appMsg', 'Workspace finished signing in with partial data: ' + e.message, 'err');
  }
  return true;
}

function renderEmptyProjectViews() {
  loadedTasks = []; loadedAlerts = []; loadedPrs = []; loadedRisk = null; loadedAgents = []; loadedAlloc = null; loadedActivity = [];
  renderOverview();
  renderArch();
  renderTaskAllocationTable();
  renderBoard([]);
  fillTaskSelectors([]);
  renderRisk([], [], null);
  renderAgents([]);
  renderMyTasks();
}

/* ---------- Projects & Team ---------- */
async function loadProjects() {
  projects = await api('/api/projects');
  if (project) project = projects.find(p => p.id === project.id) || null;
  if (!project && projects.length) project = projects[0];

  const sel = $('projectSelect');
  sel.replaceChildren();
  if (!projects.length) {
    sel.append(el('option', { value: '' }, 'No projects'));
    sel.disabled = true;
  } else {
    sel.disabled = false;
    for (const p of projects) sel.append(el('option', { value: p.id }, p.name));
    sel.value = String(project.id);
  }
  renderProjectsList();
}

$('projectSelect').onchange = async () => {
  const id = Number($('projectSelect').value);
  const found = projects.find(p => p.id === id);
  if (found) await selectProject(found);
};

function renderProjectsList() {
  const box = $('projList');
  box.replaceChildren();
  const list = projects.filter(p => !searchQuery || p.name.toLowerCase().includes(searchQuery) || (p.description || '').toLowerCase().includes(searchQuery));
  if (!list.length) {
    box.append(el('div', { class: 'empty-state', style: 'grid-column:1/-1' },
      el('h3', {}, 'No projects available'),
      el('p', {}, isManager() ? 'Create your first project using the panel on the left.' : 'Ask your project manager to add you to a project team.')));
    return;
  }
  for (const p of list) {
    const total = p.task_count || 0;
    const done = p.done_count || 0;
    const pct = total ? Math.round((done / total) * 100) : 0;
    const card = el('div', { class: 'project-card' + (project && project.id === p.id ? ' selected' : ''), onclick: () => selectProject(p) },
      el('div', { class: 'row-between' },
        el('strong', { style: 'font-size:15px' }, p.name),
        el('span', { class: 'badge ' + (p.open_risk_count ? 'badge-danger' : 'badge-ok') },
          p.open_risk_count ? p.open_risk_count + ' risk alert' : 'On track')),
      el('p', { class: 'muted', style: 'margin:0' }, p.description || 'No description provided.'),
      el('div', { class: 'progress-track' }, el('div', { class: 'progress-fill ok', style: 'width:' + pct + '%' })),
      el('div', { class: 'row-between muted' },
        el('span', {}, (p.sprint_name || 'No sprint') + ' · ' + done + '/' + total + ' tasks (' + pct + '%)'),
        el('span', {}, (p.member_count || 1) + ' members · @' + p.owner))
    );
    box.append(card);
  }
}

async function selectProject(p) {
  project = p;
  lastSrs = null; lastArch = null; lastArchSpec = ''; lastArchId = null; lastArchStatus = null;
  if ($('projectSelect')) $('projectSelect').value = String(p.id);
  renderProjectsList();
  await refreshProject();
}

$('projForm').onsubmit = async e => {
  e.preventDefault();
  try {
    const p = await api('/api/projects', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: $('pName').value, description: $('pDesc').value }),
    });
    $('pName').value = ''; $('pDesc').value = '';
    project = { id: p.id, name: p.name };
    toast('Project "' + p.name + '" created.', 'ok');
    await loadProjects();
    await refreshProject();
    await loadDb();
  } catch (err) { toast(err.message, 'err'); }
};

async function loadProjectMembers() {
  if (!project || !isManager()) return;
  try {
    const rows = await api('/api/projects/' + project.id + '/members');
    const box = $('memberBox');
    box.replaceChildren();
    if (!rows.length) { box.append(el('div', { class: 'muted' }, 'No members added yet.')); return; }
    for (const row of rows) {
      box.append(el('div', { class: 'row-between', style: 'padding:8px 10px;border:1px solid var(--border);border-radius:var(--radius-sm);background:var(--bg-elevated)' },
        el('div', {}, el('strong', { style: 'font-size:13px' }, row.full_name), el('span', { class: 'muted', style: 'margin-left:6px' }, '@' + row.username)),
        el('span', { class: 'badge' }, row.role.replace('_', ' '))
      ));
    }
  } catch (err) { say('memberMsg', err.message, 'err'); }
}

$('memberForm').onsubmit = async e => {
  e.preventDefault();
  if (!project) return;
  try {
    await api('/api/projects/' + project.id + '/members', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: $('memberUsername').value }),
    });
    $('memberUsername').value = '';
    say('memberMsg', 'Team member added to project.', 'ok');
    await loadProjectMembers();
    await loadProjects();
  } catch (err) { say('memberMsg', err.message, 'err'); }
};

/* ---------- Refresh Project Data ---------- */
async function refreshProject() {
  if (!project) return;
  await loadArchitecture();
  if (isManager()) await loadProjectMembers();

  const [tasks, alerts, prs, risk, alloc, activity] = await Promise.all([
    api('/api/projects/' + project.id + '/tasks'),
    api('/api/projects/' + project.id + '/risk-alerts'),
    api('/api/projects/' + project.id + '/pull-requests'),
    api('/api/projects/' + project.id + '/risk/latest'),
    api('/api/projects/' + project.id + '/allocation-summary'),
    api('/api/projects/' + project.id + '/activity'),
  ]);
  loadedTasks = tasks;
  loadedAlerts = alerts;
  loadedPrs = prs;
  loadedRisk = risk;
  loadedAlloc = alloc;
  loadedActivity = activity;

  updateNavBadges();
  renderOverview();
  renderMyTasks();
  renderAllocSummary();
  renderTaskAllocationTable();
  renderBoard(tasks);
  fillTaskSelectors(tasks);
  renderRisk(alerts, prs, risk);
  await pollAgents();
}

function updateNavBadges() {
  const openAlerts = loadedAlerts.filter(a => a.status === 'open').length;
  const unassigned = loadedTasks.filter(t => !t.assigned_to).length;
  $('navRiskBadge').textContent = String(openAlerts);
  $('navRiskBadge').classList.toggle('hide', openAlerts === 0);
  $('navUnassignedBadge').textContent = String(unassigned);
  $('navUnassignedBadge').classList.toggle('hide', unassigned === 0);
  $('notifDot').classList.toggle('hide', openAlerts === 0 && unassigned === 0);
}

/* ---------- Overview Dashboard ---------- */
function renderOverview() {
  const totalProjects = projects.length;
  const activeSprints = projects.filter(p => p.sprint_name).length;
  const totalTasks = loadedTasks.length;
  const doneTasks = loadedTasks.filter(t => t.status === 'done').length;
  const pendingTasks = totalTasks - doneTasks;
  const openRisks = loadedAlerts.filter(a => a.status === 'open').length;

  const kpis = [
    ['Total Projects', totalProjects, 'Workspace scope', 'accent'],
    ['Active Sprints', activeSprints, project && project.sprint_name ? project.sprint_name : 'No active sprint', 'accent'],
    ['Total Tasks', totalTasks, project ? project.name : 'Select project', ''],
    ['Completed', doneTasks, totalTasks ? Math.round((doneTasks / totalTasks) * 100) + '% done' : '0% done', 'ok'],
    ['Pending Tasks', pendingTasks, 'In backlog & active flow', pendingTasks ? 'warn' : 'ok'],
    ['High-Risk Alerts', openRisks, openRisks ? 'Requires attention' : 'Healthy', openRisks ? 'danger' : 'ok'],
  ];
  const kpiGrid = $('kpiGrid');
  kpiGrid.replaceChildren();
  for (const [label, val, sub, dot] of kpis) {
    kpiGrid.append(el('div', { class: 'kpi-card' },
      el('div', { class: 'kpi-head' },
        el('div', { class: 'kpi-label' }, label),
        el('span', { class: 'kpi-dot ' + dot })),
      el('div', { class: 'kpi-value', style: label === 'High-Risk Alerts' && openRisks ? 'color:var(--danger-text)' : '' }, val),
      el('div', { class: 'kpi-sub' }, sub)
    ));
  }

  // Project Overview Card
  const ovProj = $('ovProjectBody');
  ovProj.replaceChildren();
  if (!project) {
    $('ovProjectSub').textContent = 'No project selected.';
    ovProj.append(el('div', { class: 'empty-state' }, el('h3', {}, 'Select or create a project'),
      el('p', {}, 'Start by creating a project and generating a sprint plan in AI Workspace.')));
  } else {
    $('ovProjectSub').textContent = project.name + (project.sprint_name ? ' · ' + project.sprint_name : '');
    const pct = totalTasks ? Math.round((doneTasks / totalTasks) * 100) : 0;
    const totalPts = loadedTasks.reduce((acc, t) => acc + (t.story_points || 0), 0);
    const donePts = loadedTasks.filter(t => t.status === 'done').reduce((acc, t) => acc + (t.story_points || 0), 0);
    ovProj.append(
      el('div', { class: 'row-between', style: 'margin-bottom:8px' },
        el('span', { class: 'secondary' }, 'Sprint Completion'),
        el('strong', {}, doneTasks + ' / ' + totalTasks + ' tasks (' + pct + '%)')),
      el('div', { class: 'progress-track', style: 'margin-bottom:14px' }, el('div', { class: 'progress-fill ok', style: 'width:' + pct + '%' })),
      el('div', { class: 'grid-3', style: 'gap:10px' },
        el('div', { class: 'kpi-card' }, el('div', { class: 'kpi-label' }, 'Story Points'), el('div', { style: 'font-size:18px;font-weight:600;margin-top:2px' }, donePts + ' / ' + totalPts)),
        el('div', { class: 'kpi-card' }, el('div', { class: 'kpi-label' }, 'In Progress'), el('div', { style: 'font-size:18px;font-weight:600;margin-top:2px' }, loadedTasks.filter(t => t.status === 'in_progress').length)),
        el('div', { class: 'kpi-card' }, el('div', { class: 'kpi-label' }, 'In Review'), el('div', { style: 'font-size:18px;font-weight:600;margin-top:2px' }, loadedTasks.filter(t => t.status === 'in_review').length))
      )
    );
  }

  // Risk Overview Card
  const ovRisk = $('ovRiskBody');
  ovRisk.replaceChildren();
  if (!loadedRisk) {
    ovRisk.append(el('div', { class: 'muted' }, 'No risk assessment generated yet. Approve an architecture to calculate baseline sprint risk.'));
  } else {
    const sev = riskSeverity(loadedRisk.risk_score);
    ovRisk.append(
      el('div', { class: 'row-between', style: 'margin-bottom:10px' },
        el('div', { class: 'row' },
          el('span', { style: 'font-size:28px;font-weight:700;color:' + sev.color }, loadedRisk.risk_score + '%'),
          el('span', { class: 'badge ' + sev.badge }, sev.label)),
        el('span', { class: 'muted' }, loadedRisk.factors.stalled_pr_count + ' stalled PR · ' + loadedRisk.factors.days_remaining + 'd left')),
      el('div', { class: 'progress-track', style: 'margin-bottom:10px' },
        el('div', { class: 'progress-fill ' + sev.fill, style: 'width:' + loadedRisk.risk_score + '%' })),
      el('div', { class: 'muted' }, loadedRisk.recommendation || 'Sprint risk within monitored threshold.')
    );
  }

  // Allocation Overview Card
  const ovAlloc = $('ovAllocBody');
  ovAlloc.replaceChildren();
  if (!loadedAlloc || !loadedAlloc.total_tasks) {
    ovAlloc.append(el('div', { class: 'muted' }, 'No sprint tasks allocated yet.'));
  } else {
    ovAlloc.append(
      el('div', { class: 'row', style: 'margin-bottom:12px' },
        el('span', { class: 'badge badge-ai' }, 'AI Assigned: ' + loadedAlloc.ai_assigned_count),
        el('span', { class: 'badge badge-manual' }, 'Manual Override: ' + loadedAlloc.manually_assigned_count),
        el('span', { class: 'badge badge-unassigned' }, 'Unassigned: ' + loadedAlloc.unassigned_count)
      )
    );
    const dist = loadedAlloc.developer_distribution || [];
    if (!dist.length) {
      ovAlloc.append(el('div', { class: 'muted' }, 'All tasks are currently unassigned. Add available developers to the project team.'));
    } else {
      for (const d of dist.slice(0, 5)) {
        ovAlloc.append(el('div', { class: 'row-between', style: 'padding:7px 0;border-bottom:1px solid var(--border);font-size:13px' },
          el('span', {}, el('strong', {}, d.full_name), el('span', { class: 'muted', style: 'margin-left:6px' }, '@' + d.username)),
          el('span', { class: 'muted' }, d.assigned_tasks + ' tasks · ' + d.assigned_points + ' pts' + (d.avg_compatibility != null ? ' · ' + d.avg_compatibility + '% avg fit' : ''))
        ));
      }
    }
  }

  // Recent Activity Card
  const ovAct = $('ovActivityBody');
  ovAct.replaceChildren();
  if (!loadedActivity.length) {
    ovAct.append(el('div', { class: 'muted' }, 'No recorded activity yet for this project.'));
  } else {
    for (const act of loadedActivity.slice(0, 8)) {
      ovAct.append(el('div', { class: 'activity-item' },
        el('div', {},
          el('strong', { style: 'font-size:12.5px' }, act.subject),
          el('div', { class: 'muted' }, act.details + ' · by @' + act.actor)),
        el('span', { class: 'muted mono', style: 'font-size:11px;flex-shrink:0' }, (act.created_at || '').slice(0, 16).replace('T', ' '))
      ));
    }
  }
}

/* ---------- My Tasks View ---------- */
function renderMyTasks() {
  const box = $('myTasksBody');
  box.replaceChildren();
  $('myTasksHeading').textContent = isManager() ? 'Project Tasks' : 'My Assigned Tasks';
  $('myTasksSub').textContent = isManager()
    ? 'All tasks in the active project. Review statuses, bug reports, and assignments.'
    : 'Tasks assigned to your account, including AI compatibility rationale and acceptance criteria.';
  const list = loadedTasks.filter(t => !searchQuery || t.title.toLowerCase().includes(searchQuery) || (t.role || '').toLowerCase().includes(searchQuery));
  if (!list.length) {
    box.append(el('div', { class: 'empty-state' },
      el('h3', {}, 'No tasks found'),
      el('p', {}, isManager() ? 'Generate and approve an architecture in AI Workspace to create sprint tasks.' : 'No tasks are assigned to you in this project yet.')));
    return;
  }
  const table = el('table', { class: 'data-table' },
    el('thead', {}, el('tr', {}, ...['#', 'Task', 'Category', 'Pts', 'Status', 'Assignment', 'Assignee', 'Actions'].map(h => el('th', {}, h)))),
    el('tbody', {})
  );
  const tbody = table.querySelector('tbody');
  for (const t of list) {
    const actions = el('div', { class: 'row' },
      el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => openTaskModal(t) }, 'Details / Edit'),
      el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => openBugModal(t) }, 'Report Bug')
    );
    tbody.append(el('tr', {},
      el('td', { class: 'mono muted' }, '#' + t.id),
      el('td', {}, el('strong', {}, t.title), el('div', { class: 'muted' }, t.assignment_explanation || t.acceptance_criteria || '')),
      el('td', {}, roleBadge(t.role)),
      el('td', { class: 'mono' }, t.story_points),
      el('td', {}, el('span', { class: 'badge' }, statusLabel(t.status))),
      el('td', {}, assignmentBadge(t)),
      el('td', {}, avatarChip(t.assignee)),
      el('td', {}, actions)
    ));
  }
  box.append(el('div', { class: 'table-wrap' }, table));
}

/* ---------- Badges & Visual Helpers ---------- */
function avatarChip(username) {
  if (!username) return el('span', { class: 'muted' }, 'Unassigned');
  const initials = username.replace(/[^a-zA-Z0-9]/g, '').slice(0, 2) || username.slice(0, 2);
  return el('span', { class: 'assignee-chip' },
    el('span', { class: 'mini-avatar', 'aria-hidden': 'true' }, initials),
    el('span', {}, '@' + username));
}
function methodBadge(method) {
  const m = String(method || 'GET').toUpperCase();
  const cls = m === 'GET' ? 'method-get' : m === 'POST' ? 'method-post' : m === 'DELETE' ? 'method-delete' : 'method-put';
  return el('span', { class: 'method-pill ' + cls }, m);
}
function riskGaugeSvg(score, sev) {
  const r = 44, circ = 2 * Math.PI * r;
  const pct = Math.max(0, Math.min(100, Number(score) || 0));
  const offset = circ - (pct / 100) * circ;
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 112 112');
  svg.setAttribute('class', 'risk-gauge-svg');
  const track = document.createElementNS(svg.namespaceURI, 'circle');
  track.setAttribute('cx', '56'); track.setAttribute('cy', '56'); track.setAttribute('r', String(r));
  track.setAttribute('class', 'risk-gauge-track');
  const arc = document.createElementNS(svg.namespaceURI, 'circle');
  arc.setAttribute('cx', '56'); arc.setAttribute('cy', '56'); arc.setAttribute('r', String(r));
  arc.setAttribute('class', 'risk-gauge-arc');
  arc.setAttribute('stroke', sev.color);
  arc.setAttribute('stroke-dasharray', String(circ));
  arc.setAttribute('stroke-dashoffset', String(offset));
  svg.append(track, arc);
  return el('div', { class: 'risk-gauge-wrap' },
    svg,
    el('div', { class: 'risk-gauge-center' },
      el('div', { class: 'risk-score-num', style: 'font-size:26px;color:' + sev.color }, pct + '%'),
      el('span', { class: 'muted', style: 'font-size:10.5px;margin-top:2px' }, sev.label)));
}
function roleBadge(role) {
  const cls = role === 'Frontend' ? 'badge-role-frontend' : role === 'QA' ? 'badge-role-qa' : 'badge-role-backend';
  return el('span', { class: 'badge ' + cls }, role);
}
function assignmentBadge(t) {
  if (!t.assigned_to || t.assignment_type === 'unassigned') return el('span', { class: 'badge badge-unassigned' }, 'Unassigned');
  if (t.assignment_type === 'ai_assigned' && !t.manual_override) return el('span', { class: 'badge badge-ai' }, 'AI Assigned');
  return el('span', { class: 'badge badge-manual' }, 'Manually Assigned');
}
function statusLabel(s) {
  return ({ todo: 'To Do', in_progress: 'In Progress', in_review: 'In Review', done: 'Done' })[s] || s;
}

/* ---------- AI Workspace & Drag-and-Drop Upload (FR1 / FR10) ---------- */
function updateFilePreview(file) {
  selectedUploadFile = file || null;
  const box = $('filePreview');
  box.replaceChildren();
  if (!selectedUploadFile) { box.classList.add('hide'); return; }
  box.classList.remove('hide');
  const kb = Math.max(1, Math.round(selectedUploadFile.size / 1024));
  box.append(el('div', { class: 'file-pill', onclick: e => e.stopPropagation() },
    el('span', { class: 'mono' }, selectedUploadFile.name + ' (' + kb + ' KB)'),
    el('button', {
      class: 'btn-subtle btn-sm', type: 'button',
      onclick: e => { e.stopPropagation(); $('gFile').value = ''; updateFilePreview(null); }
    }, 'Remove')
  ));
}

const dz = $('dropzone');
dz.onclick = () => $('gFile').click();
dz.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); $('gFile').click(); } };
dz.ondragover = e => { e.preventDefault(); dz.classList.add('dragover'); };
dz.ondragleave = () => dz.classList.remove('dragover');
dz.ondrop = e => {
  e.preventDefault(); dz.classList.remove('dragover');
  if (e.dataTransfer.files && e.dataTransfer.files[0]) {
    $('gFile').files = e.dataTransfer.files;
    updateFilePreview(e.dataTransfer.files[0]);
  }
};
$('gFile').onchange = () => updateFilePreview($('gFile').files[0]);

$('loadExampleBtn').onclick = () => {
  $('gText').value = 'Customers can register and sign in, browse and search active products, and place orders only for in-stock items. Take card payments through a hosted payment provider; store the amount in minor currency units and keep only the provider reference, never card numbers. Customers may view only their own orders. Staff can update order and delivery status. Payment callbacks must be verified and idempotent so a repeated callback cannot charge an order twice. Show clear empty, validation, payment-failure, and retry states.';
  $('gText').focus();
  say('genMsg', 'Online store specification loaded. Launch orchestration when ready.', 'ok');
};

$('genForm').onsubmit = async e => {
  e.preventDefault();
  if (!project) return say('genMsg', 'Select or create a project first.', 'err');
  const fd = new FormData();
  fd.append('text', $('gText').value);
  if (selectedUploadFile) fd.append('file', selectedUploadFile);
  else if ($('gFile').files[0]) fd.append('file', $('gFile').files[0]);
  $('launchAiBtn').disabled = true;
  say('genMsg', 'Running Agent 1 (Spec-to-Architecture)...', 'info');
  try {
    watchAgentRuns();
    const d = await api('/api/projects/' + project.id + '/generate', { method: 'POST', body: fd });
    lastArch = d.architecture;
    lastArchSpec = d.specification_text || '';
    lastArchId = d.architecture_id;
    lastArchStatus = d.status;
    lastSrs = d.srs_id;
    $('editDdl').value = lastArch.ddl;
    $('editEndpoints').value = JSON.stringify(lastArch.endpoints, null, 2);
    $('editMermaid').value = lastArch.mermaid;
    say('genMsg', d.notice || 'Architecture draft ready. Review and approve it in the Architecture tab to generate and auto-assign sprint tasks.', d.used_fallback ? 'warn' : 'ok');
    renderArch();
    renderAiResultCard(d);
    await pollAgents();
    await loadDb();
    toast('Architecture draft generated. Ready for review.', d.used_fallback ? 'warn' : 'ok');
  } catch (err) {
    say('genMsg', err.message, 'err');
  } finally {
    $('launchAiBtn').disabled = false;
    if (agentTimer) { clearInterval(agentTimer); agentTimer = null; }
  }
};

function renderAiResultCard(d) {
  const box = $('aiResultSummary');
  box.classList.remove('hide');
  box.replaceChildren(
    el('div', { class: 'card-header' },
      el('div', {},
        el('h2', { class: 'card-title' }, 'Draft Ready for Review'),
        el('p', { class: 'card-subtitle' }, d.architecture.overview || '')),
      el('div', { class: 'row' },
        el('button', { class: 'btn-primary btn-sm', type: 'button', onclick: () => switchView('architecture') }, 'Review & Approve Architecture')
      )
    ),
    el('div', { class: 'row' },
      el('span', { class: 'badge badge-accent' }, (d.architecture.components || []).length + ' Components'),
      el('span', { class: 'badge badge-accent' }, (d.architecture.endpoints || []).length + ' API Endpoints'),
      el('span', { class: 'badge ' + (d.used_fallback ? 'badge-warn' : 'badge-ok') }, d.used_fallback ? 'Deterministic Fallback' : 'Model Output')
    )
  );
}

/* ---------- Architecture Viewer ---------- */
document.querySelectorAll('[data-tab]').forEach(b => b.onclick = () => {
  archTab = b.dataset.tab;
  document.querySelectorAll('[data-tab]').forEach(btn => btn.classList.toggle('active', btn.dataset.tab === archTab));
  renderArch();
});

function renderArch() {
  const box = $('archBox'), review = $('archReview'), diagram = $('archDiagram');
  const status = $('archStatus'), requirement = $('archRequirement');
  box.replaceChildren(); diagram.replaceChildren();
  $('dlPdfBtn').disabled = !project; $('dlMdBtn').disabled = !project;
  requirement.classList.toggle('hide', !lastArch || !lastArchSpec);
  $('archRequirementText').textContent = lastArchSpec;
  if (!lastArch) {
    status.classList.add('hide'); review.classList.add('hide');
    box.append(el('div', { class: 'empty-state' },
      el('h3', {}, 'No architecture generated yet'),
      el('p', {}, isManager() ? 'Open AI Workspace to submit a feature specification and generate an editable architecture draft.' : 'Your project manager has not generated an architecture for this project yet.'),
      isManager() ? el('button', { class: 'btn-primary btn-sm', type: 'button', onclick: () => switchView('ai-workspace') }, 'Open AI Workspace') : null
    ));
    return;
  }
  status.className = 'msg ' + (lastArchStatus === 'approved' ? 'ok' : 'warn');
  status.textContent = lastArchStatus === 'approved'
    ? 'Architecture approved · Sprint tasks, automatic developer assignments, and risk telemetry are active.'
    : 'Pending manager review · Inspect or edit SQL, endpoints, and flowchart, then approve to generate the sprint.';
  review.classList.toggle('hide', lastArchStatus !== 'pending_review' || !isManager());

  if (archTab === 'overview') {
    const wrap = el('div', { class: 'stack' });
    wrap.append(el('p', { style: 'margin:0;color:var(--text-secondary);line-height:1.65' }, lastArch.overview || ''));
    const grid = el('div', { class: 'component-grid' });
    for (const c of (lastArch.components || [])) {
      grid.append(el('div', { class: 'component-card' }, el('strong', {}, c.name), el('span', {}, c.responsibility)));
    }
    if (grid.childNodes.length) wrap.append(grid);
    const assumptions = lastArch.assumptions || [];
    const securities = lastArch.security_considerations || [];
    if (assumptions.length || securities.length) {
      const split = el('div', { class: 'grid-2', style: 'gap:12px;margin-top:4px' });
      const makeNoteBox = (title, items, badgeCls, tagLabel) => {
        const card = el('div', { class: 'kpi-card', style: 'padding:14px 16px' },
          el('div', { class: 'row-between', style: 'margin-bottom:10px' },
            el('strong', { style: 'font-size:13px' }, title),
            el('span', { class: 'badge ' + badgeCls }, items.length + ' ' + tagLabel)));
        const list = el('div', { class: 'stack', style: 'gap:8px' });
        for (const text of items) {
          list.append(el('div', { style: 'font-size:12.5px;color:var(--text-secondary);line-height:1.48;padding-left:10px;border-left:2px solid var(--border-strong)' }, text));
        }
        if (!items.length) list.append(el('div', { class: 'muted' }, 'None recorded.'));
        card.append(list);
        return card;
      };
      split.append(
        makeNoteBox('Assumptions to Confirm', assumptions, 'badge-accent', 'items'),
        makeNoteBox('Security Controls', securities, 'badge-ok', 'controls')
      );
      wrap.append(split);
    }
    box.append(wrap);
  } else if (archTab === 'ddl') {
    const ddl = lastArch.ddl || 'No SQL schema generated.';
    box.append(
      el('div', { class: 'code-panel-head' },
        el('span', { class: 'muted mono' }, 'SQLite DDL Schema'),
        el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => copyText(ddl, 'SQL copied to clipboard.') }, 'Copy SQL')),
      el('pre', { class: 'code-block' }, ddl)
    );
  } else if (archTab === 'eps') {
    const tbl = el('table', { class: 'data-table' },
      el('thead', {}, el('tr', {}, el('th', {}, 'Method'), el('th', {}, 'Route'), el('th', {}, 'Description'))),
      el('tbody', {})
    );
    const tb = tbl.querySelector('tbody');
    for (const ep of (lastArch.endpoints || [])) {
      tb.append(el('tr', {},
        el('td', {}, methodBadge(ep.method)),
        el('td', { class: 'mono' }, ep.path),
        el('td', {}, ep.summary)
      ));
    }
    box.append(el('div', { class: 'table-wrap' }, tbl));
  } else if (archTab === 'mer') {
    const expandBtn = el('button', {
      class: 'btn-ghost btn-sm', type: 'button',
      onclick: () => { const fw = diagram.querySelector('.flow-wrap'); if (fw) fw.classList.toggle('expanded'); }
    }, 'Toggle Expand');
    box.append(el('div', { class: 'code-panel-head' },
      el('span', { class: 'muted' }, 'System Flowchart'),
      el('div', { class: 'row' }, expandBtn, el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => copyText(lastArch.mermaid || '', 'Mermaid source copied.') }, 'Copy Mermaid'))));
    renderMermaidDiagram(lastArch.mermaid || '', diagram);
    box.append(el('details', { style: 'margin-top:10px' },
      el('summary', { class: 'muted', style: 'cursor:pointer' }, 'Show Mermaid source'),
      el('pre', { class: 'code-block', style: 'margin-top:8px' }, lastArch.mermaid || '')));
  }
}

async function copyText(txt, okMsg) {
  try { await navigator.clipboard.writeText(txt); toast(okMsg, 'ok'); }
  catch (e) { toast('Clipboard copy failed.', 'err'); }
}

function renderMermaidDiagram(source, target) {
  const nodes = new Map(), edges = [], edgeKeys = new Set();
  const nodePattern = /([A-Za-z][A-Za-z0-9_-]*)\s*(?:\[\(([^)]+)\)\]|\(\(([^)]+)\)\)|\[([^\]]+)\]|\(([^)]+)\)|\{([^}]+)\})/g;
  const edgePattern = /([A-Za-z][A-Za-z0-9_-]*)\s*(?:-->|==>|-\.->)\s*([A-Za-z][A-Za-z0-9_-]*)/g;
  for (const line of String(source || '').split(/\r?\n/)) {
    if (/^\s*(flowchart|graph|subgraph|end\b|classDef|class\s)/i.test(line)) continue;
    let match;
    while ((match = nodePattern.exec(line))) {
      const label = (match[2] || match[3] || match[4] || match[5] || match[6] || match[1]).trim().replace(/[<>]/g, '');
      if (nodes.size < 40) nodes.set(match[1], label.slice(0, 140));
    }
    nodePattern.lastIndex = 0;
    while ((match = edgePattern.exec(line))) {
      const key = match[1] + '>' + match[2];
      if (!edgeKeys.has(key) && edges.length < 80) { edgeKeys.add(key); edges.push([match[1], match[2]]); }
      if (!nodes.has(match[1])) nodes.set(match[1], match[1].replace(/[-_]/g, ' '));
      if (!nodes.has(match[2])) nodes.set(match[2], match[2].replace(/[-_]/g, ' '));
    }
    edgePattern.lastIndex = 0;
  }
  if (nodes.size < 2 || !edges.length) {
    target.append(el('div', { class: 'msg warn' }, 'Flowchart needs at least two connected steps. Source is available below.'));
    return;
  }
  const outgoing = new Map([...nodes.keys()].map(id => [id, []]));
  const incoming = new Map([...nodes.keys()].map(id => [id, 0]));
  for (const [from, to] of edges) {
    outgoing.get(from).push(to);
    incoming.set(to, (incoming.get(to) || 0) + 1);
  }
  const rank = new Map([...nodes.keys()].map(id => [id, 0]));
  const queue = [...nodes.keys()].filter(id => incoming.get(id) === 0);
  const visited = new Set();
  while (queue.length) {
    const id = queue.shift(); visited.add(id);
    for (const next of outgoing.get(id) || []) {
      rank.set(next, Math.max(rank.get(next) || 0, (rank.get(id) || 0) + 1));
      incoming.set(next, incoming.get(next) - 1);
      if (incoming.get(next) === 0) queue.push(next);
    }
  }
  const maxRank = Math.max(0, ...rank.values());
  for (const id of nodes.keys()) if (!visited.has(id) && incoming.get(id) > 0) rank.set(id, Math.max(rank.get(id) || 0, maxRank));
  const levels = new Map();
  for (const id of nodes.keys()) {
    const key = rank.get(id) || 0;
    if (!levels.has(key)) levels.set(key, []);
    levels.get(key).push(id);
  }
  const sortedLevels = [...levels.keys()].sort((a, b) => a - b);
  const nodeWidth = 216, nodeHeight = 64, columnGap = 32, rowGap = 70;
  const widest = Math.max(...[...levels.values()].map(g => g.length));
  const width = Math.max(700, 64 + widest * nodeWidth + Math.max(0, widest - 1) * columnGap);
  const height = Math.max(200, 84 + sortedLevels.length * (nodeHeight + rowGap));
  const positions = new Map();
  sortedLevels.forEach((level, layer) => {
    const group = levels.get(level), total = group.length * nodeWidth + (group.length - 1) * columnGap;
    const left = (width - total) / 2;
    group.forEach((id, index) => positions.set(id, {
      x: left + index * (nodeWidth + columnGap) + nodeWidth / 2,
      y: 44 + layer * (nodeHeight + rowGap) + nodeHeight / 2,
    }));
  });
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const markerId = 'flow-arrow-' + Math.random().toString(36).slice(2, 9);
  svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
  svg.setAttribute('width', String(width)); svg.setAttribute('height', String(height));
  svg.setAttribute('class', 'flow-svg'); svg.style.width = width + 'px';
  const defs = document.createElementNS(svg.namespaceURI, 'defs');
  const marker = document.createElementNS(svg.namespaceURI, 'marker');
  marker.setAttribute('id', markerId); marker.setAttribute('markerWidth', '8'); marker.setAttribute('markerHeight', '8');
  marker.setAttribute('refX', '6'); marker.setAttribute('refY', '3'); marker.setAttribute('orient', 'auto');
  const arrow = document.createElementNS(svg.namespaceURI, 'path');
  arrow.setAttribute('d', 'M0,0 L0,6 L7,3 z'); arrow.setAttribute('fill', '#697386');
  marker.append(arrow); defs.append(marker); svg.append(defs);
  for (const [from, to] of edges) {
    const a = positions.get(from), b = positions.get(to); if (!a || !b) continue;
    const startY = a.y + nodeHeight / 2, endY = b.y - nodeHeight / 2;
    const midY = endY > startY ? startY + (endY - startY) / 2 : startY + 26;
    const path = document.createElementNS(svg.namespaceURI, 'path');
    path.setAttribute('d', 'M ' + a.x + ' ' + startY + ' V ' + midY + ' H ' + b.x + ' V ' + endY);
    path.setAttribute('class', 'flow-edge'); path.setAttribute('marker-end', 'url(#' + markerId + ')');
    svg.append(path);
  }
  for (const [id, label] of nodes) {
    const pt = positions.get(id), rect = document.createElementNS(svg.namespaceURI, 'rect');
    rect.setAttribute('x', String(pt.x - nodeWidth / 2)); rect.setAttribute('y', String(pt.y - nodeHeight / 2));
    rect.setAttribute('width', String(nodeWidth)); rect.setAttribute('height', String(nodeHeight));
    rect.setAttribute('rx', '10'); rect.setAttribute('class', 'flow-node'); svg.append(rect);
    const text = document.createElementNS(svg.namespaceURI, 'text');
    text.setAttribute('x', String(pt.x)); text.setAttribute('y', String(pt.y));
    text.setAttribute('text-anchor', 'middle'); text.setAttribute('class', 'flow-label');
    const words = label.split(/\s+/), lines = []; let cur = '';
    for (const w of words) {
      if (cur && (cur + ' ' + w).length > 26) { lines.push(cur); cur = w; }
      else cur = cur ? cur + ' ' + w : w;
    }
    if (cur) lines.push(cur);
    const disp = lines.slice(0, 3), lh = 16, fy = pt.y - ((disp.length - 1) * lh) / 2 + 4;
    disp.forEach((l, i) => {
      const tspan = document.createElementNS(svg.namespaceURI, 'tspan');
      tspan.setAttribute('x', String(pt.x)); tspan.setAttribute('y', String(fy + i * lh));
      tspan.textContent = l; text.append(tspan);
    });
    svg.append(text);
  }
  target.append(el('div', { class: 'flow-wrap' }, svg));
}

async function loadArchitecture() {
  if (!project) return;
  try {
    const row = await api('/api/projects/' + project.id + '/architectures/latest');
    if (!row) { lastArch = null; lastArchSpec = ''; lastArchId = null; lastArchStatus = null; renderArch(); return; }
    lastArch = row.architecture; lastArchSpec = row.specification_text || ''; lastArchId = row.id; lastArchStatus = row.status;
    $('editDdl').value = lastArch.ddl; $('editEndpoints').value = JSON.stringify(lastArch.endpoints, null, 2); $('editMermaid').value = lastArch.mermaid;
    renderArch();
  } catch (err) { say('appMsg', 'Could not load architecture: ' + err.message, 'err'); }
}

$('saveArchBtn').onclick = async () => {
  if (!lastArchId) return;
  try {
    const endpoints = JSON.parse($('editEndpoints').value);
    const data = await api('/api/architectures/' + lastArchId, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ddl: $('editDdl').value, endpoints, mermaid: $('editMermaid').value }),
    });
    lastArch = data.architecture;
    say('archReviewMsg', 'Architecture edits validated and saved.', 'ok');
    toast('Architecture edits saved.', 'ok');
    renderArch();
  } catch (err) { say('archReviewMsg', err.message, 'err'); }
};

$('approveArchBtn').onclick = async () => {
  if (!lastArchId) return;
  $('approveArchBtn').disabled = true;
  say('archReviewMsg', 'Running Agents 2–4 and automatic workload-aware task allocation...', 'info');
  watchAgentRuns();
  try {
    const data = await api('/api/architectures/' + lastArchId + '/approve', { method: 'POST' });
    lastArch = data.architecture;
    lastArchStatus = 'approved';
    await loadProjects();
    await refreshProject();
    await loadDb();
    const alloc = data.allocation_summary;
    const allocMsg = alloc ? ' Auto-assigned ' + alloc.ai_assigned_count + '/' + alloc.total_tasks + ' tasks.' : '';
    toast('Sprint generated!' + allocMsg, data.used_fallback ? 'warn' : 'ok');
    switchView('allocation');
  } catch (err) {
    say('archReviewMsg', err.message, 'err');
  } finally {
    $('approveArchBtn').disabled = false;
    if (agentTimer) { clearInterval(agentTimer); agentTimer = null; }
    await pollAgents();
  }
};

async function downloadSrs(format) {
  if (!project) return;
  try {
    const rows = await api('/api/projects/' + project.id + '/srs');
    if (!rows.length) return say('srsMsg', 'Generate an architecture draft first.', 'warn');
    const id = rows[0].id;
    const response = await fetch(API + '/api/srs/' + id + '/download' + (format === 'pdf' ? '.pdf' : ''), {
      headers: { Authorization: 'Bearer ' + token },
    });
    if (!response.ok) throw new Error('Could not download SRS.');
    const url = URL.createObjectURL(await response.blob());
    const slug = project.name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'project';
    const a = el('a', { href: url, download: slug + '-srs.' + format });
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    say('srsMsg', 'SRS ' + format.toUpperCase() + ' downloaded.', 'ok');
  } catch (err) { say('srsMsg', err.message, 'err'); }
}
$('dlPdfBtn').onclick = () => downloadSrs('pdf');
$('dlMdBtn').onclick = () => downloadSrs('md');

/* ---------- Task Breakdown & Automatic Allocation ---------- */
document.querySelectorAll('#allocRoleTabs [data-role-filter]').forEach(btn => {
  btn.onclick = () => {
    allocRoleFilter = btn.dataset.roleFilter;
    document.querySelectorAll('#allocRoleTabs [data-role-filter]').forEach(b => b.classList.toggle('active', b === btn));
    renderTaskAllocationTable();
  };
});
$('allocTypeFilter').onchange = e => { allocTypeFilter = e.target.value; renderTaskAllocationTable(); };

$('reRunAutoAssignBtn').onclick = async () => {
  if (!project) return;
  $('reRunAutoAssignBtn').disabled = true;
  try {
    const sum = await api('/api/projects/' + project.id + '/auto-assign', { method: 'POST' });
    await refreshProject();
    toast('AI Auto-Allocation complete: ' + sum.ai_assigned_count + ' AI assigned, ' + sum.manually_assigned_count + ' manual preserved, ' + sum.unassigned_count + ' unassigned.', sum.unassigned_count ? 'warn' : 'ok');
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    $('reRunAutoAssignBtn').disabled = false;
  }
};

function renderAllocSummary() {
  const box = $('allocSummaryBody');
  box.replaceChildren();
  if (!loadedAlloc || !loadedAlloc.total_tasks) {
    box.append(el('div', { class: 'muted' }, 'No tasks generated yet. Approve an architecture to generate and auto-allocate tasks.'));
    return;
  }
  const topRow = el('div', { class: 'row', style: 'margin-bottom:12px' },
    el('span', { class: 'badge' }, 'Total Tasks: ' + loadedAlloc.total_tasks),
    el('span', { class: 'badge badge-ai' }, 'AI Assigned: ' + loadedAlloc.ai_assigned_count),
    el('span', { class: 'badge badge-manual' }, 'Manually Assigned: ' + loadedAlloc.manually_assigned_count),
    el('span', { class: 'badge badge-unassigned' }, 'Unassigned: ' + loadedAlloc.unassigned_count)
  );
  box.append(topRow);
  if (loadedAlloc.notice) box.append(el('div', { class: 'msg warn', style: 'margin-bottom:12px' }, loadedAlloc.notice));
  const dist = loadedAlloc.developer_distribution || [];
  if (dist.length) {
    const grid = el('div', { class: 'grid-3', style: 'gap:10px' });
    for (const d of dist) {
      grid.append(el('div', { class: 'kpi-card' },
        el('div', { class: 'row-between' },
          el('strong', { style: 'font-size:13px' }, d.full_name),
          el('span', { class: 'badge badge-accent' }, d.assigned_tasks + ' tasks')),
        el('div', { class: 'muted', style: 'margin-top:4px' }, '@' + d.username + ' · ' + d.assigned_points + ' pts' + (d.avg_compatibility != null ? ' · ' + d.avg_compatibility + '% avg fit' : ''))
      ));
    }
    box.append(grid);
  }
}

function renderTaskAllocationTable() {
  const tb = $('taskBox');
  tb.replaceChildren();
  const filtered = loadedTasks.filter(t => {
    if (allocRoleFilter !== 'ALL' && t.role !== allocRoleFilter) return false;
    if (allocTypeFilter !== 'ALL') {
      const typ = !t.assigned_to ? 'unassigned' : (t.assignment_type === 'ai_assigned' && !t.manual_override ? 'ai_assigned' : 'manually_assigned');
      if (typ !== allocTypeFilter) return false;
    }
    if (searchQuery && !t.title.toLowerCase().includes(searchQuery) && !(t.assignee || '').toLowerCase().includes(searchQuery)) return false;
    return true;
  });

  if (!filtered.length) {
    tb.append(el('div', { class: 'empty-state' },
      el('h3', {}, 'No matching sprint tasks'),
      el('p', {}, loadedTasks.length ? 'Try adjusting the category or assignment filters.' : 'Approve an architecture draft to create sprint tasks and run automatic skill-based allocation.')));
    return;
  }

  const table = el('table', { class: 'data-table' },
    el('thead', {}, el('tr', {}, ...['#', 'Task & Acceptance', 'Category', 'Pts', 'Assignee', 'AI Recommendation', 'Fit', 'Type', 'Actions'].map(h => el('th', {}, h)))),
    el('tbody', {})
  );
  const tbody = table.querySelector('tbody');
  for (const x of filtered) {
    const recText = x.ai_recommended_developer
      ? '@' + x.ai_recommended_developer + (x.ai_recommended_score != null ? ' (' + x.ai_recommended_score + '%)' : '')
      : '—';
    const fitText = x.match_score != null ? x.match_score + '%' : '—';
    const actBtns = el('div', { class: 'row' });
    if (isManager()) {
      actBtns.append(el('button', { class: 'btn-primary btn-sm', type: 'button', onclick: () => openReassignModal(x) }, 'Reassign'));
      if (x.manual_override) {
        actBtns.append(el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => resetTaskToAi(x) }, 'Reset AI'));
      }
    }
    actBtns.append(el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => openTaskModal(x) }, 'Edit'));

    tbody.append(el('tr', {},
      el('td', { class: 'mono muted' }, '#' + x.id),
      el('td', { style: 'max-width:300px' },
        el('strong', {}, x.title),
        el('div', { class: 'muted', style: 'margin-top:2px' }, x.assignment_explanation || x.acceptance_criteria || '')),
      el('td', {}, roleBadge(x.role)),
      el('td', { class: 'mono' }, x.story_points),
      el('td', {}, avatarChip(x.assignee)),
      el('td', { class: 'muted' }, recText),
      el('td', { class: 'mono' }, fitText),
      el('td', {}, assignmentBadge(x)),
      el('td', {}, actBtns)
    ));
  }
  tb.append(el('div', { class: 'table-wrap' }, table));
}

async function openReassignModal(task) {
  const loading = el('div', { class: 'muted' }, 'Evaluating eligible team members and workload...');
  openModal('Assign / Reassign Task #' + task.id, loading, [el('button', { class: 'btn-ghost', type: 'button', onclick: closeModal }, 'Close')]);
  try {
    const matches = await api('/api/tasks/' + task.id + '/matches');
    const body = el('div', { class: 'stack', style: 'gap:12px' });
    body.append(el('div', { class: 'kpi-card' },
      el('div', { class: 'row-between' },
        el('strong', {}, task.title),
        el('div', { class: 'row' }, roleBadge(task.role), el('span', { class: 'badge mono' }, task.story_points + ' pts'), assignmentBadge(task))),
      el('div', { class: 'muted', style: 'margin-top:6px' }, 'Required skills: ' + ((task.required_skills || []).join(', ') || 'General'))
    ));

    if (!matches.length) {
      body.append(el('div', { class: 'msg warn' }, 'No available team members with saved skills were found in this project. Add registered developers/QA to Project Team and ask them to complete My Skills.'));
    } else {
      for (const m of matches) {
        const isCurrent = task.assigned_to === m.developer_id;
        const row = el('div', { class: 'candidate-row' + (isCurrent ? ' current' : '') },
          el('div', { class: 'row-between' },
            el('div', {},
              el('strong', {}, m.full_name),
              el('span', { class: 'muted', style: 'margin-left:6px' }, '@' + m.username + ' · ' + (m.user_role || 'developer').replace('_', ' ')),
              isCurrent ? el('span', { class: 'badge badge-accent', style: 'margin-left:8px' }, 'Current') : null,
              m.at_capacity ? el('span', { class: 'badge badge-unassigned', style: 'margin-left:6px' }, 'High Workload') : null),
            el('div', { class: 'row' },
              el('span', { class: 'badge badge-ok mono' }, m.compatibility + '% fit'),
              el('button', {
                class: isCurrent ? 'btn-ghost btn-sm' : 'btn-primary btn-sm', type: 'button',
                onclick: async () => {
                  await assignTask(task.id, m.developer_id);
                  closeModal();
                }
              }, isCurrent ? 'Keep Manual' : 'Assign (Manual)')
            )
          ),
          el('div', { class: 'muted' }, 'Workload: ' + m.open_tasks + ' open tasks (' + (m.open_points || 0) + ' pts) · Experience: ' + m.experience_years + ' yrs'),
          el('div', {}, ...(m.matched_skills || []).map(s => el('span', { class: 'skill-chip' }, '✓ ' + s)), ...(m.missing_skills || []).map(s => el('span', { class: 'skill-chip', style: 'opacity:.65' }, 'gap: ' + s))),
          el('div', { class: 'muted', style: 'font-size:12px' }, m.explanation)
        );
        body.append(row);
      }
    }

    const footer = [];
    if (task.manual_override) {
      footer.push(el('button', {
        class: 'btn-warning', type: 'button',
        onclick: async () => { await resetTaskToAi(task); closeModal(); }
      }, 'Return to AI Control'));
    }
    footer.push(el('button', { class: 'btn-ghost', type: 'button', onclick: closeModal }, 'Cancel'));
    openModal('Reassign Task #' + task.id, body, footer);
  } catch (err) {
    openModal('Reassign Task #' + task.id, el('div', { class: 'msg err' }, err.message), [el('button', { class: 'btn-ghost', type: 'button', onclick: closeModal }, 'Close')]);
  }
}

async function resetTaskToAi(task) {
  try {
    const res = await api('/api/tasks/' + task.id + '/reset-ai', { method: 'POST' });
    toast(res.status === 'ai_assigned' ? 'Task returned to AI control (@' + res.username + ').' : 'Task returned to AI control (currently unassigned).', 'ok');
    await refreshProject();
  } catch (err) { toast(err.message, 'err'); }
}

/* ---------- Kanban Board (FR6) ---------- */
const STATUSES = [['todo', 'To Do'], ['in_progress', 'In Progress'], ['in_review', 'In Review'], ['done', 'Done']];
$('kanbanRoleFilter').onchange = () => renderBoard(loadedTasks);

function renderBoard(tasks) {
  const box = $('boardBox');
  box.replaceChildren();
  const roleF = $('kanbanRoleFilter').value;
  const visible = tasks.filter(t => {
    if (roleF !== 'ALL' && t.role !== roleF) return false;
    if (searchQuery && !t.title.toLowerCase().includes(searchQuery) && !(t.assignee || '').toLowerCase().includes(searchQuery)) return false;
    return true;
  });

  for (const [status, label] of STATUSES) {
    const colTasks = visible.filter(t => t.status === status);
    const col = el('div', { class: 'kanban-col', 'data-status': status });
    col.append(el('div', { class: 'kanban-col-head' },
      el('div', { class: 'kanban-col-title' }, el('span', { class: 'col-dot ' + status }), label),
      el('span', { class: 'badge mono' }, colTasks.length)
    ));
    col.ondragover = e => { e.preventDefault(); col.classList.add('drag-over'); };
    col.ondragleave = () => col.classList.remove('drag-over');
    col.ondrop = async e => {
      e.preventDefault();
      col.classList.remove('drag-over');
      const id = Number(e.dataTransfer.getData('text/plain'));
      if (id) await moveTask(id, status);
    };

    if (!colTasks.length) {
      col.append(el('div', { class: 'muted', style: 'text-align:center;padding:24px 8px;font-size:12px' }, 'Drop tasks here'));
    }

    for (const task of colTasks) {
      const card = el('div', { class: 'kanban-card', draggable: 'true' },
        el('div', { class: 'kanban-card-meta' },
          roleBadge(task.role),
          el('span', { class: 'badge mono' }, task.story_points + ' pts')),
        el('div', { class: 'kanban-card-title' }, task.title),
        el('div', { class: 'kanban-card-meta' },
          avatarChip(task.assignee),
          assignmentBadge(task)),
        el('div', { class: 'kanban-card-actions' },
          el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => openTaskModal(task) }, 'Edit'),
          isManager() ? el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => openReassignModal(task) }, 'Assign') : null,
          el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => openBugModal(task) }, 'Bug')
        )
      );
      card.ondragstart = e => {
        card.classList.add('dragging');
        e.dataTransfer.setData('text/plain', String(task.id));
      };
      card.ondragend = () => card.classList.remove('dragging');
      col.append(card);
    }
    box.append(col);
  }
}

async function moveTask(id, status) {
  const existing = loadedTasks.find(t => t.id === id);
  if (existing && existing.status === status) return;
  try {
    await api('/api/tasks/' + id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status }),
    });
    say('taskMsg', 'Task #' + id + ' moved to ' + statusLabel(status) + '.', 'ok');
    toast('Moved #' + id + ' to ' + statusLabel(status), 'ok');
    await refreshProject();
    await loadDb();
  } catch (err) {
    say('taskMsg', err.message, 'err');
    toast(err.message, 'err');
  }
}

function openTaskModal(task) {
  const titleIn = el('input', { value: task.title, maxlength: '200' });
  const roleSel = el('select', {});
  for (const r of ['Frontend', 'Backend', 'QA']) roleSel.append(el('option', { value: r }, r));
  roleSel.value = task.role;
  const ptsSel = el('select', {});
  for (const p of [1, 2, 3, 5, 8]) ptsSel.append(el('option', { value: String(p) }, String(p) + ' pts'));
  ptsSel.value = String(task.story_points);
  const statusSel = el('select', {});
  for (const [val, lbl] of STATUSES) statusSel.append(el('option', { value: val }, lbl));
  statusSel.value = task.status;
  const accIn = el('textarea', { style: 'min-height:80px' });
  accIn.value = task.acceptance_criteria || '';

  const body = el('div', { class: 'stack', style: 'gap:12px' },
    el('div', { class: 'row' }, assignmentBadge(task), el('span', { class: 'muted' }, task.assignee ? 'Assigned to @' + task.assignee : 'Unassigned')),
    task.assignment_explanation ? el('div', { class: 'msg info', style: 'margin:0' }, task.assignment_explanation) : null,
    el('div', { class: 'field' }, el('label', {}, 'Title'), titleIn),
    el('div', { class: 'form-grid-2' },
      el('div', { class: 'field' }, el('label', {}, 'Category'), roleSel),
      el('div', { class: 'field' }, el('label', {}, 'Story Points'), ptsSel)),
    el('div', { class: 'field' }, el('label', {}, 'Kanban Status'), statusSel),
    el('div', { class: 'field' }, el('label', {}, 'Acceptance Criteria'), accIn)
  );

  const saveBtn = el('button', {
    class: 'btn-primary', type: 'button',
    onclick: async () => {
      saveBtn.disabled = true;
      try {
        await api('/api/tasks/' + task.id, {
          method: 'PATCH', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            title: titleIn.value, role: roleSel.value,
            story_points: Number(ptsSel.value), status: statusSel.value,
            acceptance_criteria: accIn.value,
          }),
        });
        toast('Task #' + task.id + ' updated.', 'ok');
        closeModal();
        await refreshProject();
      } catch (err) { toast(err.message, 'err'); }
      finally { saveBtn.disabled = false; }
    }
  }, 'Save Changes');

  openModal('Task #' + task.id + ' Details', body, [el('button', { class: 'btn-ghost', type: 'button', onclick: closeModal }, 'Cancel'), saveBtn]);
}

async function openBugModal(task) {
  const titleIn = el('input', { placeholder: 'Short bug summary', minlength: '3', maxlength: '160' });
  const descIn = el('textarea', { placeholder: 'Steps to reproduce and expected vs observed behavior...', minlength: '5' });
  const existingBox = el('div', { class: 'stack', style: 'gap:6px' }, el('div', { class: 'muted' }, 'Loading existing bugs...'));

  const body = el('div', { class: 'stack', style: 'gap:12px' },
    el('div', { class: 'muted' }, 'Task #' + task.id + ': ' + task.title),
    el('div', { class: 'field' }, el('label', {}, 'Bug title'), titleIn),
    el('div', { class: 'field' }, el('label', {}, 'Reproduction steps'), descIn),
    el('div', {}, el('label', {}, 'Reported bugs on this task'), existingBox)
  );

  const submitBtn = el('button', {
    class: 'btn-primary', type: 'button',
    onclick: async () => {
      if (!titleIn.value.trim() || !descIn.value.trim()) return toast('Enter both bug title and description.', 'err');
      submitBtn.disabled = true;
      try {
        await api('/api/tasks/' + task.id + '/bugs', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ title: titleIn.value, description: descIn.value }),
        });
        toast('Bug report saved on task #' + task.id, 'ok');
        closeModal();
        await loadDb();
      } catch (err) { toast(err.message, 'err'); }
      finally { submitBtn.disabled = false; }
    }
  }, 'Submit Bug Report');

  openModal('Report / View Bugs — Task #' + task.id, body, [el('button', { class: 'btn-ghost', type: 'button', onclick: closeModal }, 'Close'), submitBtn]);
  try {
    const bugs = await api('/api/tasks/' + task.id + '/bugs');
    existingBox.replaceChildren();
    if (!bugs.length) existingBox.append(el('div', { class: 'muted' }, 'No bugs reported for this task yet.'));
    for (const b of bugs) {
      existingBox.append(el('div', { class: 'msg warn', style: 'margin:0' },
        el('strong', {}, b.title), ' · @' + b.reporter,
        el('div', { class: 'muted', style: 'margin-top:2px' }, b.description)));
    }
  } catch (e) { existingBox.replaceChildren(el('div', { class: 'muted' }, 'Could not load bugs.')); }
}

/* ---------- Skill Matching (FR3) ---------- */
function fillTaskSelectors(tasks) {
  const matchChoices = tasks;
  const prChoices = tasks.filter(t => ['in_progress', 'in_review'].includes(t.status));
  for (const [id, choices, placeholder] of [
    ['matchTask', matchChoices, !project ? 'Select a project first' : !tasks.length ? 'No tasks yet — approve an architecture' : 'Choose a task to rank developers'],
    ['prTask', prChoices, !project ? 'Select a project first' : !tasks.length ? 'No tasks yet' : 'No in-progress tasks yet'],
  ]) {
    const select = $(id), selected = select.value;
    select.replaceChildren(el('option', { value: '' }, placeholder));
    for (const task of choices) select.append(el('option', { value: task.id }, '#' + task.id + ' · ' + task.title + ' (' + task.role + ')'));
    if ([...select.options].some(o => o.value === selected)) select.value = selected;
    select.disabled = !choices.length;
  }
  $('matchHint').textContent = !project
    ? 'Select a project to inspect developer skill matching.'
    : !tasks.length
      ? 'Approve an architecture draft to generate tasks, then inspect skill compatibility.'
      : 'Select any task to compare required skills, compatibility %, and workload across eligible team members.';
  $('matchBtn').disabled = !project || !matchChoices.length || !$('matchTask').value;
  $('prSubmitBtn').disabled = !project || !prChoices.length || !$('prTask').value;
}
$('matchTask').onchange = () => { $('matchBtn').disabled = !$('matchTask').value; $('matchBox').replaceChildren(); };
$('prTask').onchange = () => { $('prSubmitBtn').disabled = !$('prTask').value; };

$('matchBtn').onclick = async () => {
  const taskId = Number($('matchTask').value);
  if (!taskId) return say('matchBox', 'Choose a task first.', 'err');
  $('matchBtn').disabled = true;
  try {
    const matches = await api('/api/tasks/' + taskId + '/matches');
    const box = $('matchBox');
    box.replaceChildren();
    if (!matches.length) {
      box.append(el('div', { class: 'msg warn' }, 'No available project team members with saved skills were found. Add members in Projects & Team and complete My Skills.'));
      return;
    }
    const task = loadedTasks.find(t => t.id === taskId);
    const table = el('table', { class: 'data-table' },
      el('thead', {}, el('tr', {}, ...['Rank', 'Developer', 'Compatibility', 'Skills & Gaps', 'Workload', 'Rationale', 'Action'].map(h => el('th', {}, h)))),
      el('tbody', {})
    );
    const tb = table.querySelector('tbody');
    matches.forEach((m, i) => {
      const isAssigned = task && task.assigned_to === m.developer_id;
      const skillsCell = el('div', {},
        ...(m.matched_skills || []).map(s => el('span', { class: 'skill-chip' }, '✓ ' + s)),
        ...(m.missing_skills || []).map(s => el('span', { class: 'skill-chip', style: 'opacity:.65' }, 'missing: ' + s))
      );
      const compatCell = el('div', { class: 'compat-wrap' },
        el('div', { class: 'progress-track' }, el('div', { class: 'progress-fill ok', style: 'width:' + Math.min(100, m.compatibility) + '%' })),
        el('span', { class: 'mono' }, m.compatibility + '%')
      );
      tb.append(el('tr', {},
        el('td', { class: 'mono' }, '#' + (i + 1)),
        el('td', {}, el('strong', {}, m.full_name), el('div', { class: 'muted' }, '@' + m.username + ' · ' + m.experience_years + ' yrs'), isAssigned ? el('span', { class: 'badge badge-accent' }, 'Assigned') : null),
        el('td', {}, compatCell),
        el('td', {}, skillsCell),
        el('td', { class: 'muted' }, (m.open_tasks || 0) + ' tasks (' + (m.open_points || 0) + ' pts)'),
        el('td', { class: 'muted', style: 'max-width:260px' }, m.explanation),
        el('td', {}, isManager() ? el('button', { class: 'btn-primary btn-sm', type: 'button', onclick: () => assignTask(taskId, m.developer_id) }, isAssigned ? 'Keep Assigned' : 'Assign') : '')
      ));
    });
    box.append(el('div', { class: 'table-wrap' }, table));
  } catch (err) {
    say('matchBox', err.message, 'err');
  } finally {
    $('matchBtn').disabled = !$('matchTask').value;
  }
};

async function assignTask(taskId, developerId) {
  try {
    const d = await api('/api/tasks/' + taskId + '/assign', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ developer_id: developerId }),
    });
    toast('Task #' + taskId + ' manually assigned to @' + d.username + ' (' + d.compatibility + '% fit).', 'ok');
    await refreshProject();
  } catch (err) { toast(err.message, 'err'); }
}

/* ---------- Predictive Risk Radar (FR4 / FR5) ---------- */
function riskSeverity(score) {
  if (score > 85) return { label: 'Critical', badge: 'badge-danger', color: 'var(--danger-text)', fill: 'danger' };
  if (score > 70) return { label: 'High', badge: 'badge-danger', color: 'var(--danger-text)', fill: 'danger' };
  if (score >= 40) return { label: 'Medium', badge: 'badge-unassigned', color: 'var(--warning-text)', fill: 'warn' };
  return { label: 'Low', badge: 'badge-ok', color: 'var(--success-text)', fill: 'ok' };
}

function renderRisk(alerts, prs, risk) {
  const hero = $('riskHeroBody');
  hero.replaceChildren();
  if (!risk) {
    hero.append(el('div', { class: 'muted' }, 'No risk assessment calculated yet. Approve an architecture to initialize sprint telemetry.'));
  } else {
    const sev = riskSeverity(risk.risk_score);
    const factors = risk.factors || {};
    const modelName = (risk.risk_source && risk.risk_source.endsWith('_model_estimate_uncalibrated'))
      ? risk.risk_source.replace('_model_estimate_uncalibrated', '')
      : (risk.risk_source === 'deepseek_model_estimate_uncalibrated' ? 'DeepSeek' : '');
    const sourceText = modelName
      ? 'Score source: ' + modelName + ' model estimate (uncalibrated)'
      : 'Score source: documented deterministic risk formula';

    hero.append(el('div', { class: 'risk-hero' },
      el('div', { class: 'risk-score-box' },
        riskGaugeSvg(risk.risk_score, sev),
        el('span', { class: 'badge ' + sev.badge, style: 'margin-top:10px' }, sev.label + ' Risk')),
      el('div', { style: 'flex:1;min-width:240px' },
        el('div', { class: 'progress-track', style: 'height:10px;margin-bottom:10px' },
          el('div', { class: 'progress-fill ' + sev.fill, style: 'width:' + risk.risk_score + '%' })),
        el('div', { class: 'row', style: 'margin-bottom:8px' },
          el('span', { class: 'badge' }, 'Open PRs: ' + (factors.open_pending_pr_count ?? 0)),
          el('span', { class: 'badge ' + ((factors.stalled_pr_count || 0) ? 'badge-danger' : '') }, 'Stalled >48h: ' + (factors.stalled_pr_count ?? 0)),
          el('span', { class: 'badge' }, 'Unfinished pts: ' + (factors.unfinished_story_points ?? 0)),
          el('span', { class: 'badge' }, 'Days left: ' + (factors.days_remaining ?? 14))),
        el('div', { class: 'muted' }, sourceText),
        el('div', { class: 'msg ' + (risk.risk_score > 70 ? 'err' : 'ok'), style: 'margin-top:8px' },
          risk.recommendation || 'Sprint risk within healthy range.')
      )
    ));
  }

  const prBox = $('prBox');
  prBox.replaceChildren();
  if (!prs.length) prBox.append(el('div', { class: 'muted' }, 'No pull requests recorded for this project yet.'));
  for (const pr of prs) {
    const row = el('div', { class: 'msg ' + (pr.state === 'open' ? 'warn' : 'ok'), style: 'margin:0' },
      el('div', { class: 'row-between' },
        el('div', {}, el('strong', {}, pr.pr_number + ' · ' + pr.title),
          el('div', { class: 'muted' }, pr.review_status + ' · ' + pr.hours_waiting + 'h waiting · ' + pr.source)),
        isManager() && pr.state === 'open'
          ? el('button', { class: 'btn-ghost btn-sm', type: 'button', onclick: () => reviewPr(pr.id) }, 'Mark In Review')
          : null)
    );
    prBox.append(row);
  }

  const ab = $('alertBox');
  ab.replaceChildren();
  if (!alerts.length) ab.append(el('div', { class: 'muted' }, 'No risk alerts recorded.'));
  for (const a of alerts) {
    const card = el('div', { class: 'msg ' + (a.status === 'open' ? 'err' : 'ok'), style: 'margin:0' },
      el('div', { class: 'row-between' },
        el('strong', {}, (a.status === 'open' ? 'OPEN ALERT: ' : 'RESOLVED: ') + a.bottleneck_entity),
        el('span', { class: 'badge mono' }, a.risk_score + '%')),
      a.remediation_action ? el('div', { class: 'muted', style: 'margin-top:4px' }, a.remediation_action) : null,
      a.status === 'open' && isManager()
        ? el('div', { style: 'margin-top:8px' },
          el('button', {
            class: 'btn-warning btn-sm', type: 'button',
            onclick: () => confirmDialog(
              'Confirm Auto-Remediation',
              'This will split oversized bottleneck tasks (if applicable), reassign or refresh review ownership using Skill Matching, and recalculate sprint risk.',
              'Run Auto-Remediation', 'btn-warning', () => remediate(a.id)
            )
          }, 'Auto-Remediate Bottleneck'))
        : null
    );
    ab.append(card);
  }
}

$('prForm').onsubmit = async e => {
  e.preventDefault();
  if (!project) return;
  try {
    await api('/api/projects/' + project.id + '/pull-requests', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_id: Number($('prTask').value), title: $('prTitle').value }),
    });
    $('prTitle').value = '';
    say('prMsg', 'PR recorded and risk recalculated.', 'ok');
    await refreshProject(); await loadDb();
  } catch (err) { say('prMsg', err.message, 'err'); }
};

async function reviewPr(id) {
  try {
    await api('/api/pull-requests/' + id + '/review', {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ review_status: 'in_review' }),
    });
    await refreshProject();
  } catch (err) { say('prMsg', err.message, 'err'); }
}

$('assessRiskBtn').onclick = async () => {
  if (!project) return;
  try {
    const d = await api('/api/projects/' + project.id + '/risk/assess', { method: 'POST' });
    say('remMsg', 'Risk recalculated: ' + d.risk_score + '%. ' + d.recommendation, d.high_risk ? 'warn' : 'ok');
    await refreshProject(); await loadDb();
  } catch (err) { say('remMsg', err.message, 'err'); }
};

$('stallBtn').onclick = async () => {
  if (!project) return;
  try {
    const d = await api('/api/projects/' + project.id + '/simulate-stall', { method: 'POST' });
    say('remMsg', 'Simulated 72h stalled PR; current sprint risk is ' + d.risk_score + '%.', 'warn');
    await refreshProject(); await loadDb();
  } catch (err) { say('remMsg', err.message, 'err'); }
};

async function remediate(id) {
  try {
    const d = await api('/api/risk-alerts/' + id + '/remediate', { method: 'POST' });
    say('remMsg', 'Risk updated from ' + d.risk_before + '% to ' + d.risk_after + '%. ' + d.actions.join('; '), d.high_risk ? 'warn' : 'ok');
    toast('Remediation complete: risk ' + d.risk_before + '% → ' + d.risk_after + '%', 'ok');
    await refreshProject(); await loadDb();
  } catch (err) { say('remMsg', err.message, 'err'); }
}

/* ---------- Live Agent Visualizer & Health (FR7) ---------- */
function renderAgents(rows) {
  for (const targetId of ['agentBox', 'aiPipelineBox']) {
    const box = $(targetId);
    if (!box) continue;
    box.replaceChildren();
    if (!rows.length) {
      box.append(el('div', { class: 'muted', style: 'grid-column:1/-1' }, 'No agent execution yet for this project. Launch AI Workspace to begin.'));
      continue;
    }
    const labels = { completed: 'Completed', running: 'Running', queued: 'Waiting Approval', failed: 'Failed' };
    const badges = { completed: 'badge-ok', running: 'badge-accent', queued: 'badge', failed: 'badge-danger' };
    rows.forEach((row, idx) => {
      const card = el('div', { class: 'agent-card ' + row.status },
        el('div', { class: 'row-between' },
          el('div', { class: 'row', style: 'gap:7px' },
            el('span', { class: 'agent-dot ' + row.status }),
            el('strong', { style: 'font-size:13px' }, '0' + (idx + 1) + ' · ' + row.agent_name)),
          el('span', { class: 'badge ' + (badges[row.status] || '') }, labels[row.status] || row.status)),
        el('div', { class: 'progress-track' }, el('div', { class: 'progress-fill ' + (row.status === 'completed' ? 'ok' : row.status === 'failed' ? 'danger' : ''), style: 'width:' + row.progress + '%' })),
        el('div', { class: 'muted' }, row.message || 'Queued'),
        row.used_fallback ? el('span', { class: 'badge badge-warn' }, 'Fallback Used') : null,
        row.error ? el('div', { class: 'msg err', style: 'margin:0;padding:6px 8px;font-size:11.5px' }, row.error) : null
      );
      box.append(card);
    });
  }
}

async function pollAgents() {
  if (!project) return false;
  try {
    const rows = await api('/api/projects/' + project.id + '/agents');
    loadedAgents = rows;
    renderAgents(rows);
    return rows.length > 0 && rows.every(x => ['completed', 'failed'].includes(x.status));
  } catch (e) { return false; }
}
function watchAgentRuns() {
  if (agentTimer) clearInterval(agentTimer);
  agentTimer = setInterval(async () => { if (await pollAgents()) { clearInterval(agentTimer); agentTimer = null; } }, 900);
}

async function loadHealth() {
  const box = $('healthBox');
  if (!box) return;
  try {
    const h = await api('/api/health', { auth: false });
    if ($('sidebarModelBadge') && h.default_model) $('sidebarModelBadge').textContent = h.default_model;
    const anyReachable = (h.agents || []).some(a => a.reachable);
    const anyInstalled = (h.agents || []).some(a => a.model_installed);
    box.replaceChildren(
      el('div', { class: 'row', style: 'margin-bottom:12px' },
        el('span', { class: 'badge badge-accent mono' }, 'Model: ' + (h.default_model || 'qwen2.5:0.5b')),
        el('span', { class: 'badge mono' }, 'Port: ' + (h.default_port || 11434)),
        el('span', { class: 'badge ' + (anyReachable ? 'badge-ok' : 'badge-warn') }, anyReachable ? 'Ollama Reachable' : 'Ollama Offline (Fallback Active)'),
        el('span', { class: 'badge ' + (anyInstalled ? 'badge-ok' : 'badge-warn') }, anyInstalled ? 'Model Installed' : 'Model Not Pulled')),
      el('div', { class: 'muted' }, 'Single-model low-memory architecture: all 4 agents share one lightweight local model endpoint. Deterministic fallback activates automatically when offline.')
    );
  } catch (e) {
    box.replaceChildren(el('div', { class: 'muted' }, 'Could not probe local model health.'));
  }
}
$('refreshHealthBtn').onclick = loadHealth;

/* ---------- Release Notes (FR9) ---------- */
$('releaseBtn').onclick = async () => {
  if (!project) return say('releaseMsg', 'Select a project first.', 'err');
  try {
    const d = await api('/api/projects/' + project.id + '/release-notes', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}),
    });
    lastReleaseId = d.id;
    $('releaseBox').textContent = d.content;
    say('releaseMsg', 'Release notes generated from ' + d.task_count + ' completed task(s).', 'ok');
    await loadDb();
  } catch (err) { say('releaseMsg', err.message, 'err'); }
};
$('copyReleaseBtn').onclick = () => copyText($('releaseBox').textContent || '', 'Release notes copied.');
$('releaseDownloadBtn').onclick = async () => {
  try {
    if (!lastReleaseId && project) {
      const latest = await api('/api/projects/' + project.id + '/release-notes');
      if (latest) lastReleaseId = latest.id;
    }
    if (!lastReleaseId) return say('releaseMsg', 'Generate release notes first.', 'err');
    const r = await fetch(API + '/api/release-notes/' + lastReleaseId + '/download', { headers: { Authorization: 'Bearer ' + token } });
    if (!r.ok) throw new Error('Download failed.');
    const url = URL.createObjectURL(await r.blob());
    const a = el('a', { href: url, download: 'sprintops-release-notes.md' });
    document.body.append(a); a.click(); a.remove(); URL.revokeObjectURL(url);
  } catch (err) { say('releaseMsg', err.message, 'err'); }
};

/* ---------- Developer Skills & Admin ---------- */
async function loadProfile() {
  if (!user || !['developer', 'qa_tester', 'admin'].includes(user.role)) return;
  try {
    const devs = await api('/api/developers');
    const me = devs.find(d => d.id === user.id);
    if (me) {
      $('profileName').value = me.full_name;
      $('profileYears').value = me.experience_years;
      $('profileAvailability').value = me.availability;
      $('profileSkills').value = me.skills.map(s => s.skill).join(', ');
    }
  } catch (e) {}
}

$('profileForm').onsubmit = async e => {
  e.preventDefault();
  const skills = $('profileSkills').value.split(',').map(s => s.trim()).filter(Boolean);
  try {
    await api('/api/developers/me/profile', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        full_name: $('profileName').value,
        experience_years: Number($('profileYears').value),
        availability: $('profileAvailability').value,
        skills,
      }),
    });
    say('profileMsg', 'Skill profile saved.', 'ok');
    toast('Skill profile updated.', 'ok');
    await loadDevelopers();
  } catch (err) { say('profileMsg', err.message, 'err'); }
};

async function loadDevelopers() {
  try {
    const rows = await api('/api/developers');
    const box = $('developerList');
    box.replaceChildren();
    if (!rows.length) { box.append(el('div', { class: 'muted' }, 'No registered developers or QA testers yet.')); return; }
    for (const d of rows) {
      const card = el('div', { class: 'kpi-card' },
        el('div', { class: 'row-between' },
          el('div', {}, el('strong', {}, d.full_name), el('span', { class: 'muted', style: 'margin-left:6px' }, '@' + d.username + ' · ' + (d.role || 'developer').replace('_', ' '))),
          el('span', { class: 'badge ' + (d.availability === 'available' ? 'badge-ok' : 'badge-unassigned') }, d.availability)),
        el('div', { class: 'muted', style: 'margin:4px 0 6px' }, d.experience_years + ' yrs exp · ' + (d.open_tasks || 0) + ' open tasks (' + (d.open_points || 0) + ' pts)'),
        el('div', {}, ...(d.skills || []).map(s => el('span', { class: 'skill-chip' }, s.skill + ' (' + s.proficiency + '/5)')))
      );
      box.append(card);
    }
  } catch (e) {}
}

async function loadUsers() {
  try {
    const rows = await api('/api/users');
    const box = $('userBox');
    box.replaceChildren();
    const table = el('table', { class: 'data-table' },
      el('thead', {}, el('tr', {}, ...['User', 'Email', 'Current Role', 'Change Role'].map(h => el('th', {}, h)))),
      el('tbody', {})
    );
    const tb = table.querySelector('tbody');
    for (const row of rows) {
      const choice = el('select', { style: 'width:auto;min-height:32px;height:32px;font-size:12.5px' });
      for (const [val, lbl] of [['admin', 'Admin'], ['project_manager', 'Project Manager'], ['developer', 'Developer'], ['qa_tester', 'QA Tester']]) {
        choice.append(el('option', { value: val }, lbl));
      }
      choice.value = row.role;
      const saveBtn = el('button', {
        class: 'btn-ghost btn-sm', type: 'button',
        onclick: async () => {
          try {
            await api('/api/users/' + row.id + '/role', {
              method: 'PATCH', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ role: choice.value }),
            });
            say('adminMsg', 'Updated role for @' + row.username, 'ok');
            await loadUsers();
          } catch (err) { say('adminMsg', err.message, 'err'); }
        }
      }, 'Save');
      tb.append(el('tr', {},
        el('td', {}, el('strong', {}, row.full_name), el('div', { class: 'muted' }, '@' + row.username)),
        el('td', { class: 'muted' }, row.email),
        el('td', {}, el('span', { class: 'badge' }, row.role.replace('_', ' '))),
        el('td', {}, el('div', { class: 'row' }, choice, saveBtn))
      ));
    }
    box.append(el('div', { class: 'table-wrap' }, table));
  } catch (e) { $('userBox').replaceChildren(el('div', { class: 'msg err' }, e.message)); }
}

async function loadDb() {
  try {
    const d = await api('/api/db/summary');
    const box = $('dbBox');
    box.replaceChildren();
    for (const [k, v] of Object.entries(d)) {
      box.append(el('div', { class: 'kpi-card', style: 'padding:10px 12px' },
        el('div', { class: 'kpi-label mono', style: 'font-size:11px' }, k),
        el('div', { style: 'font-size:18px;font-weight:650;margin-top:2px' }, v)));
    }
  } catch (e) {}
}
$('dbBtn').onclick = loadDb;

showAuth('login');
boot();
