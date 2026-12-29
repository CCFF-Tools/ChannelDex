/* Read durable status; badges remain truthful when the endpoint is unavailable. */
(() => {
  const summary = document.getElementById('media-queue-summary');
  const stationSelect = document.getElementById('id_active_station');
  const pageStation = stationSelect ? stationSelect.value : '';
  const staleNotice = document.getElementById('stale-workspace-notice');
  let review = document.querySelector('[data-waiting-for][data-review]');
  let edited = false;
  if (review) review.addEventListener('input', () => { edited = true; });
  function canUpdateReview() {
    return review && !edited && !workspaceStale && !document.hidden &&
      !review.querySelector('details[open]') && !review.contains(document.activeElement);
  }
  async function updateReview() {
    const response = await fetch('/schedule/publish/?batch=' + encodeURIComponent(review.dataset.review),
                                 {cache: 'no-store'});
    if (!response.ok || !canUpdateReview()) return;
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const next = page.getElementById(review.id);
    if (!next || !canUpdateReview()) return;
    const origin = next.querySelector('[name="originating_station"]');
    if (pageStation && origin && origin.value !== pageStation) {
      blockStaleWorkspace();
      return;
    }
    review.replaceWith(next);
    review = next.hasAttribute('data-waiting-for') ? next : null;
    if (review) review.addEventListener('input', () => { edited = true; });
    const notice = document.querySelector('[data-review-update]');
    if (notice) notice.textContent = 'Review updated. ' + (next.querySelector('.review-step p')?.textContent || '');
  }
  const labels = {queued: 'Queued', pending: 'Queued', encoding: 'Encoding', validating: 'Validating', transferring: 'Transferring', verifying: 'Verifying', ready: 'Ready', blocked: 'Preparation blocked', failed: 'Preparation failed'};
  let inFlight = false, workspaceStale = false;
  function blockStaleWorkspace() {
    workspaceStale = true;
    if (staleNotice) staleNotice.hidden = false;
    document.querySelectorAll('form[method="post"], form[method="POST"]').forEach(form => {
      if (form.action.endsWith('/stations/switch/')) return;
      form.querySelectorAll('button[type="submit"], input[type="submit"], button:not([type])').forEach(button => { button.disabled = true; });
    });
  }
  function setCount(node, value) {
    let valueNode = node.querySelector('[data-queue-value]');
    if (!valueNode && node.children.length) {
      valueNode = document.createElement('strong');
      valueNode.dataset.queueValue = '1';
      node.append(' ', valueNode);
    }
    (valueNode || node).textContent = value;
  }
  async function refresh() {
    if (inFlight || document.hidden || workspaceStale) return;
    inFlight = true;
    try {
      const endpoint = '/media/status/' + (review ? '?review=' + encodeURIComponent(review.dataset.review) : '');
      const response = await fetch(endpoint, {headers: {Accept: 'application/json'}, cache: 'no-store'});
      if (!response.ok) throw new Error('Queue unavailable');
      const data = await response.json(), counts = data.counts || {};
      if (pageStation && String(data.station_id || '') !== pageStation) {
        blockStaleWorkspace();
        return;
      }
      const active = ['queued', 'encoding', 'validating', 'transferring', 'verifying'].reduce((n, key) => n + (counts[key] || 0), 0);
      const processing = ['encoding', 'validating', 'transferring', 'verifying'].reduce((n, key) => n + (counts[key] || 0), 0);
      const attention = (counts.blocked || 0) + (counts.failed || 0);
      if (summary) summary.dataset.queueState = 'fresh';
      if (summary) summary.textContent = 'Queue status current';
      document.querySelectorAll('[data-queue-count="active"]').forEach(node => setCount(node, active));
      document.querySelectorAll('[data-queue-count="processing"]').forEach(node => setCount(node, processing));
      document.querySelectorAll('[data-queue-count="attention"]').forEach(node => setCount(node, attention));
      for (const [key, value] of Object.entries(counts)) document.querySelectorAll(`[data-queue-count="${key}"]`).forEach(node => setCount(node, value || 0));
      for (const item of data.items || []) {
        if (review) {
          const state = review.querySelector('[data-preparation="' + item.id + '"]');
          if (state) state.textContent = labels[item.state] || 'Needs attention';
        }
        const row = document.getElementById(`item-${item.id}`);
        if (!row) continue;
        const status = row.querySelector('[data-item-status]');
        if (status) status.textContent = labels[item.state] || 'Needs attention';
        const blocker = row.querySelector('[data-item-blocker]');
        if (blocker) blocker.textContent = item.blocker || '';
        const progress = row.querySelector('progress');
        if (progress) progress.hidden = !['encoding', 'validating', 'transferring', 'verifying'].includes(item.state);
        const retry = row.querySelector('[data-item-retry]');
        if (retry) retry.hidden = !['blocked', 'failed'].includes(item.state);
      }
      if (canUpdateReview() &&
          (review.dataset.waitingFor === 'comparison' ? data.review_busy === false :
            data.review_ready === true || (typeof data.review_waiting_key === 'string' &&
              review.dataset.waitingKey !== data.review_waiting_key))) {
        await updateReview();
      }
      for (const publication of data.publications || []) {
        const card = document.getElementById(`publication-${publication.id}`);
        if (!card) continue;
        const label = card.querySelector('[data-publication-readiness]');
        if (label) label.textContent = publication.label;
        for (const action of ['generate_nmg', 'generate_bin']) {
          const input = card.querySelector(`input[name="action"][value="${action}"]`);
          if (input) input.form.querySelector('button').disabled = !publication.ready;
        }
      }
    } catch (_) {
      if (summary) { summary.textContent = 'Media queue status unavailable'; summary.dataset.queueState = 'unavailable'; }
      document.querySelectorAll('[data-queue-count]').forEach(node => { setCount(node, '–'); node.setAttribute('aria-label', 'Queue status unavailable'); });
    } finally { inFlight = false; }
  }
  refresh();
  setInterval(refresh, 5000);
  document.addEventListener('visibilitychange', refresh);
})();
