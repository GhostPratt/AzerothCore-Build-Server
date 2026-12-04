/* acbuild - single page front end. Vanilla JS, no framework, no build step. */

'use strict';

// ---------------------------------------------------------------- helpers

const $  = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'html') el.innerHTML = v;
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(9)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const ICON = {
  git:    '<path d="M12 3v12"/><circle cx="12" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><circle cx="18" cy="6" r="3"/><path d="M6 9v3a3 3 0 003 3h6a3 3 0 003-3V9"/>',
  module: '<path d="M12 2l8 4.5v9L12 20l-8-4.5v-9z"/><path d="M12 20v-9M4 6.5l8 4.5 8-4.5"/>',
  build:  '<path d="M14 7l-1.5-1.5a3 3 0 00-4 4L4 14l3 3 4.5-4.5a3 3 0 004-4z"/><path d="M15 12l5 5-2 2-5-5"/>',
  box:    '<rect x="3" y="7" width="18" height="13" rx="2"/><path d="M3 11h18M8 7V4h8v3"/>',
  play:   '<path d="M6 4l14 8-14 8z"/>',
  down:   '<path d="M12 3v12M7 11l5 5 5-5"/>',
};

function icon(name, cls = 'row-icon') {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.9');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('class', cls);
  svg.innerHTML = ICON[name] || '';
  return svg;
}

function relTime(iso) {
  if (!iso) return '—';
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  let s = Math.round((Date.now() - then) / 1000);
  const future = s < 0;
  s = Math.abs(s);
  const units = [[60, 'second'], [60, 'minute'], [24, 'hour'], [7, 'day'], [4.35, 'week'], [12, 'month'], [99, 'year']];
  let v = s, name = 'second';
  for (const [step, label] of units) {
    if (v < step) { name = label; break; }
    v /= step; name = label;
  }
  if (name === 'second') return s < 45 ? 'just now' : 'a minute ago';
  const n = Math.round(v);
  const txt = `${n} ${name}${n === 1 ? '' : 's'}`;
  return future ? `in ${txt}` : `${txt} ago`;
}

function absTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    year: 'numeric', month: 'short', day: '2-digit',
    hour: '2-digit', minute: '2-digit',
  });
}

function bytes(n) {
  if (n === null || n === undefined) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}

function ageClass(iso) {
  if (!iso) return '';
  const days = (Date.now() - new Date(iso).getTime()) / 86400000;
  if (days < 3) return 'chip-ok';
  if (days < 21) return '';
  return 'chip-warn';
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  let data = null;
  try { data = await res.json(); } catch { /* not json */ }
  if (!res.ok) {
    const err = new Error(
      (data && (data.error || (data.errors || [])[0])) || `${res.status} ${res.statusText}`);
    err.data = data;          // validation errors travel with the exception
    throw err;
  }
  return data;
}

function toast(msg, kind = '', ms = 4200) {
  const el = h('div', { class: `toast ${kind}` }, msg);
  $('#toasts').append(el);
  setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 220); }, ms);
}

// Surface front-end errors in the page instead of failing silently: a blank
// card grid with only a console message is the worst way to find out.
function reportClientError(what, detail) {
  const banner = document.getElementById('error-banner');
  if (banner) {
    banner.replaceChildren(
      h('div', { class: 'banner-err' },
        h('strong', {}, 'UI error: '), `${what} — ${detail}`,
        h('div', { class: 'faint', style: 'margin-top:4px;font-size:11.5px' },
          'Reload the page; if it persists the browser console has the stack.')));
  }
  console.error(what, detail);
}
window.addEventListener('error', (e) =>
  reportClientError(e.message, `${e.filename || 'app.js'}:${e.lineno}`));
window.addEventListener('unhandledrejection', (e) =>
  reportClientError('unhandled promise rejection', (e.reason && e.reason.message) || e.reason));

// ---------------------------------------------------------------- state

const STEPS = [
  { id: 'pull',    name: 'Pull source',     desc: 'git fetch + checkout', on: true },
  { id: 'clean',   name: 'Wipe build dir',  desc: 'rm -rf build/', on: false, danger: true },
  { id: 'patch',   name: 'Apply patches',   desc: 'local patches from instances.json', on: true },
  { id: 'cmake',   name: 'Configure',       desc: 'cmake -S … -B build', on: true },
  { id: 'make',    name: 'Compile',         desc: 'make -jN', on: true },
  { id: 'install', name: 'Install',         desc: 'make install', on: true },
];

const App = {
  state: null,
  job: null,          // currently attached job summary
  logLines: [],
  stream: null,
  follow: true,
  filter: '',
  pollTimer: null,
};

// ---------------------------------------------------------------- render

function versionChips(g) {
  const chips = [];
  if (g.detached) chips.push(h('span', { class: 'chip chip-warn' }, 'detached'));
  else if (g.branch) chips.push(h('span', { class: 'chip' },
    h('span', { class: 'dot', style: 'background:var(--accent)' }), g.branch));
  if (g.short) chips.push(h('span', { class: 'chip mono' }, g.short));
  if (g.behind > 0) chips.push(h('span', { class: 'chip chip-warn' }, `${g.behind} behind`));
  else if (g.behind === 0 && g.upstream) chips.push(h('span', { class: 'chip chip-ok' }, 'up to date'));
  if (g.ahead > 0) chips.push(h('span', { class: 'chip chip-accent' }, `${g.ahead} ahead`));
  if (g.dirty > 0) chips.push(h('span', { class: 'chip chip-err' }, `${g.dirty} local change${g.dirty === 1 ? '' : 's'}`));
  return chips;
}

function instanceCard(inst, running) {
  const g = inst.core;
  const isRunning = running && running.instance === inst.id;

  const head = h('div', { class: 'card-head' },
    h('div', { class: 'card-title' },
      h('h3', {}, inst.label),
      h('div', { class: 'card-path' }, inst.source),
    ),
    h('span', { class: `chip ${inst.flavor === 'playerbots' ? 'chip-accent' : ''}` }, inst.id),
  );

  let body;
  if (!g.is_repo) {
    body = h('div', { class: 'version' },
      h('div', { class: 'version-main' },
        h('div', { class: 'version-when', style: 'color:var(--warn)' }, 'Not cloned'),
        h('div', { class: 'version-subject' },
          `No git checkout at this path. Run the pull step to clone ${inst.repo || 'the configured repo'}.`),
      ),
    );
  } else {
    body = h('div', { class: 'version' },
      h('div', { class: 'version-main' },
        h('div', { class: 'version-when' }, relTime(g.date)),
        h('div', { class: 'version-abs' }, absTime(g.date)),
        g.subject && h('div', { class: 'version-subject' }, g.subject),
        h('div', { class: 'version-meta' }, versionChips(g)),
      ),
    );
  }

  const rows = h('div', { class: 'rows' });

  for (const m of inst.modules) {
    rows.append(h('div', { class: 'row' },
      icon('module'),
      h('div', { class: 'row-label' }, m.name),
      h('div', { class: 'row-body truncate' },
        m.is_repo ? [relTime(m.date), ' · ', h('span', { class: 'mono' }, m.short || ''),
                     m.behind > 0 ? h('span', { class: 'chip chip-warn', style: 'margin-left:6px' }, `${m.behind} behind`) : null,
                     m.dirty > 0 ? h('span', { class: 'chip chip-err', style: 'margin-left:6px' }, 'dirty') : null]
          : h('span', { style: 'color:var(--warn)' },
              m.declared ? 'not cloned yet' : 'not a git checkout'),
        m.declared ? null : h('span', {
          class: 'chip', style: 'margin-left:6px',
          title: 'Found in modules/ but not declared in instances.json',
        }, 'auto'),
      ),
      h('div', { class: 'row-right' }, m.is_repo ? (m.detached ? 'detached' : m.branch || '') : ''),
    ));
  }

  const b = inst.build;
  rows.append(h('div', { class: 'row' },
    icon('build'),
    h('div', { class: 'row-label' }, 'Build dir'),
    h('div', { class: 'row-body truncate' },
      !b.exists ? h('span', { class: 'faint' }, 'empty — never built')
        : !b.configured ? h('span', { style: 'color:var(--warn)' }, 'present, not configured')
        : `configured ${relTime(b.configured_at)}${b.build_type ? ' · ' + b.build_type : ''}`),
    h('div', { class: 'row-right' }, b.exists ? bytes(b.size) : ''),
  ));

  const cd = inst.client_data || {};
  rows.append(h('div', { class: 'row' },
    icon('box'),
    h('div', { class: 'row-label' }, 'Client data'),
    h('div', { class: 'row-body truncate' },
      cd.tag ? `${cd.tag} · extracted ${relTime(cd.extracted_at)}`
        : cd.present ? 'present (not installed by acbuild)'
        : h('span', { style: 'color:var(--warn)' }, 'no maps or dbc yet'),
      h('button', {
        class: 'btn btn-sm btn-ghost', style: 'margin-left:8px;height:20px;padding:0 7px',
        onclick: () => openClientData(),
      }, cd.present ? 'manage' : 'fetch')),
    h('div', { class: 'row-right truncate', title: cd.path }, ''),
  ));

  const sel = inst.patches || [];
  const notIn = sel.filter(p => !['applied', 'upstream'].includes(p.state)).length;
  const stray = inst.patches_stray || 0;
  if (inst.patches_offered) {
    rows.append(h('div', { class: 'row' },
      icon('build'),
      h('div', { class: 'row-label' }, 'Patches'),
      h('div', { class: 'row-body truncate' },
        sel.length ? `${sel.length} selected` : h('span', { class: 'faint' }, 'none selected'),
        notIn ? h('span', { style: 'color:var(--warn)' }, ` · ${notIn} not in the tree`) : '',
        stray ? h('span', { style: 'color:var(--warn)' }, ` · ${stray} deselected still in the tree`) : '',
        h('button', {
          class: 'btn btn-sm btn-ghost', style: 'margin-left:8px;height:20px;padding:0 7px',
          onclick: () => openPatches(inst),
        }, 'choose')),
      h('div', { class: 'row-right truncate' }, `${inst.patches_offered} on offer`),
    ));
  }

  const i = inst.install;
  rows.append(h('div', { class: 'row' },
    icon('box'),
    h('div', { class: 'row-label' }, 'Installed'),
    h('div', { class: 'row-body truncate' },
      i.binaries.length
        ? `${i.binaries.length} binaries · built ${relTime(i.newest)}`
        : h('span', { class: 'faint' }, 'nothing installed yet')),
    h('div', { class: 'row-right' },
      i.binaries.map(x => x.name).filter(n => /server|import/.test(n)).join(' ')),
  ));

  const pips = h('div', { class: 'pips' });
  if (isRunning) {
    for (const s of running.steps) {
      pips.append(h('div', { class: `pip ${running.step_status[s] || ''}` , title: s }));
    }
  }

  const foot = h('div', { class: 'card-foot' },
    h('button', {
      class: 'btn btn-primary btn-sm',
      onclick: () => openRunModal(inst),
    }, h('span', { html: `<svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor">${ICON.play}</svg>` }), 'Build…'),
    h('button', {
      class: 'btn btn-sm',
      title: 'git fetch only — refresh how far behind origin this is',
      onclick: (e) => fetchRemote(inst.id, e.currentTarget),
    }, 'Check remote'),
    h('div', { class: 'spacer' }),
    isRunning
      ? h('button', { class: 'btn btn-sm btn-ghost', onclick: () => attachJob(running.id, true) },
          h('span', { class: 'spinner' }), running.current || running.status)
      : (g.fetched_at ? h('span', { class: 'faint', style: 'font-size:11px' }, `fetched ${relTime(g.fetched_at)}`) : null),
    pips,
  );

  return h('div', { class: `card ${isRunning ? 'is-running' : ''}` }, head, body, rows, foot);
}

function render() {
  const st = App.state;
  if (!st) return;
  $('#stat-host').textContent = st.host;
  $('#stat-cpus').textContent = st.cpus;
  const running = st.jobs.find(j => j.id === st.running);
  $('#stat-runner').textContent = running ? running.instance : (st.queued.length ? 'queued' : 'idle');
  $('#stat-runner').style.color = running ? 'var(--accent)' : '';
  $('#updated-at').textContent = 'updated ' + new Date().toLocaleTimeString();

  const grid = $('#instances');
  grid.replaceChildren(...st.instances.map(i => instanceCard(i, running)));

  const hist = $('#history');
  if (!st.jobs.length) {
    hist.replaceChildren(h('div', { class: 'faint', style: 'font-size:12.5px' }, 'No jobs yet.'));
  } else {
    hist.replaceChildren(...st.jobs.map(j => h('div', {
      class: 'hist-item', onclick: () => attachJob(j.id, true),
    },
      h('span', { class: `status-dot ${j.status}` }),
      h('span', { class: 'mono', style: 'min-width:150px' }, j.id),
      h('span', { class: 'chip' }, j.instance),
      h('span', { class: 'dim truncate' }, j.steps.join(' → ')),
      h('div', { class: 'spacer' }),
      j.error ? h('span', { style: 'color:var(--err)', class: 'truncate' }, j.error) : null,
      h('span', { class: 'faint nowrap' }, relTime(j.started || j.created)),
    )));
  }
}

// ---------------------------------------------------------------- run modal

function closeModal() { $('#modal-root').replaceChildren(); }

function openRunModal(inst) {
  // The patch step is only offered to an install that has patches declared.
  const patches = inst.patches || [];
  const strays = inst.patches_stray || 0;
  const steps = STEPS.filter(s => s.id !== 'patch' || patches.length || strays);
  const picked = new Set(steps.filter(s => s.on).map(s => s.id));
  if (!inst.build.configured) picked.add('cmake');
  const patchDesc = () => {
    const old = patches.filter(p => p.state === 'outdated').length;
    const out = patches.filter(p => !['applied', 'upstream', 'outdated'].includes(p.state)).length;
    return `${patches.length} selected`
      + (out || old || strays ? '' : ', all in the tree')
      + (out ? `, ${out} to put in` : '')
      + (old ? `, ${old} to update` : '')
      + (strays ? `, ${strays} deselected to take out` : '');
  };
  let jobs = inst.jobs;
  const modRefs = {};

  const pipeline = h('div', { class: 'pipeline' },
    steps.map((s, idx) => {
      const el = h('div', {
        class: `step-toggle ${picked.has(s.id) ? 'on' : ''} ${s.danger ? 'danger' : ''}`,
        onclick: () => {
          picked.has(s.id) ? picked.delete(s.id) : picked.add(s.id);
          el.classList.toggle('on', picked.has(s.id));
          updateSummary();
        },
      },
        h('div', { class: 'step-num' }, idx + 1),
        h('div', { class: 'step-text' },
          h('div', { class: 'step-name' }, s.name),
          h('div', { class: 'step-desc' },
            s.id === 'make' ? `make -j${inst.jobs}` : s.id === 'patch' ? patchDesc() : s.desc),
        ),
        h('div', { class: 'switch' }),
      );
      return el;
    }),
  );

  const refInput = h('input', {
    class: 'input', placeholder: `${inst.branch} (latest)`, spellcheck: 'false',
  });

  const discardEl = h('div', { class: 'inline-toggle' },
    h('div', { class: 'switch' }),
    h('div', {},
      h('div', { class: 't-name' }, 'Discard local changes'),
      h('div', { class: 't-desc' }, 'git reset --hard && git clean -fd before checkout'),
    ),
  );
  let discard = false;
  discardEl.addEventListener('click', () => {
    discard = !discard;
    $('.switch', discardEl).classList.toggle('on', discard);
    updatePatchNote();
  });

  // What happens to the install's local patches with the options as they stand.
  const patchNote = h('div', { class: 'field-hint' });
  function updatePatchNote() {
    let text = '';
    if ((patches.length || strays) && picked.has('pull')) {
      if (picked.has('patch')) {
        text = discard
          ? 'Local patches are wiped with everything else, then put back by Apply patches.'
          : 'The pull takes the local patches out first and Apply patches puts them back, '
            + 'so this is not needed for them.';
      } else if (discard) {
        text = 'This removes the local patches and nothing puts them back: '
          + 'Apply patches is switched off.';
      }
    }
    patchNote.textContent = text;
    patchNote.style.color = (discard && !picked.has('patch') && text) ? 'var(--err)' : '';
  }

  const jobsVal = h('div', { class: 'jobs-val' }, `-j${jobs}`);
  const jobsSlider = h('input', {
    type: 'range', min: '1', max: String(Math.max(inst.jobs, App.state.cpus || 16)), value: String(jobs),
    oninput: (e) => { jobs = +e.target.value; jobsVal.textContent = `-j${jobs}`; },
  });

  const summary = h('div', { class: 'field-hint' });
  function updateSummary() {
    const order = steps.filter(s => picked.has(s.id)).map(s => s.name);
    summary.replaceChildren(order.length
      ? `Will run: ${order.join(' → ')}`
      : 'Select at least one step.');
    updatePatchNote();
    runBtn.disabled = order.length === 0;
  }

  const runBtn = h('button', {
    class: 'btn btn-primary',
    onclick: async () => {
      runBtn.disabled = true;
      try {
        const body = {
          instance: inst.id,
          steps: steps.filter(s => picked.has(s.id)).map(s => s.id),
          ref: refInput.value.trim(),
          module_refs: modRefs,
          discard_local: discard,
          jobs,
        };
        const res = await api('/api/jobs', { method: 'POST', body: JSON.stringify(body) });
        closeModal();
        toast(`Started ${res.job.id}`, 'ok');
        attachJob(res.job.id, true);
        refresh();
      } catch (err) {
        toast(err.message, 'err', 7000);
        runBtn.disabled = false;
      }
    },
  }, 'Run build');

  const moduleFields = inst.modules.map(m => {
    const inp = h('input', {
      class: 'input', spellcheck: 'false',
      placeholder: m.detached && !m.declared
        ? 'detached — set a branch, tag or sha to move it'
        : `${m.branch || 'current branch'} (latest)`,
      oninput: (e) => { modRefs[m.name] = e.target.value.trim(); },
    });
    return h('div', { style: 'margin-top:10px' },
      h('div', { class: 'field-hint', style: 'margin:0 0 5px' },
        `module · ${m.name}`, m.declared ? '' : '  · auto-detected'),
      inp);
  });

  const modal = h('div', { class: 'modal', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Build ', inst.label),
      h('span', { class: 'chip' }, inst.id),
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕'),
    ),
    h('div', { class: 'modal-body' },
      h('div', { class: 'field' },
        h('label', { class: 'field-label' }, 'Steps'),
        pipeline,
        summary,
      ),
      h('div', { class: 'field' },
        h('label', { class: 'field-label' }, 'Version to check out'),
        refInput,
        moduleFields,
        h('div', { class: 'field-hint' },
          'Leave blank for the latest commit on the tracked branch. Accepts a branch, tag or commit sha — ',
          h('span', { class: 'mono' }, 'test-staging'), ', ',
          h('span', { class: 'mono' }, 'v1.0.1'), ' or ',
          h('span', { class: 'mono' }, '47960183'), '.'),
      ),
      h('div', { class: 'field' },
        h('label', { class: 'field-label' }, 'Compile jobs'),
        h('div', { class: 'jobs-row' }, jobsSlider, jobsVal),
        h('div', { class: 'field-hint' }, `This host has ${App.state.cpus} cores.`),
      ),
      h('div', { class: 'field' },
        h('label', { class: 'field-label' }, 'Options'),
        discardEl,
        patchNote,
      ),
    ),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint', style: 'font-size:11.5px' },
        'One build runs at a time; extra runs queue.'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeModal }, 'Cancel'),
      runBtn,
    ),
  );

  updateSummary();
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
  setTimeout(() => refInput.focus(), 60);
}

// ---------------------------------------------------------------- patches

const PATCH_STATE = {
  applied:  ['chip-ok', 'in the tree'],
  upstream: ['chip-ok', 'already in the source'],
  outdated: ['chip-warn', 'older revision in the tree'],
  pending:  ['', 'not in the tree'],
  conflict: ['chip-err', 'does not apply to this version'],
  missing:  ['chip-err', 'patch file missing'],
  norepo:   ['', 'module not installed'],
};

// What the next build with Apply patches will do with one patch.
function patchPlan(p, on) {
  const inTree = p.state === 'applied' || p.state === 'outdated';
  if (on) {
    if (p.state === 'applied') return 'stays in';
    if (p.state === 'upstream') return 'nothing to do, can be switched off';
    if (p.state === 'outdated') return 'will be updated to the current revision';
    if (p.state === 'pending') return 'will be put in';
    if (p.state === 'conflict') return 'the build will stop at Apply patches';
    if (p.state === 'missing') return 'the build will stop: file missing';
    return 'the build will stop: this install has no such module';
  }
  return inTree ? 'will be taken out' : '';
}

async function openPatches(inst) {
  let data;
  try {
    data = await api(`/api/patches?instance=${encodeURIComponent(inst.id)}`);
  } catch (err) { toast(err.message, 'err', 7000); return; }

  const chosen = new Set(data.patches.filter(p => p.selected).map(p => p.file));
  const before = [...chosen].sort().join('\n');
  const list = h('div', { style: 'display:flex;flex-direction:column;gap:8px' });
  const summary = h('div', { class: 'field-hint' });
  const saveBtn = h('button', { class: 'btn btn-primary' }, 'Save selection');

  function draw() {
    list.replaceChildren(...data.patches.map(p => {
      const on = chosen.has(p.file);
      const [cls, label] = PATCH_STATE[p.state] || ['', p.state];
      const plan = patchPlan(p, on);
      const el = h('div', { class: 'inline-toggle', style: 'align-items:flex-start' },
        h('div', { class: `switch ${on ? 'on' : ''}`, style: 'margin-top:2px' }),
        h('div', { style: 'min-width:0;flex:1' },
          h('div', { class: 't-name' }, p.title),
          h('div', { class: 't-desc mono', style: 'margin-top:2px' },
            p.file, ' → ', p.target, p.kind === 'copy' ? ` : ${p.to}` : '',
            p.unlisted ? '  (no catalog entry: treated as a core diff)' : ''),
          p.description ? h('div', { class: 't-desc', style: 'margin-top:4px' }, p.description) : null,
          h('div', { style: 'margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap' },
            h('span', { class: `chip ${cls}` }, label),
            plan ? h('span', { class: 't-desc' }, `next build: ${plan}`) : null),
        ),
      );
      // a patch for a module this install does not have can be dropped, not picked
      const blocked = p.state === 'norepo' && !on;
      if (blocked) el.style.opacity = '0.55';
      el.addEventListener('click', () => {
        if (blocked) {
          toast(`${inst.label} has no ${p.target} module, so this patch has nowhere to go.`, 'err');
          return;
        }
        chosen.has(p.file) ? chosen.delete(p.file) : chosen.add(p.file);
        draw();
      });
      return el;
    }));
    const changed = [...chosen].sort().join('\n') !== before;
    saveBtn.disabled = !changed;
    summary.textContent = `${chosen.size} of ${data.patches.length} selected for ${inst.label}.`
      + (changed ? ' Not saved yet.' : '');
  }

  saveBtn.addEventListener('click', async () => {
    saveBtn.disabled = true;
    try {
      await api('/api/patches', {
        method: 'POST',
        body: JSON.stringify({ instance: inst.id, selected: [...chosen] }),
      });
      closeModal();
      toast(`Patch selection saved for ${inst.label}`, 'ok');
      refresh();
    } catch (err) {
      toast(err.message, 'err', 7000);
      saveBtn.disabled = false;
    }
  });

  const modal = h('div', { class: 'modal', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Patches for ', inst.label),
      h('span', { class: 'chip' }, inst.id),
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕'),
    ),
    h('div', { class: 'modal-body' },
      (data.problems || []).map(line =>
        h('div', { class: 'field-hint', style: 'color:var(--err)' }, line)),
      h('div', { class: 'field' },
        h('label', { class: 'field-label' }, 'Local patches on offer'),
        data.patches.length ? list
          : h('div', { class: 'faint' }, `No patches in ${data.dir} yet.`),
        summary,
        h('div', { class: 'field-hint' },
          'Saving only records the choice. The source tree changes at the next build that '
          + 'has the Apply patches step: selected patches are put in, deselected ones taken out. '
          + 'Patches live in ', h('span', { class: 'mono' }, data.dir),
          '; a .patch file saved there shows up here, and ',
          h('span', { class: 'mono' }, 'catalog.json'), ' gives it a title and a target.'),
      ),
    ),
    h('div', { class: 'modal-foot' },
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeModal }, 'Cancel'),
      saveBtn,
    ),
  );
  draw();
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
}

// ---------------------------------------------------------------- console

function classify(line) {
  if (line.startsWith('$ ')) return 'cmd';
  if (/^={10,}$/.test(line) || line.startsWith('STEP:') || line.startsWith('acbuild job')) return 'banner';
  if (/\bERROR\b|\berror:|\bFAILED\b|fatal:|\*\* job failed/i.test(line)) return 'err';
  if (/\bwarning:|\bWARNING\b|\*\* CANCELLED/i.test(line)) return 'warn';
  if (/^\*\* .* ok in |\*\* job success/.test(line)) return 'ok';
  return '';
}

function logRow(text, n) {
  const cls = classify(text);
  const hit = App.filter && text.toLowerCase().includes(App.filter);
  return h('div', { class: `logline ${cls} ${hit ? 'hit' : ''}` },
    h('span', { class: 'ln' }, n), h('span', {}, text || ' '));
}

