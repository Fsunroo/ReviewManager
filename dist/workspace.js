export const projectId = new URLSearchParams(location.search).get('project');
export const projectApi = (path, options) => fetch('/p/' + encodeURIComponent(projectId) + path, options);
const byId = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
})[char]);
const criteriaList = value => value.split('\n').map(line => line.trim()).filter(Boolean);
const field = (label, name, value = '', type = 'text', attrs = '') =>
  `<label>${label}<input type="${type}" name="${name}" value="${esc(value)}" ${attrs}></label>`;

async function request(path, data, fetcher = fetch) {
  const options = data === undefined ? undefined : {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)
  };
  return responseData(await fetcher(path, options));
}

export async function responseData(response) {
  const result = await response.json();
  if (!response.ok) throw Error(result.error || 'The request failed.');
  return result;
}

const gate = () => byId('workspace-gate');

function show(html) {
  gate().hidden = false;
  byId('dashboard').hidden = true;
  gate().innerHTML = html;
}

function form(id, body, button) {
  return `<form id="${id}" class="workspace-form">${body}<div><button class="primary">${button}</button></div><div class="form-error" role="status"></div></form>`;
}

function bind(id, submit) {
  const node = byId(id);
  node.addEventListener('submit', async event => {
    event.preventDefault();
    const data = new FormData(node);
    const button = node.querySelector('button');
    const status = node.querySelector('[role=status]');
    status.textContent = '';
    button.disabled = true;
    try {
      await submit(Object.fromEntries(data), data);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

function signIn() {
  const credentials = form('login-form',
    field('Email', 'email', '', 'email', 'required autocomplete="username"') +
    field('Password', 'password', '', 'password', 'required autocomplete="current-password"'),
    'Sign in <span aria-hidden="true">→</span>');
  show(`<div class="login-layout">
    <div class="login-intro">
      <div class="login-brand"><span class="login-mark" aria-hidden="true">S</span> Scoping review</div>
      <div class="login-intro-copy">
        <p class="login-kicker">Research workspace</p>
        <p class="login-headline">Review evidence<br>together.</p>
        <p class="login-description">Screen articles, track decisions, and collaborate with your review team in one place.</p>
      </div>
    </div>
    <section class="login-access" aria-labelledby="login-title">
      <div class="login-content">
        <h1 id="login-title">Sign in</h1>
        <p class="login-description">Use the email and password provided by your workspace administrator.</p>
        ${credentials}
        <p class="login-help">Need an account or a password reset? Contact your workspace administrator.</p>
      </div>
    </section>
  </div>`);
  bind('login-form', async data => {
    await request('/api/login', data);
    location.reload();
  });
}

function passwordForm() {
  return form('password-form',
    field('Current password', 'current_password', '', 'password', 'required autocomplete="current-password"') +
    field('New password', 'password', '', 'password', 'required minlength="12" maxlength="256" autocomplete="new-password"'),
    'Change password');
}

function bindPassword() {
  bind('password-form', async data => {
    await request('/api/password', data);
    location.href = '/';
  });
}

function bindLogout() {
  byId('workspace-logout').onclick = async () => {
    try {
      await request('/api/logout', {});
      location.href = '/';
    } catch (error) {
      byId('workspace-error').textContent = error.message;
    }
  };
}

function home({user, projects}) {
  const links = projects.map(project => `<div class="workspace-entry"><a href="/?project=${esc(project.id)}"><strong>${esc(project.name)}</strong></a><p>${esc(project.description)}</p></div>`).join('');
  show(`<section class="panel"><h1>Review workspace</h1><p>Signed in as ${esc(user.name)}</p><div class="workspace-actions"><button id="workspace-logout">Sign out</button>${user.admin && !user.password_pending ? '<button id="manage-workspace">Manage workspace</button>' : ''}</div><div id="workspace-error" class="form-error" role="status"></div></section>
  ${user.password_pending ? `<section class="panel"><h2>Change your temporary password</h2>${passwordForm()}</section>` : `
  <section class="panel"><h2>Projects</h2>${links || '<p>No projects assigned.</p>'}</section>
  <section class="panel"><h2>Profile</h2>${form('profile-form',
    field('Name', 'name', user.name, 'text', 'required maxlength="150"') +
    field('Email', 'email', user.email, 'email', 'required maxlength="254"') +
    field('Affiliation', 'affiliation', user.affiliation, 'text', 'maxlength="250"') +
    field('Current password (required to change email)', 'current_password', '', 'password', 'autocomplete="current-password"'), 'Save profile')}</section>
  <section class="panel"><h2>Password</h2>${passwordForm()}</section>`}`);
  bindLogout();
  bindPassword();
  if (user.password_pending) return;
  bind('profile-form', async data => {
    await request('/api/account', data);
    home(await request('/api/account'));
    byId('profile-form').querySelector('[role=status]').textContent = 'Profile saved.';
  });
  const button = byId('manage-workspace');
  if (button) button.onclick = () => admin().catch(error => {
    byId('workspace-error').textContent = error.message;
  });
}

function projectForm(project = {}) {
  const id = project.id || 'new';
  return form('project-' + id,
    field('Project name', 'name', project.name, 'text', 'required maxlength="150"') +
    `<label>Description<textarea name="description" rows="2" maxlength="1000">${esc(project.description)}</textarea></label>
     <label>Eligibility criteria (one per line)<textarea name="criteria" rows="4">${esc(project.criteria?.join('\n'))}</textarea></label>`,
    project.id ? 'Save project' : 'Create project');
}

async function admin() {
  const {users, memberships, projects} = await request('/api/admin/config');
  const account = await request('/api/account');
  show(`<section class="panel"><div class="workspace-actions"><button id="back-home">Back to workspace</button><button id="activity-log">Activity log</button></div><h1>Manage workspace</h1><div id="workspace-error" class="form-error" role="status"></div></section>
  <section class="panel"><h2>Projects</h2><details class="workspace-entry"><summary>Create project</summary>${projectForm()}</details>
  ${projects.map(project => `<details class="workspace-entry"><summary>${esc(project.name)}</summary>${projectForm(project)}<p><a href="/?project=${esc(project.id)}">Open project</a></p></details>`).join('')}</section>
  <section class="panel"><h2>Users</h2><details class="workspace-entry"><summary>Create user</summary>${form('create-user',
    field('Name', 'name', '', 'text', 'required maxlength="150"') +
    field('Email', 'email', '', 'email', 'required maxlength="254"') +
    field('Affiliation', 'affiliation', '', 'text', 'maxlength="250"') +
    field('Temporary password', 'password', '', 'password', 'required minlength="12" maxlength="256" autocomplete="new-password"') +
    '<label class="check-label"><input type="checkbox" name="admin">Administrator</label>', 'Create user')}</details>
  ${users.map(user => `<details class="workspace-entry"><summary>${esc(user.name)} · ${esc(user.email)}${user.admin ? ' · Administrator' : ''}${user.active ? '' : ' · Disabled'}</summary>
  ${user.id === account.user.id ? '<p>Manage your own account from your profile.</p>' : form('user-' + user.id,
    `<label class="check-label"><input type="checkbox" name="active" ${user.active ? 'checked' : ''}>Account active</label>
    ${user.admin ? '<p>Administrators have access to all projects.</p>' :
    `<fieldset><legend>Project access</legend>${projects.map(project => `<label class="check-label"><input type="checkbox" name="projects" value="${esc(project.id)}" ${memberships.some(m => m.user_id === user.id && m.project_id === project.id) ? 'checked' : ''}>${esc(project.name)}</label>`).join('')}</fieldset>`}
    ${field('New temporary password (optional)', 'password', '', 'password', 'minlength="12" maxlength="256" autocomplete="new-password"')}`, 'Save user')}</details>`).join('')}</section>`);
  byId('back-home').onclick = () => home(account);
  byId('activity-log').onclick = () => activity().catch(error => {
    byId('workspace-error').textContent = error.message;
  });
  const refresh = async message => {
    await admin();
    byId('workspace-error').textContent = message;
  };
  bind('project-new', async data => {
    await request('/api/admin/projects', {...data, criteria:criteriaList(data.criteria)});
    await refresh('Project created.');
  });
  projects.forEach(project => bind('project-' + project.id, async data => {
    await request('/api/admin/projects/' + project.id, {...data, criteria:criteriaList(data.criteria)});
    await refresh('Project saved.');
  }));
  bind('create-user', async data => {
    await request('/api/admin/users', {...data, admin:data.admin === 'on'});
    await refresh('User created. Open their account below to assign projects.');
  });
  users.filter(user => user.id !== account.user.id).forEach(user => bind('user-' + user.id, async (data, fields) => {
    await request('/api/admin/users/' + user.id, {...data, active:data.active === 'on', projects:fields.getAll('projects')});
    await refresh('User access saved.');
  }));
}

async function activity(before) {
  const {events, next} = await request('/api/admin/audit' + (before ? '?before=' + before : ''));
  show(`<section class="panel"><div class="workspace-actions"><button id="back-admin">Back to management</button>${next ? '<button id="older-events">Older activity</button>' : ''}${before ? '<button id="recent-events">Latest activity</button>' : ''}</div><h1>Activity log</h1><div id="workspace-error" class="form-error" role="status"></div><div class="table-container"><table><thead><tr><th>Time</th><th>User</th><th>Project</th><th>Action</th><th>Status</th></tr></thead><tbody>${events.map(event => `<tr><td>${esc(new Date(event.timestamp).toLocaleString())}</td><td>${esc(event.actor_email || '—')}</td><td>${esc(event.project_id || '—')}</td><td>${esc(event.method + ' ' + event.action)}<br>${esc(event.target)}</td><td>${esc(event.status)}</td></tr>`).join('')}</tbody></table></div></section>`);
  const onError = error => { byId('workspace-error').textContent = error.message; };
  byId('back-admin').onclick = () => admin().catch(onError);
  if (next) byId('older-events').onclick = () => activity(next).catch(onError);
  if (before) byId('recent-events').onclick = () => activity().catch(onError);
}

export async function startWorkspace() {
  let response;
  try {
    response = await fetch('/api/account');
    if (response.status === 401) {
      signIn();
      return null;
    }
    const account = await responseData(response);
    const project = account.projects.find(item => item.id === projectId);
    if (!project || account.user.password_pending) {
      home(account);
      return null;
    }
    byId('project-select').innerHTML = account.projects.map(item =>
      `<option value="${esc(item.id)}" ${item.id === project.id ? 'selected' : ''}>${esc(item.name)}</option>`).join('');
    byId('project-select').onchange = event => {
      location.href = '/?project=' + encodeURIComponent(event.target.value);
    };
    byId('project-description').textContent = project.description;
    byId('workspace-home').onclick = () => { location.href = '/'; };
    document.title = project.name + ' · Review workspace';
    gate().hidden = true;
    byId('dashboard').hidden = false;
    return account;
  } catch (error) {
    show(`<section class="panel"><h1>Review workspace</h1><p>${esc(error.message)}</p><a href="/">Retry</a></section>`);
    return null;
  }
}
