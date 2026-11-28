(() => {
  'use strict';
  const COUNTRY_NAMES = { UGA: 'Uganda', KEN: 'Kenya', TZA: 'Tanzania', RWA: 'Rwanda' };
  const COUNTRY_COLORS = ['#48dfff', '#b3f36b', '#c0a3ff', '#ffbd70'];
  const METRIC_COLORS = ['#48dfff', '#b3f36b', '#c0a3ff', '#ffbd70'];
  const CARD_CODES = ['NY.GDP.MKTP.KD.ZG', 'NY.GDP.PCAP.CD', 'FP.CPI.TOTL.ZG', 'FX.OWN.TOTL.ZS'];
  const state = { country: 'UGA', indicators: [], sources: [], selectedCountries: ['UGA'], trendCode: CARD_CODES[0], currentView: 'country-context', loadedCountry: '' };
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);
  const indicatorName = item => item?.metadata?.name || item?.metadata?.code || 'Indicator';
  const countryLabel = code => COUNTRY_NAMES[code] || code;
  const currentYear = new Date().getUTCFullYear();
  const dateText = value => {
    if (!value) return 'Not retrieved';
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? String(value) : date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
  };
  const formatValue = (value, code = '') => {
    if (value === null || value === undefined || value === '') return '—';
    const number = Number(value);
    if (!Number.isFinite(number)) return '—';
    return number.toLocaleString(undefined, { maximumFractionDigits: code === 'SP.POP.TOTL' ? 0 : 2 });
  };
  async function api(path, options = {}) {
    const response = await fetch(path, { headers: { Accept: 'application/json', ...(options.headers || {}) }, ...options });
    if (!response.ok) {
      let message = `Request failed (${response.status})`;
      try { message = (await response.json()).detail || message; } catch (_) { /* retain status */ }
      throw new Error(message);
    }
    return response.json();
  }
  function showToast(message) {
    const toast = $('toast');
    toast.textContent = message;
    toast.classList.add('visible');
    window.clearTimeout(showToast.timer);
    showToast.timer = window.setTimeout(() => toast.classList.remove('visible'), 4200);
  }
  function statusClass(item) {
    if (item?.sync?.status === 'ERROR') return item.sync.last_success_at ? 'stale' : 'error';
    if (item?.sync?.stale) return 'stale';
    return item?.sync?.last_success_at ? '' : 'error';
  }
  function statusText(item) {
    const cls = statusClass(item);
    if (cls === 'stale') return 'STALE · LAST SUCCESS KEPT';
    if (cls === 'error') return item?.sync?.status === 'ERROR' ? 'UNAVAILABLE' : 'NOT RETRIEVED';
    return 'RETRIEVED';
  }
  function latestYear(item) { return item?.latest_observation?.year || '—'; }
  function latestValue(item) { return item?.latest_observation?.value; }

  function syncHeader(connected, retrievedAt, error = false) {
    const dotClass = connected ? 'status-dot connected' : `status-dot${error ? ' error' : ''}`;
    ['wb-hero-source-dot'].forEach(id => { if ($(id)) $(id).className = dotClass; });
    if ($('wb-hero-source-state')) $('wb-hero-source-state').textContent = connected ? 'Public source · response received' : (error ? 'Unavailable · no new values' : 'Not yet retrieved');
    if ($('wb-hero-source-detail')) $('wb-hero-source-detail').textContent = retrievedAt ? `Last successful retrieval · ${dateText(retrievedAt)}` : 'Connection state updates after an actual source response.';
    if ($('sidebar-source-text')) $('sidebar-source-text').textContent = connected
      ? `World Bank source connected · ${retrievedAt ? dateText(retrievedAt) : 'observations retrieved'}`
      : (error ? 'Source unavailable. No replacement values are displayed.' : 'Waiting for a successful source response.');
    if ($('integrity-status')) {
      $('integrity-status').className = `status-chip ${connected ? 'status-online' : error ? 'status-error' : 'status-neutral'}`;
      $('integrity-status').textContent = connected ? 'CONNECTED' : error ? 'UNAVAILABLE' : 'NOT RETRIEVED';
    }
  }

  function metricSparkline(item) {
    const records = (Array.isArray(item.observations) ? item.observations : [])
      .map(observation => ({ year: Number(observation.year), value: observation.value === null ? null : Number(observation.value) }))
      .filter(observation => Number.isInteger(observation.year))
      .sort((a, b) => a.year - b.year)
      .slice(-32);
    const valid = records.filter(observation => observation.value !== null && Number.isFinite(observation.value));
    if (!valid.length) return '<span class="metric-spark-empty">NO SOURCE OBSERVATIONS</span>';
    const low = Math.min(...valid.map(point => point.value));
    const high = Math.max(...valid.map(point => point.value));
    const pad = (high - low) * 0.12 || Math.max(Math.abs(high) * 0.06, 1);
    const min = low - pad, max = high + pad;
    const x = position => records.length < 2 ? 90 : 6 + position * 168 / (records.length - 1);
    const y = value => 3 + (max - value) * 22 / (max - min);
    const segments = [];
    let segment = [], previousYear = null;
    const flush = () => { if (segment.length) segments.push(segment); segment = []; };
    const points = [];
    records.forEach((record, position) => {
      if (record.value === null || !Number.isFinite(record.value)) {
        flush();
        previousYear = null;
        return;
      }
      const point = { x: x(position), y: y(record.value), year: record.year, value: record.value };
      if (previousYear !== null && record.year !== previousYear + 1) flush();
      segment.push(point);
      points.push(point);
      previousYear = record.year;
    });
    flush();
    const paths = segments.filter(part => part.length > 1).map(part =>
      `<path d="${part.map((point, pointIndex) => `${pointIndex ? 'L' : 'M'}${point.x.toFixed(1)},${point.y.toFixed(1)}`).join(' ')}"></path>`
    ).join('');
    const dots = points.map(point => `<circle cx="${point.x.toFixed(1)}" cy="${point.y.toFixed(1)}" r="2"><title>${point.year}: ${esc(formatValue(point.value, item.metadata.code))}</title></circle>`).join('');
    return `<svg class="metric-sparkline" viewBox="0 0 180 30" preserveAspectRatio="none" role="img" aria-label="${esc(indicatorName(item))} actual World Bank observations; gaps are not connected">${paths}${dots}</svg>`;
  }

  function renderMetrics(items) {
    const byCode = new Map(items.map(item => [item.metadata.code, item]));
    const selected = CARD_CODES.map(code => byCode.get(code)).filter(Boolean);
    $('metric-count').textContent = `${items.length} source indicators`;
    $('metric-subtitle').textContent = `${countryLabel(state.country)} · latest non-missing observation by series`;
    $('metrics').innerHTML = selected.map((item, index) => {
      const latest = item.latest_observation;
      return `<article class="metric-card" style="--metric-accent:${METRIC_COLORS[index]}"><div class="metric-head"><span class="metric-label">${esc(indicatorName(item))}</span><span class="metric-glyph" aria-hidden="true">${['↗', '◉', '⌁', '◇'][index]}</span></div><div class="metric-value">${esc(formatValue(latest?.value, item.metadata.code))}</div><div class="metric-sparkline-wrap">${metricSparkline(item)}</div><div class="metric-meta"><span class="metric-year">${latest ? `Observation year ${esc(latest.year)}` : 'No non-missing observation'}</span><span class="metric-source">${latest ? 'Source value' : 'No value'}</span></div></article>`;
    }).join('') || '<div class="empty-state">No indicator metadata was returned by the source.</div>';
  }

  function renderIndicatorTable(items) {
    const body = $('overview-table');
    body.innerHTML = items.map(item => {
      const latest = item.latest_observation;
      const meta = item.metadata;
      return `<tr><td><span class="indicator-name">${esc(indicatorName(item))}</span><span class="indicator-code">${esc(meta.code)}</span></td><td>${esc(formatValue(latest?.value, meta.code))}</td><td>${latest ? esc(latest.year) : '—'}</td><td>${esc(meta.source_name || 'Not supplied')}</td><td><span class="status-pill ${statusClass(item)}">${esc(statusText(item))}</span></td></tr>`;
    }).join('') || '<tr><td colspan="5" class="empty-state">No observations are available.</td></tr>';
  }

  function renderSeriesGrid(items) {
    $('series-grid').innerHTML = items.map(item => {
      const meta = item.metadata;
      const latest = item.latest_observation;
      return `<article class="series-card">
        <div class="series-card-top"><div><h3>${esc(indicatorName(item))}</h3><p>${esc(meta.code)}</p></div><span class="status-pill ${statusClass(item)}">${esc(statusText(item))}</span></div>
        <div class="series-value">${esc(formatValue(latest?.value, meta.code))}</div>
        <div class="series-foot"><span>${latest ? `Observed ${esc(latest.year)}` : 'No non-missing observation'}</span><span>${esc(meta.source_name || 'Source not supplied')}</span></div>
        <div class="series-foot series-retrieval"><span>Last retrieval · ${esc(dateText(item.sync?.last_success_at))}</span></div>
        <details class="series-details"><summary>Measurement &amp; lineage</summary><dl>
          <div><dt>Unit</dt><dd>${esc(meta.unit || 'Not supplied by API')}</dd></div>
          <div><dt>Frequency</dt><dd>${esc(meta.frequency || 'Not supplied by API')}</dd></div>
          <div><dt>Organization</dt><dd>${esc(meta.source_organization || 'Not supplied')}</dd></div>
          <div><dt>Definition</dt><dd>${esc(meta.definition || 'Not supplied by API')}</dd></div>
          <div><dt>Source metadata</dt><dd><a href="${esc(meta.source_url || '')}" target="_blank" rel="noopener noreferrer">World Bank indicator record ↗</a></dd></div>
        </dl></details>
      </article>`;
    }).join('') || '<div class="empty-state">No indicator metadata returned.</div>';
  }

  function renderIntegrity(items, source) {
    const success = items.map(item => item.sync?.last_success_at).filter(Boolean).sort().at(-1) || source?.last_successful_sync;
    const connected = Boolean(source?.connected || items.some(item => item.sync?.last_success_at));
    const hasError = Boolean(source?.failed_queries || items.some(item => item.sync?.status === 'ERROR'));
    syncHeader(connected, success, hasError);
    $('overview-retrieved').textContent = success ? `Last successful retrieval · ${dateText(success)}` : 'No successful retrieval yet.';
    $('integrity-list').innerHTML = [
      ['Connection', connected ? 'Connected · successful response' : hasError ? 'Unavailable · prior values retained' : 'Not yet retrieved'],
      ['Last successful sync', dateText(success)],
      ['Latest observation year', source?.latest_observation_year || Math.max(0, ...items.map(item => Number(item.latest_observation?.year) || 0)) || '—'],
      ['Stored observations', source?.stored_observations ?? items.reduce((sum, item) => sum + (item.observations?.length || 0), 0)],
      ['Missing values', source?.missing_observations ?? 'See source records'],
      ['Failed queries', source?.failed_queries ?? items.filter(item => item.sync?.status === 'ERROR').length],
    ].map(([label, value]) => `<div class="integrity-row"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
  }

  function populateIndicatorSelects(items) {
    const html = items.map(item => `<option value="${esc(item.metadata.code)}">${esc(indicatorName(item))}</option>`).join('');
    ['indicator-select', 'indicator-select-secondary'].forEach(id => {
      const select = $(id);
      if (!select) return;
      const previous = select.value || state.trendCode;
      select.innerHTML = html;
      select.value = items.some(item => item.metadata.code === previous) ? previous : (items[0]?.metadata.code || '');
    });
    state.trendCode = $('indicator-select')?.value || $('indicator-select-secondary')?.value || state.trendCode;
  }

  function renderCountryChips() {
    $('country-chips').innerHTML = Object.entries(COUNTRY_NAMES).map(([code, name]) => {
      const active = state.selectedCountries.includes(code);
      return `<button class="country-chip${active ? ' active' : ''}" type="button" data-country="${code}" aria-pressed="${active}">${esc(name)}</button>`;
    }).join('');
  }

  function drawChart(series, years, meta) {
    const valid = series.map(s => ({ ...s, points: s.observations.filter(o => o.value !== null && years.includes(Number(o.year))).map(o => ({ year: Number(o.year), value: Number(o.value) })).sort((a, b) => a.year - b.year) })).filter(s => s.points.length);
    if (!valid.length || !years.length) return '<div class="chart-empty">No non-missing observations are available for this series and period.</div>';
    const W = 900, H = 260, L = 64, R = 20, T = 15, B = 32;
    const values = valid.flatMap(s => s.points.map(p => p.value));
    const lo = Math.min(...values), hi = Math.max(...values), pad = (hi - lo) * .12 || Math.max(Math.abs(hi) * .06, 1);
    const min = lo - pad, max = hi + pad;
    const firstYear = Number(years[0]), lastYear = Number(years.at(-1));
    const x = year => lastYear === firstYear ? (W + L - R) / 2 : L + (Number(year) - firstYear) * (W - L - R) / (lastYear - firstYear);
    const y = value => T + (max - value) * (H - T - B) / (max - min);
    const ticks = [0, 1, 2, 3].map(i => min + (max - min) * i / 3);
    let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(indicatorName({ metadata: meta }))} observed values over time; gaps remain unconnected">`;
    ticks.forEach(value => { const py = y(value); svg += `<line x1="${L}" y1="${py}" x2="${W - R}" y2="${py}" stroke="#26374a"/><text x="${L - 10}" y="${py + 3}" text-anchor="end" fill="#8498af" font-size="9">${esc(formatValue(value, meta.code))}</text>`; });
    const yearTicks = [...new Set([years[0], years[Math.floor((years.length - 1) / 2)], years.at(-1)])];
    yearTicks.forEach(year => { svg += `<text x="${x(year)}" y="${H - 6}" text-anchor="middle" fill="#8498af" font-size="9">${year}</text>`; });
    valid.forEach((item, seriesIndex) => {
      const color = COUNTRY_COLORS[seriesIndex % COUNTRY_COLORS.length];
      let segment = [], previousYear = null;
      const flush = () => {
        if (segment.length > 1) {
          const path = segment.map((point, pointIndex) => `${pointIndex ? 'L' : 'M'}${x(point.year).toFixed(2)},${y(point.value).toFixed(2)}`).join(' ');
          svg += `<path d="${path}" fill="none" stroke="${color}" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>`;
        }
        segment = [];
      };
      item.points.forEach(point => {
        if (previousYear !== null && point.year !== previousYear + 1) flush();
        segment.push(point);
        previousYear = point.year;
      });
      flush();
      item.points.forEach(point => { svg += `<circle cx="${x(point.year)}" cy="${y(point.value)}" r="3.2" fill="#111c29" stroke="${color}" stroke-width="2"><title>${esc(item.label)} · ${point.year}: ${esc(formatValue(point.value, meta.code))}</title></circle>`; });
    });
    return svg + '</svg>';
  }

  async function loadTrend() {
    if (!state.trendCode) return;
    const target = $('trend-chart-secondary') ? 'trend-chart-secondary' : 'trend-chart';
    const legendTarget = $('chart-legend-secondary') ? 'chart-legend-secondary' : 'chart-legend';
    $(target).innerHTML = '<div class="chart-empty">Retrieving source observations…</div>';
    const start = 2000, end = currentYear;
    try {
      let series, years, meta;
      const selected = state.selectedCountries.length ? state.selectedCountries : [state.country];
      if (selected.length > 1) {
        const result = await api(`/api/worldbank/country-comparison?indicator=${encodeURIComponent(state.trendCode)}&countries=${encodeURIComponent(selected.join(','))}&start_year=${start}&end_year=${end}`);
        meta = result.indicator;
        years = result.common_years || [];
        series = result.countries.map(country => ({ label: countryLabel(country.country_code), observations: country.observations || [] }));
        if ($('comparison-note')) $('comparison-note').textContent = years.length ? `Showing ${years[0]}–${years.at(-1)} only where all ${selected.length} selected countries have non-missing observations.` : 'No common years with non-missing observations were returned for this selection.';
      } else {
        const code = selected[0] || state.country;
        const result = await api(`/api/worldbank/${code}/trends?indicator=${encodeURIComponent(state.trendCode)}&start_year=${start}&end_year=${end}`);
        meta = result.indicator;
        series = [{ label: countryLabel(code), observations: result.observations || [] }];
        years = [...new Set(series[0].observations.filter(item => item.value !== null).map(item => Number(item.year)))].sort((a, b) => a - b);
        if ($('comparison-note')) $('comparison-note').textContent = `${countryLabel(code)} · only non-missing observations are plotted; no values are interpolated.`;
      }
      $(target).innerHTML = drawChart(series, years, meta || { code: state.trendCode, name: state.trendCode });
      $(legendTarget).innerHTML = series.map((item, index) => `<span class="legend-key"><span class="legend-dot" style="background:${COUNTRY_COLORS[index % COUNTRY_COLORS.length]}"></span>${esc(item.label)}</span>`).join('');
      const subtitle = $('trend-subtitle');
      if (subtitle && meta) subtitle.textContent = `${esc(meta.name)} · World Bank source observations, 2000–${end}`;
    } catch (error) {
      $(target).innerHTML = `<div class="chart-empty">Source request failed: ${esc(error.message)}. No substitute series is shown.</div>`;
      $(legendTarget).innerHTML = '';
      showToast(`World Bank trend unavailable: ${error.message}`);
    }
  }

  async function loadCountry(country, refreshTrend = true) {
    state.country = country;
    if ($('country-select')) $('country-select').value = country;
    if ($('country-select-secondary')) $('country-select-secondary').value = country;
    state.selectedCountries = [country];
    renderCountryChips();
    $('metrics').innerHTML = '<div class="metric-card"><span class="loading-line">Retrieving actual source observations…</span></div>';
    $('overview-table').innerHTML = '<tr><td colspan="5" class="empty-state">Waiting for the World Bank response…</td></tr>';
    $('series-grid').innerHTML = '<div class="series-card"><span class="loading-line">Retrieving source metadata…</span></div>';
    try {
      const result = await api(`/api/worldbank/${country}/overview`);
      state.indicators = result.indicators || [];
      state.loadedCountry = country;
      renderMetrics(state.indicators);
      renderIndicatorTable(state.indicators);
      renderSeriesGrid(state.indicators);
      populateIndicatorSelects(state.indicators);
      $('country-title').textContent = `${countryLabel(country)} intelligence`;
      const source = state.sources[0];
      renderIntegrity(state.indicators, source || { connected: result.connected, last_successful_sync: result.retrieved_at });
      await loadSources();
      if (refreshTrend) await loadTrend();
    } catch (error) {
      state.indicators = [];
      renderMetrics([]);
      $('overview-table').innerHTML = `<tr><td colspan="5" class="empty-state">World Bank request failed: ${esc(error.message)}. No local or generated replacement values are shown.</td></tr>`;
      $('series-grid').innerHTML = `<div class="empty-state">The public source did not return metadata: ${esc(error.message)}</div>`;
      if ($('trend-chart')) $('trend-chart').innerHTML = `<div class="chart-empty">No chart is shown because the source request failed.</div>`;
      if ($('trend-chart-secondary')) $('trend-chart-secondary').innerHTML = `<div class="chart-empty">No chart is shown because the source request failed.</div>`;
      syncHeader(false, null, true);
      showToast(`World Bank data unavailable: ${error.message}`);
    }
  }

  function renderSourceTable(source) {
    const rows = source?.series || [];
    $('source-table').innerHTML = rows.map(row => {
      const status = row.status === 'ERROR' ? (row.last_success_at ? 'STALE · LAST SUCCESS KEPT' : 'UNAVAILABLE') : row.last_success_at ? 'CONNECTED' : 'NOT RETRIEVED';
      const cls = row.status === 'ERROR' ? (row.last_success_at ? 'stale' : 'error') : row.last_success_at ? '' : 'error';
      return `<tr><td>${esc(row.country_code)}</td><td><span class="indicator-name">${esc(row.indicator_code)}</span></td><td>${esc(row.latest_observation_year || '—')}</td><td>${esc(dateText(row.last_success_at))}</td><td><span class="status-pill ${cls}">${esc(status)}</span></td><td>${esc(row.error_message || '—')}</td></tr>`;
    }).join('') || '<tr><td colspan="6" class="empty-state">No source synchronization records are available yet.</td></tr>';
  }

  function renderSources(data) {
    state.sources = data.sources || [];
    const source = state.sources[0];
    const connected = Boolean(source?.connected);
    const failed = Boolean(source?.failed_queries);
    syncHeader(connected, source?.last_successful_sync, failed);
    $('source-card').innerHTML = state.sources.map(item => `<div class="source-hero"><div class="source-hero-main"><div class="source-logo">WB</div><div><h2>${esc(item.name)}</h2><p>${esc(item.endpoint)} · Public source, no API key required</p></div></div><span class="status-pill ${connected ? '' : failed ? 'error' : 'stale'}">${esc(item.status)}</span></div>${failed ? `<div class="source-error">${item.failed_queries} request(s) failed. Previously retrieved observations are retained and marked stale where applicable.</div>` : ''}`).join('') || '<div class="empty-state">No public data sources are configured.</div>';
    $('source-stats').innerHTML = [
      ['Stored observations', source?.stored_observations ?? 0],
      ['Indicator metadata', `${source?.indicators_with_metadata ?? 0} / ${source?.configured_indicators ?? 0}`],
      ['Missing source observations', source?.missing_observations ?? 0],
      ['Latest observation year', source?.latest_observation_year ?? '—'],
    ].map(([label, value]) => `<div class="source-stat"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
    renderSourceTable(source);
    if (state.indicators.length) renderIntegrity(state.indicators, source);
  }

  async function loadSources() {
    try {
      const data = await api('/api/data-sources');
      renderSources(data);
    } catch (error) {
      syncHeader(false, null, true);
      $('source-card').innerHTML = `<div class="source-hero"><div class="source-hero-main"><div class="source-logo">WB</div><div><h2>World Bank Indicators API v2</h2><p>Source health could not be retrieved.</p></div></div><span class="status-pill error">UNAVAILABLE</span></div><div class="source-error">${esc(error.message)}. Previously stored values, if any, are not replaced.</div>`;
      showToast(`Source status unavailable: ${error.message}`);
    }
  }

  function activatePage(name) {
    if (name === 'country-context') {
      state.currentView = 'country-context';
      if (state.loadedCountry !== state.country) loadCountry(state.country);
      else { loadSources(); loadTrend(); }
    } else if (name === 'integrations') {
      state.currentView = 'integrations';
      loadSources();
    }
  }

  async function refreshPublicData(button) {
    const trigger = button || $('refresh-button');
    trigger.disabled = true;
    const original = trigger.innerHTML;
    trigger.innerHTML = '<span>↻</span> Retrieving…';
    try {
      await api('/api/worldbank/refresh', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ countries: [state.country], start_year: 1960 }),
      });
      await loadCountry(state.country, false);
      await loadTrend();
      showToast('World Bank refresh completed. Status reflects the source response.');
    } catch (error) {
      showToast(`World Bank refresh failed: ${error.message}`);
      await loadSources();
    } finally {
      trigger.disabled = false;
      trigger.innerHTML = original;
    }
  }

  function bindEvents() {
    window.addEventListener('fraudshield:viewchange', event => activatePage(event.detail));
    ['country-select', 'country-select-secondary'].forEach(id => $(id).addEventListener('change', event => loadCountry(event.target.value)));
    ['indicator-select', 'indicator-select-secondary'].forEach(id => $(id).addEventListener('change', event => {
      state.trendCode = event.target.value;
      ['indicator-select', 'indicator-select-secondary'].forEach(other => { if ($(other)) $(other).value = state.trendCode; });
      loadTrend();
    }));
    $('country-chips').addEventListener('click', event => {
      const button = event.target.closest('[data-country]');
      if (!button) return;
      const code = button.dataset.country;
      if (state.selectedCountries.includes(code)) {
        if (state.selectedCountries.length === 1) return;
        state.selectedCountries = state.selectedCountries.filter(item => item !== code);
      } else {
        if (state.selectedCountries.length >= 4) return showToast('Select up to four countries for comparison.');
        state.selectedCountries = [...state.selectedCountries, code];
      }
      renderCountryChips();
      loadTrend();
    });
    $('refresh-button').addEventListener('click', event => refreshPublicData(event.currentTarget));
    $('refresh-source-status').addEventListener('click', async event => {
      const button = event.currentTarget;
      button.disabled = true;
      await loadSources();
      button.disabled = false;
    });
    $('download-csv').addEventListener('click', () => {
      if (!state.trendCode) return showToast('Select an indicator after source metadata has loaded.');
      const url = `/api/worldbank/export.csv?country=${encodeURIComponent(state.country)}&indicator=${encodeURIComponent(state.trendCode)}&start_year=1960&end_year=${currentYear}`;
      window.location.assign(url);
    });
  }

  async function init() {
    bindEvents();
    renderCountryChips();
  }
  document.addEventListener('DOMContentLoaded', init);
})();