function appendLog(lines) {
  const view = $('#logview');
  if (!lines.length) return;
  const frag = document.createDocumentFragment();
  let n = App.logLines.length;
  for (const line of lines) {
    n++;
    App.logLines.push(line);
    if (App.filter && !line.toLowerCase().includes(App.filter)) continue;
    frag.append(logRow(line, n));
  }
  view.append(frag);
  while (view.childElementCount > 6000) view.firstElementChild.remove();
  if (App.follow) view.scrollTop = view.scrollHeight;
}

function redrawLog() {
  const view = $('#logview');
  const frag = document.createDocumentFragment();
  App.logLines.forEach((line, i) => {
    if (App.filter && !line.toLowerCase().includes(App.filter)) return;
    frag.append(logRow(line, i + 1));
  });
  view.replaceChildren(frag);
  if (App.follow) view.scrollTop = view.scrollHeight;
}

const STEP_NAME = Object.fromEntries(STEPS.map(s => [s.id, s.name]));

function renderJobHeader(job) {
  App.job = job;
  const con = $('#console');
  con.classList.remove('hidden');
  $('#console-name').textContent = `${job.label || job.instance} · ${job.id}`;
  const parts = [job.status];
  if (job.current) parts.push(STEP_NAME[job.current] || job.current);
  if (job.started) parts.push(relTime(job.started));
  $('#console-sub').textContent = parts.join('  ·  ');

  const live = job.status === 'running' || job.status === 'queued';
  $('#console-icon').replaceChildren(live
    ? h('span', { class: 'spinner' })
    : h('span', { class: `status-dot ${job.status}` }));
  $('#btn-cancel').style.display = live ? '' : 'none';
  $('#btn-download').href = `/api/jobs/${job.id}/raw`;
  $('#btn-download').setAttribute('download', `${job.id}.log`);

  const prog = $('#progress');
  const fill = $('#progress-fill');
  if (job.status === 'running' && job.progress !== null && job.progress !== undefined) {
    prog.classList.remove('indeterminate');
    fill.style.width = job.progress + '%';
  } else if (job.status === 'running') {
    prog.classList.add('indeterminate');
  } else {
    prog.classList.remove('indeterminate');
    fill.style.width = job.status === 'success' ? '100%' : '0%';
    fill.style.background = job.status === 'failed' ? 'var(--err)'
      : job.status === 'success' ? 'var(--ok)' : '';
  }

  $('#timeline').replaceChildren(...(job.steps || []).map(s => {
    const st = (job.step_status || {})[s] || 'pending';
    const mark = st === 'done' ? '✓' : st === 'failed' ? '✕' : '';
    return h('div', { class: `tl-step ${st}` }, h('div', { class: 'tl-dot' }, mark), STEP_NAME[s] || s);
  }));
}

async function attachJob(jobId, open = false) {
  if (App.stream) { App.stream.close(); App.stream = null; }
  App.logLines = [];
  $('#logview').replaceChildren(h('div', { class: 'log-empty' }, 'loading…'));
  if (open) $('#console').classList.add('open');

  let data;
  try {
    data = await api(`/api/jobs/${jobId}`);
  } catch (err) {
    toast(err.message, 'err');
    return;
  }
  $('#logview').replaceChildren();
  renderJobHeader(data);
  appendLog(data.log || []);

  if (data.status === 'running' || data.status === 'queued') {
    const es = new EventSource(`/api/jobs/${jobId}/events?from=${data.next}`);
    App.stream = es;
    es.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'log') appendLog(msg.lines);
      else if (msg.type === 'status') {
        const was = App.job && App.job.status;
        renderJobHeader(msg.job);
        if (was !== msg.job.status && ['success', 'failed', 'cancelled'].includes(msg.job.status)) {
          toast(`${msg.job.instance}: job ${msg.job.status}`,
                msg.job.status === 'success' ? 'ok' : msg.job.status === 'failed' ? 'err' : 'warn', 9000);
          refresh();
        }
      } else if (msg.type === 'end') {
        es.close(); App.stream = null; refresh();
      }
    };
    es.onerror = () => { es.close(); App.stream = null; };
  }
}

// ---------------------------------------------------------------- actions

async function fetchRemote(id, btn) {
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Fetching…';
  try {
    const res = await api(`/api/instances/${id}/fetch`, { method: 'POST' });
    const bad = res.results.filter(r => !r.ok);
    const skipped = res.results.filter(r => r.skipped).length;
    if (bad.length) toast(`${id}: ${bad[0].error || 'fetch failed'}`, 'err', 8000);
    else toast(`${id}: remote refreshed` + (skipped ? ` (${skipped} not cloned)` : ''), 'ok', 2500);
    await refresh();
  } catch (err) {
    toast(err.message, 'err', 8000);
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
}

// Run `fn` at most once at a time. A call that arrives while one is in flight
// does not start a second request; it asks for one more run when the current
// one finishes, so a refresh after an action still gets an answer newer than
// the action. Without this, a poll slower than the 15 s timer stacked requests
// on the server until every one of them took a minute.
function singleFlight(fn) {
  let running = null;
  let again = false;
  return function run() {
    if (running) { again = true; return running; }
    running = (async () => {
      try {
        do { again = false; await fn(); } while (again);
      } finally {
        running = null;
      }
    })();
    return running;
  };
}

const refresh = singleFlight(refreshNow);
const refreshServices = singleFlight(refreshServicesNow);

async function refreshNow() {
  refreshServices();
  try {
    App.state = await api('/api/state');
    $('#error-banner').replaceChildren();
    render();
    // keep the console in sync when a job is running but not attached
    if (App.state.running && (!App.job || App.job.id !== App.state.running) && !App.stream) {
      attachJob(App.state.running);
    }
  } catch (err) {
    $('#error-banner').replaceChildren(
      h('div', { class: 'banner-err' }, 'Cannot reach the acbuild server: ' + err.message));
  }
}

// ---------------------------------------------------------------- wiring

function initTheme() {
  const saved = localStorage.getItem('acbuild-theme');
  if (saved) document.documentElement.dataset.theme = saved;
  $('#btn-theme').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    localStorage.setItem('acbuild-theme', next);
  });
}

function init() {
  initTheme();

  $('#btn-refresh').addEventListener('click', refresh);
  $('#btn-settings').addEventListener('click', openSettings);
  $('#btn-realms').addEventListener('click', openRealms);
  $('#btn-data').addEventListener('click', () => openClientData());
  $('#btn-conf').addEventListener('click', () => openConfEditor());
  $('#btn-console').addEventListener('click', () => openConsole());
  $('#btn-chars').addEventListener('click', () => openChars());
  $('#btn-subs').addEventListener('click', () => openSubs());
  $('#btn-versions').addEventListener('click', () => openVersions());

  $('#console-bar').addEventListener('click', () => $('#console').classList.toggle('open'));
  $('#btn-toggle-console').addEventListener('click', (e) => {
    e.stopPropagation();
    $('#console').classList.toggle('open');
  });

  const followBtn = $('#btn-follow');
  const setFollow = (v) => {
    App.follow = v;
    followBtn.classList.toggle('btn-primary', v);
    followBtn.classList.toggle('btn-ghost', !v);
    if (v) $('#logview').scrollTop = $('#logview').scrollHeight;
  };
  followBtn.addEventListener('click', () => setFollow(!App.follow));
  setFollow(true);

  $('#logview').addEventListener('scroll', (e) => {
    const el = e.target;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    if (!atBottom && App.follow) setFollow(false);
  });

  let filterTimer;
  $('#log-filter').addEventListener('input', (e) => {
    clearTimeout(filterTimer);
    const v = e.target.value.trim().toLowerCase();
    filterTimer = setTimeout(() => { App.filter = v; redrawLog(); }, 160);
  });

  $('#btn-copy').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(App.logLines.join('\n'));
      toast('Log copied', 'ok', 2000);
    } catch { toast('Clipboard blocked by the browser', 'warn'); }
  });

  $('#btn-cancel').addEventListener('click', async () => {
    if (!App.job) return;
    try {
      await api(`/api/jobs/${App.job.id}/cancel`, { method: 'POST' });
      toast('Cancel requested', 'warn');
    } catch (err) { toast(err.message, 'err'); }
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      if ($('#modal-root').firstChild) (Cfg.data && Cfg.dirty ? closeSettings : closeModal)();
      else $('#console').classList.remove('open');
    }
    if (e.key === '`' && !/input|textarea/i.test(document.activeElement.tagName)) {
      e.preventDefault();
      $('#console').classList.toggle('open');
    }
    if (e.key === 'r' && (e.metaKey || e.ctrlKey) === false
        && !/input|textarea/i.test(document.activeElement.tagName)) {
      refresh();
    }
  });

  refresh();
  App.pollTimer = setInterval(() => { if (!document.hidden) refresh(); }, 15000);
}

document.addEventListener('DOMContentLoaded', init);

// ---------------------------------------------------------------- config editor
//
// Edits mutate Cfg.data in place and only mark the dialog dirty; the dialog is
// re-rendered solely on structural changes (add/remove/tab switch), because a
// re-render on every keystroke would fight the caret.

const Cfg = {
  data: null, text: '', tab: 'instances', dirty: false, addMode: 'clone',
  backups: [], errors: [], open: new Set(), cpus: 16, running: null,
};

function inputEl(value, attrs = {}) {
  const el = h('input', { class: 'input', spellcheck: 'false', ...attrs });
  el.value = value === null || value === undefined ? '' : String(value);
  return el;
}

function textareaEl(value, attrs = {}) {
  const el = h('textarea', { class: 'input', spellcheck: 'false', ...attrs });
  el.value = value === null || value === undefined ? '' : String(value);
  return el;
}

function markDirty() {
  Cfg.dirty = true;
  const dot = $('#cfg-dirty');
  if (dot) dot.style.visibility = 'visible';
  const save = $('#cfg-save');
  if (save) save.disabled = false;
}

function field(label, obj, key, opts = {}) {
  const el = inputEl(obj[key], {
    placeholder: opts.placeholder || '',
    oninput: (e) => {
      const v = e.target.value;
      if (v === '' && opts.optional) delete obj[key]; else obj[key] = v;
      markDirty();
    },
  });
  return h('div', { class: 'cfg-field' + (opts.wide ? ' span-2' : '') },
    h('label', {}, label), el,
    opts.note ? h('div', { class: 'note' }, opts.note) : null);
}

function listField(label, obj, key, opts = {}) {
  const el = textareaEl((obj[key] || []).join('\n'), {
    placeholder: opts.placeholder || '',
    oninput: (e) => {
      const lines = e.target.value.split('\n').map(s => s.trim()).filter(Boolean);
      if (!lines.length && opts.optional) delete obj[key]; else obj[key] = lines;
      markDirty();
    },
  });
  el.style.minHeight = opts.tall ? '150px' : '72px';
  return h('div', { class: 'cfg-field span-2' },
    h('label', {}, label), el,
    opts.note ? h('div', { class: 'note' }, opts.note) : null);
}

function toggleField(label, desc, obj, key, dflt) {
  const on = obj[key] === undefined ? dflt : !!obj[key];
  const sw = h('div', { class: `switch ${on ? 'on' : ''}` });
  const row = h('div', { class: 'inline-toggle', onclick: () => {
    const now = !sw.classList.contains('on');
    sw.classList.toggle('on', now);
    if (now === dflt) delete obj[key]; else obj[key] = now;
    markDirty();
  } }, sw, h('div', {}, h('div', { class: 't-name' }, label), h('div', { class: 't-desc' }, desc)));
  return h('div', { class: 'cfg-field span-2' }, row);
}

function moduleRows(inst) {
  const wrap = h('div', {});
  const draw = () => {
    wrap.replaceChildren(
      ...(inst.modules || []).map((m, idx) => {
        const branchCell = h('div', {});
        const drawBranch = (choices) => {
          if (choices && choices.length) {
            const sel = h('select', { class: 'input', onchange: (e) => {
              m.branch = e.target.value; markDirty();
            } }, ...choices.map(b => h('option', { value: b }, b)));
            sel.value = choices.includes(m.branch) ? m.branch : choices[0];
            m.branch = sel.value;
            branchCell.replaceChildren(sel);
          } else {
            branchCell.replaceChildren(inputEl(m.branch, {
              placeholder: 'branch (blank = repo default)',
              oninput: (e) => { m.branch = e.target.value.trim(); markDirty(); } }));
          }
        };
        drawBranch(null);
        const look = h('button', {
          class: 'btn btn-sm btn-ghost btn-icon', title: 'Ask the repository which branches it has',
          onclick: async (e) => {
            const btn = e.currentTarget; btn.disabled = true;
            try {
              const r = await api('/api/config/probe-remote', {
                method: 'POST', body: JSON.stringify({ url: m.repo }) });
              if (r.error) { toast(r.error, 'err', 8000); return; }
              if (!m.branch || !r.branches.includes(m.branch)) m.branch = r.default_branch;
              drawBranch(r.branches);
              markDirty();
              toast(`${r.repo_name}: default branch is ${r.default_branch}`, 'ok', 4000);
            } catch (err) { toast(err.message, 'err', 8000); }
            finally { btn.disabled = false; }
          },
        }, '⌕');
        return h('div', { class: 'mod-row', style: 'grid-template-columns:minmax(110px,1fr) minmax(150px,2fr) 30px minmax(90px,.9fr) 30px' },
          inputEl(m.name, { placeholder: 'mod-name (directory under modules/)',
            oninput: (e) => { m.name = e.target.value.trim(); markDirty(); } }),
          inputEl(m.repo, { placeholder: 'https://github.com/…  (needed to clone it)',
            oninput: (e) => { m.repo = e.target.value.trim(); markDirty(); } }),
          look,
          branchCell,
          h('button', { class: 'btn btn-sm btn-ghost btn-icon',
            title: 'Remove this module — from the config, and optionally from disk',
            onclick: () => removeModule(inst, idx, draw) }, '✕'),
        );
      }),
      h('button', {
        class: 'btn btn-sm', style: 'margin-top:4px',
        onclick: () => {
          inst.modules = inst.modules || [];
          inst.modules.push({ name: '', repo: '', branch: '' });
          markDirty(); draw();
        },
      }, '+ Declare a module'),
      h('div', { class: 'note', style: 'margin-top:7px' },
        'Declaring pins a branch and lets the panel clone the module onto a fresh '
        + 'install. Modules already sitting in modules/ are picked up automatically '
        + 'either way — you do not need to list them here. Use ⌕ to ask the '
        + 'repository which branches it has; leave the branch blank to take its '
        + 'default, which is not always “master”.'),
    );
  };
  draw();
  return wrap;
}

