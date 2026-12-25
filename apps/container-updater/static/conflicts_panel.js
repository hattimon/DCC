// Mounts the shared conflicts view in the Updater. Uses the helpers of app.js.
import {mountConflicts} from './conflicts.js';

const texts = JSON.parse(document.getElementById('conflict-texts').textContent);

async function request(path, payload) {
  const response = await fetch(path, {method: payload === undefined ? 'GET' : 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: payload === undefined ? undefined : JSON.stringify(payload)});
  if (response.status === 401) location.assign('/login');
  const value = await response.json();
  if (!response.ok) throw Object.assign(new Error(value.error || value.progress || t('job_error')), {code: value.code, params: value.params, job: value, status: response.status});
  return value;
}
const running = job => job && ['queued', 'running'].includes(job.status);

async function finish(job, progress) {
  while (running(job)) {
    progress(job.progress || '');
    await pause(900);
    job = await request(`/api/job?id=${encodeURIComponent(job.id)}`);
  }
  return job;
}
async function perform(action, payload, options) {
  const progress = options.progress || (() => {});
  for (;;) {
    let result;
    try { result = await request(`/api/conflicts/${action}`, payload); }
    catch (error) {
      if (error.status !== 409 || !running(error.job)) throw error;
      await finish(error.job, progress);  // Wait for the update or scan that is already running.
      continue;
    }
    if (!result.kind) return result;
    const job = await finish(result, progress);
    if (job.status === 'error') throw new Error(job.progress);
    return job.results;
  }
}
const panel = mountConflicts({
  root: document.getElementById('health-view'), scheduleRoot: document.getElementById('conflict-schedule'), texts, language: document.documentElement.lang,
  host: {
    read: (view, id = '') => request(`/api/conflicts/${view}${id ? '/' + encodeURIComponent(id) : ''}`),
    act: perform,
    done: ok => playSound(ok ? 'success' : 'error'),
  },
});
document.getElementById('tab-health').addEventListener('click', panel.refresh);
document.getElementById('tab-schedule').addEventListener('click', panel.refresh);
panel.refresh();
