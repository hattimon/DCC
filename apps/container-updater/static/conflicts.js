// Docker conflicts view shared by DCC Container Updater and DCC Web.
// The host page supplies transport and permissions; all text comes from conflicts/texts.py.

const SEVERITIES = ['critical', 'high', 'warning', 'info'];
const STATUSES = ['OPEN', 'ACKNOWLEDGED', 'SCHEDULED', 'REPAIRING', 'FAILED', 'ROLLED_BACK', 'IGNORED', 'RESOLVED'];
const ALERTS = ['critical', 'new', 'plan', 'repaired', 'failed', 'rollback'];
const MODES = ['off', 'diagnose', 'notify', 'plan', 'repair_safe', 'repair_policy'];
const DOTS = '••••••';

export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== 'list') node[key] = value;
    else node.setAttribute(key, value === true ? '' : value);
  }
  node.append(...children.flat(Infinity).filter(child => child !== null && child !== undefined && child !== false));
  return node;
}

export function mountConflicts({root, scheduleRoot = null, host, texts, language}) {
  const t = (code, values = {}) => {
    const filled = {...values};
    if (filled.type) filled.type = texts['type_' + filled.type] || filled.type;
    if (typeof filled.reason === 'string') filled.reason = texts[filled.reason] || filled.reason;
    return (texts[code] || code).replace(/\{(\w+)\}/g, (_match, name) => filled[name] ?? '');
  };
  const say = item => t(item.code, item.params);
  const date = stamp => stamp ? new Intl.DateTimeFormat(language, {dateStyle: 'medium', timeStyle: 'short'}).format(new Date(stamp * 1000)) : '';
  const state = {data: null, filters: {text: '', type: '', status: 'active', severity: '', host: ''}, open: new Set(), stopped: false, busy: false};
  const allowed = {repair: true, configure: true, ...host.permissions};
  const buttons = new Set();

  // Small building blocks -------------------------------------------------
  const button = (label, onclick, {kind = '', disabled = false} = {}) => {
    const node = el('button', {type: 'button', class: kind, onclick: () => run(onclick)}, t(label));
    node.dataset.off = disabled ? '1' : '';
    node.disabled = disabled || state.busy;
    buttons.add(node);
    return node;
  };
  const field = (label, control, hint = '', values = {}) => el('label', {class: 'cf-field'}, el('span', {}, t(label, values)), control, hint && el('small', {}, t(hint)));
  const input = (value = '', props = {}) => el('input', {type: 'text', autocomplete: 'off', spellcheck: false, ...props, value: value ?? ''});
  const select = (options, value, props = {}) => {
    const node = el('select', props, options.map(([key, text]) => el('option', {value: key}, text)));
    node.value = value;
    return node;
  };
  const toggle = (label, checked, hint = '') => {
    const box = el('input', {type: 'checkbox', checked: !!checked});
    return {box, node: el('label', {class: 'cf-check'}, box, el('span', {}, t(label), hint && el('small', {}, t(hint))))};
  };
  const facts = rows => el('dl', {class: 'cf-facts'}, rows.filter(([, value]) => value !== '' && value !== undefined && value !== null).map(([label, value]) => [el('dt', {}, t(label)), el('dd', {}, value)]));
  const notice = (text, kind = '') => el('p', {class: `cf-notice ${kind}`, role: kind === 'error' ? 'alert' : 'note'}, text);
  const list = items => el('ul', {class: 'cf-list'}, items.map(item => el('li', {}, item)));
  const more = (label, ...body) => el('details', {class: 'cf-more'}, el('summary', {}, label), ...body);

  const status = el('p', {class: 'cf-status', role: 'status', 'aria-live': 'polite'});
  const show = (text, kind = '') => { status.textContent = text; status.className = `cf-status ${kind}`; };

  async function run(work) {
    if (state.busy) return;
    state.busy = true;
    for (const node of buttons) { if (!node.isConnected) buttons.delete(node); else node.disabled = true; }
    try { await work(); }
    catch (error) { show(error.code ? t(error.code, error.params) : error.message, 'error'); }
    finally {
      state.busy = false;
      for (const node of buttons) node.disabled = !!node.dataset.off;
    }
  }
  /** Run one action; a refusal inside a finished job is an error like any other. */
  async function act(action, payload = {}, approval = {}) {
    show(t('working'));
    const result = await host.act(action, payload, {...approval, progress: text => show(texts[text] || text || t('working'))});
    if (result?.error_code) throw Object.assign(new Error(t(result.error_code, result.error_params)), {code: result.error_code, params: result.error_params});
    show('');
    return result;
  }
  async function refresh() {
    state.data = await host.read('overview');
    render();
    renderSchedule();
  }

  // Dialogs ---------------------------------------------------------------
  function dialog(title, body, actions = [], wide = false) {
    const heading = el('h2', {}, title);
    const box = el('dialog', {class: `cf cf-dialog ${wide ? 'wide' : ''}`, 'aria-label': title});
    const close = () => { box.close(); box.remove(); };
    box.append(el('div', {class: 'cf-dialog-head'}, heading, el('button', {type: 'button', class: 'quiet', onclick: close, 'aria-label': t('close')}, '×')),
      el('div', {class: 'cf-dialog-body'}, body), el('div', {class: 'cf-dialog-foot'}, el('button', {type: 'button', onclick: close}, t('cancel')), ...actions));
    box.addEventListener('cancel', () => setTimeout(() => box.remove()));
    document.body.append(box);
    box.showModal();
    return {box, close};
  }

  const changeLabel = change => t('change_' + change.kind, change).replace(/[\s,]+$/, '');
  function changesTable(changes, label = changeLabel) {
    return el('div', {class: 'cf-changes'}, changes.map(change => el('div', {class: 'cf-change'}, el('strong', {}, label(change)),
      el('code', {class: 'cf-old'}, change.before || '—'), el('span', {'aria-hidden': 'true'}, '→'), el('code', {class: 'cf-new'}, change.after || '—'))));
  }
  function planView(plan, typed) {
    const impact = plan.impact;
    const names = values => values.length ? values.join(', ') : '';
    return el('section', {class: 'cf-plan'},
      el('div', {class: 'cf-plan-head'}, el('h3', {}, plan.target[1]), el('span', {class: `cf-badge risk-${plan.risk}`}, `${t('risk')}: ${t('risk_' + plan.risk)}`)),
      plan.blockers.length ? el('div', {class: 'cf-notice error', role: 'alert'}, el('strong', {}, t('plan_blockers')), list(plan.blockers.map(say))) : null,
      changesTable(plan.changes),
      el('p', {class: 'cf-muted'}, plan.reasons.map(say).join(' ')),
      plan.warnings.length ? el('div', {class: 'cf-notice'}, el('strong', {}, t('plan_warnings')), list(plan.warnings.map(say))) : null,
      facts([['plan_recreate', names(impact.recreate)], ['plan_start', names(impact.start)], ['plan_networks', names(impact.networks)], ['plan_reconnect', names(impact.reconnect)], ['plan_unaffected', String(impact.unaffected)]]),
      plan.diff ? more(t('plan_diff'), el('pre', {class: 'cf-diff'}, plan.diff.split('\n').map(line => el('span', {class: line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : ''}, line + '\n')))) : null,
      plan.details.length ? more(t('plan_details'), changesTable(plan.details, item => item.path)) : null,
      typed ? el('label', {class: 'cf-field'}, el('span', {}, t('plan_typed', {name: plan.target[1]})), typed) : null);
  }
  function reviewPlans({plans, failed}) {
    const runnable = plans.filter(plan => !plan.blockers.length);
    const typed = new Map(runnable.filter(plan => plan.risk === 'HIGH').map(plan => [plan.id, input('', {'aria-label': plan.target[1]})]));
    const body = [...plans.map(plan => planView(plan, typed.get(plan.id))),
      failed.length ? notice(failed.map(item => `${item.target[1]}: ${say(item)}`).join(' '), 'error') : null, runnable.length ? el('p', {class: 'cf-muted'}, t('plan_backup')) : null];
    const apply = runnable.length ? el('button', {type: 'button', class: 'primary'}, t('apply')) : null;
    const view = dialog(t('plan_title'), body, [apply].filter(Boolean), true);
    if (!apply) return;
    const ready = () => { apply.disabled = [...typed].some(([id, node]) => node.value.trim() !== plans.find(plan => plan.id === id).target[1]); };
    typed.forEach(node => node.addEventListener('input', ready));
    ready();
    apply.addEventListener('click', () => { view.close(); run(async () => {
      const result = await act('execute', {plans: runnable.map(plan => ({plan: plan.id, confirm: true, typed: typed.get(plan.id)?.value.trim() || ''}))}, {confirmed: true, target: runnable.map(plan => plan.id).join('.')});
      await refresh();
      report(result);
    }); });
  }
  function report(result) {
    const operations = result.operations || [], failed = operations.filter(item => !item.ok), skipped = result.skipped || [];
    const lines = operations.map(item => `${item.target[1]}: ${t('state_' + item.state)}${item.error && !item.ok ? '. ' + say(item.error) : ''}`);
    if (skipped.length) lines.push(`${t('skipped')}: ${skipped.map(item => `${item.target[1]} (${say(item)})`).join(', ')}`);
    show(lines.join(' ') || t('empty_all'), failed.length ? 'error' : 'ok');
    host.done?.(!failed.length);
  }
  function confirmDialog(title, detail, label, work) {
    const go = el('button', {type: 'button', class: 'primary'}, t(label));
    const view = dialog(title, detail ? el('p', {}, detail) : '', [go]);
    go.addEventListener('click', () => { view.close(); run(work); });
  }
  function scheduleDialog(conflict) {
    const at = new Date(Date.now() + 3600e3);
    const when = input(new Date(at - at.getTimezoneOffset() * 60e3).toISOString().slice(0, 16), {type: 'datetime-local', required: true});
    const go = el('button', {type: 'button', class: 'primary'}, t('save'));
    const view = dialog(t('schedule_repair'), [field('when', when), el('p', {class: 'cf-muted'}, t('schedule_hint'))], [go]);
    go.addEventListener('click', () => { if (!when.reportValidity()) return; const stamp = new Date(when.value).getTime() / 1000; view.close();
      run(async () => { state.data = await act('schedule', {conflict: conflict.id, at: stamp}); render(); }); });
  }

  // Manual form -------------------------------------------------------------
  async function manualDialog(conflict) {
    const form = await host.read('form', conflict.id);
    show('');
    const [kind] = form.target, now = form.current, proposed = form.proposed || {};
    const collect = [], sections = [];
    const portRows = (current, suggested, fixed) => {
      const rows = el('div', {class: 'cf-rows'}), entries = [];
      const add = (item, before) => {
        const ip = input(item.host_ip, {placeholder: t('all_addresses')}), published = input(item.published, {inputMode: 'numeric'});
        const target = input(item.target, {inputMode: 'numeric', disabled: fixed}), protocol = select([['tcp', 'TCP'], ['udp', 'UDP'], ['sctp', 'SCTP']], item.protocol || 'tcp', {disabled: fixed});
        const entry = {ip, published, target, protocol};
        entries.push(entry);
        const row = el('div', {class: 'cf-row'}, field('listen', ip), field('host_port', published), field('container_port', target), field('protocol', protocol));
        if (before && (before.published !== item.published || before.host_ip !== item.host_ip)) row.append(el('small', {}, t('current_label', {value: [before.host_ip, before.published].filter(Boolean).join(':')})));
        if (!fixed) row.append(el('button', {type: 'button', class: 'quiet', onclick: () => { entries.splice(entries.indexOf(entry), 1); row.remove(); changed(); }}, t('remove')));
        rows.append(row);
      };
      (suggested || current).forEach((item, index) => add(item, current[index]));
      const extra = fixed ? null : el('button', {type: 'button', onclick: () => { add({host_ip: '', published: '', target: '', protocol: 'tcp'}); changed(); }}, t('add_port'));
      return {node: el('div', {}, rows, extra), value: () => entries.map(e => ({host_ip: e.ip.value.trim(), published: e.published.value.trim(), target: e.target.value.trim(), protocol: e.protocol.value}))};
    };
    const subnetRows = (current, suggested) => {
      const entries = (suggested || current).map((item, index) => ({subnet: input(item.subnet), gateway: input(item.gateway, {placeholder: t('automatic')}), range: input(item.ip_range, {placeholder: t('automatic')}), before: current[index]?.subnet}));
      return {node: el('div', {class: 'cf-rows'}, entries.map(e => el('div', {class: 'cf-row'}, field('subnet', e.subnet), field('gateway', e.gateway), field('ip_range', e.range), e.before && e.before !== e.subnet.value ? el('small', {}, t('current_label', {value: e.before})) : null))),
        value: () => entries.map(e => Object.fromEntries([['subnet', e.subnet.value.trim()], ['gateway', e.gateway.value.trim()], ['ip_range', e.range.value.trim()]].filter(([, value]) => value)))};
    };
    if (kind === 'container') {
      const ports = portRows(now.ports, proposed.ports, true);
      sections.push(ports.node); collect.push(changes => { changes.ports = ports.value(); });
    } else if (kind === 'network') {
      const subnets = subnetRows(now.config, proposed.config);
      sections.push(subnets.node); collect.push(changes => { changes.config = subnets.value(); });
    } else {
      collect.push(changes => { changes.networks = {}; changes.services = {}; });
      const networks = Object.entries(now.networks);
      if (networks.length) sections.push(el('h3', {}, t('networks')));
      for (const [key, item] of networks) {
        if (!item.config.length) continue;
        const subnets = subnetRows(item.config, proposed.networks?.[key]);
        sections.push(el('fieldset', {}, el('legend', {}, item.name), subnets.node));
        collect.push(changes => { changes.networks[key] = {config: subnets.value()}; });
      }
      sections.push(el('h3', {}, t('services')));
      for (const [name, item] of Object.entries(now.services)) sections.push(serviceForm(name, item, proposed.services?.[name], portRows, collect, conflict));
    }
    const verdict = el('div', {'aria-live': 'polite'}), go = el('button', {type: 'button', class: 'primary', disabled: true}, t('manual_prepare'));
    const changes = () => { const value = {}; collect.forEach(read => read(value)); return value; };
    let timer, turn = 0;
    function changed() {
      clearTimeout(timer); go.disabled = true; verdict.replaceChildren(el('p', {class: 'cf-muted'}, t('manual_checking')));
      const mine = ++turn;
      timer = setTimeout(async () => {
        let content, ok = false;
        try {
          const {plan} = await host.act('validate', {target: form.target, changes: changes()}, {});
          ok = !plan.blockers.length;
          content = ok ? [notice(t('manual_ok'), 'ok'), changesTable(plan.changes), plan.warnings.length ? list(plan.warnings.map(say)) : null] : [el('div', {class: 'cf-notice error'}, list(plan.blockers.map(say)))];
        } catch (error) { content = [notice(error.code ? t(error.code, error.params) : error.message, error.code === 'no_changes' ? '' : 'error')]; }
        if (mine !== turn) return;  // A newer edit is already being checked.
        verdict.replaceChildren(...content.filter(Boolean)); go.disabled = !ok;
      }, 500);
    }
    const body = el('form', {class: 'cf-form', onsubmit: event => event.preventDefault(), oninput: changed}, el('p', {class: 'cf-muted'}, t('manual_hint')), sections, verdict);
    const view = dialog(`${t('manual_title')}: ${form.target[1]}`, body, [go], true);
    go.addEventListener('click', () => { const payload = {target: form.target, changes: changes()}; view.close(); run(async () => reviewPlans(await act('manual', payload))); });
    changed();
  }
  function serviceForm(name, item, proposed, portRows, collect, conflict) {
    const ports = portRows(item.ports, proposed?.ports, false);
    const addresses = Object.entries(item.addresses).map(([key, value]) => [key, value, input(proposed?.addresses?.[key] ?? value, {placeholder: t('automatic')})]);
    const variables = Object.entries(item.environment).map(([key, value]) => [key, value, input(value)]);
    const variableRows = el('div', {class: 'cf-rows'}, variables.map(([key, , node]) => el('label', {class: 'cf-field'}, el('span', {class: 'cf-mono'}, key), node)));
    const added = [];
    const addVariable = () => { const key = input('', {placeholder: t('name')}), value = input('', {placeholder: t('value')}); added.push([key, value]); variableRows.append(el('div', {class: 'cf-row'}, field('name', key), field('value', value))); };
    const volumes = [], volumeRows = el('div', {class: 'cf-rows'});
    const addVolume = volume => {
      const type = select([['volume', 'volume'], ['bind', 'bind'], ['tmpfs', 'tmpfs']], volume.type), source = input(volume.source), target = input(volume.target), readOnly = toggle('read_only', volume.read_only), entry = {type, source, target, box: readOnly.box};
      volumes.push(entry);
      const row = el('div', {class: 'cf-row'}, field('filter_type', type), field('source', source), field('target', target), readOnly.node);
      row.append(el('button', {type: 'button', class: 'quiet', onclick: () => { volumes.splice(volumes.indexOf(entry), 1); row.remove(); row.closest('form')?.dispatchEvent(new Event('input')); }}, t('remove')));
      volumeRows.append(row);
    };
    item.volumes.forEach(addVolume);
    const readVolumes = () => volumes.map(v => ({type: v.type.value, source: v.source.value.trim(), target: v.target.value.trim(), read_only: v.box.checked}));
    const original = JSON.stringify(item.volumes);
    collect.push(changes => {
      const value = {ports: ports.value()};
      const moved = addresses.filter(([, before, node]) => node.value.trim() !== before).map(([key, , node]) => [key, node.value.trim()]);
      if (moved.length) value.addresses = Object.fromEntries(moved);
      const edited = [...variables.filter(([, before, node]) => node.value !== before && node.value !== DOTS).map(([key, , node]) => [key, node.value]), ...added.filter(([key]) => key.value.trim()).map(([key, node]) => [key.value.trim(), node.value])];
      if (edited.length) value.environment = Object.fromEntries(edited);
      if (JSON.stringify(readVolumes()) !== original) value.volumes = readVolumes();
      changes.services[name] = value;
    });
    return el('details', {class: 'cf-service', open: conflict.service === name || !!proposed}, el('summary', {}, el('strong', {}, name), ' ', el('small', {}, item.image)),
      ports.node, addresses.map(([key, before, node]) => el('div', {class: 'cf-row'}, field('static_address', node, '', {name: key}), before && before !== node.value ? el('small', {}, t('current_label', {value: before})) : null)),
      more(t('environment'), el('p', {class: 'cf-muted'}, t('secret_hint')), variableRows, el('button', {type: 'button', onclick: addVariable}, t('add_variable'))),
      more(t('volumes'), volumeRows, el('button', {type: 'button', onclick: () => addVolume({type: 'volume', source: '', target: '', read_only: false})}, t('add_volume'))));
  }

  // Main view -------------------------------------------------------------
  function cause(conflict) {
    const type = conflict.type.startsWith('subnet') ? (conflict.type === 'subnet_docker' ? 'cause_subnet_docker' : 'cause_subnet') : conflict.type === 'port' ? `cause_port_${conflict.other_kind}` : `cause_${conflict.type}`;
    const where = conflict.current?.interface ? `${conflict.other} (${conflict.current.interface})` : conflict.other;
    return [t(texts[type] ? type : 'cause_other', {other: where}), conflict.latent ? t('latent') : ''].filter(Boolean).join(' ');
  }
  const plan = conflict => async () => reviewPlans(await act('plan', {conflicts: [conflict.id]}));
  const mark = (conflict, value) => async () => { state.data = await act('status', {conflict: conflict.id, status: value}); render(); };

  function row(conflict) {
    const name = [conflict.application, conflict.service && conflict.service !== conflict.application ? conflict.service : ''].filter(Boolean).join(' / ');
    const active = !['IGNORED', 'RESOLVED', 'REPAIRING'].includes(conflict.status), canRepair = allowed.repair && active;
    const details = el('details', {class: 'cf-more', open: state.open.has(conflict.id), ontoggle: event => event.target.open ? state.open.add(conflict.id) : state.open.delete(conflict.id)},
      el('summary', {}, t('details')),
      el('p', {}, cause(conflict)), conflict.advice ? notice(t(conflict.advice, {name: conflict.project || conflict.application, resource: conflict.resource})) : null,
      facts([['current_value', conflict.resource], ['conflicts_with', conflict.other], ['first_seen', date(conflict.first_seen)], ['last_seen', date(conflict.last_seen)], ['attempts', conflict.attempts ? String(conflict.attempts) : ''], ['scheduled_for', date(conflict.scheduled_at)]]),
      el('div', {class: 'cf-actions'},
        canRepair && conflict.auto && state.data.scheduling ? button('schedule_repair', async () => scheduleDialog(conflict)) : null,
        canRepair && conflict.status === 'OPEN' ? button('acknowledge', mark(conflict, 'ACKNOWLEDGED')) : null,
        canRepair ? button('ignore', mark(conflict, 'IGNORED')) : null));
    return el('article', {class: `cf-item severity-${conflict.severity}`, 'data-conflict': conflict.id},
      el('div', {class: 'cf-item-main'},
        el('div', {class: 'cf-item-title'}, el('strong', {}, t('type_' + conflict.type)), el('code', {}, conflict.resource)),
        el('p', {class: 'cf-muted'}, name, conflict.host ? ` · ${conflict.host}` : '')),
      el('div', {class: 'cf-badges'}, el('span', {class: `cf-badge severity-${conflict.severity}`}, t('severity_' + conflict.severity)), el('span', {class: 'cf-badge'}, t('status_' + conflict.status))),
      el('div', {class: 'cf-actions'},
        canRepair && conflict.auto ? button('repair_auto', plan(conflict), {kind: 'primary'}) : null,
        canRepair && conflict.target ? button('edit_manual', () => { show(t('loading')); return manualDialog(conflict); }) : null,
        allowed.repair && conflict.status === 'IGNORED' ? button('restore', mark(conflict, 'OPEN')) : null),
      details);
  }
  function filtered() {
    const f = state.filters, text = f.text.trim().toLowerCase();
    return state.data.conflicts.filter(item => (!text || `${item.application} ${item.service} ${item.container} ${item.network} ${item.resource} ${item.other}`.toLowerCase().includes(text))
      && (!f.type || item.type === f.type) && (!f.severity || item.severity === f.severity) && (!f.host || item.host === f.host)
      && (f.status === '' || (f.status === 'active' ? !['IGNORED', 'RESOLVED'].includes(item.status) : item.status === f.status)));
  }
  const results = el('div', {class: 'cf-items'}), dormant = el('div', {class: 'cf-dormant'});
  function renderList() {
    // What only a stopped container would run into is kept apart from real, current conflicts.
    const split = state.filters.status === 'active', apart = item => split && item.latent;
    const found = filtered(), items = found.filter(item => !apart(item)), stopped = found.filter(apart);
    const any = state.data.conflicts.some(item => !item.latent && !['IGNORED', 'RESOLVED'].includes(item.status));
    results.replaceChildren(...(items.length ? items.map(row) : [el('p', {class: 'cf-empty'}, t(!state.data.last_scan ? 'not_scanned' : any || !split ? 'empty' : 'empty_all'))]));
    dormant.replaceChildren(...(stopped.length ? [el('details', {class: 'cf-more', open: state.stopped, ontoggle: event => { state.stopped = event.target.open; }},
      el('summary', {}, t('stopped_title', {value: stopped.length})), el('p', {class: 'cf-muted'}, t('stopped_hint')), el('div', {class: 'cf-items'}, stopped.map(row)))] : []));
  }
  function filters() {
    const conflicts = state.data.conflicts, unique = key => [...new Set(conflicts.map(item => item[key]).filter(Boolean))].sort();
    const bind = (key, node) => { node.addEventListener('input', () => { state.filters[key] = node.value; renderList(); }); return node; };
    const hosts = unique('host');
    return el('div', {class: 'cf-filters'},
      field('filter_application', bind('text', input(state.filters.text, {type: 'search'}))),
      field('filter_type', bind('type', select([['', t('all')], ...unique('type').map(type => [type, t('type_' + type)])], state.filters.type))),
      field('filter_status', bind('status', select([['active', t('active')], ['', t('all')], ...STATUSES.map(value => [value, t('status_' + value)])], state.filters.status))),
      field('filter_severity', bind('severity', select([['', t('all')], ...SEVERITIES.map(value => [value, t('severity_' + value)])], state.filters.severity))),
      field('host', bind('host', select([['', t('all')], ...hosts.map(value => [value, value])], state.filters.host))));
  }
  function hostNotice(scan) {
    if (!scan) return null;
    if (scan.host.probe !== 'ok') return notice(t('probe_' + scan.host.probe));
    return scan.host.desktop ? notice(t('probe_desktop')) : null;
  }
  function coverage(scan) {
    if (!scan) return null;
    const project = item => item.state === 'ok' ? t(item.writable ? 'project_ok' : 'project_readonly') : texts['project_' + item.state] ? t('project_' + item.state, item) : t('project_other');
    return more(t('coverage'), el('p', {class: 'cf-muted'}, t('probe_' + scan.host.probe)), facts([['host', scan.host.name]]),
      scan.host.networks.length ? [el('h4', {}, t('host_networks')), list(scan.host.networks.map(item => `${item.cidr}${item.interface ? ' · ' + item.interface : ''} · ${{lan: 'LAN', vpn: 'VPN', virtual: 'virtual', reserved: t('reserved_subnets')}[item.kind] || item.kind}`))] : null,
      scan.projects.length ? [el('h4', {}, t('projects')), list(scan.projects.map(item => `${item.name}: ${project(item)}`))] : null);
  }
  function history() {
    const box = el('div', {class: 'cf-history'}), details = more(t('history'), box);
    const load = async () => {
      const {operations} = await host.read('history');
      box.replaceChildren(...(operations.length ? operations.map(item => el('div', {class: 'cf-history-item'},
        el('div', {}, el('strong', {}, item.target[1]), ' ', el('span', {class: `cf-badge state-${item.state}`}, t('state_' + item.state)), el('p', {class: 'cf-muted'}, `${date(item.created)} · ${t(item.automatic ? 'by_schedule' : 'by_user')}`),
          changesTable(item.changes), item.error ? el('p', {class: 'cf-muted'}, say(item.error)) : null, item.notes.map(note => el('p', {class: 'cf-muted'}, say(note)))),
        allowed.repair && item.state === 'RESOLVED' ? button('rollback', async () => rollback(item)) : null)) : [el('p', {class: 'cf-muted'}, t('history_empty'))]));
    };
    details.addEventListener('toggle', () => { if (details.open) load().catch(error => box.replaceChildren(notice(error.message, 'error'))); });
    return details;
  }
  function rollback(item) {
    confirmDialog(t('rollback'), t('rollback_question', {name: item.target[1]}), 'rollback', async () => { const result = await act('rollback', {operation: item.id, confirm: true}, {confirmed: true, target: item.id}); await refresh(); report(result); });
  }

  function render() {
    const {counters, settings, last_scan: scan, intervention} = state.data;
    const stat = (label, value, kind = '') => el('div', {class: kind}, el('span', {}, t(label)), el('strong', {}, String(value)));
    root.replaceChildren(
      el('header', {class: 'cf-head'}, el('div', {}, el('h2', {}, `${t('health')}: ${t('title')}`), el('p', {class: 'cf-muted'}, t('intro'))),
        el('div', {class: 'cf-actions'}, allowed.repair ? button('repair_safe', async () => confirmDialog(t('repair_safe_question'), t('repair_safe_detail'), 'repair_safe', async () => { const result = await act('safe', {confirm: true}, {confirmed: true, target: 'low-risk'}); await refresh(); report(result); }), {disabled: !counters.auto}) : null,
          button('scan_now', async () => { await act('scan'); await refresh(); show(t('scan_done'), 'ok'); }, {kind: 'primary'}))),
      el('div', {class: 'cf-counters'}, stat('count_total', counters.total), stat('count_critical', counters.critical, counters.critical ? 'alert' : ''), stat('count_auto', counters.auto), stat('count_ignored', counters.ignored), stat('count_stopped', counters.stopped)),
      facts([['auto_detection', t(settings.detection ? 'on' : 'off')], ['auto_repair', state.data.scheduling ? t('mode_' + settings.automation.mode) : ''], ['last_scan', scan ? date(scan.at) : t('never')], ['next_scan', state.data.scheduling ? date(state.data.next_scan) || t('none') : ''],
        ['last_repair', state.data.last_repair ? `${date(state.data.last_repair.updated)} · ${state.data.last_repair.target[1]} · ${t('state_' + state.data.last_repair.state)}` : t('never')], ['next_repair', state.data.scheduling ? date(state.data.next_repair) || t('none') : '']]),
      status,
      ...intervention.map(item => el('div', {class: 'cf-notice error', role: 'alert'}, el('p', {}, t('intervention', {name: item.target[1]}), ' ', item.rollback_error ? say(item.rollback_error) : ''),
        allowed.repair ? el('div', {class: 'cf-actions'}, button('rollback', async () => rollback(item)), button('intervention_close', async () => { state.data = await act('close', {operation: item.id}); render(); })) : null)),
      ...[hostNotice(scan), allowed.repair ? null : notice(t('forbidden'))].filter(Boolean),
      filters(), results, dormant, ...[history(), coverage(scan), settingsForm()].filter(Boolean));
    renderList();
  }

  // Settings --------------------------------------------------------------
  const lines = value => value.split(/[\n,]+/).map(item => item.trim()).filter(Boolean);
  const area = value => el('textarea', {rows: 3, spellcheck: false, value: value.join('\n')});
  async function save(change) {
    const settings = structuredClone(state.data.settings);
    change(settings);
    await act('settings', {settings});
    await refresh();
    show(t('settings_saved'), 'ok');
  }
  function settingsForm() {
    if (!allowed.configure) return null;
    const {settings} = state.data, {alerts, pools, reserved} = settings, guard = settings.protected;
    const detection = toggle('set_detection', settings.detection, 'set_detection_hint'), periodic = toggle('set_periodic', settings.periodic.enabled), hours = input(settings.periodic.hours, {type: 'number', min: 1, max: 168});
    const enabled = toggle('set_alerts', alerts.enabled, 'set_alerts_hint'), kinds = ALERTS.map(key => [key, toggle('alert_' + key, alerts[key])]);
    const types = Object.keys(texts).filter(key => key.startsWith('type_')).map(key => key.slice(5)), mutedTypes = types.map(type => [type, toggle('type_' + type, alerts.muted_types.includes(type))]);
    const areas = {applications: area(alerts.muted_applications), hosts: area(alerts.muted_hosts), subnets: area(pools.subnets), reserved: area(reserved.subnets), protectedApps: area(guard.applications), protectedNetworks: area(guard.networks), protectedVolumes: area(guard.volumes)};
    const range = input(pools.ports, {pattern: '\\d+-\\d+'}), reservedPorts = input(reserved.ports.join(', ')), protectedPorts = input(guard.ports.join(', '));
    const numbers = node => lines(node.value).map(Number);
    const scheduling = state.data.scheduling;
    return el('details', {class: 'cf-more cf-settings'}, el('summary', {}, t('settings')),
      el('div', {class: 'cf-toggles'}, detection.node, scheduling ? periodic.node : null, scheduling ? field('set_hours', hours) : null),
      scheduling ? [el('div', {class: 'cf-toggles'}, enabled.node), el('div', {class: 'cf-toggles'}, kinds.map(([, item]) => item.node)),
        more(t('muted_types'), el('div', {class: 'cf-toggles'}, mutedTypes.map(([, item]) => item.node))),
        el('div', {class: 'cf-grid'}, field('muted_applications', areas.applications, 'names_hint'), field('muted_hosts', areas.hosts, 'names_hint'))] : notice(t('web_schedule_note')),
      el('h3', {}, t('pools')), el('p', {class: 'cf-muted'}, t('protected_hint')),
      el('div', {class: 'cf-grid'}, field('pool_subnets', areas.subnets, 'subnets_hint'), field('reserved_subnets', areas.reserved, 'subnets_hint'), field('pool_ports', range), field('reserved_ports', reservedPorts, 'ports_hint'),
        field('protected_applications', areas.protectedApps, 'names_hint'), field('protected_networks', areas.protectedNetworks, 'names_hint'), field('protected_volumes', areas.protectedVolumes, 'names_hint'), field('protected_ports', protectedPorts, 'ports_hint')),
      el('div', {class: 'cf-actions'}, button('settings_save', () => save(next => {
        next.detection = detection.box.checked; next.periodic = {enabled: periodic.box.checked, hours: Number(hours.value)};
        next.alerts = {enabled: enabled.box.checked, ...Object.fromEntries(kinds.map(([key, item]) => [key, item.box.checked])), muted_types: mutedTypes.filter(([, item]) => item.box.checked).map(([type]) => type), muted_applications: lines(areas.applications.value), muted_hosts: lines(areas.hosts.value)};
        next.pools = {subnets: lines(areas.subnets.value), ports: range.value.trim()}; next.reserved = {subnets: lines(areas.reserved.value), ports: numbers(reservedPorts)};
        next.protected = {applications: lines(areas.protectedApps.value), networks: lines(areas.protectedNetworks.value), volumes: lines(areas.protectedVolumes.value), ports: numbers(protectedPorts)};
      }), {kind: 'primary'})));
  }

  // Schedule --------------------------------------------------------------
  function calendar(label, value, configured) {
    const enabled = toggle('enabled', value.enabled), kind = select(['daily', 'weekly', 'monthly', 'interval', 'once'].map(key => [key, t('kind_' + key)]), value.kind), time = input(value.time, {type: 'time', required: true});
    const zone = input(configured ? value.timezone : Intl.DateTimeFormat().resolvedOptions().timeZone || value.timezone), day = input(value.date || new Date().toISOString().slice(0, 10), {type: 'date'});
    const weekday = select([0, 1, 2, 3, 4, 5, 6].map(index => [index, t('day_' + index)]), value.weekday), monthDay = input(value.month_day, {type: 'number', min: 1, max: 31}), every = input(value.every, {type: 'number', min: 1, max: 8760}), unit = select([['hours', t('hours')], ['days', t('days')]], value.unit);
    const days = [0, 1, 2, 3, 4, 5, 6].map(index => toggle('day_' + index, value.days.includes(index)));
    const shown = {daily: [el('div', {class: 'cf-wide'}, el('span', {class: 'cf-muted'}, t('weekdays')), el('div', {class: 'cf-toggles'}, days.map(item => item.node)))], weekly: [field('weekday', weekday)], monthly: [field('month_day', monthDay)], interval: [field('date', day), field('every', every), field('unit', unit)], once: [field('date', day)]};
    shown.once = shown.once.map(() => shown.interval[0]);  // One date field serves both kinds.
    const extra = el('div', {class: 'cf-grid'}), update = () => extra.replaceChildren(...shown[kind.value]);
    kind.addEventListener('change', update); update();
    return {node: el('fieldset', {}, el('legend', {}, t(label)), el('div', {class: 'cf-toggles'}, enabled.node), el('div', {class: 'cf-grid'}, field('recurrence', kind), field('time', time), field('timezone', zone)), extra),
      value: () => ({enabled: enabled.box.checked, kind: kind.value, time: time.value, timezone: zone.value.trim(), date: ['once', 'interval'].includes(kind.value) ? day.value : '', weekday: Number(weekday.value), month_day: Number(monthDay.value), every: Number(every.value), unit: unit.value, days: kind.value === 'daily' ? days.flatMap((item, index) => item.box.checked ? [index] : []) : []})};
  }
  function renderSchedule() {
    if (!scheduleRoot || !allowed.configure) return;
    const {settings} = state.data, auto = settings.automation;
    const mode = select(MODES.map(key => [key, t('mode_' + key)]), auto.mode), hint = el('p', {class: 'cf-muted'});
    const explain = () => { hint.textContent = t('mode_hint_' + mode.value); };
    mode.addEventListener('change', explain); explain();
    const after = toggle('after_updates', auto.after_updates), ports = toggle('allow_ports', auto.allow_ports), networks = toggle('allow_networks', auto.allow_networks);
    const number = (key, min, max) => input(auto[key], {type: 'number', min, max, required: true});
    const delay = number('delay_minutes', 0, 1440), window_ = number('window_minutes', 0, 1440), attempts = number('max_attempts', 1, 10), repairs = number('max_repairs', 1, 50);
    const include = area(auto.include), exclude = area(auto.exclude);
    const repair = calendar('repair_schedule', auto.schedule, auto.schedule.enabled), scan = calendar('scan_schedule', settings.scan_schedule, settings.scan_schedule.enabled);
    const message = el('p', {class: 'cf-status', role: 'status'});
    const form = el('form', {class: 'cf-form cf-schedule', onsubmit: event => { event.preventDefault(); run(async () => {
      try {
        await save(next => {
          next.scan_schedule = scan.value();
          next.automation = {mode: mode.value, after_updates: after.box.checked, delay_minutes: Number(delay.value), schedule: repair.value(), window_minutes: Number(window_.value), max_attempts: Number(attempts.value), max_repairs: Number(repairs.value), include: lines(include.value), exclude: lines(exclude.value), allow_ports: ports.box.checked, allow_networks: networks.box.checked};
        });
        scheduleRoot.querySelector('.cf-status').textContent = t('settings_saved');
      } catch (error) { message.textContent = error.code ? t(error.code, error.params) : error.message; message.className = 'cf-status error'; }
    }); }},
      el('h3', {}, t('schedule_title')), el('p', {class: 'cf-muted'}, t('schedule_intro')),
      field('mode', mode), hint, el('div', {class: 'cf-toggles'}, after.node, ports.node, networks.node),
      el('div', {class: 'cf-grid'}, field('delay', delay), field('window', window_), field('max_attempts', attempts), field('max_repairs', repairs), field('include', include, 'names_hint'), field('exclude', exclude, 'names_hint')),
      repair.node, scan.node, facts([['next_scan', date(state.data.next_scan) || t('none')], ['next_repair', date(state.data.next_repair) || t('none')]]),
      el('div', {class: 'cf-actions'}, el('button', {type: 'submit', class: 'primary'}, t('settings_save')), message));
    scheduleRoot.replaceChildren(form);
  }

  root.classList.add('cf');
  scheduleRoot?.classList.add('cf');
  root.replaceChildren(el('p', {class: 'cf-muted'}, t('loading')));
  return {refresh: () => refresh().catch(error => root.replaceChildren(notice(t('load_failed') + ' ' + (error.message || ''), 'error'), el('button', {type: 'button', onclick: () => refresh().catch(() => {})}, t('scan_now'))))};
}