function instanceEditor(inst, idx) {
  const card = h('div', { class: 'cfg-card' + (Cfg.open.has(idx) ? ' open' : '') });
  const title = h('h4', {}, inst.id || '(new installation)');
  let confirming = false;

  const del = h('button', {
    class: 'btn btn-sm btn-ghost', title: 'Remove from the panel',
    onclick: (e) => {
      e.stopPropagation();
      if (!confirming) {
        confirming = true;
        del.textContent = 'Remove?';
        del.classList.add('btn-danger');
        setTimeout(() => {
          if (!confirming) return;
          confirming = false; del.textContent = 'Remove'; del.classList.remove('btn-danger');
        }, 4000);
        return;
      }
      Cfg.data.instances.splice(idx, 1);
      Cfg.open = new Set([...Cfg.open].filter(i => i !== idx).map(i => (i > idx ? i - 1 : i)));
      markDirty();
      renderSettings();
    },
  }, 'Remove');

  card.append(
    h('div', { class: 'cfg-head', onclick: () => {
      Cfg.open.has(idx) ? Cfg.open.delete(idx) : Cfg.open.add(idx);
      card.classList.toggle('open');
    } },
      h('span', { class: 'cfg-caret', html: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></svg>' }),
      title,
      h('span', { class: 'chip' }, inst.label || '—'),
      inst.id === Cfg.running ? h('span', { class: 'chip chip-accent' }, 'building now') : null,
      h('div', { class: 'spacer' }),
      h('span', { class: 'faint mono', style: 'font-size:11px' }, inst.source || ''),
      del,
    ),
    h('div', { class: 'cfg-body' },
      h('div', { class: 'cfg-grid' },
        field('id', inst, 'id', { note: 'used in URLs and log names — letters, digits, . - _' }),
        field('label', inst, 'label', { note: 'shown on the card' }),
        field('flavor', inst, 'flavor', { placeholder: 'vanilla / playerbots', optional: true }),
        field('branch', inst, 'branch', { note: 'checked out by the pull step' }),
        field('source', inst, 'source', { wide: true, note: 'the git checkout containing CMakeLists.txt' }),
        field('build dir', inst, 'build', { wide: true, note: 'must be inside the source tree — this is what the wipe step deletes' }),
        field('install prefix', inst, 'install', { wide: true, note: 'CMAKE_INSTALL_PREFIX — bin/ and etc/ land here; must be inside the source tree' }),
        field('repo url', inst, 'repo', { wide: true, note: 'used to clone the tree if it is missing' }),
        field('jobs', inst, 'jobs', { optional: true, placeholder: `inherit (${Cfg.data.defaults?.jobs ?? Cfg.cpus})`, note: 'default -jN for this install' }),
        listField('extra cmake flags', inst, 'cmake_extra', {
          optional: true, placeholder: '-DWITH_SOMETHING=ON', note: 'one per line, appended after the shared defaults' }),
        toggleField('Discover modules automatically',
          'Pull and show every git checkout under modules/, not just the declared ones',
          inst, 'discover_modules', true),
        toggleField('Run servers under gdb',
          'A crash writes a full backtrace to logs/crashes/gdb-<time>.txt instead of '
          + 'leaving nothing behind. Costs a debugger in front of the process, so keep '
          + 'it off unless you are chasing a crash. Applies next time the server starts.',
          inst, 'gdb', false),
      ),
      h('div', { class: 'subhead' }, 'Declared modules', h('div', { class: 'rule' })),
      moduleRows(inst),
    ),
  );
  return card;
}

// Cloning a brand new installation: a git url and a destination. The instance
// is written to the config and the existing pull step does the clone, so there
// is one code path that clones, not two.
function cloneInstanceBox() {
  const state = { remote: null, target: null, branch: '' };
  const urlInput = inputEl('', { placeholder: 'https://github.com/azerothcore/azerothcore-wotlk.git' });
  const pathInput = inputEl('', { placeholder: '/mnt/disks/data/myrealm  (created by the clone)' });
  const idInput = inputEl('', { placeholder: 'id used in URLs and log names' });
  const branchWrap = h('div', {});
  const urlResult = h('div', {});
  const pathResult = h('div', {});
  const cloneBtn = h('button', { class: 'btn btn-primary btn-sm' }, 'Clone and add');
  cloneBtn.disabled = true;

  const refreshReady = () => {
    cloneBtn.disabled = !(state.remote && state.remote.ok && state.branch
                          && state.target && !state.target.error);
  };

  const lookUp = h('button', { class: 'btn btn-sm' }, 'Look up');
  lookUp.addEventListener('click', async () => {
    lookUp.disabled = true; lookUp.textContent = 'Looking…';
    try {
      const r = await api('/api/config/probe-remote', {
        method: 'POST', body: JSON.stringify({ url: urlInput.value }) });
      state.remote = r;
      if (r.error) {
        urlResult.replaceChildren(h('div', { class: 'probe-result', style: 'color:var(--err)' }, r.error));
        branchWrap.replaceChildren();
      } else {
        state.branch = r.default_branch;
        const sel = h('select', { class: 'input', onchange: (e) => {
          state.branch = e.target.value; refreshReady();
        } }, ...r.branches.map(b => h('option', { value: b },
          b + (b === r.default_branch ? '  (default)' : ''))));
        sel.value = r.default_branch;
        branchWrap.replaceChildren(h('div', { class: 'cfg-field', style: 'margin-top:10px' },
          h('label', {}, 'branch'), sel,
          h('div', { class: 'note' }, `${r.branches.length} branches on ${r.repo_name}`)));
        urlResult.replaceChildren(h('div', { class: 'probe-result' },
          h('div', {}, h('span', { class: 'k' }, 'repo'), r.repo_name),
          h('div', {}, h('span', { class: 'k' }, 'default'), r.default_branch || '(none)')));
        if (!idInput.value) idInput.value = r.suggested_id;
      }
    } catch (err) {
      urlResult.replaceChildren(h('div', { class: 'probe-result', style: 'color:var(--err)' }, err.message));
    } finally {
      lookUp.disabled = false; lookUp.textContent = 'Look up'; refreshReady();
    }
  });

  const checkPath = h('button', { class: 'btn btn-sm' }, 'Check');
  checkPath.addEventListener('click', async () => {
    checkPath.disabled = true;
    try {
      const t = await api('/api/config/probe-target', {
        method: 'POST', body: JSON.stringify({ path: pathInput.value }) });
      state.target = t;
      pathResult.replaceChildren(h('div', {
        class: 'probe-result', style: t.error ? 'color:var(--err)' : '' },
        t.error ? t.error : [
          h('div', {}, h('span', { class: 'k' }, 'source'), t.path),
          h('div', {}, h('span', { class: 'k' }, 'build'), t.build),
          h('div', {}, h('span', { class: 'k' }, 'prefix'), t.install),
          h('div', {}, h('span', { class: 'k' }, 'state'),
            t.exists ? (t.is_repo ? 'already a checkout — it will be updated, not re-cloned'
                                  : 'exists and is empty') : 'will be created'),
        ]));
      if (!idInput.value && t.suggested_id) idInput.value = t.suggested_id;
    } catch (err) {
      pathResult.replaceChildren(h('div', { class: 'probe-result', style: 'color:var(--err)' }, err.message));
    } finally { checkPath.disabled = false; refreshReady(); }
  });

  cloneBtn.addEventListener('click', async () => {
    cloneBtn.disabled = true;
    const id = (idInput.value || state.target.suggested_id || '').trim();
    const inst = {
      id, label: id, source: state.target.path,
      build: state.target.build, install: state.target.install,
      repo: urlInput.value.trim(), branch: state.branch, modules: [],
    };
    try {
      const cfg = (await api('/api/config')).config;
      if (cfg.instances.some(i => i.id === id)) throw new Error(`there is already an installation called ${id}`);
      cfg.instances.push(inst);
      await api('/api/config', { method: 'POST', body: JSON.stringify({ config: cfg }) });
      const res = await api('/api/jobs', {
        method: 'POST', body: JSON.stringify({ instance: id, steps: ['pull'] }) });
      closeModal();
      toast(`Added ${id} — cloning ${state.branch}`, 'ok');
      attachJob(res.job.id, true);
      refresh();
    } catch (err) {
      toast((err.data && err.data.errors ? err.data.errors.join(' · ') : err.message), 'err', 10000);
      cloneBtn.disabled = false;
    }
  });

  urlInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') lookUp.click(); });
  pathInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') checkPath.click(); });

  return h('div', {},
    h('div', { class: 'note', style: 'margin-bottom:8px' },
      'Give it a git url and where to put the source. The instance is added to the '
      + 'config and the pull step clones it, streaming into the console — the same '
      + 'step that keeps it up to date afterwards.'),
    h('div', { class: 'cfg-field' }, h('label', {}, 'git url'),
      h('div', { style: 'display:flex;gap:8px' }, urlInput, lookUp), urlResult),
    branchWrap,
    h('div', { class: 'cfg-field', style: 'margin-top:10px' }, h('label', {}, 'install location'),
      h('div', { style: 'display:flex;gap:8px' }, pathInput, checkPath),
      h('div', { class: 'note' }, 'The source tree. build/ and env/dist go inside it.'),
      pathResult),
    h('div', { class: 'cfg-field', style: 'margin-top:10px' }, h('label', {}, 'id'), idInput),
    h('div', { style: 'margin-top:12px' }, cloneBtn),
  );
}

function addInstanceBox() {
  const pathInput = inputEl('', { placeholder: '/mnt/disks/data/…  (source tree, or the directory holding it)' });
  const result = h('div', {});

  const detect = h('button', { class: 'btn btn-primary btn-sm', onclick: async () => {
    detect.disabled = true;
    try {
      const p = await api('/api/config/probe', {
        method: 'POST', body: JSON.stringify({ path: pathInput.value }) });
      if (p.error) {
        result.replaceChildren(h('div', { class: 'probe-result', style: 'color:var(--err)' }, p.error));
        return;
      }
      result.replaceChildren(h('div', { class: 'probe-result' },
        h('div', {}, h('span', { class: 'k' }, 'source'), p.source),
        h('div', {}, h('span', { class: 'k' }, 'found'),
          p.exists ? (p.looks_like_core ? 'an AzerothCore tree' : 'a directory, but no CMakeLists.txt + src/')
                   : h('span', { style: 'color:var(--err)' }, 'nothing at that path')),
        p.is_repo ? h('div', {}, h('span', { class: 'k' }, 'git'), `${p.branch || 'detached'} — ${p.repo || 'no origin'}`)
                  : h('div', {}, h('span', { class: 'k' }, 'git'), 'not a checkout'),
        h('div', {}, h('span', { class: 'k' }, 'modules'),
          p.modules.length ? p.modules.map(m => m.name).join(', ') : 'none'),
        h('div', { style: 'margin-top:9px' },
          h('button', { class: 'btn btn-sm btn-primary', onclick: () => {
            const inst = {
              id: p.suggested_id, label: p.suggested_label, source: p.source,
              build: p.build, install: p.install,
              repo: p.repo || '', branch: p.branch || 'master',
              modules: p.modules.filter(m => m.repo).map(m => ({ name: m.name, repo: m.repo, branch: m.branch || 'master' })),
            };
            Cfg.data.instances.push(inst);
            Cfg.open.add(Cfg.data.instances.length - 1);
            markDirty();
            renderSettings();
          } }, 'Add this installation')),
      ));
    } catch (err) {
      result.replaceChildren(h('div', { class: 'probe-result', style: 'color:var(--err)' }, err.message));
    } finally { detect.disabled = false; }
  } }, 'Detect');

  pathInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') detect.click(); });

  const body = h('div', {});
  const draw = () => {
    if (Cfg.addMode === 'clone') { body.replaceChildren(cloneInstanceBox()); return; }
    body.replaceChildren(
      h('div', { class: 'note', style: 'margin-bottom:8px' },
        'Point it at a source tree that is already on disk and it reads back the '
        + 'remote, branch, modules and the standard build/install paths. Everything '
        + 'stays editable afterwards.'),
      h('div', { style: 'display:flex;gap:8px' }, pathInput, detect),
      result,
      h('div', { style: 'margin-top:10px' },
        h('button', { class: 'btn btn-sm', onclick: () => {
          Cfg.data.instances.push({ id: '', label: '', source: '', build: '', install: '',
                                    repo: '', branch: 'master', modules: [] });
          Cfg.open.add(Cfg.data.instances.length - 1);
          markDirty(); renderSettings();
        } }, '+ Add a blank one instead')));
  };

  const modeTab = (id, label) => h('button', {
    class: `tab ${Cfg.addMode === id ? 'on' : ''}`,
    onclick: (e) => {
      Cfg.addMode = id;
      $$('.tab', e.currentTarget.parentElement).forEach(t => t.classList.remove('on'));
      e.currentTarget.classList.add('on');
      draw();
    },
  }, label);

  draw();
  return h('div', { class: 'cfg-card open', style: 'background:var(--surface)' },
    h('div', { class: 'cfg-body', style: 'border-top:0' },
      h('div', { class: 'subhead', style: 'margin-top:8px' }, 'Add an installation',
        h('div', { class: 'rule' }),
        h('div', { class: 'tabs' },
          modeTab('clone', 'Clone from git'), modeTab('detect', 'Use an existing tree'))),
      body,
    ));
}

/* strings in, correct JSON types out */
function normalizeConfig(data) {
  const out = JSON.parse(JSON.stringify(data));
  const num = (o, k) => {
    if (o[k] === '' || o[k] === null || o[k] === undefined) { delete o[k]; return; }
    const n = Number(o[k]);
    if (Number.isFinite(n)) o[k] = Math.round(n);
  };
  if (out.defaults) num(out.defaults, 'jobs');
  for (const inst of out.instances || []) {
    num(inst, 'jobs');
    for (const k of ['flavor', 'repo', 'cmake_extra']) {
      if (inst[k] === '' || (Array.isArray(inst[k]) && !inst[k].length)) delete inst[k];
    }
    inst.modules = (inst.modules || []).filter(
      m => (m.name || '').trim() || (m.repo || '').trim());
    if (!inst.modules.length) inst.modules = [];
  }
  return out;
}

function settingsBody() {
  const d = Cfg.data;
  if (Cfg.tab === 'instances') {
    return h('div', {},
      Cfg.running ? h('div', { class: 'okbox', style: 'color:var(--text-dim);background:var(--surface-2);border-color:var(--border)' },
        `A build is running on ${Cfg.running}. Saving is safe — it keeps the settings it started with.`) : null,
      ...(d.instances || []).map((inst, i) => instanceEditor(inst, i)),
      addInstanceBox(),
    );
  }
  if (Cfg.tab === 'realms') return realmsSettingsTab();
  if (Cfg.tab === 'database') return databaseSettingsTab();
  if (Cfg.tab === 'defaults') {
    d.defaults = d.defaults || {};
    return h('div', { class: 'cfg-grid' },
      field('jobs', d.defaults, 'jobs', { note: `default -jN when an install does not set its own (this host has ${Cfg.cpus} cores)` }),
      field('C compiler', d.defaults, 'cc'),
      field('C++ compiler', d.defaults, 'cxx'),
      listField('shared cmake flags', d.defaults, 'cmake_args', {
        tall: true,
        note: 'one per line, used by every installation. CMAKE_INSTALL_PREFIX, the compilers '
            + 'and the source/build dirs are set per install and must not be repeated here.' }),
    );
  }
  if (Cfg.tab === 'json') {
    const ta = textareaEl(Cfg.text, { class: 'json-editor', oninput: (e) => {
      Cfg.text = e.target.value; markDirty();
    } });
    return h('div', {},
      h('div', { class: 'note', style: 'margin-bottom:8px' },
        'Edited here, the file is saved exactly as validated and re-indented to 2 spaces. '
        + 'Switching back to the other tabs parses this text first.'),
      ta);
  }
  // backups
  return h('div', {},
    h('div', { class: 'note', style: 'margin-bottom:10px' },
      `Every save copies the previous file into config-backups/ (last ${Cfg.backups.length} kept). `
      + 'Restoring writes it back as the live config — which itself gets backed up first.'),
    ...(Cfg.backups.length ? Cfg.backups.map(b => h('div', { class: 'backup-row' },
        h('span', { class: 'mono' }, b.name),
        h('span', { class: 'faint' }, relTime(b.saved)),
        h('div', { class: 'spacer' }),
        h('span', { class: 'faint' }, bytes(b.size)),
        h('button', { class: 'btn btn-sm', onclick: async () => {
          try {
            const res = await api('/api/config/restore', {
              method: 'POST', body: JSON.stringify({ name: b.name }) });
            if (res.ok) {
              Cfg.data = res.config; Cfg.text = res.text; Cfg.backups = res.backups;
              Cfg.dirty = false; Cfg.errors = [];
              toast('Configuration restored', 'ok');
              renderSettings(); refresh();
            }
          } catch (err) { toast(err.message, 'err', 8000); }
        } }, 'Restore'))) 
      : [h('div', { class: 'faint' }, 'No backups yet — they appear after your first save.')]),
  );
}

function ensureShape(d) {
  const out = (d && typeof d === 'object' && !Array.isArray(d)) ? d : {};
  if (!Array.isArray(out.instances)) out.instances = [];
  if (!out.defaults || typeof out.defaults !== 'object') out.defaults = {};
  return out;
}

function realmsSettingsTab() {
  const d = Cfg.data;
  d.auth = d.auth || {};
  const ids = d.instances.map(i => i.id).filter(Boolean);

  const ownerSel = h('select', { class: 'input', onchange: (e) => {
    d.auth.owner = e.target.value; markDirty();
  } }, ...ids.map(id => h('option', { value: id }, id)));
  ownerSel.value = d.auth.owner || ids[0] || '';

  return h('div', {},
    h('div', { class: 'notebox' },
      'One authserver serves every realm. It is the only process allowed to migrate '
      + 'the shared auth database, so its install keeps ',
      h('span', { class: 'mono' }, 'Updates.EnableDatabases'),
      ' bit 1 while every worldserver gets 6 (world + characters). Each realm needs '
      + 'its own realm id, port, world DB, characters DB and DataDir — sharing any of '
      + 'them breaks both realms quietly rather than loudly, so the panel refuses to save it.'),
    h('div', { class: 'cfg-grid' },
      h('div', { class: 'cfg-field' },
        h('label', {}, 'authserver owned by'), ownerSel,
        h('div', { class: 'note' }, 'This install\u2019s authserver.conf is the live one. '
          + 'Do not start the authserver on the others.')),
      field('realm address for clients', d, 'realm_address', {
        placeholder: '192.168.1.210',
        note: 'default for new realms; each realm can override it below' }),
    ),
    h('div', { style: 'display:flex;gap:8px;align-items:center;margin-bottom:4px' },
      h('button', { class: 'btn btn-sm', onclick: async (e) => {
        const btn = e.currentTarget; btn.disabled = true;
        try {
          const preview = await api('/api/config/autoname', {
            method: 'POST', body: JSON.stringify({}) });
          if (!preview.changes) { toast('Database names are already collision-free', 'ok'); return; }
          const lines = preview.plan.filter(x => Object.keys(x.changes).length)
            .map(x => `${x.id}: ` + Object.entries(x.changes)
              .map(([k, v]) => `${x.current[k] || '(unset)'} → ${v}`).join(', '))
            .join('\n');
          if (!window.confirm(
              `Rename ${preview.changes} database name(s)?\n\n${lines}\n\n`
              + 'This changes which database each server uses. It does not rename an '
              + 'existing database, so anything already imported stays where it is.')) return;
          const res = await api('/api/config/autoname', {
            method: 'POST', body: JSON.stringify({ apply: true }) });
          toast(`${res.changes} name(s) reassigned`, 'ok');
          await openSettings();
          refresh();
        } catch (err) {
          toast((err.data && err.data.errors ? err.data.errors.join(' · ') : err.message), 'err', 10000);
        } finally { btn.disabled = false; }
      } }, 'Auto-assign database names'),
      h('span', { class: 'note' },
        'Derives acore_world_<id> and acore_characters_<id> for every realm, so no two share one.')),
    ...d.instances.map((inst, idx) => {
      inst.realm = inst.realm || {};
      const r = inst.realm;
      const on = r.enabled === undefined ? true : !!r.enabled;
      const sw = h('div', { class: `switch ${on ? 'on' : ''}` });
      return h('div', { class: 'cfg-card open', style: 'margin-top:12px' },
        h('div', { class: 'cfg-head', style: 'cursor:default' },
          h('h4', {}, inst.id || '(unnamed)'),
          inst.id === (d.auth.owner || ids[0]) ? h('span', { class: 'chip chip-accent' }, 'authserver') : null,
          h('div', { class: 'spacer' }),
          h('div', { class: 'inline-toggle', style: 'padding:5px 9px', onclick: () => {
            const now = !sw.classList.contains('on');
            sw.classList.toggle('on', now);
            if (now) delete r.enabled; else r.enabled = false;
            markDirty();
          } }, sw, h('div', { class: 't-name' }, 'in the realm list'))),
        h('div', { class: 'cfg-body' },
          h('div', { class: 'cfg-grid' },
            field('realm id', r, 'id', { note: 'must match realmlist.id — a mismatch drops sessions' }),
            field('realm name', r, 'name', { note: 'max 32 characters, unique' }),
            field('world server port', r, 'port'),
            field('gamebuild', r, 'gamebuild', { placeholder: '12340' }),
            field('world database', r, 'world_db'),
            field('characters database', r, 'characters_db'),
            field('address', r, 'address', { note: 'what external clients connect to' }),
            field('local address', r, 'local_address', { note: 'what LAN clients connect to' }),
            field('subnet mask', r, 'subnet_mask'),
            field('SOAP port', r, 'soap_port'),
            field('RA port', r, 'ra_port'),
            field('DataDir', r, 'data_dir', { wide: true,
              note: 'absolute path to this realm\u2019s extracted maps/vmaps/mmaps/dbc. '
                  + 'Relative paths resolve against the server\u2019s working directory '
                  + 'and cannot be fixed by a config reload.' }),
          )));
    }),
  );
}

function databaseSettingsTab() {
  const d = Cfg.data;
  d.auth = d.auth || {};
  d.auth.pools = d.auth.pools || {};
  const sec = Cfg.secrets || {};
  const POOLS = [
    ['login', 'LoginDatabaseInfo', 'The shared auth database — every realm uses this one'],
    ['world', 'WorldDatabaseInfo', 'Per realm; the account is granted only the realms\u2019 world databases'],
    ['characters', 'CharacterDatabaseInfo', 'Per realm; holds player data, so worth its own account'],
  ];

  const pwInputs = {};
  const result = h('div', {});

  const poolFields = POOLS.map(([pool, key, why]) => {
    d.auth.pools[pool] = d.auth.pools[pool] || {};
    const stored = (sec.pools || {})[pool];
    const shared = (sec.pool_shared || {})[pool];
    const pw = inputEl('', {
      type: 'password',
      placeholder: stored ? (shared ? '\u2022\u2022\u2022\u2022 (using the shared password)'
                                    : '\u2022\u2022\u2022\u2022 (stored)')
                          : 'not set',
    });
    pwInputs[pool] = pw;
    return h('div', { class: 'cfg-card open', style: 'margin-bottom:10px' },
      h('div', { class: 'cfg-head', style: 'cursor:default' },
        h('h4', {}, key),
        stored ? h('span', { class: 'chip chip-ok' }, 'password set')
               : h('span', { class: 'chip chip-warn' }, 'no password'),
        h('div', { class: 'spacer' })),
      h('div', { class: 'cfg-body' },
        h('div', { class: 'note', style: 'margin:8px 0 0' }, why),
        h('div', { class: 'cfg-grid' },
          field('user', d.auth.pools[pool], 'user', { placeholder: 'acore' }),
          h('div', { class: 'cfg-field' }, h('label', {}, 'password'), pw,
            h('div', { class: 'note' }, 'blank keeps the stored one')),
        )));
  });

  // per-installation overrides: usernames in the config, passwords in secrets
  const overrideInputs = {};
  const overrideRows = (d.instances || []).map(inst => {
    inst.realm = inst.realm || {};
    inst.realm.db_users = inst.realm.db_users || {};
    const have = (sec.instances || {})[inst.id] || [];
    const cells = ['world', 'characters'].map(pool => {
      const pw = inputEl('', {
        type: 'password',
        placeholder: have.includes(pool) ? '\u2022\u2022\u2022\u2022 (stored)' : 'inherits',
      });
      overrideInputs[`${inst.id}:${pool}`] = pw;
      return h('div', { class: 'cfg-field' },
        h('label', {}, `${pool} user / password`),
        h('div', { style: 'display:flex;gap:7px' },
          inputEl(inst.realm.db_users[pool] || '', {
            placeholder: 'inherits',
            oninput: (e) => {
              const v = e.target.value.trim();
              if (v) inst.realm.db_users[pool] = v; else delete inst.realm.db_users[pool];
              markDirty();
            },
          }), pw));
    });
    return h('div', { class: 'cfg-card open', style: 'margin-bottom:8px' },
      h('div', { class: 'cfg-head', style: 'cursor:default' },
        h('h4', {}, inst.id),
        have.length ? h('span', { class: 'chip chip-accent' }, `${have.length} override${have.length === 1 ? '' : 's'}`) : null,
        h('div', { class: 'spacer' })),
      h('div', { class: 'cfg-body' }, h('div', { class: 'cfg-grid' }, ...cells)));
  });

  const bootstrapBox = h('div', { style: 'margin-top:10px' });
  const adminUser = inputEl(sec.admin_user || '', { placeholder: 'acbuild_admin' });
  const adminPw = inputEl('', {
    type: 'password',
    placeholder: sec.has_admin_password ? '\u2022\u2022\u2022\u2022 (stored)' : 'not set',
  });

  const collectSecrets = () => {
    const body = {};
    const perPool = {};
    for (const [pool] of POOLS) if (pwInputs[pool].value) perPool[pool] = pwInputs[pool].value;
    if (Object.keys(perPool).length) body.db_passwords = perPool;
    const perInstance = {};
    for (const [k, el] of Object.entries(overrideInputs)) {
      if (!el.value) continue;
      const [id, pool] = k.split(':');
      perInstance[id] = perInstance[id] || {};
      perInstance[id][pool] = el.value;
    }
    if (Object.keys(perInstance).length) body.instances = perInstance;
    if (adminPw.value) body.admin_password = adminPw.value;
    if (adminUser.value !== (sec.admin_user || '')) body.admin_user = adminUser.value;
    return body;
  };

  return h('div', {},
    h('div', { class: 'notebox' },
      'Each of the three ',
      h('span', { class: 'mono' }, '*DatabaseInfo'),
      ' lines gets its own account. Passwords are kept in ',
      h('span', { class: 'mono' }, sec.path || 'secrets.json'),
      ' with 0600 permissions — never in instances.json, which is world readable — '
      + 'and are masked out of every API response, preview and job log. Usernames '
      + 'are not secret and live in the config.'),
    h('div', { class: 'cfg-grid' },
      field('host', d.auth, 'host', { placeholder: '127.0.0.1' }),
      field('port', d.auth, 'port', { placeholder: '3306' }),
      field('auth database', d.auth, 'auth_db', { placeholder: 'acore_auth',
        note: 'the one database every realm shares' }),
      field('realmlist refresh (s)', d.auth, 'realms_state_update_delay', {
        placeholder: '20', note: 'how often the authserver re-reads realmlist' }),
    ),
    h('div', { class: 'subhead' }, 'One account per pool', h('div', { class: 'rule' })),
    ...poolFields,
    h('div', { class: 'subhead' }, 'Per-installation overrides', h('div', { class: 'rule' })),
    h('div', { class: 'note', style: 'margin:-4px 0 9px' },
      'Optional. Leave blank and every realm shares the pool accounts above. Giving a '
      + 'realm its own characters account means a compromised worldserver cannot read '
      + 'another realm\u2019s player data.'),
    ...overrideRows,
    h('div', { class: 'subhead' }, 'Admin account', h('div', { class: 'rule' })),
    h('div', { class: 'note', style: 'margin:-4px 0 9px' },
      'Only used to CREATE DATABASE, CREATE USER and GRANT. It can be cleared once '
      + 'that is done. It must be an account that authenticates with a password: on '
      + 'Ubuntu, ',
      h('span', { class: 'mono' }, 'root@localhost'),
      ' uses the auth_socket plugin, which takes no password and only works over the '
      + 'unix socket as the OS root user — acbuild cannot use it.'),
    h('div', { class: 'cfg-grid' },
      h('div', { class: 'cfg-field' }, h('label', {}, 'admin user'), adminUser),
      h('div', { class: 'cfg-field' }, h('label', {}, 'admin password'), adminPw),
    ),
    h('div', { style: 'margin-top:10px' },
      h('button', { class: 'btn btn-sm', onclick: async (e) => {
        const btn = e.currentTarget; btn.disabled = true;
        try {
          const res = await api('/api/db/admin-bootstrap', {
            method: 'POST',
            body: JSON.stringify({ user: adminUser.value.trim() || 'acbuild_admin' }) });
          Cfg.secrets = res;
          bootstrapBox.replaceChildren(
            h('div', { class: 'note', style: 'margin-bottom:6px' },
              'Run this once as root. The password is already stored in secrets.json, '
              + 'so Test connection works straight afterwards.'),
            h('pre', { class: 'sql' }, res.command),
            h('div', { style: 'display:flex;gap:8px' },
              h('button', { class: 'btn btn-sm', onclick: async () => {
                try { await navigator.clipboard.writeText(res.command); toast('Copied', 'ok', 1800); }
                catch { toast('Clipboard blocked by the browser', 'warn'); }
              } }, 'Copy command'),
              h('span', { class: 'note' },
                `Creates ${res.user}@${res.host} with full privileges. `
                + 'Delete the file afterwards — it holds the password in clear.')));
        } catch (err) {
          bootstrapBox.replaceChildren(h('div', { class: 'testres bad' }, err.message));
        } finally { btn.disabled = false; }
      } }, 'Set up an admin account\u2026')),
    bootstrapBox,
    h('div', { style: 'display:flex;gap:8px;margin-top:16px' },
      h('button', { class: 'btn btn-primary btn-sm', onclick: async (e) => {
        const btn = e.currentTarget; btn.disabled = true;
        try {
          // usernames ride along with the config, passwords go to secrets
          if (Cfg.dirty) {
            await api('/api/config', { method: 'POST',
              body: JSON.stringify({ config: normalizeConfig(Cfg.data) }) });
            Cfg.dirty = false;
          }
          const body = collectSecrets();
          if (Object.keys(body).length) {
            Cfg.secrets = await api('/api/secrets', { method: 'POST', body: JSON.stringify(body) });
          }
          toast('Database settings saved', 'ok');
          renderSettings();
          refresh();
        } catch (err) {
          toast((err.data && err.data.errors ? err.data.errors.join(' \u00b7 ') : err.message), 'err', 10000);
          btn.disabled = false;
        }
      } }, 'Save users and passwords'),
      h('button', { class: 'btn btn-sm', onclick: async (e) => {
        const btn = e.currentTarget; btn.disabled = true; btn.textContent = 'Testing\u2026';
        try {
          const res = await api('/api/db/test', { method: 'POST', body: JSON.stringify(collectSecrets()) });
          result.replaceChildren(h('div', { class: 'testres' },
            ...res.results.map(r => {
              if (!r.configured) return h('div', { class: 'faint' }, `${r.account}: no credentials`);
              if (r.same_as_above) return h('div', { class: 'faint' }, `${r.account}: same account as above`);
              if (!r.ok) return h('div', { class: 'bad' },
                [`${r.account} (${r.user}): ${r.error || 'could not connect'}`]
                  .concat(r.explain || []).join('\n'));
              const bits = [`${r.account} (${r.user}): connected, MySQL ${r.version}`];
              if (r.auth_db_exists !== undefined) {
                bits.push(`  ${res.auth.auth_db}: ${r.auth_db_exists ? 'exists' : 'does not exist yet'}`);
                if (r.auth_db_exists) bits.push(`  realmlist: ${r.realmlist_exists ? 'present' : 'not created yet'}`);
              }
              return h('div', { class: 'ok' }, bits.join('\n'));
            })));
        } catch (err) {
          result.replaceChildren(h('div', { class: 'testres bad' }, err.message));
        } finally { btn.disabled = false; btn.textContent = 'Test connection'; }
      } }, 'Test connection'),
    ),
    result,
  );
}

function syncFromJsonTab() {
  if (Cfg.tab !== 'json') return true;
  try {
    Cfg.data = ensureShape(JSON.parse(Cfg.text));
    return true;
  } catch (err) {
    Cfg.errors = [`JSON syntax error: ${err.message}`];
    return false;
  }
}

function renderSettings() {
  if (Cfg.tab !== 'json') Cfg.text = JSON.stringify(normalizeConfig(Cfg.data), null, 2);

  const tab = (id, name) => h('button', {
    class: `tab ${Cfg.tab === id ? 'on' : ''}`,
    onclick: () => {
      if (!syncFromJsonTab()) { renderSettings(); return; }
      Cfg.tab = id; Cfg.errors = []; renderSettings();
    },
  }, name);

  const errbox = Cfg.errors.length
    ? h('div', { class: 'errbox' },
        h('b', {}, Cfg.errors.length === 1 ? 'Not saved — 1 problem:' : `Not saved — ${Cfg.errors.length} problems:`),
        h('ul', {}, Cfg.errors.map(e => h('li', {}, e))))
    : null;

  const saveBtn = h('button', { id: 'cfg-save', class: 'btn btn-primary', onclick: () => saveSettings() }, 'Save configuration');
  saveBtn.disabled = !Cfg.dirty;

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Configuration'),
      h('span', { id: 'cfg-dirty', class: 'dirty-dot', style: `visibility:${Cfg.dirty ? 'visible' : 'hidden'}`, title: 'unsaved changes' }),
      h('div', { style: 'flex:1' }),
      h('div', { class: 'tabs' },
        tab('instances', 'Installations'), tab('realms', 'Realms'),
        tab('database', 'Database'), tab('defaults', 'Defaults'),
        tab('json', 'JSON'), tab('backups', 'Backups')),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeSettings }, '✕'),
    ),
    h('div', { class: 'modal-body' }, errbox, settingsBody()),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint mono', style: 'font-size:11px' }, Cfg.path || ''),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeSettings }, 'Close'),
      saveBtn,
    ),
  );
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeSettings }, modal));
}

function closeSettings() {
  if (Cfg.dirty && !window.confirm('Discard unsaved configuration changes?')) return;
  Cfg.dirty = false;
  closeModal();
}

async function saveSettings() {
  if (!syncFromJsonTab()) { renderSettings(); return; }
  const body = Cfg.tab === 'json'
    ? { text: Cfg.text }
    : { config: normalizeConfig(Cfg.data) };
  try {
    const res = await api('/api/config', { method: 'POST', body: JSON.stringify(body) });
    Cfg.data = res.config; Cfg.text = res.text; Cfg.backups = res.backups;
    Cfg.errors = []; Cfg.dirty = false;
    toast(`Configuration saved — ${res.instances.length} installation${res.instances.length === 1 ? '' : 's'}`, 'ok');
    renderSettings();
    refresh();
  } catch (err) {
    Cfg.errors = (err.data && err.data.errors) || [err.message];
    renderSettings();
  }
}

async function openSettings() {
  try {
    const res = await api('/api/config');
    Cfg.data = ensureShape(res.config);
    Cfg.text = res.text;
    Cfg.backups = res.backups || [];
    try { Cfg.secrets = await api('/api/secrets'); } catch { Cfg.secrets = null; }
    Cfg.errors = res.errors || [];
    Cfg.cpus = res.cpus || 16;
    Cfg.running = res.running;
    Cfg.path = res.path;
    Cfg.dirty = false;
    Cfg.tab = res.config ? 'instances' : 'json';
    Cfg.open = new Set();
    renderSettings();
  } catch (err) {
    toast(err.message, 'err', 8000);
  }
}

// ---------------------------------------------------------------- realms
//
// Editing lives in the Config dialog; this view previews and applies. The plan
// endpoint reads only, so opening it is always safe.

const Realms = { plan: null, tab: 'changes', dropUser: false, wipe: null,
                 imp: { text: '', id: '', source: '', preview: null } };

