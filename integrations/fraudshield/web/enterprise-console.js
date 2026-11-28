(() => {
  'use strict';

  const state = {
    key: '', connected: false, tenantId: '', activePage: 'command',
    modules: null, events: null, alerts: null, network: null, relationships: null,
    deviceLinks: null, audit: null, memberships: [], proposals: [],
    activeAlertId: '', activeAlert: null, activeCaseId: '', activeCase: null,
    alertDetails: new Map(),
  };
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[ch]));
  const dateText = value => {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? String(value) : date.toLocaleString();
  };
  const shortId = value => String(value || '').length > 18 ? `${String(value).slice(0, 12)}…` : String(value || '—');
  const fmtInt = value => Number.isFinite(Number(value)) ? Number(value).toLocaleString() : '—';
  const moduleNames = { banking:'Banking assessment', network:'Network analysis', telecom:'Telecom relationships', phishing:'Phishing', enterprise:'Enterprise activity' };
  const patternNames = {
    NETWORK_BENEFICIARY_FAN_IN:'Beneficiary fan-in', NETWORK_ACCOUNT_FAN_OUT:'Account fan-out',
    NETWORK_SHARED_DEVICE_CLUSTER:'Shared-device cluster', NETWORK_RAPID_PASS_THROUGH:'Rapid pass-through',
  };
  let toastTimer;

  class ApiError extends Error { constructor(message, status) { super(message); this.status = status; } }

  function toast(message) {
    const node = $('toast');
    if (!node) return;
    node.textContent = message;
    node.classList.add('visible');
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => node.classList.remove('visible'), 3800);
  }

  async function request(path, options = {}, authenticated = true) {
    const headers = { Accept:'application/json', ...(options.headers || {}) };
    if (authenticated) {
      if (!state.key) throw new Error('Connect an authorised tenant credential first.');
      headers.Authorization = `Bearer ${state.key}`;
    }
    const response = await fetch(path, { ...options, headers, cache:'no-store' });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = body.detail;
      const message = typeof detail === 'string' ? detail : detail?.message || detail?.code || `Request failed (${response.status})`;
      throw new ApiError(message, response.status);
    }
    return body;
  }

  function setConnection(status, message, mode = 'offline') {
    const chip = $('connection-chip');
    chip.textContent = status;
    chip.className = `status-chip ${mode === 'online' ? 'status-online' : mode === 'error' ? 'status-error' : 'status-offline'}`;
    $('connection-message').textContent = message;
    $('tenant-pill').textContent = state.connected ? `Tenant · ${state.tenantId}` : 'Tenant disconnected';
    $('tenant-pill').classList.toggle('connected', state.connected);
    $('sidebar-status-dot').className = `status-dot${state.connected ? ' connected' : mode === 'error' ? ' error' : ''}`;
    $('sidebar-tenant-status').textContent = state.connected ? 'TENANT CONNECTED' : mode === 'error' ? 'AUTHENTICATION ERROR' : 'TENANT OFFLINE';
    $('sidebar-tenant-name').textContent = state.connected ? state.tenantId : 'No workspace credential';
    $('disconnect-workspace').disabled = !state.connected;
    $('access-tenant-id').textContent = state.connected ? state.tenantId : 'Not connected';
    $('current-tenant-id').textContent = state.connected ? state.tenantId : 'Not connected';
    $('current-tenant-boundary').textContent = state.connected ? 'Tenant-scoped evaluation data only; no bank connection is implied.' : 'No tenant data is available.';
    $('module-tenant-label').textContent = state.connected ? state.tenantId : 'Awaiting tenant';
    $('event-source-note').textContent = state.connected ? 'Authenticated tenant API · manual refresh only · not a bank feed.' : 'Connect an authorised evaluation tenant to query events.';
    const disabled = !state.connected;
    ['membership-consortium-id','membership-agreement-version'].forEach(id => { if ($(id)) $(id).disabled = disabled; });
    const membershipSubmit = document.querySelector('#membership-request-form button[type="submit"]');
    if (membershipSubmit) membershipSubmit.disabled = disabled;
    ['indicator-consortium','indicator-alert','indicator-pattern','indicator-entity-type','indicator-reference','indicator-expiry','query-consortium','query-alert','query-entity-type','query-purpose','query-reference'].forEach(id => { if ($(id)) $(id).disabled = disabled; });
    if (!state.connected) {
      $('indicator-submit').disabled = true;
      $('query-submit').disabled = true;
      ['case-note-input','case-status','case-status-reason','case-review-label','case-review-note'].forEach(id => { if ($(id)) $(id).disabled = true; });
      ['case-note-button','case-status-button','case-review-button','load-case-button'].forEach(id => { if ($(id)) $(id).disabled = true; });
    }
  }

  function setEmptySession() {
    state.modules = state.events = state.alerts = state.network = state.relationships = state.deviceLinks = state.audit = null;
    state.memberships = []; state.proposals = []; state.activeAlertId = ''; state.activeAlert = null;
    state.activeCaseId = ''; state.activeCase = null; state.alertDetails.clear();
    ['kpi-events','kpi-alerts','kpi-open-cases','kpi-network','network-node-count','network-edge-count','network-finding-count','device-link-count','report-event-total','report-alert-total','report-open-total','report-network-total'].forEach(id => { if ($(id)) $(id).textContent = '—'; });
    $('module-grid').innerHTML = '<div class="empty-state">Connect a tenant to retrieve entitled module status. Nothing is assumed.</div>';
    $('intelligence-module-grid').innerHTML = '<div class="empty-state">Module status is unavailable until a tenant session is connected.</div>';
    $('command-alerts').innerHTML = '<div class="empty-state">No tenant connection; there is no activity to display.</div>';
    $('event-count').textContent = '— records';
    $('event-rows').innerHTML = '<tr><td colspan="5" class="empty-cell">Connect a tenant to load event records.</td></tr>';
    $('alert-count').textContent = '— alerts'; $('alert-list').innerHTML = '<div class="empty-state">Connect a tenant to load alerts.</div>';
    $('alert-detail').innerHTML = '<div class="empty-state">No alert selected.</div>';
    $('network-status').textContent = 'Not connected';
    $('network-patterns').innerHTML = '<div class="empty-state">No graph data is available until tenant events contain approved references.</div>';
    $('network-rows').innerHTML = '<tr><td colspan="5" class="empty-cell">No relationship records loaded.</td></tr>';
    $('device-rows').innerHTML = '<tr><td colspan="4" class="empty-cell">No device relationships loaded.</td></tr>';
    $('membership-list').innerHTML = '<div class="empty-state">Connect a tenant to retrieve membership state.</div>';
    $('institution-memberships').innerHTML = '<div class="empty-state">Connect a tenant to retrieve membership state.</div>';
    $('indicator-list').innerHTML = '<div class="empty-state">No proposals loaded.</div>';
    $('audit-count').textContent = '— entries'; $('audit-rows').innerHTML = '<tr><td colspan="5" class="empty-cell">Connect a credential with audit-read permission to load entries.</td></tr>';
    $('audit-status').textContent = '';
    $('report-severity').innerHTML = '<div class="empty-state">Connect a tenant to calculate this report.</div>';
    $('report-note').textContent = 'No report is populated with sample values.';
    $('case-alert-select').innerHTML = '<option value="">Connect a tenant and select an alert</option>';
    $('indicator-alert').innerHTML = '<option value="">Select an investigating or resolved alert</option>';
    $('query-alert').innerHTML = '<option value="">Select a triaged or investigating alert</option>';
    ['indicator-consortium','query-consortium'].forEach(id => { $(id).innerHTML = '<option value="">No active membership</option>'; });
    $('indicator-pattern').innerHTML = '<option value="">Select an eligible alert first</option>';
    $('case-workspace').innerHTML = '<section class="panel"><div class="empty-state">No case is selected. Case activity appears only when returned by the tenant API.</div></section>';
    $('case-timeline').innerHTML = '<div class="empty-state">No case selected.</div>';
    $('case-context').innerHTML = '<div class="empty-state">No case selected.</div>';
    $('case-notes').innerHTML = '<div class="empty-state">No case selected.</div>';
    $('case-note-form').reset(); $('case-status-form').reset(); $('case-review-form').reset();
    $('case-note-input').disabled = true; $('case-status').disabled = true; $('case-status-reason').disabled = true;
    $('case-review-label').disabled = true; $('case-review-note').disabled = true;
    $('case-note-button').disabled = true; $('case-status-button').disabled = true; $('case-review-button').disabled = true; $('load-case-button').disabled = true;
    $('membership-result').textContent = ''; $('indicator-result').textContent = ''; $('query-result').textContent = '';
  }

  function setPage(name) {
    const target = $(`page-${name}`);
    if (!target) return;
    state.activePage = name;
    document.querySelectorAll('.page').forEach(page => page.classList.toggle('active', page === target));
    document.querySelectorAll('[data-fs-page]').forEach(button => {
      const active = button.dataset.fsPage === name;
      button.classList.toggle('active', active);
      if (button.classList.contains('nav-item')) {
        if (active) button.setAttribute('aria-current','page'); else button.removeAttribute('aria-current');
      }
    });
    $('mobile-view-select').value = name;
    document.title = `FraudShield | ${target.dataset.title || 'Workspace'}`;
    window.scrollTo({ top:0, behavior:'instant' });
    $('main-content').focus({ preventScroll:true });
    window.dispatchEvent(new CustomEvent('fraudshield:viewchange', { detail:name }));
    loadPage(name);
  }

  function moduleStateClass(status) {
    const value = String(status || '').toLowerCase();
    if (value.includes('enabled') || value === 'active') return 'enabled';
    if (value.includes('not_implemented')) return 'unimplemented';
    if (value.includes('not_entitled')) return 'disabled';
    return 'unimplemented';
  }
  function moduleDescription(item) {
    if (item.status === 'enabled_for_evaluation') return `Evaluation entitlement · ${(item.event_types || item.capabilities || []).join(' · ') || 'tenant-scoped'}`;
    if (item.status === 'relationship_graph_enabled_for_evaluation') return `Evaluation relationship graph · ${(item.capabilities || []).join(' · ') || 'tenant-scoped'}`;
    if (item.status === 'not_entitled') return 'Not entitled for this tenant credential.';
    if (item.status === 'not_implemented') return 'No implementation is exposed by the current service.';
    return 'Status returned by the tenant module registry.';
  }
  function renderModules() {
    const modules = state.modules?.modules || [];
    if (!modules.length) {
      const message = state.connected ? '<div class="empty-state">The API returned no module entries.</div>' : '<div class="empty-state">Connect a tenant to retrieve module status.</div>';
      $('module-grid').innerHTML = message; $('intelligence-module-grid').innerHTML = message; return;
    }
    const html = modules.map(item => {
      const label = moduleNames[item.key] || item.key;
      const status = String(item.status || 'unknown').replaceAll('_',' ');
      return `<article class="module-card"><div class="module-card-top"><strong>${esc(label)}</strong><span class="module-state ${moduleStateClass(item.status)}">${esc(status)}</span></div><p>${esc(moduleDescription(item))}</p></article>`;
    }).join('');
    $('module-grid').innerHTML = html; $('intelligence-module-grid').innerHTML = html;
  }

  function updateKPIs() {
    if (state.events) $('kpi-events').textContent = fmtInt(state.events.count);
    if (state.alerts) {
      $('kpi-alerts').textContent = fmtInt(state.alerts.count);
      $('kpi-open-cases').textContent = fmtInt((state.alerts.items || []).filter(item => item.status !== 'resolved').length);
    }
    if (state.network) $('kpi-network').textContent = fmtInt(state.network.relationship_count);
    if (state.events) $('report-event-total').textContent = fmtInt(state.events.count);
    if (state.alerts) {
      $('report-alert-total').textContent = fmtInt(state.alerts.count);
      $('report-open-total').textContent = fmtInt((state.alerts.items || []).filter(item => item.status === 'new' || item.status === 'triaged' || item.status === 'investigating').length);
    }
    if (state.network) $('report-network-total').textContent = fmtInt(state.network.finding_count);
    renderReport();
  }

  function formatMinorUnits(attributes) {
    const amount = attributes?.amount_minor;
    const currency = attributes?.currency;
    if (!Number.isFinite(Number(amount)) || !currency) return '—';
    return `${fmtInt(amount)} ${esc(currency)} · minor units`;
  }

  async function loadEvents() {
    if (!state.connected) return;
    try {
      state.events = await request('/api/v1/events?limit=100');
      $('event-count').textContent = `${fmtInt(state.events.count)} records`;
      const rows = state.events.items || [];
      $('event-rows').innerHTML = rows.length ? rows.map(item => `<tr><td class="mono" title="${esc(item.event_id)}">${esc(shortId(item.event_id))}</td><td>${esc(item.event_type)}</td><td>${esc(item.source)}</td><td>${esc(dateText(item.occurred_at))}</td><td>${formatMinorUnits(item.attributes || {})}</td></tr>`).join('') : '<tr><td colspan="5" class="empty-cell">No accepted events are recorded for this tenant.</td></tr>';
      updateKPIs();
    } catch (error) { $('event-rows').innerHTML = `<tr><td colspan="5" class="empty-cell">Event query unavailable: ${esc(error.message)}</td></tr>`; toast(`Could not refresh events: ${error.message}`); }
  }

  function severityClass(value) { return ['critical','high','medium','low'].includes(String(value || '').toLowerCase()) ? String(value).toLowerCase() : ''; }
  function renderAlertList() {
    const items = state.alerts?.items || [];
    $('alert-count').textContent = state.alerts ? `${fmtInt(state.alerts.count)} alerts` : '— alerts';
    if (!state.connected) { $('alert-list').innerHTML = '<div class="empty-state">Connect a tenant to load alerts.</div>'; return; }
    if (!items.length) { $('alert-list').innerHTML = '<div class="empty-state">No alerts have been returned for this tenant. Nothing has been added to the queue by the interface.</div>'; $('command-alerts').innerHTML = '<div class="empty-state">No alert records returned for this tenant.</div>'; return; }
    const render = item => `<button type="button" class="alert-item${item.alert_id === state.activeAlertId ? ' selected' : ''}" data-alert-id="${esc(item.alert_id)}"><span class="alert-score">${esc(item.priority_score ?? '—')}</span><span class="alert-main"><strong>${esc(item.module || 'Assessment')} · ${esc(shortId(item.event_id))}</strong><small>${esc(item.detector_version || 'Version not supplied')} · ${esc(item.status || 'unknown')}</small></span><span><span class="severity-chip ${severityClass(item.severity)}">${esc(item.severity || 'info')}</span><small class="alert-time">${esc(dateText(item.created_at))}</small></span></button>`;
    $('alert-list').innerHTML = items.map(render).join('');
    $('command-alerts').innerHTML = items.slice(0,4).map(item => `<button class="compact-row" type="button" data-alert-id="${esc(item.alert_id)}"><span><strong>${esc(item.module || 'Assessment')} · ${esc(shortId(item.event_id))}</strong><small>${esc(item.status)} · ${esc(dateText(item.created_at))}</small></span><span class="severity-chip ${severityClass(item.severity)}">${esc(item.severity)}</span></button>`).join('');
    updateAlertSelectors();
  }

  function renderAlertDetail(alert) {
    state.activeAlert = alert; state.activeAlertId = alert.alert_id;
    renderAlertList();
    $('alert-detail-hint').textContent = `Alert ${shortId(alert.alert_id)} · ${alert.status || 'status unavailable'}`;
    const findings = alert.findings || [];
    $('alert-detail').innerHTML = `<div class="detail-grid"><div class="detail-stat"><small>Priority</small><strong>${esc(alert.priority_score ?? '—')} / 100</strong></div><div class="detail-stat"><small>Severity</small><strong>${esc(alert.severity || '—')}</strong></div><div class="detail-stat"><small>Detector</small><strong>${esc(alert.detector_version || '—')}</strong></div><div class="detail-stat"><small>Status</small><strong>${esc(alert.status || '—')}</strong></div></div><p class="panel-footnote">${esc(alert.score_semantics || 'Operational priority only; not a calibrated probability of fraud.')}</p><div>${findings.length ? findings.map(item => `<article class="finding-card"><strong>${esc(item.title || item.code)}</strong><p>${esc(item.explanation || '')}</p><small>${esc(item.code || '')} · ${esc(item.severity || '')}</small></article>`).join('') : '<div class="empty-state">No finding details were returned.</div>'}</div><div class="detail-action-row"><button type="button" class="primary-button" data-open-case="${esc(alert.alert_id)}">Open investigation case</button></div>`;
  }

  async function loadAlert(alertId) {
    if (!state.connected || !alertId) return;
    try {
      let alert = state.alertDetails.get(alertId);
      if (!alert) { alert = await request(`/api/v1/alerts/${encodeURIComponent(alertId)}`); state.alertDetails.set(alertId, alert); }
      renderAlertDetail(alert);
    } catch (error) { $('alert-detail').innerHTML = `<div class="empty-state">Alert detail unavailable: ${esc(error.message)}</div>`; toast(`Could not load alert: ${error.message}`); }
  }

  async function loadAlerts() {
    if (!state.connected) return;
    try {
      state.alerts = await request('/api/v1/alerts?limit=100');
      state.alertDetails.clear();
      renderAlertList(); updateKPIs();
      if (state.activeAlertId && (state.alerts.items || []).some(item => item.alert_id === state.activeAlertId)) await loadAlert(state.activeAlertId);
      else if (state.activeAlertId) { state.activeAlertId = ''; state.activeAlert = null; $('alert-detail').innerHTML = '<div class="empty-state">Select a returned alert to inspect evidence.</div>'; }
    } catch (error) { $('alert-list').innerHTML = `<div class="empty-state">Alert query unavailable: ${esc(error.message)}</div>`; toast(`Could not refresh alerts: ${error.message}`); }
  }

  function renderNetwork() {
    const data = state.network;
    if (!data) return;
    $('network-node-count').textContent = fmtInt(data.node_count);
    $('network-edge-count').textContent = fmtInt(data.relationship_count);
    $('network-finding-count').textContent = fmtInt(data.finding_count);
    $('network-status').textContent = data.graph_status === 'active' ? 'Graph has relationships' : 'Awaiting relationship data';
    const patterns = Object.entries(data.pattern_counts || {}).filter(([,count]) => Number(count) > 0);
    $('network-patterns').innerHTML = patterns.length ? patterns.map(([code,count]) => `<article class="pattern-card"><span>${esc(patternNames[code] || code)}</span><strong>${esc(fmtInt(count))}</strong><small>Returned finding records</small></article>`).join('') : '<div class="empty-state">No network pattern findings were returned.</div>';
    const edges = state.relationships?.items || [];
    $('network-rows').innerHTML = edges.length ? edges.map(edge => `<tr><td class="mono" title="${esc(edge.source_node_id)}">${esc(edge.source_type)} · ${esc(String(edge.source_node_id).slice(0,12))}…</td><td>${esc(edge.relationship_type)}</td><td class="mono" title="${esc(edge.target_node_id)}">${esc(edge.target_type)} · ${esc(String(edge.target_node_id).slice(0,12))}…</td><td>${esc(dateText(edge.occurred_at))}</td><td>${formatMinorUnits({amount_minor:edge.amount_minor,currency:edge.currency})}</td></tr>`).join('') : '<tr><td colspan="5" class="empty-cell">No pseudonymous graph edges are recorded.</td></tr>';
  }

  async function loadNetwork() {
    if (!state.connected) return;
    try {
      const [overview, relations] = await Promise.all([request('/api/v1/network/overview'),request('/api/v1/network/relationships?limit=100')]);
      state.network = overview; state.relationships = relations; renderNetwork(); updateKPIs();
    } catch (error) { $('network-patterns').innerHTML = `<div class="empty-state">Network data unavailable: ${esc(error.message)}</div>`; toast(`Could not refresh network: ${error.message}`); }
  }

  async function loadDeviceLinks() {
    if (!state.connected) return;
    try {
      state.deviceLinks = await request('/api/v1/network/relationships?relationship_type=USED_DEVICE&limit=100');
      const items = state.deviceLinks.items || [];
      $('device-link-count').textContent = fmtInt(state.deviceLinks.count ?? items.length);
      $('device-rows').innerHTML = items.length ? items.map(edge => `<tr><td class="mono" title="${esc(edge.source_node_id)}">account · ${esc(String(edge.source_node_id).slice(0,12))}…</td><td class="mono" title="${esc(edge.target_node_id)}">device · ${esc(String(edge.target_node_id).slice(0,12))}…</td><td class="mono">${esc(shortId(edge.event_id))}</td><td>${esc(dateText(edge.occurred_at))}</td></tr>`).join('') : '<tr><td colspan="4" class="empty-cell">No shared-device relationships have been returned.</td></tr>';
    } catch (error) { $('device-rows').innerHTML = `<tr><td colspan="4" class="empty-cell">Device relationship query unavailable: ${esc(error.message)}</td></tr>`; toast(`Could not load device links: ${error.message}`); }
  }

  function renderReport() {
    if (!state.connected || !state.alerts) return;
    const items = state.alerts.items || [];
    if (!items.length) { $('report-severity').innerHTML = '<div class="empty-state">No alert rows were returned; severity distribution is not applicable.</div>'; $('report-note').textContent = 'Report reflects the current tenant API response only.'; return; }
    const levels = ['critical','high','medium','low','info'];
    const counts = Object.fromEntries(levels.map(level => [level,items.filter(item => String(item.severity || '').toLowerCase() === level).length]));
    const max = Math.max(1,...Object.values(counts));
    $('report-severity').innerHTML = levels.filter(level => counts[level] > 0).map(level => `<div class="distribution-row"><span>${esc(level.toUpperCase())}</span><div class="distribution-track"><div class="distribution-fill ${severityClass(level)}" style="width:${Math.max(4,counts[level] / max * 100)}%"></div></div><strong>${esc(fmtInt(counts[level]))}</strong></div>`).join('') || '<div class="empty-state">No known severity values are present in the returned alerts.</div>';
    $('report-note').textContent = `Derived from ${items.length} returned alert record(s). No extrapolation or benchmark is applied.`;
  }

  function updateAlertSelectors() {
    const items = state.alerts?.items || [];
    const make = (list, placeholder) => `<option value="">${esc(placeholder)}</option>` + list.map(item => `<option value="${esc(item.alert_id)}">${esc(item.severity || 'alert')} · ${esc(item.status || 'unknown')} · ${esc(shortId(item.alert_id))}</option>`).join('');
    const caseSelect = $('case-alert-select');
    const casePrev = caseSelect.value;
    caseSelect.innerHTML = make(items,'Select a tenant alert');
    if (items.some(item => item.alert_id === casePrev)) caseSelect.value = casePrev;
    const proposalItems = items.filter(item => item.status === 'investigating' || item.status === 'resolved');
    const propPrev = $('indicator-alert').value;
    $('indicator-alert').innerHTML = make(proposalItems,'No eligible investigating/resolved alerts');
    if (proposalItems.some(item => item.alert_id === propPrev)) $('indicator-alert').value = propPrev;
    const queryItems = items.filter(item => item.status === 'triaged' || item.status === 'investigating');
    const queryPrev = $('query-alert').value;
    $('query-alert').innerHTML = make(queryItems,'No eligible triaged/investigating alerts');
    if (queryItems.some(item => item.alert_id === queryPrev)) $('query-alert').value = queryPrev;
    $('load-case-button').disabled = !state.connected || !caseSelect.value;
    updateExchangeActions();
  }

  function activeMemberships() { return state.memberships.filter(item => item.status === 'active' && item.consortium_status === 'active'); }
  function renderMemberships() {
    const items = state.memberships;
    if (!state.connected) return;
    const html = items.length ? items.map(item => `<article class="stack-row"><span><strong>${esc(item.display_name || item.consortium_id)}</strong><small>${esc(item.policy_version || 'Policy version not supplied')} · threshold ${esc(item.minimum_independent_sources ?? '—')} · agreement ${esc(item.agreement_version || '—')}</small></span><span><span class="module-state ${item.status === 'active' ? 'enabled':'disabled'}">${esc(item.status)}${item.consortium_status ? ` / ${esc(item.consortium_status)}` : ''}</span>${item.status === 'active' ? ` <button class="text-button" type="button" data-withdraw-membership="${esc(item.consortium_id)}">Withdraw</button>` : ''}</span></article>`).join('') : '<div class="empty-state">No consortium memberships have been returned for this tenant.</div>';
    $('membership-list').innerHTML = html; $('institution-memberships').innerHTML = html;
    const active = activeMemberships();
    const options = `<option value="">${active.length ? 'Select active consortium':'No active membership'}</option>` + active.map(item => `<option value="${esc(item.consortium_id)}">${esc(item.display_name || item.consortium_id)} · ${esc(item.policy_version || '')}</option>`).join('');
    ['indicator-consortium','query-consortium'].forEach(id => { const prev=$(id).value; $(id).innerHTML=options; if (active.some(item=>item.consortium_id===prev)) $(id).value=prev; });
    updateExchangeActions();
  }

  function renderProposals(result) {
    state.proposals = result.items || [];
    const canApprove = Boolean(result.can_approve);
    $('indicator-list').innerHTML = state.proposals.length ? state.proposals.map(item => `<article class="stack-row"><span><strong>${esc(item.pattern_code)} · ${esc(item.entity_type)}</strong><small>${esc(item.status)} · expires ${esc(dateText(item.expires_at))} · proposed by ${esc(item.proposed_by || 'tenant actor')}</small></span><span><span class="module-state ${item.status === 'active' ? 'enabled' : item.status === 'pending' ? 'disabled':'unimplemented'}">${esc(item.status)}</span>${canApprove && item.status === 'pending' ? ` <button class="text-button" type="button" data-approve-indicator="${esc(item.indicator_id)}">Approve</button>` : ''}${item.status === 'active' || item.status === 'pending' ? ` <button class="text-button danger-text" type="button" data-revoke-indicator="${esc(item.indicator_id)}">Revoke</button>` : ''}</span></article>`).join('') : '<div class="empty-state">No indicators have been proposed by this tenant.</div>';
  }

  async function loadSharing() {
    if (!state.connected) return;
    try {
      const result = await request('/api/v1/intelligence/memberships');
      state.memberships = result.items || []; renderMemberships();
    } catch (error) {
      $('membership-list').innerHTML = `<div class="empty-state">Membership status unavailable: ${esc(error.message)}</div>`;
      $('institution-memberships').innerHTML = `<div class="empty-state">Membership status unavailable: ${esc(error.message)}</div>`;
      state.memberships = []; renderMemberships();
    }
    try { renderProposals(await request('/api/v1/intelligence/indicators')); }
    catch (error) { $('indicator-list').innerHTML = `<div class="empty-state">Proposal list unavailable for this credential: ${esc(error.message)}</div>`; state.proposals=[]; }
    updateExchangeActions();
  }

  function updateExchangeActions() {
    const hasMembership = activeMemberships().length > 0;
    const canPropose = Boolean(state.connected && hasMembership && $('indicator-alert').value && $('indicator-pattern').value && $('indicator-reference').value.trim());
    const canQuery = Boolean(state.connected && hasMembership && $('query-alert').value && $('query-reference').value.trim());
    $('indicator-submit').disabled = !canPropose;
    $('query-submit').disabled = !canQuery;
  }

  async function getAlertDetails(alertId) {
    if (state.alertDetails.has(alertId)) return state.alertDetails.get(alertId);
    const item = await request(`/api/v1/alerts/${encodeURIComponent(alertId)}`);
    state.alertDetails.set(alertId,item); return item;
  }

  async function populatePatterns(alertId) {
    const select = $('indicator-pattern');
    if (!alertId) { select.innerHTML='<option value="">Select an eligible alert first</option>'; updateExchangeActions(); return; }
    select.innerHTML='<option value="">Loading findings…</option>';
    try {
      const alert = await getAlertDetails(alertId);
      const findings = alert.findings || [];
      select.innerHTML = findings.length ? '<option value="">Select pattern from this alert</option>' + findings.map(item => `<option value="${esc(item.code)}">${esc(patternNames[item.code] || item.title || item.code)}</option>`).join('') : '<option value="">No pattern findings on this alert</option>';
    } catch (error) { select.innerHTML='<option value="">Could not retrieve alert findings</option>'; toast(`Could not load alert findings: ${error.message}`); }
    updateExchangeActions();
  }

  async function submitMembershipRequest(event) {
    event.preventDefault();
    const id=$('membership-consortium-id').value.trim();
    if (!state.connected || !id) return;
    if (!window.confirm('Request tenant membership in this consortium using the exact agreement version shown?')) return;
    const button=document.querySelector('#membership-request-form button[type="submit"]'); button.disabled=true;
    try {
      const result=await request(`/api/v1/intelligence/consortia/${encodeURIComponent(id)}/membership`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({agreement_version:$('membership-agreement-version').value.trim()})});
      $('membership-result').textContent=`Request recorded: ${result.status || 'pending'}.`; toast('Membership request submitted.'); await loadSharing();
    } catch(error) { $('membership-result').textContent=`Request not submitted: ${error.message}`; toast(`Membership request failed: ${error.message}`); }
    finally { button.disabled=false; }
  }

  async function submitIndicator(event) {
    event.preventDefault();
    if (!state.connected) return;
    if (!window.confirm('Submit this minimised indicator for independent approval? Only an approved high-entropy opaque reference is allowed; do not enter direct identifiers.')) return;
    const button=$('indicator-submit'); button.disabled=true;
    try {
      const result=await request('/api/v1/intelligence/indicators',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({consortium_id:$('indicator-consortium').value,entity_type:$('indicator-entity-type').value,opaque_reference:$('indicator-reference').value.trim(),pattern_code:$('indicator-pattern').value,source_alert_id:$('indicator-alert').value,expires_in_days:Number($('indicator-expiry').value)})});
      $('indicator-result').textContent=`Proposal ${shortId(result.indicator_id)} submitted and pending independent approval.`; toast('Indicator proposal submitted.'); await loadSharing();
    } catch(error) { $('indicator-result').textContent=`Proposal not submitted: ${error.message}`; toast(`Proposal failed: ${error.message}`); }
    finally { $('indicator-reference').value=''; button.disabled=true; updateExchangeActions(); }
  }

  async function submitQuery(event) {
    event.preventDefault();
    if (!state.connected) return;
    if (!window.confirm(`Submit a consortium query for purpose “${$('query-purpose').selectedOptions[0].textContent}” and the selected local alert? The query is audited and returns only corroborated pattern codes.`)) return;
    const button=$('query-submit'); button.disabled=true;
    try {
      const result=await request('/api/v1/intelligence/query',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({consortium_id:$('query-consortium').value,entity_type:$('query-entity-type').value,opaque_reference:$('query-reference').value.trim(),case_alert_id:$('query-alert').value,purpose:$('query-purpose').value})});
      $('query-result').textContent=result.matched ? `Corroborated patterns: ${(result.pattern_codes || []).join(', ')} · independent-source threshold ${result.minimum_independent_sources}. No member identities or source case details are disclosed.` : 'No corroborated pattern met the required independent-source threshold. A single contribution is not disclosed.';
      toast(result.matched?'Corroborated pattern returned.':'No corroborated pattern returned.');
    } catch(error) { $('query-result').textContent=`Query unavailable: ${error.message}`; toast(`Consortium query failed: ${error.message}`); }
    finally { $('query-reference').value=''; button.disabled=true; updateExchangeActions(); }
  }

  async function approveIndicator(id, button) {
    if (!window.confirm('Approve this pending indicator? Approval is recorded against this tenant and requires the proper server permission.')) return;
    button.disabled=true;
    try { await request(`/api/v1/intelligence/indicators/${encodeURIComponent(id)}/approve`,{method:'POST'}); toast('Indicator approval recorded.'); await loadSharing(); }
    catch(error) { toast(`Approval failed: ${error.message}`); button.disabled=false; }
  }
  async function revokeIndicator(id, button) {
    if (!window.confirm('Revoke this tenant contribution for future consortium queries? This action is audited.')) return;
    button.disabled=true;
    try { await request(`/api/v1/intelligence/indicators/${encodeURIComponent(id)}/revoke`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reason_code:'governance_request'})}); toast('Indicator revocation recorded.'); await loadSharing(); }
    catch(error) { toast(`Revocation failed: ${error.message}`); button.disabled=false; }
  }
  async function withdrawMembership(id, button) {
    if (!window.confirm('Withdraw this tenant from the consortium? The tenant’s contributions will be excluded from future queries.')) return;
    button.disabled=true;
    try { await request(`/api/v1/intelligence/consortia/${encodeURIComponent(id)}/membership/withdraw`,{method:'POST'}); toast('Membership withdrawal recorded.'); await loadSharing(); }
    catch(error) { toast(`Withdrawal failed: ${error.message}`); button.disabled=false; }
  }

  function safeAttributes(attributes) {
    const allowed = Object.entries(attributes || {}).filter(([key,value]) => !/(ref|reference|token|account|device|session|agent|merchant|wallet|beneficiary)/i.test(key) && (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'));
    return allowed.length ? allowed.map(([key,value]) => `${key}: ${value}`).join(' · ') : 'No non-reference attributes displayed.';
  }

  function renderCase(file) {
    state.activeCase=file; state.activeCaseId=file.alert?.alert_id || '';
    const alert=file.alert || {}; const summary=file.investigator_summary || {};
    $('case-workspace').innerHTML=`<section class="panel"><div class="panel-heading"><div><p class="eyebrow">CASE ${esc(shortId(file.case_id))}</p><h2>${esc(alert.module || 'Investigation')} · ${esc(alert.severity || '—')}</h2><p>Trigger event ${esc(shortId(alert.event_id))} · opened ${esc(dateText(alert.created_at))}</p></div><span class="severity-chip ${severityClass(alert.status)}">${esc(alert.status || 'unknown')}</span></div><div class="case-summary">${(summary.facts || []).map(item=>`<p>${esc(item)}</p>`).join('')}${(summary.limitations || []).map(item=>`<p>Limit: ${esc(item)}</p>`).join('')}</div></section>`;
    const timeline=file.evidence_timeline || [];
    $('case-timeline').innerHTML=timeline.length?timeline.map(item=>`<article class="timeline-card"><time>${esc(dateText(item.occurred_at))}</time><strong>${esc(item.event_type)}${item.is_trigger_event?' · TRIGGER':''}</strong><p>${esc(safeAttributes(item.attributes))}</p><small>Event ${esc(shortId(item.event_id))} · ${(item.assessments||[]).map(a=>`${esc(a.module)} ${esc(a.severity)} (${esc(a.priority_score)}/100)`).join(' · ') || 'No stored assessment'}</small></article>`).join(''):'<div class="empty-state">No timeline events were returned for this case.</div>';
    const checks=file.recommended_checks||[]; const edges=file.graph_relationships||[];
    $('case-context').innerHTML=[...checks.map(item=>`<article class="context-card"><strong>${esc(item.finding_code || 'Recommended check')}</strong><p>${esc(item.recommended_check || '')}</p></article>`),...edges.map(edge=>`<article class="context-card"><strong>${esc(edge.relationship_type)}</strong><p>${esc(edge.source_type)} · ${esc(String(edge.source_node_id).slice(0,14))}… → ${esc(edge.target_type)} · ${esc(String(edge.target_node_id).slice(0,14))}…</p><small>${esc(dateText(edge.occurred_at))}</small></article>`)].join('') || '<div class="empty-state">No mapped checks or graph evidence were returned.</div>';
    const notes=file.case_notes||[];
    $('case-notes').innerHTML=notes.length?notes.map(note=>`<article class="stack-row"><span><strong>${esc(note.actor_id)}</strong><small>${esc(dateText(note.created_at))}</small><small>${esc(note.note_text)}</small></span></article>`).join(''):'<div class="empty-state">No analyst notes are recorded.</div>';
    $('case-alert-select').value=state.activeCaseId;
    const next={new:'triaged',triaged:'investigating',investigating:'resolved',resolved:'investigating'};
    $('case-status').value=next[alert.status]||'investigating'; $('case-status-reason').value=''; $('case-note-input').value='';
    $('case-review-label').value=alert.review_label||'inconclusive'; $('case-review-note').value=alert.review_note||'';
    ['case-note-input','case-status','case-status-reason','case-review-label','case-review-note'].forEach(id=>$(id).disabled=false);
    ['case-note-button','case-status-button','case-review-button'].forEach(id=>$(id).disabled=false);
  }

  async function loadCase(alertId) {
    if (!state.connected || !alertId) return;
    $('load-case-button').disabled=true;
    try {
      const file=await request(`/api/v1/alerts/${encodeURIComponent(alertId)}/investigation`);
      renderCase(file); state.activeCaseId=alertId;
    } catch(error) { $('case-workspace').innerHTML=`<section class="panel"><div class="empty-state">Investigation case unavailable: ${esc(error.message)}</div></section>`; toast(`Could not load case: ${error.message}`); }
    finally { $('load-case-button').disabled=!state.connected || !$('case-alert-select').value; }
  }

  async function openCaseFromAlert(alertId) { setPage('cases'); $('case-alert-select').value=alertId; await loadCase(alertId); }

  async function submitCaseNote(event) {
    event.preventDefault(); const alertId=state.activeCaseId; const note=$('case-note-input').value.trim();
    if (!alertId || !note) return;
    if (!window.confirm('Add this note to the tenant audit trail? Ensure it contains only necessary, factual investigative context.')) return;
    const button=$('case-note-button');button.disabled=true;
    try { await request(`/api/v1/alerts/${encodeURIComponent(alertId)}/notes`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note_text:note})}); await loadCase(alertId); toast('Case note recorded.'); }
    catch(error) { toast(`Could not add note: ${error.message}`); }
    finally { button.disabled=false; }
  }
  async function submitCaseStatus(event) {
    event.preventDefault(); const alertId=state.activeCaseId;if(!alertId)return;
    const status=$('case-status').value;
    if (!window.confirm(`Change this case status to “${status}”? The transition is recorded in the tenant audit trail.`)) return;
    const button=$('case-status-button');button.disabled=true;
    try { await request(`/api/v1/alerts/${encodeURIComponent(alertId)}/status`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({status,reason:$('case-status-reason').value.trim()})}); await Promise.all([loadAlerts(),loadCase(alertId)]); toast('Case status updated. No payment or account action was performed.'); }
    catch(error) { toast(`Could not update case status: ${error.message}`); }
    finally { button.disabled=false; }
  }
  async function submitCaseReview(event) {
    event.preventDefault();const alertId=state.activeCaseId;if(!alertId)return;
    if (!window.confirm('Save this human review label and note to the tenant record? This does not perform a payment or account action.')) return;
    const button=$('case-review-button');button.disabled=true;
    try { await request(`/api/v1/alerts/${encodeURIComponent(alertId)}/feedback`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({label:$('case-review-label').value,note:$('case-review-note').value.trim()})}); await Promise.all([loadAlerts(),loadCase(alertId)]); toast('Human review saved.'); }
    catch(error) { toast(`Could not save human review: ${error.message}`); }
    finally { button.disabled=false; }
  }

  async function loadAudit() {
    if (!state.connected) return;
    try {
      state.audit=await request('/api/v1/audit?limit=100');
      const items=state.audit.items||[];
      $('audit-count').textContent=`${fmtInt(state.audit.count)} entries`;
      $('audit-status').textContent='Tenant-scoped audit events returned by the authenticated endpoint.';
      $('audit-rows').innerHTML=items.length?items.map(item=>`<tr><td>${esc(dateText(item.occurred_at))}</td><td>${esc(item.actor_id)}</td><td>${esc(item.action)}</td><td class="mono">${esc(shortId(item.entity_ref))}</td><td>${esc(JSON.stringify(item.details||{}).slice(0,220))}</td></tr>`).join(''):'<tr><td colspan="5" class="empty-cell">No tenant audit entries were returned.</td></tr>';
    } catch(error) {
      $('audit-count').textContent='Unavailable';
      $('audit-status').textContent=error.status===403?'This credential does not have audit:read permission.':'Tenant audit query unavailable.';
      $('audit-rows').innerHTML=`<tr><td colspan="5" class="empty-cell">${error.status===403?'Audit access is restricted by the server for this role.':`Audit query failed: ${esc(error.message)}`}</td></tr>`;
    }
  }

  async function loadHealth() {
    try {
      const data=await request('/api/health',{},false);
      const ok=String(data.status||'').toLowerCase()==='ok' || String(data.status||'').toLowerCase()==='healthy';
      $('health-state').textContent=ok?'Healthy':'Responding'; $('health-led').className=`state-led${ok?'':' warn'}`;
      $('performance-health').textContent=ok?'Healthy':'Responding'; $('performance-chip').textContent=ok?'READY':'CHECK'; $('performance-chip').className=`status-chip ${ok?'status-online':'status-neutral'}`;
      $('performance-feed').textContent=data.transaction_source||'NOT_CONNECTED';
      $('feed-state').textContent=(data.transaction_source||'NOT_CONNECTED')==='NOT_CONNECTED'?'Not connected':String(data.transaction_source);
      $('performance-detail').textContent=`Mode: ${data.mode||'not supplied'} · transaction source: ${data.transaction_source||'not supplied'}.`;
      $('transaction-source-chip').textContent=(data.transaction_source||'NOT_CONNECTED').replaceAll('_',' ');
      $('integration-transaction-state').textContent=(data.transaction_source||'NOT_CONNECTED')==='NOT_CONNECTED'?'No bank or payment source is configured.':'Transaction source status returned by service: '+data.transaction_source;
    } catch(error) {
      $('health-state').textContent='Unavailable'; $('health-led').className='state-led error'; $('performance-health').textContent='Unavailable'; $('performance-chip').textContent='UNAVAILABLE'; $('performance-chip').className='status-chip status-error'; $('performance-detail').textContent='Health endpoint did not return a response.';
    }
  }

  async function loadIntegrations() {
    await loadHealth();
    try { await request('/api/data-sources',{},false); }
    catch(error) { toast(`Could not retrieve public source status: ${error.message}`); }
  }

  async function loadTenantSummary() {
    if (!state.connected) return;
    try {
      const modules=await request('/api/v1/modules');
      state.modules=modules; state.tenantId=modules.tenant_id||state.tenantId; renderModules();
      setConnection('CONNECTED',`Connected to tenant ${state.tenantId}. This is an evaluation API session, not a bank connector.`,'online');
    } catch(error) { renderModules(); throw error; }
  }

  async function loadPage(name) {
    if (name==='performance') await loadHealth();
    if (name==='integrations') await loadIntegrations();
    if (name==='country-context') return;
    if (!state.connected) return;
    if (name==='command') await Promise.allSettled([loadTenantSummary(),loadEvents(),loadAlerts(),loadNetwork()]);
    if (name==='monitoring') await loadEvents();
    if (name==='intelligence') await loadTenantSummary();
    if (name==='network') await loadNetwork();
    if (name==='devices') await loadDeviceLinks();
    if (name==='exchange') await loadSharing();
    if (name==='alerts') await loadAlerts();
    if (name==='cases' && state.activeCaseId) await loadCase(state.activeCaseId);
    if (name==='institutions') await loadSharing();
    if (name==='audit') await loadAudit();
    if (name==='reports') await Promise.allSettled([loadEvents(),loadAlerts(),loadNetwork()]);
    if (name==='access') await loadTenantSummary();
  }

  async function refreshAll() {
    await loadHealth();
    if (!state.connected) return;
    await Promise.allSettled([loadTenantSummary(),loadEvents(),loadAlerts(),loadNetwork(),loadDeviceLinks(),loadSharing(),loadAudit()]);
    updateKPIs();
  }

  async function refreshActive() {
    const button=$('refresh-workspace');button.disabled=true;
    try { await loadPage(state.activePage); toast('Current view refreshed from available endpoints.'); }
    finally { button.disabled=false; }
  }

  function disconnect(clearMessage = true) {
    state.key=''; state.connected=false; state.tenantId=''; setEmptySession();
    $('tenant-api-key').value=''; setConnection('DISCONNECTED',clearMessage?'Tenant disconnected. The API key was cleared from memory.':'Credential was not accepted.','offline');
    $('connect-button').disabled=false; $('connect-button').textContent='Connect securely';
    toast('Tenant session cleared from memory.');
  }

  async function connect(event) {
    event.preventDefault();
    const candidate=$('tenant-api-key').value.trim();
    if (!candidate) return;
    state.key=candidate;
    $('connect-button').disabled=true; $('connect-button').textContent='Verifying…';
    setConnection('VERIFYING','Checking the tenant credential with the server…','offline');
    try {
      const modules=await request('/api/v1/modules');
      if (!modules.tenant_id) throw new Error('Credential did not resolve to an authenticated tenant.');
      state.connected=true; state.tenantId=modules.tenant_id; state.modules=modules;
      renderModules(); setConnection('CONNECTED',`Connected to tenant ${state.tenantId}. Tenant API remains evaluation-only.`,'online');
      $('connect-button').textContent='Connected';
      $('tenant-api-key').value='';
      await refreshAll();
      toast('Tenant-scoped session connected. No bank feed is implied.');
    } catch(error) {
      state.key='';state.connected=false;state.tenantId='';setEmptySession();
      setConnection('NOT CONNECTED',`Credential could not be verified: ${error.message}`,'error');
      $('connect-button').disabled=false;$('connect-button').textContent='Connect securely';
    }
  }

  function attachEvents() {
    $('connect-form').addEventListener('submit',connect);
    $('disconnect-workspace').addEventListener('click',()=>disconnect());
    $('refresh-workspace').addEventListener('click',refreshActive);
    $('mobile-view-select').addEventListener('change',event=>setPage(event.target.value));
    document.addEventListener('click',event=>{
      const nav=event.target.closest('[data-fs-page]'); if(nav){setPage(nav.dataset.fsPage);return;}
      const refresh=event.target.closest('[data-refresh]'); if(refresh){
        const kind=refresh.dataset.refresh;
        const work={events:loadEvents,modules:loadTenantSummary,network:loadNetwork,devices:loadDeviceLinks,sharing:loadSharing,alerts:loadAlerts,audit:loadAudit,reports:async()=>{await Promise.allSettled([loadEvents(),loadAlerts(),loadNetwork()]);}};
        if(work[kind]) work[kind](); return;
      }
      const alertButton=event.target.closest('[data-alert-id]'); if(alertButton){state.activeAlertId=alertButton.dataset.alertId;loadAlert(state.activeAlertId);return;}
      const openCase=event.target.closest('[data-open-case]'); if(openCase){openCaseFromAlert(openCase.dataset.openCase);return;}
      const approve=event.target.closest('[data-approve-indicator]');if(approve){approveIndicator(approve.dataset.approveIndicator,approve);return;}
      const revoke=event.target.closest('[data-revoke-indicator]');if(revoke){revokeIndicator(revoke.dataset.revokeIndicator,revoke);return;}
      const withdraw=event.target.closest('[data-withdraw-membership]');if(withdraw){withdrawMembership(withdraw.dataset.withdrawMembership,withdraw);return;}
    });
    $('case-alert-select').addEventListener('change',()=>{$('load-case-button').disabled=!state.connected||!$('case-alert-select').value;});
    $('load-case-button').addEventListener('click',()=>loadCase($('case-alert-select').value));
    $('case-note-form').addEventListener('submit',submitCaseNote);
    $('case-status-form').addEventListener('submit',submitCaseStatus);
    $('case-review-form').addEventListener('submit',submitCaseReview);
    $('membership-request-form').addEventListener('submit',submitMembershipRequest);
    $('indicator-form').addEventListener('submit',submitIndicator);
    $('query-form').addEventListener('submit',submitQuery);
    $('indicator-alert').addEventListener('change',event=>populatePatterns(event.target.value));
    ['indicator-consortium','indicator-alert','indicator-pattern','indicator-reference','query-consortium','query-alert','query-reference'].forEach(id=>$(id).addEventListener('input',updateExchangeActions));
    ['indicator-consortium','indicator-alert','indicator-pattern','query-consortium','query-alert'].forEach(id=>$(id).addEventListener('change',updateExchangeActions));
    $('refresh-health').addEventListener('click',loadHealth);
  }

  async function init() {
    attachEvents();
    setEmptySession();
    setConnection('DISCONNECTED','No tenant workspace connected. Operational modules remain empty.','offline');
    await loadHealth();
  }
  document.addEventListener('DOMContentLoaded',init);
})();