function realmRow(entry, auth) {
  const r = entry.realm;
  return h('tr', { class: entry.is_auth_owner ? 'owner' : '' },
    h('td', { class: 'name' }, entry.id,
      entry.is_auth_owner ? h('span', { class: 'chip chip-accent', style: 'margin-left:7px' }, 'authserver') : null),
    h('td', {}, r.id),
    h('td', { class: 'name' }, r.name),
    h('td', {}, r.port),
    h('td', {}, r.world_db),
    h('td', {}, r.characters_db),
    h('td', {}, entry.is_auth_owner ? '1 (auth)' : '6'),
    h('td', {}, entry.pending
      ? h('span', { class: 'chip chip-warn' }, `${entry.pending} to write`)
      : h('span', { class: 'chip chip-ok' }, 'applied')),
    h('td', {}, h('div', { style: 'display:flex;gap:6px' },
      h('button', {
        class: 'btn btn-sm',
        title: `Create ${(entry.databases || []).join(', ')} and the accounts that use them`,
        onclick: () => createRealmDb(entry.id),
      }, 'Create DB & users'),
      h('button', {
        class: 'btn btn-sm',
        title: 'Download this realm\u2019s settings for another acbuild server',
        onclick: () => exportRealm(entry.id),
      }, 'Export'),
      h('button', {
        class: 'btn btn-sm btn-danger',
        title: 'Drop and recreate this realm\u2019s databases so the next start rebuilds them',
        onclick: () => openWipe(entry.id, false),
      }, 'Wipe DB'))),
  );
}

function diffFile(file) {
  const pending = file.changes.filter(c => c.action !== 'same');
  const same = file.changes.filter(c => c.action === 'same');
  return h('div', { class: 'diff-file' },
    h('div', { class: 'diff-head' },
      h('span', {}, file.name),
      h('span', { class: 'faint' }, file.path),
      h('div', { class: 'spacer' }),
      !file.exists ? h('span', { class: 'chip chip-err' }, 'not installed')
        : pending.length ? h('span', { class: 'chip chip-warn' }, `${pending.length} change${pending.length === 1 ? '' : 's'}`)
        : h('span', { class: 'chip chip-ok' }, 'up to date'),
    ),
    h('div', { class: 'diff-body' },
      ...pending.map(c => h('div', { class: `diff-row ${c.action}` },
        h('span', { class: 'verb' }, c.action),
        h('div', {}, h('span', { class: 'diff-key' }, c.key + ' = '),
          c.old !== null ? [h('span', { class: 'diff-old' }, c.old), ' '] : null,
          h('span', { class: 'diff-new' }, c.new)))),
      ...same.map(c => h('div', { class: 'diff-row same' },
        h('span', { class: 'verb' }, 'ok'),
        h('div', {}, h('span', { class: 'diff-key' }, c.key + ' = '), c.new))),
    ));
}

function sqlBlock(title, sql, note) {
  if (!sql || !sql.trim()) return null;
  const pre = h('pre', { class: 'sql' },
    ...sql.split('\n').map(line => line.startsWith('--')
      ? h('span', { class: 'c' }, line + '\n')
      : document.createTextNode(line + '\n')));
  return h('div', { style: 'margin-bottom:16px' },
    h('div', { class: 'sql-head' }, title, h('div', { class: 'spacer' }),
      h('button', {
        class: 'btn btn-sm btn-ghost',
        onclick: async () => {
          try { await navigator.clipboard.writeText(sql); toast('SQL copied', 'ok', 1800); }
          catch { toast('Clipboard blocked by the browser', 'warn'); }
        },
      }, 'Copy')),
    note ? h('div', { class: 'note', style: 'margin:-2px 0 6px' }, note) : null,
    pre);
}

async function applyRealmConfig(onlyId) {
  const targets = Realms.plan.instances
    .filter(e => (!onlyId || e.id === onlyId) && e.files.some(f => f.exists))
    .map(e => e.id);
  if (!targets.length) { toast('Nothing to apply', 'warn'); return; }
  let first = null;
  for (const id of targets) {
    try {
      const res = await api('/api/jobs', {
        method: 'POST',
        body: JSON.stringify({ instance: id, steps: ['realmconf'] }),
      });
      first = first || res.job.id;
    } catch (err) { toast(`${id}: ${err.message}`, 'err', 8000); }
  }
  closeModal();
  toast(`Applying realm config to ${targets.join(', ')}`, 'ok');
  if (first) attachJob(first, true);
  refresh();
}

function exportRealm(instanceId) {
  // straight to the browser as a download; the server keeps a copy in exports/
  const url = `/api/realms/export?instance=${encodeURIComponent(instanceId)}&download=1`;
  const a = h('a', { href: url, download: `${instanceId}.acbuild.json` });
  document.body.append(a);
  a.click();
  a.remove();
  toast(`Exported ${instanceId} — a copy is kept in acbuild/exports/`, 'ok', 6000);
}

async function previewImport() {
  const i = Realms.imp;
  try {
    i.preview = await api('/api/realms/import/preview', {
      method: 'POST',
      body: JSON.stringify({ bundle: i.text, id: i.id, source: i.source }) });
  } catch (err) {
    i.preview = { error: err.message };
  }
  renderRealms();
}

async function runImport() {
  const i = Realms.imp;
  try {
    const res = await api('/api/realms/import', {
      method: 'POST',
      body: JSON.stringify({ bundle: i.text, id: i.id, source: i.source }) });
    Realms.imp = { text: '', id: '', source: '', preview: null };
    closeModal();
    toast(`Imported ${res.instance.id} — ${res.conf_total} settings stored. `
          + 'Build it, then run Apply realm config and Apply imported settings.',
          'ok', 12000);
    refresh();
  } catch (err) {
    toast(err.message, 'err', 12000);
  }
}

function renderImportView() {
  const i = Realms.imp;
  const p = i.preview;

  const text = textareaEl(i.text, {
    class: 'json-editor', placeholder: 'paste the exported .acbuild.json here',
    oninput: (e) => { i.text = e.target.value; },
  });
  text.style.minHeight = '150px';

  const idInput = inputEl(i.id, { placeholder: 'installation id on this server',
    oninput: (e) => { i.id = e.target.value.trim(); } });
  const srcInput = inputEl(i.source, {
    placeholder: '/mnt/disks/data/<name>/azerothcore-wotlk',
    oninput: (e) => { i.source = e.target.value.trim(); } });

  const body = h('div', {},
    h('div', { class: 'notebox' },
      h('b', {}, 'What travels, and what cannot'),
      h('div', { style: 'margin-top:4px' },
        'An export carries the realm\u2019s settings, its module list and its '
        + 'preferred realm id and ports — every option that differs from the '
        + 'shipped .conf.dist. It deliberately carries no paths and no database '
        + 'credentials, because neither is valid on another machine. Realm '
        + 'identity that is already taken here gets reassigned.')),

    h('div', { class: 'cfg-grid' },
      h('div', { class: 'cfg-field span-2' }, h('label', {}, 'exported bundle'), text),
      h('div', { class: 'cfg-field' }, h('label', {}, 'id on this server'), idInput),
      h('div', { class: 'cfg-field' }, h('label', {}, 'source tree location'), srcInput,
        h('div', { class: 'note' }, 'build/ and env/dist go inside it')),
      h('div', { class: 'cfg-field span-2' },
        h('button', { class: 'btn btn-sm', onclick: previewImport }, 'Check')),
    ),

    p && p.error ? h('div', { class: 'errbox', style: 'margin-top:12px' }, p.error) : null,

    p && !p.error ? h('div', { style: 'margin-top:12px' },
      h('div', { class: 'subhead' }, 'What would happen', h('div', { class: 'rule' })),
      h('div', { class: 'opt-meta' },
        `from ${(p.bundle_from || {}).host || '?'} / `
        + `${(p.bundle_from || {}).instance || '?'}, exported ${relTime(p.exported_at)}
`
        + `core there: ${(p.bundle_from || {}).core_branch || '?'} `
        + `${(p.bundle_from || {}).core_commit || ''}`),
      h('div', { class: 'rtable-wrap', style: 'margin-top:10px' },
        h('table', { class: 'rtable' },
          h('tbody', {},
            h('tr', {}, h('td', {}, 'realm'),
              h('td', { class: 'mono' }, `${p.realm.id} · ${p.realm.name} · port ${p.realm.port}`)),
            h('tr', {}, h('td', {}, 'source'), h('td', { class: 'mono' }, p.source || '—')),
            h('tr', {}, h('td', {}, 'install'), h('td', { class: 'mono' }, p.install || '—')),
            h('tr', {}, h('td', {}, 'settings'),
              h('td', { class: 'mono' }, `${p.conf_total} across ${Object.keys(p.conf_files || {}).length} files`)),
            h('tr', {}, h('td', {}, 'modules'), h('td', { class: 'mono' }, String((p.modules || []).length))),
            h('tr', {}, h('td', {}, 'client data'),
              h('td', { class: 'mono' }, (p.client_data || {}).tag || 'none recorded'))))),

      (p.adjustments || []).length ? h('div', { class: 'okbox',
        style: 'margin-top:12px;color:var(--text-dim);background:var(--surface-2);border-color:var(--border)' },
        h('b', {}, 'Adjusted to fit this server'),
        h('div', { class: 'opt-meta', style: 'margin-top:4px' }, p.adjustments.join('\n'))) : null,

      (p.warnings || []).length ? h('div', { class: 'errbox', style: 'margin-top:12px' },
        h('b', {}, 'Needs your decision first'),
        h('ul', {}, p.warnings.map(w => h('li', {}, w)))) : null,

      h('div', { class: 'note', style: 'margin-top:12px' },
        'Importing only writes the installation into the config. Then: Pull, '
        + 'Configure, Compile, Install, Apply realm config, Apply imported '
        + 'settings, Create DB & users.'),
    ) : null,
  );

  const goBtn = h('button', { class: 'btn btn-primary', onclick: runImport },
    'Import this realm');
  goBtn.disabled = !(p && !p.error && p.ok);

  return { body, footer: [
    h('button', { class: 'btn', onclick: () => {
      Realms.imp.preview = null; Realms.tab = 'overview'; renderRealms();
    } }, '← Back'),
    h('div', { class: 'spacer' }),
    goBtn] };
}

async function openWipe(instanceId, includeAuth) {
  try {
    const preview = await api('/api/realms/wipe-preview', {
      method: 'POST',
      body: JSON.stringify({ instance: instanceId, include_auth: !!includeAuth }) });
    Realms.wipe = { instance: instanceId, preview, includeAuth: !!includeAuth,
                    backup: false, typed: '' };
    Realms.tab = 'wipe';
    renderRealms();
  } catch (err) { toast(err.message, 'err', 9000); }
}

async function runWipe() {
  const w = Realms.wipe;
  try {
    const res = await api('/api/jobs', {
      method: 'POST',
      body: JSON.stringify({ instance: w.instance, steps: ['dbwipe'],
                             confirm: w.typed, include_auth: w.includeAuth,
                             backup: w.backup }) });
    Realms.wipe = null;
    closeModal();
    toast(`Wiping ${w.instance}'s databases`, 'warn', 6000);
    attachJob(res.job.id, true);
    refresh();
  } catch (err) { toast(err.message, 'err', 10000); }
}

function renderWipeView() {
  const w = Realms.wipe;
  const p = w.preview;
  const rows = p.targets.map(t => h('div', { class: 'opt', style: 'grid-template-columns:1fr auto' },
    h('div', {},
      h('div', { class: 'opt-name' }, t.db,
        t.shared ? h('span', { class: 'chip chip-err', style: 'margin-left:8px' },
          'shared by every realm') : null),
      h('div', { class: 'opt-meta' },
        t.exists === false ? 'does not exist'
          : `${t.tables} tables · ${bytes(t.bytes || 0)}`)),
    h('div', { class: 'mono faint' }, t.pool)));

  const confirmInput = inputEl('', { placeholder: w.instance });
  const wipeBtn = h('button', { class: 'btn btn-danger' }, 'Drop and recreate');
  const sync = () => {
    w.typed = confirmInput.value.trim();
    wipeBtn.disabled = w.typed !== w.instance || p.blocking.length > 0 || !p.has_admin;
  };
  confirmInput.addEventListener('input', sync);

  const backupSw = h('div', { class: `switch ${w.backup ? 'on' : ''}` });
  const authSw = h('div', { class: `switch ${w.includeAuth ? 'on' : ''}` });

  const body = h('div', {},
    h('div', { class: 'errbox' },
      h('b', {}, 'This drops databases. It cannot be undone.'),
      h('div', { style: 'margin-top:5px;font-size:12px' },
        'They are recreated empty, and the next start of this realm\u2019s '
        + 'worldserver rebuilds the schema through Updates.AutoSetup. Characters on '
        + 'this realm are gone.')),

    h('div', { class: 'subhead' }, `Would be dropped — realm ${p.realm.id} “${p.realm.name}”`,
      h('div', { class: 'rule' })),
    ...rows,

    !w.includeAuth ? h('div', { class: 'notebox', style: 'margin-top:12px' },
      h('b', {}, `${p.auth_db} is left alone`),
      h('div', { style: 'margin-top:4px' },
        'It holds every account and the realm list, and all realms share it. '
        + 'Wiping it would delete the accounts for your other realms too.')) : null,

    p.blocking.length ? h('div', { class: 'errbox', style: 'margin-top:12px' },
      h('b', {}, 'Stop these first'),
      h('div', { style: 'margin-top:4px;font-size:12px' },
        p.blocking.map(b => `${b.name} for ${b.key.split('-')[0]} is ${b.state} (pid ${b.pid})`).join('; '),
        '. The schema is only rebuilt at start-up, so dropping it under a live '
        + 'server does not give a clean slate.')) : null,

    !p.has_admin ? h('div', { class: 'errbox', style: 'margin-top:12px' },
      'No admin account stored — dropping databases needs one. Set it under '
      + 'Config → Database.') : null,

    h('div', { class: 'cfg-grid', style: 'margin-top:14px' },
      h('div', { class: 'cfg-field span-2' },
        h('div', { class: 'inline-toggle', onclick: () => {
          w.backup = !w.backup; backupSw.classList.toggle('on', w.backup);
        } }, backupSw, h('div', {},
          h('div', { class: 't-name' }, 'Dump each database first'),
          h('div', { class: 't-desc' }, `mysqldump into ${p.dumps_to} before dropping`)))),
      h('div', { class: 'cfg-field span-2' },
        h('div', { class: 'inline-toggle', onclick: () => openWipe(w.instance, !w.includeAuth) },
          authSw, h('div', {},
            h('div', { class: 't-name' }, `Also wipe ${p.auth_db}`),
            h('div', { class: 't-desc' },
              'Deletes every account and the realm list, for all realms. '
              + 'Needs the authserver stopped as well.')))),
      h('div', { class: 'cfg-field span-2' },
        h('label', {}, `type “${w.instance}” to confirm`), confirmInput),
    ));

  sync();
  return { body, footer: [
    h('button', { class: 'btn', onclick: () => { Realms.wipe = null; Realms.tab = 'overview'; renderRealms(); } },
      '← Back'),
    h('div', { class: 'spacer' }),
    wipeBtn] , wipeBtn };
}

async function createRealmDb(instanceId) {
  const drop = Realms.dropUser;
  if (drop && !window.confirm(
      `Drop and recreate the database accounts for ${instanceId}?\n\n`
      + 'Dropping an account revokes every grant it holds, including grants for '
      + 'other realms that share it. Only do this if you mean to reset it.')) return;
  try {
    const res = await api('/api/jobs', {
      method: 'POST',
      body: JSON.stringify({ instance: instanceId, steps: ['dbcreate'], drop_user: drop }),
    });
    closeModal();
    toast(`Creating databases and users for ${instanceId}`, 'ok');
    attachJob(res.job.id, true);
    refresh();
  } catch (err) { toast(err.message, 'err', 9000); }
}

async function applyRealmDb() {
  const owner = Realms.plan.auth.owner;
  try {
    const res = await api('/api/jobs', {
      method: 'POST', body: JSON.stringify({ instance: owner, steps: ['realmdb'] }) });
    closeModal();
    toast('Applying database changes', 'ok');
    attachJob(res.job.id, true);
  } catch (err) { toast(err.message, 'err', 8000); }
}

function renderRealms() {
  const p = Realms.plan;
  const pendingTotal = p.instances.reduce((n, e) => n + e.pending, 0);

  const tab = (id, name) => h('button', {
    class: `tab ${Realms.tab === id ? 'on' : ''}`,
    onclick: () => { Realms.tab = id; renderRealms(); },
  }, name);

  let body, wipeFooter = null;
  if (Realms.tab === 'import') {
    const built = renderImportView();
    body = built.body;
    wipeFooter = built.footer;
  } else if (Realms.tab === 'wipe' && Realms.wipe) {
    const built = renderWipeView();
    body = built.body;
    wipeFooter = built.footer;
    built.wipeBtn.addEventListener('click', runWipe);
  } else if (Realms.tab === 'motd') {
    const inst = Motd.instance || (p.instances[0] || {}).id || '';
    if (inst && !Motd.data && !Motd.loading) loadMotd(inst);
    body = motdTab(inst);
  } else if (Realms.tab === 'data') {
    const inst = RealmData.instance || (p.instances[0] || {}).id || '';
    // loadRealmData re-renders, so the guard has to be the in-flight flag and
    // not "overview is empty" - that recurses until the stack gives out
    if (inst && !RealmData.overview && !RealmData.loading) loadRealmData(inst);
    body = dataTab(inst);
  } else if (Realms.tab === 'changes') {
    body = h('div', {},
      ...p.instances.map(e => h('div', { style: 'margin-bottom:18px' },
        h('div', { class: 'subhead', style: 'margin-top:0' },
          `${e.id} — realm ${e.realm.id} · ${e.realm.name}`,
          h('div', { class: 'rule' }),
          e.pending ? h('button', {
            class: 'btn btn-sm', onclick: () => applyRealmConfig(e.id),
          }, 'Apply this one') : null,
          h('button', { class: 'btn btn-sm', onclick: () => createRealmDb(e.id) },
            'Create DB & users')),
        ...e.files.map(diffFile))));
  } else if (Realms.tab === 'sql') {
    const dropSw = h('div', { class: `switch ${Realms.dropUser ? 'on' : ''}` });
    body = h('div', {},
      h('div', { class: 'inline-toggle', style: 'margin-bottom:12px', onclick: () => {
        Realms.dropUser = !Realms.dropUser;
        dropSw.classList.toggle('on', Realms.dropUser);
      } }, dropSw, h('div', {},
        h('div', { class: 't-name' }, 'Drop and recreate accounts'),
        h('div', { class: 't-desc' },
          'Matches AzerothCore\u2019s create_mysql.sql exactly. Off by default: dropping '
          + 'an account revokes every grant it holds, including other realms\u2019.'))),
      sqlBlock('1 · Databases and users — all realms', p.sql.create,
        'Needs an admin account. Safe to re-run: the accounts and databases are '
        + 'created only if missing, and the passwords are re-applied either way.'),
      ...p.instances.map(e => sqlBlock(
        `1b · ${e.id} only`, e.create_sql,
        `Just this realm: ${(e.databases || []).join(', ')}`)),
      sqlBlock('2 · Realm registry', p.sql.realmlist,
        'Runs against the shared auth database. It only works once that database has '
        + 'been populated, because realmlist does not exist before then.'),
      sqlBlock('Recovery · Reset stuck flags', p.sql.reset_flags,
        'A realm invisible in the client list is usually stuck at flag 3.'),
      sqlBlock('Optional · Unmanaged rows', p.sql.prune,
        'Commented out on purpose — review before running.'),
    );
  } else {
    body = h('div', {},
      h('div', { class: 'notebox' },
        h('b', {}, 'Why these settings'),
        h('ul', {}, p.notes.map(n => h('li', {}, n)))),
      h('div', { class: 'rtable-wrap' },
        h('table', { class: 'rtable' },
          h('thead', {}, h('tr', {},
            ...['install', 'realm', 'name', 'port', 'world db', 'characters db',
              'updates', 'config', 'databases']
              .map(t => h('th', {}, t)))),
          h('tbody', {}, ...p.instances.map(e => realmRow(e, p.auth))))),
      h('div', { class: 'cfg-grid', style: 'margin-top:16px' },
        h('div', { class: 'cfg-field' }, h('label', {}, 'auth database'),
          h('div', { class: 'mono' }, p.auth.auth_db)),
        h('div', { class: 'cfg-field' }, h('label', {}, 'authserver owned by'),
          h('div', { class: 'mono' }, p.auth.owner || '—')),
        h('div', { class: 'cfg-field' }, h('label', {}, 'realm address'),
          h('div', { class: 'mono' }, p.realm_address)),
        h('div', { class: 'cfg-field' }, h('label', {}, 'mysql client'),
          h('div', { class: 'mono' }, p.mysql ? 'available' : 'not installed')),
      ));
  }

  const conflicts = p.conflicts.length
    ? h('div', { class: 'errbox' },
        h('b', {}, `${p.conflicts.length} thing${p.conflicts.length === 1 ? '' : 's'} to fix before applying:`),
        h('ul', {}, p.conflicts.map(c => h('li', {}, c))))
    : null;

  const applyBtn = h('button', {
    class: 'btn btn-primary', onclick: () => applyRealmConfig(null),
  }, pendingTotal ? `Write ${pendingTotal} setting${pendingTotal === 1 ? '' : 's'}` : 'Config already applied');
  applyBtn.disabled = !!p.conflicts.length || !pendingTotal;

  const dbBtn = h('button', { class: 'btn', onclick: applyRealmDb }, 'Register realms');
  dbBtn.disabled = !!p.conflicts.length || !p.mysql;

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Realms'),
      h('span', { class: 'chip' }, `${p.instances.length} behind one authserver`),
      h('div', { style: 'flex:1' }),
      h('div', { class: 'tabs' }, tab('overview', 'Overview'), tab('changes', 'Config changes'),
        tab('sql', 'SQL'), tab('data', 'Data'), tab('motd', 'MOTD')),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕'),
    ),
    h('div', { class: 'modal-body' }, wipeFooter ? null : conflicts, body),
    wipeFooter ? h('div', { class: 'modal-foot' }, ...wipeFooter)
    : h('div', { class: 'modal-foot' },
      h('button', {
        class: 'btn btn-sm', title: 'Import a realm exported from another acbuild server',
        onclick: () => { Realms.tab = 'import'; renderRealms(); },
      }, 'Import a realm\u2026'),
      h('button', {
        class: 'btn btn-sm btn-ghost',
        title: 'Clears a realm stuck invisible at flag 3',
        onclick: async () => {
          try {
            const res = await api('/api/realms/reset-flags', { method: 'POST' });
            toast('Realm flags reset', 'ok');
            console.log(res.rows);
          } catch (err) { toast(err.message, 'err', 8000); }
        },
      }, 'Reset flags'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeModal }, 'Close'),
      dbBtn, applyBtn,
    ),
  );
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
}

async function openRealms() {
  try {
    Realms.plan = await api('/api/realms');
    Realms.tab = 'overview';
    renderRealms();
  } catch (err) {
    toast(err.message, 'err', 8000);
  }
}

// ---------------------------------------------------------------- services

const Svc = { list: [], logsOpen: new Set(), busy: new Set(), portal: null };

function duration(seconds) {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.floor(seconds);
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${sec}s`;
  return `${sec}s`;
}

async function serviceAction(key, action) {
  if (Svc.busy.has(key)) return;
  Svc.busy.add(key);
  renderServices();
  try {
    const res = await api(`/api/services/${key}/${action}`, { method: 'POST' });
    const msg = res.messages.filter(Boolean).join(' · ');
    toast(msg || `${action} done`, res.ok ? 'ok' : 'err', res.ok ? 4000 : 12000);
    if (!res.ok) Svc.logsOpen.add(key);   // a failure is only useful with its log
  } catch (err) {
    toast(err.message, 'err', 10000);
  } finally {
    Svc.busy.delete(key);
    await refreshServices();
  }
}

function serviceCard(s) {
  const busy = Svc.busy.has(s.key);
  const showLogs = Svc.logsOpen.has(s.key);

  let pillText = 'Stopped', facts = [];
  if (!s.installed) pillText = 'Not built';
  else if (s.state === 'running') pillText = 'Running';
  else if (s.state === 'stopping') pillText = 'Stopping';
  else if (s.state === 'restarting') pillText = 'Restarting';
  else if (s.state === 'exited') pillText = `Exited (code ${s.exit_code ?? '?'})`;

  if (s.state === 'running' || s.state === 'stopping') {
    facts = [
      ['pid', s.pid],
      ['uptime', duration(s.uptime)],
      ['memory', s.rss ? bytes(s.rss) : '—'],
      ['port ' + s.port, s.listening ? 'listening' : 'not bound'],
    ];
  } else {
    facts = [
      ['port', s.port],
      ['config', s.configured ? 'present' : 'missing'],
      ['binary', s.installed ? 'built' : 'not built'],
    ];
  }

  const inFlight = s.state === 'stopping' || s.state === 'restarting';
  const btn = (label, action, cls) => {
    const b = h('button', { class: `btn btn-sm ${cls || ''}`, onclick: () => serviceAction(s.key, action) }, label);
    const running = s.state === 'running';
    b.disabled = busy || inFlight || !s.installed || !s.configured
      || (action === 'start' && running) || (action === 'stop' && !running);
    return b;
  };

  const logs = [];
  if (showLogs) {
    if (s.server_log_tail && s.server_log_tail.length) {
      logs.push(h('div', { class: 'lg-head' }, `${s.server_log} — the server's own log`));
      logs.push(...s.server_log_tail.map(l => h('div', {
        class: /error|could not|denied|fail/i.test(l) ? 'bad' : '',
      }, l)));
    }
    if (s.log && s.log.length) {
      logs.push(h('div', { class: 'lg-head' }, `${s.console} — console output`));
      logs.push(...s.log.map(l => h('div', {}, l)));
    }
    if (!logs.length) logs.push(h('div', { class: 'faint' }, 'No output yet.'));
  }

  const subtitle = s.kind === 'world' && s.realm_id !== undefined
    ? `${s.instance} · realm ${s.realm_id} “${s.realm_name}”`
    : `${s.instance} · ${s.auth_db ? 'shared ' + s.auth_db : s.binary}`;

  return h('div', { class: `svc ${s.state}` },
    h('div', { class: 'svc-pill' },
      (busy || inFlight) ? h('span', { class: 'spinner' }) : h('span', { class: 'beat' }), pillText),
    h('div', { class: 'svc-id' },
      h('h3', {}, s.name,
        s.kind === 'auth' ? h('span', { class: 'chip chip-accent', style: 'margin-left:8px' }, 'shared') : null,
        s.adopted ? h('span', {
          class: 'chip', style: 'margin-left:8px',
          title: 'Matched by its config path - acbuild did not start it, but can stop it',
        }, 'started elsewhere') : null),
      h('div', { class: 'sub' }, subtitle)),
    h('div', { class: 'svc-facts' },
      ...facts.map(([k, v]) => h('div', { class: 'svc-fact' },
        h('span', { class: 'v' }, String(v)), h('span', { class: 'k' }, k)))),
    h('div', { class: 'svc-actions' },
      btn('Start', 'start', 'btn-primary'),
      btn('Stop', 'stop', 'btn-danger'),
      btn('Restart', 'restart'),
      h('button', {
        class: 'btn btn-sm btn-ghost',
        onclick: () => {
          Svc.logsOpen.has(s.key) ? Svc.logsOpen.delete(s.key) : Svc.logsOpen.add(s.key);
          renderServices();
        },
      }, showLogs ? 'Hide log' : 'Log')),
    !s.installed ? h('div', { class: 'svc-warn' },
      `${s.binary} does not exist — build and install ${s.instance} first.`) : null,
    s.installed && !s.configured ? h('div', { class: 'svc-warn' },
      `${s.conf} is missing — the install step creates it from the shipped .conf.dist.`) : null,
    s.state === 'stopping' ? h('div', { class: 'svc-warn' },
      `Shutting down — a worldserver saves every online player first. It has `
      + `${Math.round(s.grace)}s before it is killed`
      + (s.stopping_for ? ` (${Math.round(s.stopping_for)}s so far).` : '.')) : null,
    s.port_clash && s.port_clash.length ? h('div', { class: 'svc-warn' },
      `Port ${s.port} is also configured for ${s.port_clash.join(', ')}. `
      + 'Whichever starts second cannot bind it — apply the realm config to give '
      + 'each realm its own port.') : null,
    s.kind === 'world' && s.data_dir_ready === false ? h('div', { class: 'svc-warn' },
      `No maps or dbc found in ${s.data_dir} — the worldserver needs extracted `
      + 'client data there and will exit without it.') : null,
    s.message && s.state !== 'running' ? h('div', { class: 'svc-warn' }, s.message) : null,
    s.strays && s.strays.length ? h('div', { class: 'svc-warn' },
      `Another ${s.name} process is running outside acbuild `
      + `(pid ${s.strays.map(x => x.pid).join(', ')}). `
      + (s.kind === 'auth'
          ? 'Only one may serve a given auth database — stop the other one.'
          : 'That may be another realm\u2019s worldserver, which is fine, or a '
            + 'leftover of this one, which is not.')) : null,
    showLogs ? h('div', { class: 'svc-logs' }, ...logs) : null,
  );
}

function renderServices() {
  const root = $('#services');
  if (!root) return;
  if (!Svc.list.length) {
    root.replaceChildren(h('div', { class: 'faint', style: 'font-size:12.5px' },
      'No authserver configured — set the owner under Config → Realms.'));
    return;
  }
  root.replaceChildren(...Svc.list.map(serviceCard),
    Svc.portal ? portalCard(Svc.portal) : null);
}

async function refreshServicesNow() {
  try {
    const res = await api('/api/services');
    Svc.list = res.services || [];
    Svc.portal = res.portal || null;
    renderServices();
  } catch {
    /* the main refresh already reports an unreachable server */
  }
}

// ---------------------------------------------------------------- client data

const Data = { plan: null, releases: null, tag: '', keep: false, force: false };

function dataDirChips(st) {
  const order = ['maps', 'vmaps', 'mmaps', 'dbc', 'Cameras'];
  return h('div', { class: 'cd-dirs' }, ...order.map(name => {
    const d = (st.dirs || {})[name] || {};
    return h('span', { class: `cd-dir ${d.exists && d.entries ? 'on' : ''}` },
      name, h('span', { class: 'n' }, d.exists ? String(d.entries) : '—'));
  }));
}

async function saveDataDir(instanceId, value, btn) {
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = 'Saving…';
  try {
    const cfg = (await api('/api/config')).config;
    const inst = cfg.instances.find(i => i.id === instanceId);
    if (!inst) throw new Error('instance not found');
    inst.realm = inst.realm || {};
    inst.realm.data_dir = value.trim();
    await api('/api/config', { method: 'POST', body: JSON.stringify({ config: cfg }) });
    toast(`${instanceId}: DataDir saved`, 'ok');
    await openClientData(Data.tag);
  } catch (err) {
    toast((err.data && err.data.errors ? err.data.errors.join(' · ') : err.message), 'err', 9000);
    btn.disabled = false;
    btn.textContent = old;
  }
}

async function fetchClientData(instanceId) {
  if (!Data.tag) { toast('Pick a version first', 'warn'); return; }
  try {
    const res = await api('/api/jobs', {
      method: 'POST',
      body: JSON.stringify({
        instance: instanceId, steps: ['clientdata'],
        tag: Data.tag, keep_archive: Data.keep, force: Data.force,
      }),
    });
    closeModal();
    toast(`Fetching ${Data.tag} for ${instanceId}`, 'ok');
    attachJob(res.job.id, true);
    refresh();
  } catch (err) {
    toast(err.message, 'err', 9000);
  }
}

function clientDataInstance(inst) {
  const pathInput = inputEl(inst.data_dir || '', { placeholder: '/absolute/path/to/data' });
  const saveBtn = h('button', { class: 'btn btn-sm' }, 'Save path');
  saveBtn.addEventListener('click', () => saveDataDir(inst.instance, pathInput.value, saveBtn));

  const installed = inst.installed;
  let badge;
  if (!inst.absolute) badge = h('span', { class: 'chip chip-err' }, 'not an absolute path');
  else if (installed) badge = h('span', { class: 'chip chip-ok' }, `${installed.tag} installed`);
  else if (inst.ready) badge = h('span', { class: 'chip chip-ok' }, 'data present');
  else badge = h('span', { class: 'chip chip-warn' }, 'no data');

  return h('div', { class: 'cd-inst' },
    h('div', { class: 'cd-top' },
      h('h4', {}, inst.label || inst.instance),
      h('span', { class: 'chip' }, inst.instance),
      badge,
      h('div', { class: 'spacer' }),
      inst.free !== null && inst.free !== undefined
        ? h('span', { class: 'faint mono', style: 'font-size:11px' }, `${bytes(inst.free)} free`) : null,
      h('button', {
        class: 'btn btn-sm btn-primary',
        onclick: () => fetchClientData(inst.instance),
      }, installed && installed.tag === Data.tag && !Data.force
        ? `Re-fetch ${Data.tag || ''}`.trim() : `Fetch ${Data.tag || ''}`.trim()),
    ),
    h('div', { class: 'cd-path' }, pathInput, saveBtn),
    dataDirChips(inst),
    installed ? h('div', { class: 'note', style: 'margin-top:7px' },
      `${installed.tag} · ${installed.entries} entries · ${bytes(installed.bytes || 0)} · `
      + `extracted ${relTime(installed.extracted_at)}`) : null,
  );
}

function renderClientData() {
  const p = Data.plan, rel = Data.releases;
  const releases = (rel && rel.releases) || [];

  const sel = h('select', { class: 'input', onchange: (e) => { Data.tag = e.target.value; renderClientData(); } },
    ...releases.map(r => h('option', { value: r.tag },
      `${r.tag} — ${r.name} · ${bytes(r.asset.size)} · ${(r.published || '').slice(0, 10)}`)));
  if (Data.tag) sel.value = Data.tag;

  const toggle = (label, desc, key) => {
    const sw = h('div', { class: `switch ${Data[key] ? 'on' : ''}` });
    return h('div', { class: 'inline-toggle', onclick: () => {
      Data[key] = !Data[key];
      sw.classList.toggle('on', Data[key]);
      renderClientData();
    } }, sw, h('div', {}, h('div', { class: 't-name' }, label), h('div', { class: 't-desc' }, desc)));
  };

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Client data'),
      h('span', { class: 'chip' }, `${releases.length} releases`),
      rel && rel.stale ? h('span', { class: 'chip chip-warn' }, 'offline — cached list') : null,
      h('div', { style: 'flex:1' }),
      h('button', {
        class: 'btn btn-sm', onclick: async (e) => {
          e.currentTarget.disabled = true;
          try {
            Data.releases = await api('/api/clientdata/releases?refresh=1');
            toast('Release list refreshed', 'ok', 2000);
          } catch (err) { toast(err.message, 'err', 8000); }
          renderClientData();
        },
      }, 'Refresh list'),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕'),
    ),
    h('div', { class: 'modal-body' },
      h('div', { class: 'notebox' },
        'Extracted maps, vmaps, mmaps, dbc and Cameras from ',
        h('a', { href: 'https://github.com/wowgaming/client-data/releases', target: '_blank',
                 rel: 'noreferrer', style: 'color:var(--accent)' }, 'wowgaming/client-data'),
        '. The chosen archive is downloaded, unpacked into the realm’s DataDir and then '
        + 'deleted. Downloads resume if interrupted, and a worldserver only reads DataDir '
        + 'at start-up, so restart it afterwards.'),
      h('div', { class: 'cfg-grid', style: 'margin-bottom:6px' },
        h('div', { class: 'cfg-field span-2' }, h('label', {}, 'version'), sel),
        h('div', { class: 'cfg-field' }, toggle('Keep the archive',
          'Skip the cleanup — saves re-downloading for the next realm', 'keep')),
        h('div', { class: 'cfg-field' }, toggle('Force',
          'Fetch and extract even if this version is already installed', 'force')),
      ),
      h('div', { class: 'subhead' }, 'Per installation', h('div', { class: 'rule' })),
      ...(p ? p.instances.map(clientDataInstance) : []),
      p && p.archives && p.archives.length ? h('div', {},
        h('div', { class: 'subhead' }, 'Archives kept on disk', h('div', { class: 'rule' })),
        ...p.archives.map(a => h('div', { class: 'backup-row' },
          h('span', { class: 'mono' }, a.name),
          h('div', { class: 'spacer' }),
          h('span', { class: 'faint' }, bytes(a.size)))),
        h('div', { class: 'note' }, `In ${p.download_dir}`)) : null,
    ),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint', style: 'font-size:11.5px' },
        'Around 1.2 GB per download, several times that once unpacked.'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeModal }, 'Close'),
    ),
  );
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
}

async function openClientData(keepTag) {
  try {
    const [plan, rel] = await Promise.all([
      api('/api/clientdata'),
      Data.releases ? Promise.resolve(Data.releases) : api('/api/clientdata/releases'),
    ]);
    Data.plan = plan;
    Data.releases = rel;
    Data.tag = keepTag || Data.tag
      || ((rel.releases && rel.releases[0] && rel.releases[0].tag) || '');
    renderClientData();
  } catch (err) {
    toast(err.message, 'err', 9000);
  }
}

// ---------------------------------------------------------------- conf editor
//
// The form is generated from the file itself: AzerothCore documents every
// option in a comment block above it, so the labels, help text, defaults and
// value lists all come from the file being edited. Nothing here knows what a
// worldserver option is, which is what keeps it working across releases.

const ConfUI = {
  files: null, instance: '', file: '', data: null,
  changes: {}, search: '', modifiedOnly: false, open: new Set(),
  copy: null,          // { from, preview, picked:Set } while comparing installs
};

function optionMeta(o) {
  const bits = [];
  if (o.default) bits.push(`default ${o.default}`);
  if (o.min) bits.push(`range ${o.min}–${o.max}`);
  if (o.documented_with && o.documented_with.length)
    bits.push(`documented with ${o.documented_with.join(', ')}`);
  return bits.join('  ·  ');
}

function optionExtras(o) {
  const out = [];
  for (const key of ['Values', 'Range', 'Example', 'Note', 'Important', 'Format', 'Formula']) {
    if (o.doc[key]) out.push(`${key}: ${o.doc[key]}`);
  }
  return out.join('\n');
}

function optionRow(o) {
  const current = ConfUI.changes[o.name] !== undefined ? ConfUI.changes[o.name] : o.value;
  const changed = ConfUI.changes[o.name] !== undefined && ConfUI.changes[o.name] !== o.value;

  const row = h('div', { class: `opt ${changed ? 'changed' : ''} ${o.obsolete ? 'obsolete' : ''}` });
  const setValue = (v) => {
    if (v === o.value) delete ConfUI.changes[o.name]; else ConfUI.changes[o.name] = v;
    row.classList.toggle('changed', ConfUI.changes[o.name] !== undefined);
    nameEl.replaceChildren(o.name, ConfUI.changes[o.name] !== undefined
      ? h('span', { class: 'dot', title: 'changed, not yet saved' }) : '');
    updateConfFooter();
  };

  let control;
  if (o.secret) {
    control = h('div', {},
      inputEl(current, { disabled: true }),
      h('div', { class: 'opt-secret' },
        'Holds a password — edit it under Config → Database, which keeps it out of '
        + 'this file’s view.'));
  } else if (o.type === 'bool') {
    const sw = h('div', { class: `switch ${current === '1' ? 'on' : ''}` });
    control = h('div', { class: 'inline-toggle', style: 'padding:6px 10px', onclick: () => {
      const now = !sw.classList.contains('on');
      sw.classList.toggle('on', now);
      setValue(now ? '1' : '0');
    } }, sw, h('div', { class: 't-name' }, current === '1' ? 'enabled' : 'disabled'));
    // keep the label in step with the switch
    const label = control.querySelector('.t-name');
    control.addEventListener('click', () => {
      label.textContent = sw.classList.contains('on') ? 'enabled' : 'disabled';
    });
  } else if (o.type === 'enum' && o.choices.length) {
    // A dropdown built from the documented values, plus a way out: a config
    // file that lists two of them does not always mean only two are valid.
    const box = h('div', {});
    const asNumber = () => {
      const inp = inputEl(ConfUI.changes[o.name] !== undefined ? ConfUI.changes[o.name] : o.value,
        { type: 'number', oninput: (e) => setValue(e.target.value) });
      box.replaceChildren(inp,
        h('button', { class: 'reset', onclick: asSelect }, 'back to the listed values'));
      inp.focus();
    };
    const asSelect = () => {
      const value = ConfUI.changes[o.name] !== undefined ? ConfUI.changes[o.name] : o.value;
      const known = o.choices.some(c => c.value === value);
      const sel = h('select', { class: 'input', onchange: (e) => {
        if (e.target.value === '\u0000other') { asNumber(); return; }
        setValue(e.target.value);
      } },
        ...o.choices.map(c => h('option', { value: c.value }, `${c.value} — ${c.label}`)),
        known ? null : h('option', { value: value }, `${value} — (current)`),
        h('option', { value: '\u0000other' }, 'Other…'));
      sel.value = value;
      box.replaceChildren(sel);
    };
    asSelect();
    control = box;
  } else {
    const inp = inputEl(current, {
      type: (o.type === 'int' || o.type === 'float') ? 'number' : 'text',
      step: o.type === 'float' ? 'any' : '1',
      oninput: (e) => setValue(e.target.value),
    });
    if (o.min) { inp.min = o.min; inp.max = o.max; }
    control = inp;
  }

  const nameEl = h('div', { class: 'opt-name' }, o.name,
    changed ? h('span', { class: 'dot' }) : '');

  const extras = optionExtras(o);
  row.append(
    nameEl,
    h('div', { class: 'opt-ctl' }, control,
      (!o.secret && o.default && o.default.replace(/"/g, '') !== o.value)
        ? h('button', { class: 'reset', onclick: () => {
            const d = o.default.replace(/^"|"$/g, '');
            setValue(d);
            renderConfBody();
          } }, `reset to default (${o.default})`) : null),
    o.doc.Description ? h('div', { class: 'opt-desc' }, o.doc.Description) : null,
    (optionMeta(o) || extras)
      ? h('div', { class: 'opt-meta' }, [optionMeta(o), extras].filter(Boolean).join('\n'))
      : null,
    o.obsolete ? h('div', { class: 'opt-meta', style: 'color:var(--err)' },
      'not present in this version’s .conf.dist — Sync will remove it') : null,
  );
  return row;
}

function matchingOptions() {
  const q = ConfUI.search.trim().toLowerCase();
  const out = [];
  for (const section of ConfUI.data.sections) {
    for (const o of section.options) {
      if (ConfUI.modifiedOnly && ConfUI.changes[o.name] === undefined) continue;
      if (q && !(o.name.toLowerCase().includes(q)
                 || (o.doc.Description || '').toLowerCase().includes(q)
                 || section.name.toLowerCase().includes(q))) continue;
      out.push({ section: section.name, option: o });
    }
  }
  return out;
}

async function previewCopy(from) {
  try {
    const preview = await api('/api/conf/copy', {
      method: 'POST',
      body: JSON.stringify({ from, to: ConfUI.instance, file: ConfUI.file }) });
    ConfUI.copy = { from, preview, picked: new Set(preview.changes.map(c => c.name)) };
    renderConfBody();
  } catch (err) { toast(err.message, 'err', 9000); }
}

async function applyCopy() {
  const { from, picked } = ConfUI.copy;
  if (!picked.size) { toast('Nothing selected', 'warn'); return; }
  try {
    const res = await api('/api/conf/copy', {
      method: 'POST',
      body: JSON.stringify({ from, to: ConfUI.instance, file: ConfUI.file,
                             only: [...picked], apply: true }) });
    toast(`Copied ${res.applied.length} setting${res.applied.length === 1 ? '' : 's'} `
          + `from ${from}`, 'ok', 6000);
    ConfUI.copy = null;
    await loadConfFile(ConfUI.instance, ConfUI.file);
  } catch (err) { toast(err.message, 'err', 10000); }
}

function renderCopyView(root) {
  const { from, preview, picked } = ConfUI.copy;
  const rows = preview.changes.map(c => {
    const box = h('input', { type: 'checkbox' });
    box.checked = picked.has(c.name);
    box.addEventListener('change', () => {
      box.checked ? picked.add(c.name) : picked.delete(c.name);
      count.textContent = `${picked.size} of ${preview.changes.length} selected`;
    });
    return h('div', { class: 'opt', style: 'grid-template-columns:24px 1fr' },
      box,
      h('div', {},
        h('div', { class: 'opt-name' }, c.name,
          h('span', { class: 'conf-count', style: 'margin-left:8px' }, c.section)),
        h('div', { class: 'opt-meta' },
          h('span', { class: 'diff-old' }, c.to), '  →  ',
          h('span', { class: 'diff-new' }, c.from))));
  });
  const count = h('span', { class: 'conf-count' },
    `${picked.size} of ${preview.changes.length} selected`);

  root.replaceChildren(
    h('div', { style: 'display:flex;gap:8px;align-items:center;margin-bottom:12px' },
      h('button', { class: 'btn btn-sm', onclick: () => { ConfUI.copy = null; renderConfBody(); } },
        '← Back'),
      h('b', {}, `${from} → ${ConfUI.instance}`),
      count,
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-sm', onclick: () => {
        preview.changes.forEach(c => picked.add(c.name)); renderCopyView(root);
      } }, 'All'),
      h('button', { class: 'btn btn-sm', onclick: () => { picked.clear(); renderCopyView(root); } },
        'None'),
      h('button', { class: 'btn btn-sm btn-primary', onclick: applyCopy }, 'Copy selected')),

    preview.skipped_managed.length ? h('div', { class: 'notebox' },
      h('b', {}, `${preview.skipped_managed.length} settings left alone — this install owns them`),
      h('div', { style: 'margin-top:4px' },
        'Realm identity, ports, database connections and paths are per install. '
        + 'Copying them would give two realms the same id, port or character database.'),
      h('div', { class: 'opt-meta', style: 'margin-top:6px' },
        preview.skipped_managed.map(m => `${m.name}: keeping ${m.yours}`).join('\n'))) : null,

    preview.skipped_missing.length ? h('div', { class: 'okbox',
      style: 'color:var(--text-dim);background:var(--surface-2);border-color:var(--border)' },
      `${preview.skipped_missing.length} option(s) exist on ${from} but not here — `
      + 'different version, so they are skipped: '
      + preview.skipped_missing.slice(0, 10).join(', ')) : null,

    h('div', { class: 'conf-count', style: 'margin:10px 0' },
      `${preview.identical} settings already match`),
    ...(rows.length ? rows
      : [h('div', { class: 'faint', style: 'padding:14px' },
          'Nothing else differs — the two files already agree.')]),
  );
}

function renderConfBody() {
  const root = $('#conf-body');
  if (!root) return;
  if (!ConfUI.data) { root.replaceChildren(h('div', { class: 'faint' }, 'Loading…')); return; }
  if (ConfUI.copy) { renderCopyView(root); return; }

  const filtering = ConfUI.search.trim() || ConfUI.modifiedOnly;
  if (filtering) {
    const hits = matchingOptions();
    root.replaceChildren(
      h('div', { class: 'conf-count', style: 'margin-bottom:8px' },
        `${hits.length} of ${ConfUI.data.count} options`),
      ...hits.slice(0, 300).map(x => optionRow(x.option)),
      hits.length > 300 ? h('div', { class: 'faint', style: 'padding:10px' },
        `…and ${hits.length - 300} more. Narrow the search.`) : null);
    return;
  }

  root.replaceChildren(...ConfUI.data.sections.map(section => {
    const open = ConfUI.open.has(section.name);
    const changedHere = section.options.filter(o => ConfUI.changes[o.name] !== undefined).length;
    const body = h('div', { class: 'conf-sec-body' });
    if (open) body.append(...section.options.map(optionRow));
    const card = h('div', { class: 'conf-sec' },
      h('div', { class: 'conf-sec-head', onclick: () => {
        ConfUI.open.has(section.name) ? ConfUI.open.delete(section.name)
                                      : ConfUI.open.add(section.name);
        renderConfBody();
      } },
        h('span', { class: 'cfg-caret', style: open ? 'transform:rotate(90deg)' : '',
          html: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></svg>' }),
        section.name || '(unnamed)',
        changedHere ? h('span', { class: 'chip chip-warn' }, `${changedHere} changed`) : null,
        h('div', { class: 'spacer' }),
        h('span', { class: 'conf-count' }, `${section.options.length}`)),
      open ? body : null);
    return card;
  }));
}

function updateConfFooter() {
  const n = Object.keys(ConfUI.changes).length;
  const btn = $('#conf-save');
  if (btn) {
    btn.disabled = !n;
    btn.textContent = n ? `Save ${n} change${n === 1 ? '' : 's'}` : 'No changes';
  }
}

// Pending conf edits live only in ConfUI.changes until Save posts them. Every
// path that reloads or closes the editor used to drop them silently, which
// looks exactly like a save that did not stick.
function closeConfEditor() {
  if (confirmDiscardConf()) closeModal();
}

function confirmDiscardConf() {
  const n = Object.keys(ConfUI.changes).length;
  if (!n) return true;
  return window.confirm(
    `${n} unsaved change${n === 1 ? '' : 's'} to ${ConfUI.file}.\n\n`
    + 'Leaving now discards them. Press Cancel, then Save, to keep them.');
}

async function loadConfFile(instance, file) {
  ConfUI.instance = instance; ConfUI.file = file;
  ConfUI.changes = {}; ConfUI.open = new Set(); ConfUI.data = null; ConfUI.copy = null;
  renderConfEditor();
  try {
    ConfUI.data = await api(`/api/conf?instance=${encodeURIComponent(instance)}`
                            + `&file=${encodeURIComponent(file)}`);
  } catch (err) {
    toast(err.message, 'err', 9000);
  }
  renderConfEditor();
}

async function syncConfFile() {
  try {
    const preview = await api('/api/conf/sync', {
      method: 'POST',
      body: JSON.stringify({ instance: ConfUI.instance, file: ConfUI.file }) });
    const removed = preview.removed.map(x => x.name);
    const added = preview.added.map(x => x.name);
    if (!removed.length && !added.length) {
      toast('Already matches the shipped file for this version', 'ok');
      return;
    }
    const lines = [
      `Rebuild ${ConfUI.file} from the version shipped with this build?`, '',
      `Keeps your ${preview.preserved} changed value(s).`,
      removed.length ? `Removes ${removed.length} option(s) no longer in this version:\n  ${removed.slice(0, 12).join(', ')}` : '',
      added.length ? `Adds ${added.length} new option(s) at their defaults:\n  ${added.slice(0, 12).join(', ')}` : '',
      '', 'The current file is backed up first.',
    ].filter(Boolean);
    if (!window.confirm(lines.join('\n'))) return;
    const res = await api('/api/conf/sync', {
      method: 'POST',
      body: JSON.stringify({ instance: ConfUI.instance, file: ConfUI.file, apply: true }) });
    toast(`Synced — ${res.removed.length} removed, ${res.added.length} added`, 'ok', 7000);
    await loadConfFile(ConfUI.instance, ConfUI.file);
  } catch (err) { toast(err.message, 'err', 9000); }
}

function renderConfEditor() {
  const files = ConfUI.files || { instances: [] };
  const inst = files.instances.find(i => i.instance === ConfUI.instance)
               || files.instances[0] || { files: [] };

  const instSel = h('select', { class: 'input', onchange: (e) => {
    if (!confirmDiscardConf()) { e.target.value = ConfUI.instance; return; }
    const next = files.instances.find(i => i.instance === e.target.value);
    loadConfFile(e.target.value, (next.files[0] || {}).id || '');
  } }, ...files.instances.map(i => h('option', { value: i.instance }, i.instance)));
  instSel.value = ConfUI.instance;

  const fileSel = h('select', { class: 'input', onchange: (e) => {
    if (!confirmDiscardConf()) { e.target.value = ConfUI.file; return; }
    loadConfFile(ConfUI.instance, e.target.value);
  } },
    ...inst.files.filter(f => f.exists).map(f => h('option', { value: f.id }, f.id)));
  fileSel.value = ConfUI.file;

  const search = inputEl(ConfUI.search, { placeholder: 'search name or description…' });
  let timer;
  search.addEventListener('input', (e) => {
    clearTimeout(timer);
    const v = e.target.value;
    timer = setTimeout(() => { ConfUI.search = v; renderConfBody(); }, 160);
  });

  const modSw = h('div', { class: `switch ${ConfUI.modifiedOnly ? 'on' : ''}` });
  // only installs that actually have this same file can be copied from
  const others = files.instances.filter(i => i.instance !== ConfUI.instance
    && i.files.some(f => f.id === ConfUI.file && f.exists));
  const drift = ConfUI.data && ConfUI.data.drift;
  const obsolete = drift ? drift.removed.length : 0;
  const fresh = drift ? drift.added.length : 0;

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Config files'),
      ConfUI.data ? h('span', { class: 'chip' }, `${ConfUI.data.count} options`) : null,
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕')),
    h('div', { class: 'modal-body' },
      h('div', { class: 'conf-bar' },
        instSel, fileSel,
        h('div', { class: 'grow' }, search),
        h('div', { class: 'inline-toggle', style: 'padding:6px 10px', onclick: () => {
          ConfUI.modifiedOnly = !ConfUI.modifiedOnly;
          modSw.classList.toggle('on', ConfUI.modifiedOnly);
          renderConfBody();
        } }, modSw, h('div', { class: 't-name' }, 'changed only')),
        others.length ? h('select', {
          class: 'input', style: 'max-width:190px',
          onchange: (e) => { if (e.target.value) previewCopy(e.target.value); e.target.value = ''; },
        }, h('option', { value: '' }, 'Copy from…'),
           ...others.map(i => h('option', { value: i.instance }, i.instance))) : null),
      ConfUI.data ? h('div', { class: 'note', style: 'margin:10px 0' },
        'Every field, its help text and its default are read out of ',
        h('span', { class: 'mono' }, ConfUI.data.path),
        ' — the form follows whatever this build ships.') : null,
      (obsolete || fresh) ? h('div', {
        class: obsolete ? 'errbox' : 'okbox',
        style: obsolete ? '' : 'color:var(--text-dim);background:var(--surface-2);border-color:var(--border)' },
        h('b', {}, obsolete
          ? `${obsolete} option${obsolete === 1 ? '' : 's'} no longer exist in this version`
          : `${fresh} new option${fresh === 1 ? '' : 's'} in this version`),
        h('div', { style: 'margin-top:5px;font-size:12px' },
          [obsolete ? `Removed upstream: ${drift.removed.map(x => x.name).slice(0, 8).join(', ')}` : '',
           fresh ? `Added upstream: ${drift.added.map(x => x.name).slice(0, 8).join(', ')}` : '']
            .filter(Boolean).join(' · ')),
        h('button', { class: 'btn btn-sm', style: 'margin-top:8px', onclick: syncConfFile },
          'Sync with this version')) : null,
      h('div', { id: 'conf-body' })),
    h('div', { class: 'modal-foot' },
      ConfUI.data ? h('button', { class: 'btn btn-sm btn-ghost', onclick: syncConfFile },
        'Sync with .dist') : null,
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeConfEditor }, 'Close'),
      h('button', { id: 'conf-save', class: 'btn btn-primary', onclick: saveConfChanges },
        'No changes')),
  );
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeConfEditor }, modal));
  renderConfBody();
  updateConfFooter();
}

async function saveConfChanges() {
  const changes = ConfUI.changes;
  if (!Object.keys(changes).length) return;
  try {
    const res = await api('/api/conf', {
      method: 'POST',
      body: JSON.stringify({ instance: ConfUI.instance, file: ConfUI.file, changes }) });
    toast(`Saved ${res.applied.length} change${res.applied.length === 1 ? '' : 's'} to ${ConfUI.file}`,
          'ok', 6000);
    await loadConfFile(ConfUI.instance, ConfUI.file);
    refresh();
  } catch (err) {
    toast(err.message, 'err', 10000);
  }
}

async function openConfEditor(instance, file) {
  try {
    ConfUI.files = await api('/api/conf/files');
    const first = ConfUI.files.instances[0];
    const inst = instance || ConfUI.instance || (first && first.instance) || '';
    const entry = ConfUI.files.instances.find(i => i.instance === inst) || first;
    const wanted = file || ConfUI.file
      || ((entry.files.find(f => f.id === 'worldserver.conf') || entry.files[0] || {}).id);
    await loadConfFile(inst, wanted);
  } catch (err) { toast(err.message, 'err', 9000); }
}

// ---------------------------------------------------------------- console
//
// Commands go to the running worldserver's own console, so everything obeys the
// server's command handling, permissions and logging. acbuild never writes to
// the game databases itself.

const Term = { instance: '', size: 0, history: [], hpos: -1, timer: null, running: false };

function termAppend(lines, cls) {
  const view = $('#term-view');
  if (!view) return;
  const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 60;
  for (const line of lines) view.append(h('div', { class: cls || '' }, line));
  while (view.childElementCount > 3000) view.firstElementChild.remove();
  if (atBottom) view.scrollTop = view.scrollHeight;
}

async function termLoad(instance) {
  Term.instance = instance;
  Term.size = 0;
  const view = $('#term-view');
  if (view) view.replaceChildren(h('div', { class: 'sys' }, 'loading…'));
  try {
    const res = await api(`/api/console?instance=${encodeURIComponent(instance)}`);
    Term.size = res.size;
    Term.running = res.running;
    if (view) view.replaceChildren();
    termAppend(res.lines || []);
    if (!res.running) termAppend([`— ${instance}'s worldserver is not running —`], 'sys');
    updateTermState();
  } catch (err) {
    if (view) view.replaceChildren(h('div', { class: 'err' }, err.message));
  }
}

async function termPoll() {
  if (!Term.instance || !$('#term-view')) return;
  try {
    const res = await api(`/api/console?instance=${encodeURIComponent(Term.instance)}`
                          + `&from=${Term.size}`);
    if (res.size !== Term.size) {
      Term.size = res.size;
      termAppend(res.lines || []);
    }
    if (res.running !== Term.running) { Term.running = res.running; updateTermState(); }
  } catch { /* the panel shows the error on the next send */ }
}

function updateTermState() {
  const input = $('#term-cmd');
  const send = $('#term-send');
  const pill = $('#term-state');
  if (input) input.disabled = !Term.running;
  if (send) send.disabled = !Term.running;
  if (pill) {
    pill.textContent = Term.running ? 'running' : 'not running';
    pill.className = `chip ${Term.running ? 'chip-ok' : 'chip-warn'}`;
  }
}

async function termSend(command) {
  const cmd = (command || '').trim();
  if (!cmd) return;
  Term.history.push(cmd);
  Term.hpos = Term.history.length;
  try {
    const res = await api('/api/console', {
      method: 'POST', body: JSON.stringify({ instance: Term.instance, command: cmd }) });
    Term.size = res.size || Term.size;
    // the server echoes the command itself, so only its reply is appended
    termAppend(res.output || []);
  } catch (err) {
    termAppend([`! ${err.message}`], 'err');
  }
}

function quickAccountForm() {
  const user = inputEl('', { placeholder: 'username' });
  const pass = inputEl('', { type: 'password', placeholder: 'password' });
  const level = h('select', { class: 'input' },
    ...[['0', 'Player (0)'], ['1', 'Moderator (1)'], ['2', 'Game Master (2)'],
        ['3', 'Administrator (3)']].map(([v, l]) => h('option', { value: v }, l)));
  const realm = h('select', { class: 'input' },
    h('option', { value: '-1' }, 'All realms (-1)'),
    ...((App.state && App.state.instances) || []).map(i =>
      h('option', { value: String((i.client_data && i.realm_id) || '') },
        `${i.id}`)));

  const realmIds = {};
  for (const i of ((App.state && App.state.instances) || [])) realmIds[i.id] = i.id;

  const go = h('button', { class: 'btn btn-sm btn-primary', onclick: async () => {
    go.disabled = true;
    try {
      const body = {
        instance: Term.instance, username: user.value.trim(), password: pass.value,
        gmlevel: level.value, realm_id: realm.value,
      };
      const res = await api('/api/accounts', { method: 'POST', body: JSON.stringify(body) });
      termAppend(res.output || []);
      if (res.gmlevel) termAppend(res.gmlevel.output || []);
      if (res.log_scrubbed) termAppend(
        [`(password removed from ${res.log_scrubbed} line(s) of the server's console log)`], 'sys');
      pass.value = '';
      if (res.ok) user.value = '';
    } catch (err) {
      termAppend([`! ${err.message}`], 'err');
    } finally { go.disabled = false; }
  } }, 'Create account');

  const setGm = h('button', { class: 'btn btn-sm', onclick: async () => {
    setGm.disabled = true;
    try {
      const res = await api('/api/accounts/gmlevel', { method: 'POST',
        body: JSON.stringify({ instance: Term.instance, username: user.value.trim(),
                               gmlevel: level.value, realm_id: realm.value }) });
      termAppend(res.output || [`! ${res.error || 'failed'}`], res.ok ? '' : 'err');
    } catch (err) { termAppend([`! ${err.message}`], 'err'); }
    finally { setGm.disabled = false; }
  } }, 'Set GM level only');

  return h('div', {},
    h('div', { class: 'subhead' }, 'Accounts', h('div', { class: 'rule' })),
    h('div', { class: 'note', style: 'margin:-4px 0 6px' },
      'Runs ', h('span', { class: 'mono' }, 'account create'), ' and ',
      h('span', { class: 'mono' }, 'account set gmlevel'),
      ' on this server — the same commands you would type below. The first account '
      + 'is made this way too: the console needs no credentials. Level 4 is the '
      + 'console\\u2019s own and the server refuses to grant it.'),
    h('div', { class: 'quick' },
      h('div', { class: 'cfg-field' }, h('label', {}, 'username'), user),
      h('div', { class: 'cfg-field' }, h('label', {}, 'password'), pass),
      h('div', { class: 'cfg-field' }, h('label', {}, 'gm level'), level),
      h('div', { class: 'cfg-field' }, h('label', {}, 'realm'), realm),
      h('div', { style: 'display:flex;gap:8px' }, go, setGm)));
}

function renderConsole() {
  const worlds = (Svc.list || []).filter(s => s.kind === 'world');
  const instSel = h('select', { class: 'input', style: 'max-width:170px',
    onchange: (e) => termLoad(e.target.value) },
    ...worlds.map(s => h('option', { value: s.instance }, s.instance)));
  instSel.value = Term.instance;

  const cmd = inputEl('', { id: 'term-cmd', placeholder: 'server info' });
  cmd.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { const v = cmd.value; cmd.value = ''; termSend(v); }
    else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (Term.hpos > 0) { Term.hpos--; cmd.value = Term.history[Term.hpos] || ''; }
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (Term.hpos < Term.history.length - 1) { Term.hpos++; cmd.value = Term.history[Term.hpos] || ''; }
      else { Term.hpos = Term.history.length; cmd.value = ''; }
    }
  });

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Console'),
      instSel,
      h('span', { id: 'term-state', class: 'chip' }, '—'),
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: () => {
        clearInterval(Term.timer); Term.timer = null; closeModal();
      } }, '✕')),
    h('div', { class: 'modal-body' },
      h('div', { class: 'note', style: 'margin-bottom:8px' },
        'This is the worldserver\\u2019s own console. Anything you can type at the '
        + 'server terminal works here, including ',
        h('span', { class: 'mono' }, '.server shutdown'),
        '. Passwords typed in a command are blanked out of the server\\u2019s console '
        + 'log afterwards, because its CLI echoes what it reads.'),
      h('div', { id: 'term-view', class: 'term' }),
      h('div', { class: 'term-input' },
        h('span', { class: 'prompt' }, 'AC>'), cmd,
        h('button', { id: 'term-send', class: 'btn btn-sm btn-primary', onclick: () => {
          const v = cmd.value; cmd.value = ''; termSend(v);
        } }, 'Send')),
      quickAccountForm()),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint', style: 'font-size:11.5px' },
        'Commands run as the server console, which has full permissions.'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: () => {
        clearInterval(Term.timer); Term.timer = null; closeModal();
      } }, 'Close')),
  );
  $('#modal-root').replaceChildren(h('div', { class: 'overlay' }, modal));
  setTimeout(() => cmd.focus(), 60);
}

async function openConsole(instance) {
  await refreshServices();
  const worlds = (Svc.list || []).filter(s => s.kind === 'world');
  if (!worlds.length) { toast('No worldserver configured', 'warn'); return; }
  const preferred = instance || Term.instance
    || (worlds.find(s => s.state === 'running') || worlds[0]).instance;
  renderConsole();
  await termLoad(preferred);
  clearInterval(Term.timer);
  Term.timer = setInterval(termPoll, 2500);
}

// ---------------------------------------------------------------- remove a module
//
// The ✕ beside a declared module removes it from the config. On its own that
// leaves the directory in modules/, where cmake still finds and compiles it —
// so this also offers to delete it from disk, after showing what is there.

async function removeModule(inst, idx, redraw) {
  const mod = inst.modules[idx];
  const name = (mod.name || '').trim();

  const dropDeclaration = () => {
    inst.modules.splice(idx, 1);
    markDirty();
    closeModal();
    redraw();
  };

  if (!name) { dropDeclaration(); return; }

  let state = null;
  try {
    state = await api('/api/modules/preview', {
      method: 'POST', body: JSON.stringify({ instance: inst.id, name }) });
  } catch {
    // not on disk (never cloned, or already deleted) — nothing to delete
    state = null;
  }

  if (!state) {
    dropDeclaration();
    toast(`${name} removed from the config; nothing of it on disk`, 'ok');
    return;
  }

  const atRisk = [].concat(
    state.modified.map(l => `modified: ${l.trim()}`),
    state.untracked.map(l => `untracked: ${l}`),
    state.unpushed.map(l => (state.no_upstream ? 'never pushed anywhere: ' : 'unpushed commit: ') + l));

  const forceSw = h('div', { class: 'switch' });
  let force = false;
  const diskBtn = h('button', { class: 'btn btn-danger' }, 'Delete from disk');
  const syncDisk = () => { diskBtn.disabled = atRisk.length > 0 && !force; };

  diskBtn.addEventListener('click', async () => {
    if (Cfg.dirty) {
      toast('Save or discard your other config changes first — deleting also '
            + 'rewrites the config', 'warn', 9000);
      return;
    }
    diskBtn.disabled = true;
    try {
      const res = await api('/api/modules/delete', {
        method: 'POST',
        body: JSON.stringify({ instance: inst.id, name, confirm: name,
                               remove_declaration: true, force }) });
      closeModal();
      toast(`${name} deleted from disk. ${res.note}`, 'ok', 9000);
      await openSettings();
      refresh();
    } catch (err) {
      toast(err.message, 'err', 12000);
      diskBtn.disabled = false;
    }
  });

  const modal = h('div', { class: 'modal', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Remove ', name),
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕')),
    h('div', { class: 'modal-body' },
      h('div', { class: 'note', style: 'margin-bottom:10px' }, state.path),
      h('div', { class: 'cfg-grid' },
        h('div', { class: 'cfg-field' }, h('label', {}, 'on disk'),
          h('div', { class: 'mono' }, `${state.files} files · ${bytes(state.bytes)}`)),
        h('div', { class: 'cfg-field' }, h('label', {}, 'checkout'),
          h('div', { class: 'mono' }, state.is_repo
            ? `${state.branch} · ${(state.head || '').split(' ')[0]}`
            : 'not a git checkout')),
        state.remote ? h('div', { class: 'cfg-field span-2' }, h('label', {}, 'remote'),
          h('div', { class: 'mono', style: 'font-size:11px' }, state.remote)) : null),

      atRisk.length ? h('div', { class: 'errbox', style: 'margin-top:12px' },
        h('b', {}, `${atRisk.length} thing(s) here exist nowhere else`),
        h('div', { class: 'opt-meta', style: 'margin-top:5px' }, atRisk.slice(0, 12).join('\n')),
        h('div', { class: 'inline-toggle', style: 'margin-top:9px', onclick: () => {
          force = !force; forceSw.classList.toggle('on', force); syncDisk();
        } }, forceSw, h('div', {},
          h('div', { class: 't-name' }, 'Delete it anyway'),
          h('div', { class: 't-desc' }, 'Push or copy it out first if you want to keep it')))) : null,

      h('div', { class: 'notebox', style: 'margin-top:12px' },
        h('b', {}, 'Removing it from the config is not enough on its own'),
        h('div', { style: 'margin-top:4px' },
          'AzerothCore compiles every directory under ',
          h('span', { class: 'mono' }, 'modules/'),
          ', declared or not — so a module left on disk keeps being built. '
          + 'Deleting it also needs Configure and a rebuild before it leaves the '
          + 'server binary.')),
    ),
    h('div', { class: 'modal-foot' },
      h('button', { class: 'btn', onclick: closeModal }, 'Cancel'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: dropDeclaration }, 'Config only'),
      diskBtn),
  );
  syncDisk();
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
}

// ---------------------------------------------------------------- characters
//
// Copying is done by the two servers themselves, through their consoles:
// `character pdump write` on the source, `character pdump load` on the target.
// A character spans about a hundred tables and its items have their own guid
// space, so PlayerDump — which reassigns guids and validates as it goes — is
// the only sane way to move one. The panel never writes to a characters
// database; the listing below is its single read.

const Chars = { instance: '', data: null, search: '', picked: null,
                target: '', newName: '', account: '', slots: null, busy: false };

async function loadChars(instance) {
  Chars.instance = instance;
  Chars.data = null;
  Chars.picked = null;
  if (Chars.target === instance) Chars.target = '';   // can't copy to itself
  Chars.account = ''; Chars.slots = null;
  renderChars();
  try {
    Chars.data = await api('/api/characters', {
      method: 'POST', body: JSON.stringify({ instance }) });
  } catch (err) {
    Chars.data = { error: err.message };
  }
  renderChars();
}

async function copyCharacter() {
  const c = Chars.picked;
  if (!c || !Chars.target) return;
  Chars.busy = true;
  renderChars();
  try {
    const res = await api('/api/jobs', {
      method: 'POST',
      body: JSON.stringify({
        instance: Chars.instance, steps: ['charcopy'],
        character: c.name, target_instance: Chars.target,
        new_name: Chars.newName, account: Chars.account || c.account_name }) });
    closeModal();
    toast(`Copying ${c.name} to ${Chars.target}`, 'ok');
    attachJob(res.job.id, true);
    refresh();
  } catch (err) {
    toast(err.message, 'err', 10000);
    Chars.busy = false;
    renderChars();
  }
}

// PlayerDump refuses a load once the destination account holds ten characters
// on that realm, so ask before offering the button.
async function checkSlots() {
  const acct = Chars.account, inst = Chars.target;
  Chars.slots = null;
  if (!acct || !inst) { renderChars(); return; }
  try {
    Chars.slots = await api('/api/characters/slots', {
      method: 'POST', body: JSON.stringify({ instance: inst, account: acct }) });
  } catch (err) {
    Chars.slots = { error: err.message };
  }
  if (Chars.slots) Chars.slots.forAccount = acct, Chars.slots.forInstance = inst;
  renderChars();
}

function charRow(c) {
  const on = Chars.picked && Chars.picked.guid === c.guid;
  return h('tr', {
    style: `cursor:pointer${on ? ';background:var(--accent-soft)' : ''}`,
    onclick: () => {
      Chars.picked = c;
      Chars.account = c.account_name || '';
      renderChars();
      checkSlots();
    },
  },
    h('td', { class: 'name' }, c.name,
      c.online ? h('span', { class: 'chip chip-warn', style: 'margin-left:7px' }, 'online') : null),
    h('td', {}, c.level),
    h('td', {}, c.race),
    h('td', {}, c.class),
    h('td', {}, c.account_name || c.account),
    h('td', {}, c.playtime_hours ? `${c.playtime_hours}h` : '—'));
}

function renderChars() {
  const worlds = (Svc.list || []).filter(s => s.kind === 'world');
  const instSel = h('select', { class: 'input', style: 'max-width:170px',
    onchange: (e) => loadChars(e.target.value) },
    ...worlds.map(s => h('option', { value: s.instance }, s.instance)));
  instSel.value = Chars.instance;

  const search = inputEl(Chars.search, { id: 'chars-filter', placeholder: 'filter by name…' });
  let timer;
  search.addEventListener('input', (e) => {
    clearTimeout(timer);
    const v = e.target.value.trim().toLowerCase();
    timer = setTimeout(() => { Chars.search = v; renderChars(); }, 150);
  });

  const d = Chars.data;
  let body;
  if (!d) {
    body = h('div', { class: 'faint', style: 'padding:14px' }, 'loading…');
  } else if (d.error) {
    body = h('div', { class: 'errbox' }, d.error);
  } else {
    const rows = d.characters.filter(c => !Chars.search
      || c.name.toLowerCase().includes(Chars.search));
    body = h('div', {},
      h('div', { class: 'conf-count', style: 'margin-bottom:8px' },
        `${rows.length} of ${d.count} on realm ${d.realm} · ${d.database}`
        + (d.count >= 500 ? ' (first 500)' : '')),
      h('div', { class: 'rtable-wrap', style: 'max-height:34vh;overflow-y:auto' },
        h('table', { class: 'rtable' },
          h('thead', {}, h('tr', {},
            ...['name', 'level', 'race', 'class', 'account', 'played'].map(t => h('th', {}, t)))),
          h('tbody', {}, ...rows.slice(0, 500).map(charRow)))));
  }

  const others = worlds.filter(s => s.instance !== Chars.instance);
  const targetSel = h('select', { class: 'input',
    onchange: (e) => { Chars.target = e.target.value; renderChars(); checkSlots(); } },
    h('option', { value: '' }, 'choose a realm…'),
    ...others.map(s => h('option', { value: s.instance },
      `${s.instance}${s.state === 'running' ? '' : '  (not running)'}`)));
  targetSel.value = Chars.target;

  const nameInput = inputEl(Chars.newName, {
    placeholder: 'server picks one',
    oninput: (e) => { Chars.newName = e.target.value.trim(); } });

  const acctInput = inputEl(Chars.account, {
    placeholder: 'owning account',
    onchange: (e) => { Chars.account = e.target.value.trim(); checkSlots(); } });

  const sl = Chars.slots;
  const slotsNote = !Chars.picked || !Chars.target
    ? h('div', { class: 'note' }, 'accounts are shared by every realm')
    : sl && sl.error
      ? h('div', { class: 'note', style: 'color:var(--err)' }, sl.error)
      : sl && sl.forAccount === Chars.account && sl.forInstance === Chars.target
        ? h('div', { class: 'note', style: sl.room ? '' : 'color:var(--err)' },
            `holds ${sl.used} of ${sl.limit} characters there`
            + (sl.room ? '' : ' — full, pick another account'))
        : h('div', { class: 'note' }, 'checking…');

  const srcRunning = (worlds.find(s => s.instance === Chars.instance) || {}).state === 'running';
  const dstRunning = (worlds.find(s => s.instance === Chars.target) || {}).state === 'running';
  const copyBtn = h('button', { class: 'btn btn-primary', onclick: copyCharacter },
    Chars.picked ? `Copy ${Chars.picked.name}` : 'Pick a character');
  copyBtn.disabled = Chars.busy || !Chars.picked || !Chars.target || !Chars.account
    || !srcRunning || !dstRunning || (Chars.picked && Chars.picked.online)
    || !!(sl && (sl.error || !sl.room));

  const blockers = [];
  if (!srcRunning) blockers.push(`${Chars.instance}'s worldserver is not running`);
  if (Chars.target && !dstRunning) blockers.push(`${Chars.target}'s worldserver is not running`);
  if (Chars.picked && !Chars.target) blockers.push('Choose a realm to copy to.');
  if (Chars.picked && Chars.target && sl && !sl.error && !sl.room)
    blockers.push(`Account ${sl.account} already holds ${sl.used} characters on `
                  + `${Chars.target}. PlayerDump refuses a load at ${sl.limit}, so `
                  + 'copy into another account or free a slot there first.');
  if (Chars.picked && Chars.picked.online)
    blockers.push(`${Chars.picked.name} is online — a dump is taken from the database, `
                  + 'so unsaved progress would be lost. Log it out first.');

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Characters'), instSel,
      h('div', { class: 'grow', style: 'flex:1' }),
      h('div', { style: 'width:180px' }, search),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕')),
    h('div', { class: 'modal-body' },
      body,
      h('div', { class: 'subhead' }, 'Copy to another realm', h('div', { class: 'rule' })),
      h('div', { class: 'note', style: 'margin:-4px 0 9px' },
        'Done by the servers themselves — ',
        h('span', { class: 'mono' }, 'pdump write'),
        ' on this realm, then ',
        h('span', { class: 'mono' }, 'pdump load'),
        ' on the target, which gives the copy a new guid. The original is left '
        + 'alone. Leave the name blank and the server names the copy after the '
        + 'original plus its new guid in hex (e.g. ',
        h('span', { class: 'mono' }, 'Pobas5DD'),
        ') and makes the player rename it at first login — give a free name to '
        + 'avoid that. A name already taken there is silently replaced the same way.'),
      h('div', { class: 'quick' },
        h('div', { class: 'cfg-field' }, h('label', {}, 'character'),
          h('div', { class: 'mono' }, Chars.picked
            ? `${Chars.picked.name} · level ${Chars.picked.level} ${Chars.picked.class}`
            : '(pick one above)')),
        h('div', { class: 'cfg-field' }, h('label', {}, 'to realm'), targetSel),
        h('div', { class: 'cfg-field' }, h('label', {}, 'into account'), acctInput,
          slotsNote),
        h('div', { class: 'cfg-field' }, h('label', {}, 'name it'), nameInput,
          h('div', { class: 'note' }, 'blank = original + guid, rename on login')),
        h('div', {}, copyBtn)),
      blockers.length ? h('div', { class: 'errbox', style: 'margin-top:10px' },
        h('ul', {}, blockers.map(b => h('li', {}, b)))) : null),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint', style: 'font-size:11.5px' },
        'Realms with different world databases may not resolve every item or quest.'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeModal }, 'Close')),
  );
  // the filter box re-renders the whole panel, so carry focus and caret over
  const prev = document.activeElement;
  const keep = prev && prev.id === 'chars-filter'
    ? [prev.selectionStart, prev.selectionEnd] : null;
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
  if (keep) {
    search.focus();
    try { search.setSelectionRange(keep[0], keep[1]); } catch { /* not selectable */ }
  }
}

async function openChars() {
  await refreshServices();
  const worlds = (Svc.list || []).filter(s => s.kind === 'world');
  if (!worlds.length) { toast('No worldserver configured', 'warn'); return; }
  const first = Chars.instance
    || (worlds.find(s => s.state === 'running') || worlds[0]).instance;
  await loadChars(first);
}

// ------------------------------------------------------------- realm data
//
// The config export next door carries the recipe for a realm; this carries its
// contents. Same modal, separate tab, because they are wanted at different
// times and differ in size by four orders of magnitude.

const RealmData = { instance: '', overview: null, loading: false, pick: new Set(), bundle: null, preview: null,
               confirm: '', skipBackup: false, keepExtra: false, busy: false };

async function loadRealmData(instance) {
  RealmData.instance = instance;
  RealmData.overview = null;
  RealmData.loading = true;
  renderRealms();
  try {
    RealmData.overview = await api(`/api/data?instance=${encodeURIComponent(instance)}`);
    if (!RealmData.pick.size) {
      for (const c of RealmData.overview.components || []) {
        if (!c.shared && c.exists) RealmData.pick.add(c.pool);   // never auth by default
      }
    }
  } catch (err) {
    RealmData.overview = { error: err.message };
  } finally {
    RealmData.loading = false;
  }
  renderRealms();
}

async function exportData(instance) {
  const components = [...RealmData.pick];
  if (!components.length) { toast('Nothing selected to export', 'warn'); return; }
  try {
    const res = await api('/api/jobs', { method: 'POST', body: JSON.stringify({
      instance, steps: ['dataexport'], components }) });
    closeModal();
    toast(`Exporting ${components.length} database${components.length === 1 ? '' : 's'}`, 'ok');
    attachJob(res.job.id, true);
    refresh();
  } catch (err) { toast(err.message, 'err', 10000); }
}

async function previewDataImport(instance, name) {
  RealmData.bundle = name;
  RealmData.preview = null;
  RealmData.confirm = '';
  renderRealms();
  try {
    RealmData.preview = await api('/api/data/import/preview', {
      method: 'POST', body: JSON.stringify({ instance, bundle: name }) });
    RealmData.pick = new Set((RealmData.preview.mapping || [])
      .filter(m => m.mappable && !m.shared).map(m => m.pool));
  } catch (err) {
    RealmData.preview = { error: err.message };
  }
  renderRealms();
}

async function runDataImport(instance) {
  const components = [...RealmData.pick];
  if (!components.length) { toast('Nothing selected to restore', 'warn'); return; }
  try {
    const res = await api('/api/jobs', { method: 'POST', body: JSON.stringify({
      instance, steps: ['dataimport'], bundle: RealmData.bundle, components,
      confirm: RealmData.confirm, skip_backup: RealmData.skipBackup,
      keep_extra_tables: RealmData.keepExtra }) });
    closeModal();
    toast('Restoring databases', 'ok');
    attachJob(res.job.id, true);
    refresh();
  } catch (err) { toast(err.message, 'err', 12000); }
}

async function uploadBundle(instance, file) {
  if (!file) return;
  if (!file.name.endsWith('.acbuild-data.tar')) {
    toast('That is not an acbuild data bundle', 'err', 8000); return;
  }
  toast(`Uploading ${file.name} (${bytes(file.size)})…`, 'ok');
  try {
    const res = await fetch(`/api/data/upload?name=${encodeURIComponent(file.name)}`, {
      method: 'POST', headers: { 'Content-Type': 'application/x-tar' }, body: file });
    const data = await res.json().catch(() => null);
    if (!res.ok) throw new Error((data && data.error) || `${res.status}`);
    toast(`${file.name} is ready to restore`, 'ok');
    await loadRealmData(instance);
  } catch (err) { toast(err.message, 'err', 12000); }
}

async function deleteBundle(instance, name) {
  try {
    await api('/api/data/delete', { method: 'POST', body: JSON.stringify({ name }) });
    if (RealmData.bundle === name) { RealmData.bundle = null; RealmData.preview = null; }
    toast(`Removed ${name}`, 'ok');
    await loadRealmData(instance);
  } catch (err) { toast(err.message, 'err', 8000); }
}

function dataComponentRows(instance) {
  const d = RealmData.overview;
  return (d.components || []).map(c => {
    const on = RealmData.pick.has(c.pool);
    const sw = h('div', { class: `switch ${on ? 'on' : ''}` }, h('span', {}));
    return h('tr', { style: c.exists ? '' : 'opacity:.55' },
      h('td', {}, h('div', { class: 'inline-toggle', style: 'cursor:pointer',
        onclick: () => {
          if (!c.exists) return;
          if (RealmData.pick.has(c.pool)) RealmData.pick.delete(c.pool); else RealmData.pick.add(c.pool);
          renderRealms();
        } }, sw, h('div', {},
          h('div', { class: 't-name' }, c.pool,
            c.shared ? h('span', { class: 'chip chip-warn', style: 'margin-left:6px' }, 'shared') : null),
          h('div', { class: 't-desc' }, c.about)))),
      h('td', { class: 'mono' }, c.database),
      h('td', {}, c.exists ? c.tables : '—'),
      h('td', {}, c.exists ? bytes(c.bytes) : 'does not exist'));
  });
}

function bundleCard(instance, b) {
  const m = b.manifest;
  const src = (m && m.source) || {};
  const chosen = RealmData.bundle === b.name;
  return h('div', { class: 'notebox', style: 'margin-top:8px' + (chosen ? ';border-color:var(--accent)' : '') },
    h('div', { style: 'display:flex;gap:10px;align-items:baseline;flex-wrap:wrap' },
      h('b', { class: 'mono' }, b.name),
      h('span', { class: 'chip' }, bytes(b.bytes)),
      h('div', { style: 'flex:1' }),
      h('a', { class: 'btn btn-sm', href: `/api/data/download?name=${encodeURIComponent(b.name)}` }, 'Download'),
      h('button', { class: 'btn btn-sm btn-primary',
        onclick: () => previewDataImport(instance, b.name) }, 'Restore here…'),
      h('button', { class: 'btn btn-sm btn-ghost', title: 'Delete this bundle',
        onclick: () => deleteBundle(instance, b.name) }, '✕')),
    b.error ? h('div', { class: 'note', style: 'color:var(--err)' }, b.error)
      : h('div', { class: 'note', style: 'margin-top:5px' },
          `from ${src.host || '?'} · ${src.instance || '?'} · realm ${src.realm_id} `
          + `“${src.realm_name || ''}” · core ${src.core_commit || '?'} · ${m.created || ''}`,
          h('div', { style: 'margin-top:3px' },
            (m.components || []).map(c =>
              h('span', { class: 'chip', style: 'margin-right:5px' },
                `${c.pool} ${bytes(c.gz_bytes)}`)))));
}

function dataImportPanel(instance) {
  const p = RealmData.preview;
  if (!p) return h('div', { class: 'faint', style: 'padding:10px' }, 'reading the bundle…');
  if (p.error) return h('div', { class: 'errbox' }, p.error);

  const rows = (p.mapping || []).map(m => {
    const on = RealmData.pick.has(m.pool);
    const sw = h('div', { class: `switch ${on ? 'on' : ''}` }, h('span', {}));
    return h('tr', { style: m.mappable ? '' : 'opacity:.55' },
      h('td', {}, h('div', { class: 'inline-toggle', style: 'cursor:pointer',
        onclick: () => {
          if (!m.mappable) return;
          if (RealmData.pick.has(m.pool)) RealmData.pick.delete(m.pool); else RealmData.pick.add(m.pool);
          renderRealms();
        } }, sw, h('div', {}, h('div', { class: 't-name' }, m.pool,
          m.shared ? h('span', { class: 'chip chip-warn', style: 'margin-left:6px' }, 'shared') : null)))),
      h('td', { class: 'mono' }, m.from_database),
      h('td', {}, '→'),
      h('td', { class: 'mono' }, m.to_database || h('span', { style: 'color:var(--err)' }, 'no such pool here')),
      h('td', {}, `${m.source_tables} tables, ${bytes(m.gz_bytes)}`),
      h('td', {}, m.target_exists ? `replaces ${m.target_tables} tables (${bytes(m.target_bytes)})`
                                  : 'target database missing'));
  });

  const confirmInput = inputEl(RealmData.confirm, {
    placeholder: p.confirm_with,
    oninput: (e) => {
      RealmData.confirm = e.target.value.trim();
      restoreBtn.disabled = !canRestore();
    } });
  const backupSw = h('div', { class: `switch ${RealmData.skipBackup ? '' : 'on'}` }, h('span', {}));
  const extraSw = h('div', { class: `switch ${RealmData.keepExtra ? '' : 'on'}` }, h('span', {}));

  const canRestore = () => !RealmData.busy && p.ok && RealmData.pick.size > 0
    && RealmData.confirm === p.confirm_with;
  const restoreBtn = h('button', { class: 'btn btn-danger',
    onclick: () => runDataImport(instance) }, 'Restore into this realm');
  restoreBtn.disabled = !canRestore();

  return h('div', {},
    h('div', { class: 'conf-count', style: 'margin-bottom:8px' },
      `${p.bundle} · ${bytes(p.bytes)}`),
    h('div', { class: 'rtable-wrap' }, h('table', { class: 'rtable' },
      h('thead', {}, h('tr', {}, ...['', 'from', '', 'into', 'bundle', 'target']
        .map(t => h('th', {}, t)))),
      h('tbody', {}, ...rows))),

    p.core_drift ? h('div', { class: 'notebox', style: 'margin-top:10px' },
      h('b', {}, 'Different core revision'),
      h('div', { style: 'margin-top:4px' }, p.core_drift)) : null,

    (p.warnings || []).length ? h('div', { class: 'notebox', style: 'margin-top:10px' },
      h('b', {}, 'Worth knowing'),
      h('ul', { style: 'margin:5px 0 0 16px' }, (p.warnings || []).map(w => h('li', {}, w)))) : null,

    (p.blockers || []).length ? h('div', { class: 'errbox', style: 'margin-top:10px' },
      h('b', {}, 'Cannot restore yet'),
      h('ul', { style: 'margin:5px 0 0 16px' }, (p.blockers || []).map(b => h('li', {}, b)))) : null,

    h('div', { class: 'cfg-grid', style: 'margin-top:14px' },
      h('div', { class: 'cfg-field span-2' },
        h('div', { class: 'inline-toggle', onclick: () => { RealmData.skipBackup = !RealmData.skipBackup; renderRealms(); } },
          backupSw, h('div', {},
            h('div', { class: 't-name' }, 'Dump the current contents first'),
            h('div', { class: 't-desc' }, 'gzipped into db-dumps/ before anything is replaced')))),
      h('div', { class: 'cfg-field span-2' },
        h('div', { class: 'inline-toggle', onclick: () => { RealmData.keepExtra = !RealmData.keepExtra; renderRealms(); } },
          extraSw, h('div', {},
            h('div', { class: 't-name' }, 'Drop the existing tables first'),
            h('div', { class: 't-desc' },
              'off leaves tables the bundle does not contain in place — a module '
              + 'this realm has and the source did not keeps its data')))),
      h('div', { class: 'cfg-field span-2' },
        h('label', {}, `type “${p.confirm_with}” to confirm`), confirmInput)),

    h('div', { style: 'margin-top:12px;display:flex;gap:8px' },
      h('button', { class: 'btn', onclick: () => { RealmData.bundle = null; RealmData.preview = null; renderRealms(); } },
        '← Back to bundles'),
      h('div', { style: 'flex:1' }), restoreBtn));
}

function dataTab(instance) {
  const p = Realms.plan || { instances: [] };
  const picker = h('select', { class: 'input', style: 'max-width:210px',
    onchange: (e) => { RealmData.pick = new Set(); RealmData.bundle = null; RealmData.preview = null;
                       loadRealmData(e.target.value); } },
    ...p.instances.map(e => h('option', { value: e.id },
      `${e.id} — realm ${e.realm.id} ${e.realm.name}`)));
  picker.value = instance;
  const head = h('div', { style: 'display:flex;gap:9px;align-items:center;margin-bottom:11px' },
    h('span', { class: 'faint', style: 'font-size:12px' }, 'realm'), picker);

  const d = RealmData.overview;
  if (!d) return h('div', {}, head,
    h('div', { class: 'faint', style: 'padding:14px' }, 'reading databases…'));
  if (d.error && !d.components) return h('div', {}, head, h('div', { class: 'errbox' }, d.error));
  if (RealmData.bundle) return h('div', {}, head, dataImportPanel(instance));

  const upload = h('input', { type: 'file', accept: '.tar', style: 'display:none' });
  upload.addEventListener('change', (e) => {
    uploadBundle(instance, e.target.files[0]);
    e.target.value = '';
  });

  const exportBtn = h('button', { class: 'btn btn-primary', onclick: () => exportData(instance) },
    `Export ${RealmData.pick.size} database${RealmData.pick.size === 1 ? '' : 's'}`);
  exportBtn.disabled = !RealmData.pick.size || !d.have_admin || (d.missing_tools || []).length > 0;

  return h('div', {}, head,
    h('div', { class: 'note', style: 'margin-bottom:10px' },
      'The realm export on the Overview tab carries the recipe — repo, modules, '
      + 'ports — in a few kilobytes of JSON. This carries the contents. The dumps '
      + 'name no database, so a bundle restores into a realm whose databases are '
      + 'called something else entirely.'),

    (d.missing_tools || []).length ? h('div', { class: 'errbox', style: 'margin-bottom:10px' },
      `${d.missing_tools.join(' and ')} not installed — install the mysql client package`) : null,
    !d.have_admin ? h('div', { class: 'errbox', style: 'margin-bottom:10px' },
      'No admin database account stored — exporting and restoring both need one. '
      + 'Set it under Config → Database.') : null,

    h('div', { class: 'rtable-wrap' }, h('table', { class: 'rtable' },
      h('thead', {}, h('tr', {}, ...['component', 'database', 'tables', 'size']
        .map(t => h('th', {}, t)))),
      h('tbody', {}, ...dataComponentRows(instance)))),

    h('div', { style: 'margin-top:10px;display:flex;gap:8px;align-items:center' },
      exportBtn,
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-sm', onclick: () => upload.click() }, 'Upload a bundle…'),
      upload),

    h('div', { class: 'subhead', style: 'margin-top:16px' }, 'Bundles on this server',
      h('div', { class: 'rule' })),
    h('div', { class: 'note' },
      `written to ${d.exports_dir}; anything dropped in ${d.imports_dir} shows up here too`),
    (d.bundles || []).length
      ? h('div', {}, ...d.bundles.map(b => bundleCard(instance, b)))
      : h('div', { class: 'faint', style: 'padding:10px' },
          'No bundles yet — export one, or upload one from another acbuild server.'));
}

// -------------------------------------------------------------------- motd
//
// The MOTD lives in the auth database keyed by realm, with realmid -1 as the
// fallback every realm shares. '@' separates the lines the client shows, so the
// editor works in real lines and joins them on save. Writing goes through a
// running server's own `server set motd` command.

const Motd = { instance: '', data: null, cmds: null, text: '', loading: false,
               busy: false, showCmds: false };

async function loadMotd(instance) {
  Motd.instance = instance;
  Motd.data = null;
  Motd.cmds = null;
  Motd.loading = true;
  renderRealms();
  try {
    Motd.data = await api(`/api/motd?instance=${encodeURIComponent(instance)}`);
    Motd.text = (Motd.data.has_own ? Motd.data.text : Motd.data.effective || '')
      .split('@').join('\n');
  } catch (err) {
    Motd.data = { error: err.message };
  }
  try {
    Motd.cmds = await api(`/api/motd/commands?instance=${encodeURIComponent(instance)}`);
  } catch (err) {
    Motd.cmds = { error: err.message };
  }
  Motd.loading = false;
  renderRealms();
}

async function saveMotd() {
  const text = Motd.text.split('\n').map(l => l.trim()).filter(Boolean).join('@');
  if (!text) { toast('Nothing to save', 'warn'); return; }
  Motd.busy = true;
  renderRealms();
  try {
    const res = await api('/api/motd', { method: 'POST',
      body: JSON.stringify({ instance: Motd.instance, text }) });
    toast(res.borrowed ? `Saved via ${res.applied_by}'s console` : 'MOTD saved', 'ok', 7000);
    (res.notes || []).forEach(n => toast(n, 'warn', 14000));
    await loadMotd(Motd.instance);
  } catch (err) {
    toast(err.message, 'err', 12000);
  } finally {
    Motd.busy = false;
    renderRealms();
  }
}

// |cffRRGGBBtext|r is how the client colours a string; show it the same way
function motdPreviewLine(line) {
  const out = [];
  const re = /\|c([0-9a-fA-F]{8})(.*?)(\|r|$)/g;
  let at = 0, m;
  while ((m = re.exec(line)) !== null) {
    if (m.index > at) out.push(document.createTextNode(line.slice(at, m.index)));
    out.push(h('span', { style: `color:#${m[1].slice(2)}` }, m[2]));
    at = re.lastIndex;
  }
  if (at < line.length) out.push(document.createTextNode(line.slice(at)));
  return h('div', { class: 'motd-line' }, ...(out.length ? out : [line || ' ']));
}

function motdTab(instance) {
  const p = Realms.plan || { instances: [] };
  const picker = h('select', { class: 'input', style: 'max-width:210px',
    onchange: (e) => loadMotd(e.target.value) },
    ...p.instances.map(e => h('option', { value: e.id },
      `${e.id} — realm ${e.realm.id} ${e.realm.name}`)));
  picker.value = instance;
  const head = h('div', { style: 'display:flex;gap:9px;align-items:center;margin-bottom:11px' },
    h('span', { class: 'faint', style: 'font-size:12px' }, 'realm'), picker,
    h('div', { style: 'flex:1' }),
    Motd.cmds && !Motd.cmds.error
      ? h('button', { class: 'btn btn-sm', title: 'Replace the text with a generated list of the module commands players can use',
          onclick: () => { Motd.text = Motd.cmds.draft.split('@').join('\n'); renderRealms(); } },
          'Insert player commands')
      : null);

  const d = Motd.data;
  if (!d) return h('div', {}, head,
    h('div', { class: 'faint', style: 'padding:14px' }, 'reading the MOTD…'));
  if (d.error) return h('div', {}, head, h('div', { class: 'errbox' }, d.error));

  const area = textareaEl(Motd.text, { rows: 9, style: 'font-family:var(--mono);font-size:12.5px' });
  area.addEventListener('input', (e) => {
    Motd.text = e.target.value;
    counter.textContent = counterText();
    preview.replaceChildren(...previewLines());
  });
  const joined = () => Motd.text.split('\n').map(l => l.trim()).filter(Boolean).join('@');
  const counterText = () => {
    const n = joined().length;
    return `${n} of ${d.max_length} characters · `
      + `${Motd.text.split('\n').filter(l => l.trim()).length} lines`;
  };
  const counter = h('span', { class: 'faint', style: 'font-size:11.5px' }, counterText());
  const previewLines = () => Motd.text.split('\n').filter(l => l.trim()).map(motdPreviewLine);
  const preview = h('div', { class: 'motd-preview' }, ...previewLines());

  const saveBtn = h('button', { class: 'btn btn-primary', onclick: saveMotd },
    Motd.busy ? 'Saving…' : 'Save MOTD');
  saveBtn.disabled = Motd.busy || !joined();

  const worlds = (Svc.list || []).filter(s => s.kind === 'world');
  const ownUp = (worlds.find(s => s.instance === instance) || {}).state === 'running';
  const other = worlds.find(s => s.instance !== instance && s.state === 'running');
  const where = ownUp
    ? h('div', { class: 'note' },
        `applied through ${instance}'s own console, and live immediately`)
    : other
      ? h('div', { class: 'notebox', style: 'margin-top:10px' },
          h('b', {}, `${instance}'s worldserver is down — ${other.instance}'s will be used`),
          h('div', { style: 'margin-top:4px' },
            'The command takes the realm id and writes to the shared auth database, '
            + 'so any running realm can set this one’s MOTD. It also replaces the '
            + 'running server’s own MOTD in memory, so acbuild runs ',
            h('span', { class: 'mono' }, 'reload motd'),
            ` there afterwards to put ${other.instance}'s back. ${instance} picks the `
            + 'new text up when it next starts.'))
      : h('div', { class: 'errbox', style: 'margin-top:10px' },
          'No worldserver is running. The MOTD is set through a server’s own '
          + 'console, so at least one realm has to be up — it does not have to be '
          + 'this one.');

  const cmds = Motd.cmds;
  const cmdBlock = !cmds || cmds.error
    ? h('div', { class: 'note' }, (cmds && cmds.error) || 'reading module commands…')
    : h('div', {},
        h('div', { class: 'inline-toggle', style: 'cursor:pointer;margin-bottom:6px',
          onclick: () => { Motd.showCmds = !Motd.showCmds; renderRealms(); } },
          h('div', { class: `switch ${Motd.showCmds ? 'on' : ''}` }, h('span', {})),
          h('div', {},
            h('div', { class: 't-name' }, 'What the modules add'),
            h('div', { class: 't-desc' },
              Object.entries(cmds.counts || {}).map(([k, v]) => `${v} ${k}`).join(', ')
              + ' — read from the module sources, since the security level in the C++ '
              + 'registration is what actually governs'))),
        Motd.showCmds
          ? h('div', { class: 'rtable-wrap', style: 'max-height:30vh;overflow-y:auto' },
              h('table', { class: 'rtable' },
                h('thead', {}, h('tr', {}, ...['command', 'who', 'module', 'file']
                  .map(t => h('th', {}, t)))),
                h('tbody', {}, ...Object.entries(cmds.modules || {}).flatMap(([mod, list]) =>
                  list.map(c => h('tr', { style: c.level === 'player' ? '' : 'opacity:.6' },
                    h('td', { class: 'mono' }, '.' + c.command),
                    h('td', {}, c.level === 'player'
                      ? h('span', { class: 'chip' }, 'player') : c.level),
                    h('td', {}, mod.replace(/^mod-/, '')),
                    h('td', { class: 'faint' }, c.file)))))))
          : null);

  return h('div', {}, head,
    h('div', { class: 'note', style: 'margin-bottom:10px' },
      'Shown to every player as they log in. One line here is one line in the '
      + 'client — acbuild joins them with ',
      h('span', { class: 'mono' }, '@'),
      ', which is what the server splits on. Colour with ',
      h('span', { class: 'mono' }, '|cffffd000text|r'), '.'),

    !d.has_own ? h('div', { class: 'note', style: 'margin-bottom:8px' },
      'This realm has no MOTD of its own yet, so it shows the shared default '
      + `(realm -1): “${d.shared_default || ''}”. Saving gives it its own.`) : null,

    area,
    h('div', { style: 'display:flex;align-items:center;gap:10px;margin-top:6px' },
      counter, h('div', { style: 'flex:1' }), saveBtn),

    h('div', { class: 'subhead', style: 'margin-top:14px' }, 'As players will see it',
      h('div', { class: 'rule' })),
    preview,
    where,
    h('div', { class: 'subhead', style: 'margin-top:16px' }, 'Module commands',
      h('div', { class: 'rule' })),
    cmdBlock);
}

// ----------------------------------------------------------------- versions
//
// Matching one environment to another. The build steps already take an exact
// commit for the core and for each module, so this only has to read the hashes
// off one install and hand them to the other; the pull does the work.

const Ver = { from: '', fromSet: '', to: '', data: null, sets: [], instances: [],
              cmp: null, busy: false, saveName: '' };

async function loadVersions() {
  try {
    const q = Ver.from ? `?instance=${encodeURIComponent(Ver.from)}` : '';
    const res = await api(`/api/versions${q}`);
    Ver.sets = res.sets || [];
    Ver.instances = res.instances || [];
    Ver.data = res.snapshot || null;
    if (!Ver.from && Ver.instances.length) { Ver.from = Ver.instances[0]; }
    if (!Ver.to) Ver.to = Ver.instances.find(i => i !== Ver.from) || '';
  } catch (err) {
    Ver.data = { error: err.message };
  }
  renderVersions();
}

async function compareVersions() {
  Ver.cmp = null;
  renderVersions();
  const body = Ver.fromSet ? { from_set: Ver.fromSet, to: Ver.to }
                           : { from_instance: Ver.from, to: Ver.to };
  try {
    Ver.cmp = await api('/api/versions/compare', {
      method: 'POST', body: JSON.stringify(body) });
  } catch (err) {
    Ver.cmp = { error: err.message };
  }
  renderVersions();
}

async function captureVersions() {
  try {
    const res = await api('/api/versions/capture', { method: 'POST',
      body: JSON.stringify({ instance: Ver.from, name: Ver.saveName }) });
    toast(`Saved version set “${res.name}”`, 'ok', 6000);
    Ver.saveName = '';
    await loadVersions();
  } catch (err) { toast(err.message, 'err', 9000); }
}

async function deleteVersionSet(name) {
  try {
    await api('/api/versions/delete', { method: 'POST',
      body: JSON.stringify({ name }) });
    if (Ver.fromSet === name) { Ver.fromSet = ''; Ver.cmp = null; }
    toast(`Removed ${name}`, 'ok');
    await loadVersions();
  } catch (err) { toast(err.message, 'err', 8000); }
}

async function applyVersionPlan() {
  const c = Ver.cmp;
  if (!c || !c.ok || !c.actionable) return;
  Ver.busy = true;
  renderVersions();
  try {
    const res = await api('/api/jobs', { method: 'POST', body: JSON.stringify({
      instance: c.target, steps: ['pull'],
      ref: c.plan.ref, module_refs: c.plan.module_refs }) });
    closeModal();
    toast(`Pulling ${c.target} to match ${c.source.name || c.source.instance}`, 'ok');
    attachJob(res.job.id, true);
    refresh();
  } catch (err) {
    toast(err.message, 'err', 12000);
  } finally {
    Ver.busy = false;
  }
}

const VER_STATE = {
  match:   { label: 'same',      cls: 'chip' },
  differs: { label: 'differs',   cls: 'chip chip-warn' },
  missing: { label: 'missing',   cls: 'chip chip-warn' },
  extra:   { label: 'extra',     cls: 'chip' },
  unknown: { label: 'no commit', cls: 'chip' },
};

function versionRow(r) {
  const meta = VER_STATE[r.state] || VER_STATE.unknown;
  const dim = (r.state === 'match' || r.state === 'extra') ? 'opacity:.6' : '';
  return h('tr', { style: dim },
    h('td', {}, h('span', { class: meta.cls }, meta.label)),
    h('td', {}, r.name, r.kind === 'core' ? h('span', { class: 'faint' }, '  (core)') : null),
    h('td', { class: 'mono' }, r.have_short || '—'),
    h('td', {}, r.state === 'differs' || r.state === 'missing' ? '→' : ''),
    h('td', { class: 'mono' }, r.want_short || '—'),
    h('td', { class: 'faint' },
      r.state === 'differs' && r.reachable === false
        ? 'not fetched yet — the pull will fetch it'
        : (r.want_subject || '').slice(0, 54)));
}

function renderVersions() {
  const pick = (value, options, onchange, width) => {
    const sel = h('select', { class: 'input', style: `max-width:${width || 170}px`,
      onchange: (e) => onchange(e.target.value) }, ...options);
    sel.value = value;
    return sel;
  };

  const fromSel = pick(Ver.fromSet || Ver.from, [
    ...Ver.instances.map(i => h('option', { value: i }, `${i}  (live)`)),
    ...(Ver.sets.length
      ? [h('option', { value: '', disabled: true }, '── saved sets ──'),
         ...Ver.sets.map(s => h('option', { value: `set:${s.name}` },
           `${s.name}  (${(s.captured || '').slice(0, 10)})`))]
      : []),
  ], (v) => {
    if (v.startsWith('set:')) { Ver.fromSet = v.slice(4); }
    else { Ver.fromSet = ''; Ver.from = v; }
    Ver.cmp = null;
    loadVersions();
  }, 230);
  if (Ver.fromSet) fromSel.value = `set:${Ver.fromSet}`;

  const toSel = pick(Ver.to,
    Ver.instances.filter(i => Ver.fromSet || i !== Ver.from)
      .map(i => h('option', { value: i }, i)),
    (v) => { Ver.to = v; Ver.cmp = null; renderVersions(); });

  const cmpBtn = h('button', { class: 'btn', onclick: compareVersions }, 'Compare');
  cmpBtn.disabled = !Ver.to || (!Ver.fromSet && !Ver.from);

  const c = Ver.cmp;
  const applyBtn = h('button', { class: 'btn btn-primary', onclick: applyVersionPlan },
    c && c.actionable ? `Pull ${c.target} to match` : 'Nothing to pull');
  applyBtn.disabled = Ver.busy || !c || !c.ok || !c.actionable;

  const nameInput = inputEl(Ver.saveName, {
    placeholder: `${Ver.from}-${new Date().toISOString().slice(0, 10)}`,
    oninput: (e) => { Ver.saveName = e.target.value.trim(); } });

  let body;
  if (Ver.data && Ver.data.error) {
    body = h('div', { class: 'errbox' }, Ver.data.error);
  } else if (c && c.error) {
    body = h('div', { class: 'errbox' }, c.error);
  } else if (c) {
    const changed = c.rows.filter(r => r.state === 'differs' || r.state === 'missing');
    body = h('div', {},
      h('div', { class: 'conf-count', style: 'margin-bottom:8px' },
        c.differences
          ? `${c.differences} of ${c.rows.length} repositories differ`
          : `all ${c.rows.length} repositories already match`),
      h('div', { class: 'rtable-wrap', style: 'max-height:42vh;overflow-y:auto' },
        h('table', { class: 'rtable' },
          h('thead', {}, h('tr', {}, ...['', 'repository', c.target, '', 'source', '']
            .map(t => h('th', {}, t)))),
          h('tbody', {}, ...c.rows.map(versionRow)))),
      (c.blockers || []).length ? h('div', { class: 'errbox', style: 'margin-top:10px' },
        h('b', {}, 'Cannot match'),
        h('ul', { style: 'margin:5px 0 0 16px' }, c.blockers.map(b => h('li', {}, b)))) : null,
      (c.warnings || []).length ? h('div', { class: 'notebox', style: 'margin-top:10px' },
        h('b', {}, 'Worth knowing'),
        h('ul', { style: 'margin:5px 0 0 16px' }, c.warnings.map(w => h('li', {}, w)))) : null,
      changed.length ? h('div', { class: 'note', style: 'margin-top:10px' },
        'Matching checks each repository out at an exact commit, so they end up '
        + 'detached rather than on a branch. That is what a pin is: a later plain '
        + 'pull leaves them alone instead of moving them on.') : null);
  } else if (Ver.data) {
    const s = Ver.data;
    body = h('div', {},
      h('div', { class: 'conf-count', style: 'margin-bottom:8px' },
        `${s.instance} is on these ${s.repos.length} commits`),
      h('div', { class: 'rtable-wrap', style: 'max-height:42vh;overflow-y:auto' },
        h('table', { class: 'rtable' },
          h('thead', {}, h('tr', {}, ...['repository', 'commit', 'branch', 'when', '']
            .map(t => h('th', {}, t)))),
          h('tbody', {}, ...s.repos.map(r => h('tr', {},
            h('td', {}, r.name, r.kind === 'core' ? h('span', { class: 'faint' }, '  (core)') : null),
            h('td', { class: 'mono' }, r.short || '—'),
            h('td', {}, r.branch || '—'),
            h('td', { class: 'faint' }, (r.date || '').slice(0, 10)),
            h('td', { class: 'faint' },
              r.dirty ? h('span', { class: 'chip chip-warn' }, `${r.dirty} uncommitted`) : ''))))))); 
  } else {
    body = h('div', { class: 'faint', style: 'padding:14px' }, 'reading commits…');
  }

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Versions'),
      h('span', { class: 'faint', style: 'font-size:12px' }, 'match'),
      fromSel,
      h('span', { class: 'faint', style: 'font-size:12px' }, 'onto'),
      toSel, cmpBtn,
      h('div', { style: 'flex:1' }),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕')),
    h('div', { class: 'modal-body' },
      h('div', { class: 'note', style: 'margin-bottom:10px' },
        'Reads the commit each repository is on and pulls the other environment '
        + 'to the same ones, so what you tested is what you build. Nothing moves '
        + 'until you press the button.'),
      body,
      h('div', { class: 'subhead', style: 'margin-top:16px' }, 'Saved version sets',
        h('div', { class: 'rule' })),
      h('div', { class: 'note' },
        'A snapshot of one install’s commits, kept so you can come back to a '
        + 'known-good combination later.'),
      h('div', { class: 'quick', style: 'margin-top:8px' },
        h('div', { class: 'cfg-field' }, h('label', {}, `save ${Ver.from}’s commits as`), nameInput),
        h('div', {}, h('button', { class: 'btn', onclick: captureVersions }, 'Capture'))),
      Ver.sets.length
        ? h('div', { class: 'rtable-wrap', style: 'margin-top:8px' },
            h('table', { class: 'rtable' },
              h('thead', {}, h('tr', {}, ...['name', 'from', 'captured', 'repos', '']
                .map(t => h('th', {}, t)))),
              h('tbody', {}, ...Ver.sets.map(s => h('tr', {},
                h('td', { class: 'mono' }, s.name),
                h('td', {}, s.instance || '—'),
                h('td', { class: 'faint' }, (s.captured || '').slice(0, 19).replace('T', ' ')),
                h('td', {}, s.count ?? '—'),
                h('td', {}, h('button', { class: 'btn btn-sm btn-ghost',
                  onclick: () => deleteVersionSet(s.name) }, '✕')))))))
        : null),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint', style: 'font-size:11.5px' },
        'Matching pulls only — build and install separately when you are happy.'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn', onclick: closeModal }, 'Close'),
      applyBtn));
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
}

async function openVersions() {
  Ver.cmp = null;
  renderVersions();
  await loadVersions();
}

// ---------------------------------------------------------------- player portal
//
// The player portal is a separate process (portal/, its own systemd unit).
// acbuild reads its tables through /api/portal and every admin action below
// only enqueues a row for the portal's worker - nothing here touches a
// worldserver directly.

const Subs = { data: null, filter: '', busy: false, showActions: true, showTips: false };

const SUBS_STATE_CHIP = {
  'active': 'chip-ok',
  'inactive': 'chip-warn',
  'blocked by moderation ban': 'chip-err',
  'exempt': '',
  'pending': '',
};

function portalCard(p) {
  let pill = 'Not configured';
  if (p.configured && p.reachable) pill = 'Running';
  else if (p.configured) pill = 'Unreachable';
  const facts = [
    ['port', p.port],
    ['game accounts', p.enabled === null || p.enabled === undefined ? '—' : (p.enabled ? 'open' : 'closed')],
    ['pending', p.pending ?? '—'],
    ['worlds running', p.worlds_running ?? '—'],
  ];
  if (p.uptime !== undefined && p.uptime !== null) facts.splice(1, 0, ['uptime', duration(p.uptime)]);
  const state = p.configured && p.reachable ? 'running' : (p.configured ? 'exited' : 'stopped');
  return h('div', { class: `svc ${state}` },
    h('div', { class: 'svc-pill' }, h('span', { class: 'beat' }), pill),
    h('div', { class: 'svc-id' },
      h('h3', {}, 'player portal',
        h('span', { class: 'chip chip-accent', style: 'margin-left:8px' }, 'systemd')),
      h('div', { class: 'sub' }, p.base_url || 'no base_url configured')),
    h('div', { class: 'svc-facts' },
      ...facts.map(([k, v]) => h('div', { class: 'svc-fact' },
        h('span', { class: 'v' }, String(v)), h('span', { class: 'k' }, k)))),
    h('div', { class: 'svc-actions' },
      h('button', { class: 'btn btn-sm btn-primary', onclick: () => openSubs() }, 'Accounts')),
    !p.configured ? h('div', { class: 'svc-warn' },
      'Not configured — set auth.portal in instances.json and db_passwords.portal in '
      + 'secrets.json, then run Create DB & users. See the README.') : null,
    p.configured && !p.reachable ? h('div', { class: 'svc-warn' },
      `The portal at ${p.host}:${p.port} does not answer (${p.error || 'no reply'}). `
      + 'It is a systemd unit acbuild cannot control — start it with '
      + '`sudo systemctl start acbuild-portal` and check `systemctl status acbuild-portal`.') : null,
    p.configured && p.reachable && !(p.trusted_proxies || []).length ? h('div', { class: 'svc-warn' },
      'portal.trusted_proxies is empty — the portal refuses every request except /healthz.') : null,
    p.configured && p.reachable && p.donations_configured === false ? h('div', { class: 'svc-warn' },
      'PayPal is not configured — everything works except the donation page, which is closed '
      + 'until portal.paypal_client_id and the paypal_client_secret are set.') : null,
    p.configured && p.reachable && p.failed ? h('div', { class: 'svc-warn' },
      `${p.failed} console action(s) failed — open Accounts to see why and retry.`) : null,
  );
}

async function loadSubs() {
  try {
    Subs.data = await api('/api/portal');
  } catch (err) {
    Subs.data = { error: err.message };
  }
  renderSubs();
}

async function subsAction(name, body, okMsg) {
  if (Subs.busy) return;
  Subs.busy = true;
  renderSubs();
  try {
    const res = await api(`/api/portal/${name}`, { method: 'POST', body: JSON.stringify(body || {}) });
    toast(okMsg || 'done', 'ok');
    return res;
  } catch (err) {
    toast(err.message, 'err', 10000);
  } finally {
    Subs.busy = false;
    await loadSubs();
  }
  return null;
}

async function enableEnforcement() {
  const d = Subs.data;
  const found = d.existing_count === null || d.existing_count === undefined
    ? 'all current accounts' : `${d.existing_count} found`;
  const bots = d.bot_count ? `, ${d.bot_count} bot account(s) skipped` : '';
  if (!window.confirm(
    'Open the portal for game accounts?\n\n'
    + `Registers every existing game account (${found}${bots}) and lets players request `
    + 'and claim game accounts. Game accounts are free. This cannot be undone.')) return;
  const res = await subsAction('enable', {}, 'portal opened');
  if (res) toast(`${res.grandfathered} account(s) registered, ${res.bots_skipped} bot(s) skipped`, 'ok', 8000);
}

function subsRow(a) {
  const chip = h('span', { class: `chip ${SUBS_STATE_CHIP[a.display_state] || ''}` }, a.display_state);
  const b = (label, name, body, cls, okMsg) => h('button', {
    class: `btn btn-sm ${cls || ''}`, disabled: Subs.busy || null,
    onclick: () => subsAction(name, body, okMsg) }, label);
  const actions = [];
  if (!a.bot) {
    // game accounts are free: the one thing left to decide per account is
    // whether the portal keeps it out of the game
    if (!a.gm) actions.push(a.admin_override === 'force_inactive'
      ? b('Reactivate', 'force', { id: a.id, mode: 'none' }, '', `${a.username} reactivated`)
      : b('Deactivate', 'force', { id: a.id, mode: 'force_inactive' }, 'btn-danger', `${a.username} deactivated`));
    actions.push(a.email
      ? b('Unlink', 'link', { id: a.id, email: null }, '', `${a.username} unlinked`)
      : h('button', { class: 'btn btn-sm', disabled: Subs.busy || null, onclick: () => {
          const email = window.prompt(`Link ${a.username} to which portal account (email)?`);
          if (email) subsAction('link', { id: a.id, email }, `${a.username} linked to ${email}`);
        } }, 'Link…'));
  }
  const flags = [];
  if (a.gm) flags.push('GM');
  if (a.bot) flags.push('bot');
  return h('tr', {},
    h('td', { class: 'name mono' }, a.username,
      flags.length ? h('span', { class: 'chip chip-accent', style: 'margin-left:6px' }, flags.join(' ')) : null),
    h('td', {}, a.email || h('span', { class: 'faint' }, '—')),
    h('td', {}, chip),
    h('td', {}, a.source || '—'),
    h('td', {}, a.pending ? h('span', { class: 'chip chip-warn' }, 'pending') : '—'),
    h('td', { style: 'max-width:220px' }, a.last_error
      ? h('span', { style: 'color:var(--err)', title: a.last_error }, a.last_error) : '—'),
    h('td', {}, h('div', { style: 'display:flex;gap:4px;flex-wrap:wrap' }, ...actions)),
  );
}

function subsActionsTable(actions) {
  return h('table', { class: 'rtable' },
    h('thead', {}, h('tr', {}, ...['id', 'kind', 'account', 'status', 'attempts', 'by', 'when', 'error', '']
      .map(t => h('th', {}, t)))),
    h('tbody', {}, ...actions.map(x => h('tr', {},
      h('td', {}, x.id),
      h('td', {}, x.kind),
      h('td', { class: 'mono' }, x.username || (x.portal_account_id ? `portal #${x.portal_account_id}` : '—')),
      h('td', {}, h('span', { class: `chip ${x.status === 'done' ? 'chip-ok' : x.status === 'failed' ? 'chip-err' : x.status === 'pending' || x.status === 'running' ? 'chip-warn' : ''}` }, x.status)),
      h('td', {}, x.attempts),
      h('td', {}, x.requested_by),
      h('td', { class: 'nowrap', title: x.finished_at || x.created_at || '' }, relTime(x.finished_at || x.created_at)),
      h('td', { style: 'max-width:280px' }, x.last_error
        ? h('span', { style: 'color:var(--err)', title: (x.console_reply || '') }, x.last_error) : '—'),
      h('td', {}, x.status === 'failed' ? h('button', {
        class: 'btn btn-sm', disabled: Subs.busy || !((x.kind !== 'create' && x.kind !== 'setpw') || x.has_secret) || null,
        title: (x.kind === 'create' || x.kind === 'setpw') && !x.has_secret ? 'the password is gone - the player has to request again' : '',
        onclick: () => subsAction('retry', { action_id: x.id }, `action ${x.id} queued again`) }, 'Retry') : null),
    ))));
}

function subsTipsTable(tips) {
  return h('table', { class: 'rtable' },
    h('thead', {}, h('tr', {}, ...['when', 'amount', 'status', 'from', 'portal account', 'note'].map(t => h('th', {}, t)))),
    h('tbody', {}, ...tips.map(t => h('tr', {},
      h('td', { class: 'nowrap', title: t.captured_at || t.created_at || '' }, relTime(t.captured_at || t.created_at)),
      h('td', { class: 'mono' }, `$${t.amount}`),
      h('td', {}, h('span', { class: `chip ${t.status === 'captured' ? 'chip-ok' : t.status === 'failed' ? 'chip-err' : ''}` }, t.status)),
      h('td', {}, t.payer_email || '—'),
      h('td', {}, t.email || '—'),
      h('td', {}, t.message || '—'),
    ))));
}

function renderSubs() {
  const d = Subs.data;
  const search = inputEl(Subs.filter, { id: 'subs-filter', placeholder: 'filter by name or email…' });
  let timer;
  search.addEventListener('input', (e) => {
    clearTimeout(timer);
    const v = e.target.value.trim().toLowerCase();
    timer = setTimeout(() => { Subs.filter = v; renderSubs(); }, 150);
  });

  let head = [], body;
  if (!d) {
    body = h('div', { class: 'faint', style: 'padding:14px' }, 'loading…');
  } else if (d.error) {
    body = h('div', { class: 'errbox' }, d.error,
      d.configured === false ? h('div', { class: 'faint', style: 'margin-top:6px' },
        'Set auth.portal.user in instances.json and db_passwords.portal in secrets.json, then '
        + 'run Create DB & users on any install. The README section "Player portal" '
        + 'walks through it.') : null);
  } else {
    const hl = d.health || {};
    head = [
      h('span', { class: `chip ${d.enabled ? 'chip-ok' : 'chip-warn'}` },
        d.enabled ? `open since ${absTime(d.enabled_at)}` : 'game accounts closed'),
      h('span', { class: `chip ${hl.reachable ? 'chip-ok' : 'chip-err'}` },
        hl.reachable ? 'portal running' : 'portal unreachable'),
      !d.enabled ? h('button', { class: 'btn btn-sm btn-primary', disabled: Subs.busy || null,
        onclick: enableEnforcement }, 'Open the portal') : null,
      h('button', { class: 'btn btn-sm', disabled: Subs.busy || null,
        onclick: () => subsAction('reconcile', {}, 'reconciliation requested') }, 'Reconcile now'),
      h('button', { class: 'btn btn-sm', disabled: Subs.busy || null, onclick: () => {
        const email = window.prompt('Send a portal password reset mail to which address?');
        if (email) subsAction('reset-email', { email }, `reset mail queued for ${email}`);
      } }, 'Send reset email…'),
    ];
    const rows = (d.accounts || []).filter(a => !Subs.filter
      || a.username.toLowerCase().includes(Subs.filter)
      || (a.email || '').toLowerCase().includes(Subs.filter));
    const actions = d.actions || [], tips = d.tips || [];
    const tipTotals = d.tip_totals || { count: 0, total: '0' };
    const failed = actions.filter(x => x.status === 'failed').length;
    const pending = actions.filter(x => x.status === 'pending' || x.status === 'running').length;
    body = h('div', {},
      h('div', { class: 'conf-count', style: 'margin-bottom:8px' },
        `${rows.length} of ${(d.accounts || []).length} game account(s)`
        + (d.bot_count ? ` · ${d.bot_count} bot account(s) hidden (prefix ${d.bot_prefixes.join(', ')})` : '')
        + ` · ban reason on a deactivated account: ${d.marker_reason}`),
      h('div', { class: 'rtable-wrap', style: 'max-height:42vh;overflow-y:auto' },
        h('table', { class: 'rtable' },
          h('thead', {}, h('tr', {},
            ...['username', 'owner email', 'state', 'source', 'pending', 'error', '']
              .map(t => h('th', {}, t)))),
          h('tbody', {}, ...rows.map(subsRow)))),
      !rows.length ? h('div', { class: 'faint', style: 'padding:10px' },
        d.enabled ? 'No game accounts match.' : 'Nothing yet — open the portal to register '
        + 'the existing accounts.') : null,
      h('details', { open: Subs.showActions || null, ontoggle: (e) => { Subs.showActions = e.target.open; } },
        h('summary', { class: 'subhead', style: 'cursor:pointer;margin-top:14px' },
          `Console actions (${pending} pending, ${failed} failed, last ${actions.length})`),
        h('div', { class: 'rtable-wrap', style: 'max-height:30vh;overflow-y:auto' },
          actions.length ? subsActionsTable(actions) : h('div', { class: 'faint', style: 'padding:10px' }, 'none yet'))),
      h('details', { open: Subs.showTips || null, ontoggle: (e) => { Subs.showTips = e.target.open; } },
        h('summary', { class: 'subhead', style: 'cursor:pointer;margin-top:14px' },
          `Donations (${tipTotals.count} received, $${tipTotals.total} total)`),
        h('div', { class: 'rtable-wrap', style: 'max-height:30vh;overflow-y:auto' },
          tips.length ? subsTipsTable(tips) : h('div', { class: 'faint', style: 'padding:10px' }, 'none yet'))),
    );
  }

  const modal = h('div', { class: 'modal wide', onclick: (e) => e.stopPropagation() },
    h('div', { class: 'modal-head' },
      h('h3', {}, 'Player portal'), ...head,
      h('div', { class: 'grow', style: 'flex:1' }),
      h('div', { style: 'width:200px' }, search),
      h('button', { class: 'btn btn-ghost btn-icon btn-sm', onclick: closeModal }, '✕')),
    h('div', { class: 'modal-body' }, body),
    h('div', { class: 'modal-foot' },
      h('span', { class: 'faint', style: 'font-size:11.5px' },
        'Every change goes through a console_action row that the portal’s worker carries '
        + 'out on a running worldserver; with none running it waits as pending.'),
      h('div', { class: 'spacer' }),
      h('button', { class: 'btn btn-sm', disabled: Subs.busy || null, onclick: loadSubs }, 'Reload'),
      h('button', { class: 'btn', onclick: closeModal }, 'Close')),
  );
  const prev = document.activeElement;
  const keep = prev && prev.id === 'subs-filter' ? [prev.selectionStart, prev.selectionEnd] : null;
  $('#modal-root').replaceChildren(h('div', { class: 'overlay', onclick: closeModal }, modal));
  if (keep) {
    search.focus();
    try { search.setSelectionRange(keep[0], keep[1]); } catch { /* not selectable */ }
  }
}

async function openSubs() {
  Subs.data = null;
  renderSubs();
  await loadSubs();
}
