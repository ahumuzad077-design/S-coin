(() => {
  "use strict";

  let apiKey = "";
  let activeAlertId = "";
  let lastAlerts = [];
  let activeCase = null;
  let activeMemberships = [];
  let sharingCanApprove = false;

  const $ = (id) => document.getElementById(id);
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);

  function toast(message) {
    const node = $("toast");
    node.textContent = message;
    node.classList.add("visible");
    window.setTimeout(() => node.classList.remove("visible"), 3200);
  }

  function setConnection(message, state = "") {
    const node = $("connection-state");
    node.textContent = message;
    node.className = `connection-state ${state}`;
  }

  async function api(path, options = {}) {
    if (!apiKey) throw new Error("Connect an evaluation tenant first.");
    const response = await fetch(path, {
      ...options,
      headers: {
        "Authorization": `Bearer ${apiKey}`,
        ...(options.headers || {})
      },
      cache: "no-store"
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = body.detail;
      const message = typeof detail === "string" ? detail : detail?.message || detail?.code || JSON.stringify(detail || body);
      throw new Error(message || `Request failed (${response.status})`);
    }
    return body;
  }

  function uuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (char) => {
      const random = Math.random() * 16 | 0;
      return (char === "x" ? random : (random & 3 | 8)).toString(16);
    });
  }

  const scenarios = {
    benign: {
      title: "Ordinary transfer",
      description: "A low-value transfer with familiar beneficiary and normal activity context. Expected to produce an assessment without an alert.",
      dot: "benign",
      event_type: "banking.transaction",
      attributes: { amount_minor: 150000, currency: "UGX", velocity_1h: 1, new_beneficiary: false, device_shared: false, geo_mismatch: false }
    },
    "new-beneficiary": {
      title: "New beneficiary + high value",
      description: "A new beneficiary receives a transfer above the configured UGX review threshold. This combination creates a finding for analyst review.",
      dot: "warn",
      event_type: "banking.transaction",
      attributes: { amount_minor: 3500000, currency: "UGX", velocity_1h: 1, new_beneficiary: true, device_shared: false, geo_mismatch: false }
    },
    velocity: {
      title: "Unusual transfer velocity",
      description: "Repeated transfers exceed the demonstration's configured one-hour velocity threshold. Velocity alone is not proof of fraud.",
      dot: "warn",
      event_type: "banking.transaction",
      attributes: { amount_minor: 150000, currency: "UGX", velocity_1h: 8, new_beneficiary: false, device_shared: false, geo_mismatch: false }
    },
    combined: {
      title: "Multiple risk signals",
      description: "New beneficiary, high value, elevated velocity and a shared-device signal occur together. The combined pattern receives a higher review priority.",
      dot: "danger",
      event_type: "banking.transaction",
      attributes: { amount_minor: 3500000, currency: "UGX", velocity_1h: 8, new_beneficiary: true, device_shared: true, geo_mismatch: true }
    },
    "account-takeover": {
      title: "Account takeover indicators",
      description: "Repeated failed logins, a new device, recent password reset and a privileged action form a synthetic account-activity pattern.",
      dot: "danger",
      event_type: "banking.account_activity",
      attributes: { login_failed_count: 5, new_device: true, geo_mismatch: true, password_reset_age_hours: 1, privileged_action: true }
    },
    "beneficiary-fan-in": {
      title: "Three accounts → one beneficiary",
      description: "Three separate pseudonymous source accounts send transfers to one beneficiary within minutes. The graph should surface a fan-in pattern.",
      dot: "danger",
      events: [
        { event_type: "banking.transaction", attributes: { amount_minor: 400000, currency: "UGX", velocity_1h: 1, new_beneficiary: true, device_shared: false, geo_mismatch: false, source_account_ref: "demo-source-account-0001", beneficiary_ref: "demo-shared-beneficiary-0001" } },
        { event_type: "banking.transaction", attributes: { amount_minor: 420000, currency: "UGX", velocity_1h: 1, new_beneficiary: true, device_shared: false, geo_mismatch: false, source_account_ref: "demo-source-account-0002", beneficiary_ref: "demo-shared-beneficiary-0001" } },
        { event_type: "banking.transaction", attributes: { amount_minor: 380000, currency: "UGX", velocity_1h: 1, new_beneficiary: true, device_shared: false, geo_mismatch: false, source_account_ref: "demo-source-account-0003", beneficiary_ref: "demo-shared-beneficiary-0001" } }
      ]
    },
    "shared-device-cluster": {
      title: "Three accounts → one device",
      description: "Three separate account profiles are associated with the same pseudonymous device reference. Shared devices may be legitimate and require context.",
      dot: "warn",
      events: [
        { event_type: "banking.account_activity", subject_ref: "demo-account-profile-0001", attributes: { login_failed_count: 0, new_device: false, geo_mismatch: false, password_reset_age_hours: 48, privileged_action: false, device_ref: "demo-shared-device-0001" } },
        { event_type: "banking.account_activity", subject_ref: "demo-account-profile-0002", attributes: { login_failed_count: 0, new_device: false, geo_mismatch: false, password_reset_age_hours: 48, privileged_action: false, device_ref: "demo-shared-device-0001" } },
        { event_type: "banking.account_activity", subject_ref: "demo-account-profile-0003", attributes: { login_failed_count: 0, new_device: false, geo_mismatch: false, password_reset_age_hours: 48, privileged_action: false, device_ref: "demo-shared-device-0001" } }
      ]
    },
    "rapid-pass-through": {
      title: "Funds received then sent onward",
      description: "One pseudonymous account receives a transfer and sends funds onward shortly afterwards. This is a review lead, not proof of laundering.",
      dot: "danger",
      events: [
        { event_type: "banking.transaction", attributes: { amount_minor: 700000, currency: "UGX", velocity_1h: 1, new_beneficiary: true, device_shared: false, geo_mismatch: false, source_account_ref: "demo-origin-account-0001", beneficiary_ref: "demo-middle-account-0001" } },
        { event_type: "banking.transaction", attributes: { amount_minor: 650000, currency: "UGX", velocity_1h: 1, new_beneficiary: true, device_shared: false, geo_mismatch: false, source_account_ref: "demo-middle-account-0001", beneficiary_ref: "demo-final-account-0001" } }
      ]
    }
  };

  function updateScenarioSummary() {
    const scenario = scenarios[$("scenario-select").value];
    $("scenario-summary").innerHTML = `
      <span class="scenario-dot ${scenario.dot}"></span>
      <div><strong>${escapeHtml(scenario.title)}</strong><p>${escapeHtml(scenario.description)}${scenario.events ? " · " + scenario.events.length + " synthetic events" : ""}</p></div>
    `;
  }

  function updateStats(tenantName, assessmentCount, openAlertCount) {
    $("tenant-status").textContent = "Connected";
    $("tenant-name").textContent = tenantName;
    $("assessment-count").textContent = String(assessmentCount);
    $("alert-count").textContent = String(openAlertCount);
  }

  async function connect(event) {
    event.preventDefault();
    const candidate = $("api-key").value.trim();
    if (!candidate.startsWith("fs_eval_")) {
      setConnection("Use a local fs_eval_ evaluation key.", "error");
      return;
    }
    apiKey = candidate;
    $("connect-button").disabled = true;
    setConnection("Verifying tenant credential…");
    try {
      const modules = await api("/api/v1/modules");
      if (!modules.tenant_id) throw new Error("The credential did not resolve to a tenant.");
      $("tenant-name").textContent = modules.tenant_id;
      $("tenant-status").textContent = "Connected";
      $("run-scenario").disabled = false;
      $("refresh-alerts").disabled = false;
      $("refresh-network").disabled = false;
      $("refresh-sharing").disabled = false;
      setConnection(`Connected to ${modules.tenant_id}. Evaluation data is tenant-isolated.`, "connected");
      $("connect-button").textContent = "Connected";
      await refreshAlerts();
      await refreshNetwork();
      await refreshSharing();
      toast("Evaluation tenant connected.");
    } catch (error) {
      apiKey = "";
      $("run-scenario").disabled = true;
      $("refresh-alerts").disabled = true;
      $("refresh-network").disabled = true;
      $("refresh-sharing").disabled = true;
      $("tenant-status").textContent = "Offline";
      setConnection(error.message, "error");
      $("connect-button").disabled = false;
    }
  }

  async function refreshAlerts() {
    if (!apiKey) return;
    try {
      const [alerts, events] = await Promise.all([
        api("/api/v1/alerts?limit=100"),
        api("/api/v1/events?limit=1")
      ]);
      lastAlerts = alerts.items || [];
      $("queue-count").textContent = `${alerts.count || 0} total`;
      const openCount = lastAlerts.filter((alert) => alert.status === "new").length;
      updateStats($("tenant-name").textContent, events.count || 0, openCount);
      renderAlerts();
    } catch (error) {
      toast(`Could not refresh alert queue: ${error.message}`);
    }
  }

  async function refreshNetwork() {
    if (!apiKey) return;
    try {
      const responses = await Promise.all([
        api("/api/v1/network/overview"),
        api("/api/v1/network/relationships?limit=12")
      ]);
      const overview = responses[0];
      const relationships = responses[1];
      $("network-node-count").textContent = String(overview.node_count || 0);
      $("network-edge-count").textContent = String(overview.relationship_count || 0);
      $("network-finding-count").textContent = String(overview.finding_count || 0);
      $("network-alert-count").textContent = String(overview.open_network_alerts || 0);

      const labels = {
        NETWORK_BENEFICIARY_FAN_IN: "Beneficiary fan-in",
        NETWORK_ACCOUNT_FAN_OUT: "Account fan-out",
        NETWORK_SHARED_DEVICE_CLUSTER: "Shared-device cluster",
        NETWORK_RAPID_PASS_THROUGH: "Rapid pass-through"
      };
      const counts = overview.pattern_counts || {};
      const active = Object.keys(labels).filter((code) => (counts[code] || 0) > 0);
      $("network-patterns").innerHTML = active.length
        ? active.map((code) =>
            '<article class="network-pattern"><span>' + escapeHtml(labels[code]) +
            '</span><strong>' + escapeHtml(counts[code]) +
            '</strong><small>versioned network findings</small></article>'
          ).join("")
        : '<div class="network-empty">No network pattern has crossed its review threshold yet. Try one of the multi-event graph scenarios.</div>';

      const items = relationships.items || [];
      $("network-relationships").innerHTML = items.length
        ? items.map((edge) =>
            '<div class="network-link-row">' +
              '<span class="network-node"><strong>' + escapeHtml(edge.source_type) + ' · ' +
                escapeHtml(edge.source_node_id.slice(0, 12)) + '…</strong><small>pseudonymous source</small></span>' +
              '<span class="network-link-arrow" aria-hidden="true">→</span>' +
              '<span class="network-node"><strong>' + escapeHtml(edge.target_type) + ' · ' +
                escapeHtml(edge.target_node_id.slice(0, 12)) + '…</strong><small>pseudonymous target</small></span>' +
              '<span class="network-link-type">' + escapeHtml(edge.relationship_type) + '</span>' +
              '<time>' + escapeHtml(new Date(edge.occurred_at).toLocaleString()) + '</time>' +
            '</div>'
          ).join("")
        : '<div class="network-empty">No relationships stored yet. Events without approved account, beneficiary or device references do not create graph edges.</div>';
    } catch (error) {
      toast("Could not refresh network graph: " + error.message);
    }
  }

  function renderAlerts() {
    const list = $("alert-list");
    if (!lastAlerts.length) {
      list.innerHTML = `<div class="empty-queue"><span class="empty-symbol">◇</span><strong>No alerts yet</strong><p>Run a synthetic scenario that produces findings. A normal event receives an assessment but does not create an alert.</p></div>`;
      $("detail-content").hidden = true;
      $("detail-empty").hidden = false;
      activeAlertId = "";
      return;
    }
    list.innerHTML = lastAlerts.map((alert) => {
      const severity = String(alert.severity || "info").toLowerCase();
      const selected = alert.alert_id === activeAlertId ? " selected" : "";
      return `
        <button type="button" class="alert-row${selected}" data-alert-id="${escapeHtml(alert.alert_id)}">
          <span class="score-chip ${escapeHtml(severity)}">${escapeHtml(alert.priority_score)}</span>
          <span class="alert-main"><strong>${escapeHtml(alert.module)} · ${escapeHtml(alert.event_id.slice(0, 13))}…</strong><small>${escapeHtml(alert.detector_version)} · ${escapeHtml(alert.status)}</small></span>
          <span class="alert-tail"><span class="severity ${escapeHtml(severity)}">${escapeHtml(severity)}</span><small>${escapeHtml(new Date(alert.created_at).toLocaleString())}</small></span>
        </button>`;
    }).join("");
  }

  function renderSharingCaseControls() {
    const findings = activeCase?.trigger_assessment?.findings || [];
    const previous = $("share-pattern-code").value;
    const patternOptions = findings.filter((finding) => finding.code).map((finding) =>
      '<option value="' + escapeHtml(finding.code) + '">' +
      escapeHtml(finding.code) + " · " + escapeHtml(finding.title) + "</option>"
    );
    $("share-pattern-code").innerHTML = patternOptions.length
      ? '<option value="">Select pattern from this case</option>' + patternOptions.join("")
      : '<option value="">No shareable findings in selected case</option>';
    if (patternOptions.some((item) => item.includes('value="' + previous + '"'))) {
      $("share-pattern-code").value = previous;
    }
    const status = activeCase?.alert?.status;
    const canShare = Boolean(activeCase && ["investigating", "resolved"].includes(status));
    const canQuery = Boolean(activeCase && ["triaged", "investigating"].includes(status));
    $("share-submit").disabled = !canShare || activeMemberships.length === 0 || patternOptions.length === 0;
    $("query-submit").disabled = !canQuery || activeMemberships.length === 0;
    if (activeCase) {
      $("share-result").textContent = canShare
        ? "Source case " + activeCase.case_id + " is eligible for a proposal."
        : "Move this case to investigating before proposing a shared indicator.";
      $("query-result").textContent = canQuery
        ? "Queries are linked to this local case: " + activeCase.case_id
        : "Move this case to triaged or investigating before querying.";
    }
  }

  async function refreshSharing() {
    if (!apiKey) return;
    try {
      const membershipResult = await api("/api/v1/intelligence/memberships");
      activeMemberships = (membershipResult.items || []).filter((item) =>
        item.status === "active" && item.consortium_status === "active"
      );
      const priorShare = $("share-consortium").value;
      const priorQuery = $("query-consortium").value;
      const options = activeMemberships.map((item) =>
        '<option value="' + escapeHtml(item.consortium_id) + '">' +
        escapeHtml(item.display_name) + " · " + escapeHtml(item.policy_version) + "</option>"
      ).join("");
      const placeholder = activeMemberships.length
        ? '<option value="">Select consortium</option>' + options
        : '<option value="">No active consortium membership</option>';
      $("share-consortium").innerHTML = placeholder;
      $("query-consortium").innerHTML = placeholder;
      if (activeMemberships.some((item) => item.consortium_id === priorShare)) {
        $("share-consortium").value = priorShare;
      } else if (activeMemberships.length) {
        $("share-consortium").value = activeMemberships[0].consortium_id;
      }
      if (activeMemberships.some((item) => item.consortium_id === priorQuery)) {
        $("query-consortium").value = priorQuery;
      } else if (activeMemberships.length) {
        $("query-consortium").value = activeMemberships[0].consortium_id;
      }

      $("sharing-memberships").innerHTML = membershipResult.items?.length
        ? membershipResult.items.map((item) =>
            '<article class="sharing-member-row"><div><strong>' +
            escapeHtml(item.display_name) + "</strong><small>" +
            escapeHtml(item.policy_version) + " · corroboration threshold " +
            escapeHtml(item.minimum_independent_sources) + " · agreement " +
            escapeHtml(item.agreement_version) + "</small></div><span class=\"sharing-status " +
            escapeHtml(item.status) + '">' + escapeHtml(item.status) + "</span></article>"
          ).join("")
        : '<div class="network-empty">No consortium membership has been requested for this tenant.</div>';
    } catch (error) {
      $("sharing-memberships").innerHTML =
        '<div class="network-empty">Membership status unavailable: ' + escapeHtml(error.message) + "</div>";
      activeMemberships = [];
    }

    try {
      const proposals = await api("/api/v1/intelligence/indicators");
      sharingCanApprove = Boolean(proposals.can_approve);
      const items = proposals.items || [];
      $("sharing-indicators").innerHTML = items.length
        ? items.map((item) =>
            '<article class="sharing-indicator-row"><div><strong>' +
            escapeHtml(item.pattern_code) + " · " + escapeHtml(item.entity_type) +
            "</strong><small>" + escapeHtml(item.status) + " · expires " +
            escapeHtml(new Date(item.expires_at).toLocaleDateString()) +
            " · proposed by " + escapeHtml(item.proposed_by) + "</small></div>" +
            '<div><span class="sharing-status ' + escapeHtml(item.status) + '">' +
            escapeHtml(item.status) + "</span>" +
            (sharingCanApprove && item.status === "pending"
              ? ' <button class="quiet-button sharing-approve" type="button" data-indicator-approve="' +
                escapeHtml(item.indicator_id) + '">Approve</button>'
              : "") +
            "</div></article>"
          ).join("")
        : '<div class="network-empty">No indicators have been proposed by this tenant.</div>';
    } catch (error) {
      sharingCanApprove = false;
      $("sharing-indicators").innerHTML =
        '<div class="network-empty">Your current role cannot view indicator proposals: ' +
        escapeHtml(error.message) + "</div>";
    }
    renderSharingCaseControls();
  }

  async function submitSharedIndicator(event) {
    event.preventDefault();
    if (!activeCase) {
      toast("Select an eligible investigator case first.");
      return;
    }
    const reference = $("share-reference").value.trim();
    const button = $("share-submit");
    button.disabled = true;
    $("share-result").textContent = "Submitting a privacy-minimised proposal…";
    try {
      const result = await api("/api/v1/intelligence/indicators", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          consortium_id: $("share-consortium").value,
          entity_type: $("share-entity-type").value,
          opaque_reference: reference,
          pattern_code: $("share-pattern-code").value,
          source_alert_id: activeCase.alert.alert_id,
          expires_in_days: Number($("share-expiry").value)
        })
      });
      $("share-result").textContent =
        "Proposal " + result.indicator_id + " is pending approval by a different tenant administrator. It is not queryable until approved.";
      toast("Indicator proposal submitted for independent approval.");
      await refreshSharing();
    } catch (error) {
      $("share-result").textContent = "Proposal not submitted: " + error.message;
      toast("Could not propose shared intelligence: " + error.message);
    } finally {
      $("share-reference").value = "";
      button.disabled = false;
      renderSharingCaseControls();
    }
  }

  async function querySharedIntelligence(event) {
    event.preventDefault();
    if (!activeCase) {
      toast("Select a triaged or investigating case first.");
      return;
    }
    const reference = $("query-reference").value.trim();
    const button = $("query-submit");
    button.disabled = true;
    $("query-result").textContent = "Querying for independently corroborated indicators…";
    try {
      const result = await api("/api/v1/intelligence/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          consortium_id: $("query-consortium").value,
          entity_type: $("query-entity-type").value,
          opaque_reference: reference,
          case_alert_id: activeCase.alert.alert_id,
          purpose: $("query-purpose").value
        })
      });
      if (result.matched) {
        $("query-result").innerHTML =
          '<div class="sharing-result-match"><strong>Corroborated consortium pattern</strong><br>' +
          result.pattern_codes.map((code) =>
            escapeHtml(code) + " · " + escapeHtml(result.pattern_severities[code])
          ).join("<br>") +
          "<br>Independent-source threshold: " + escapeHtml(result.minimum_independent_sources) +
          ". No member identities or source case details are disclosed.</div>";
        toast("Corroborated intelligence returned for this case.");
      } else {
        $("query-result").innerHTML =
          '<div class="sharing-result-none">No corroborated pattern met the consortium threshold. A single member contribution is deliberately not disclosed.</div>';
        toast("No corroborated consortium indicator found.");
      }
    } catch (error) {
      $("query-result").textContent = "Query unavailable: " + error.message;
      toast("Consortium query failed: " + error.message);
    } finally {
      $("query-reference").value = "";
      button.disabled = false;
      renderSharingCaseControls();
    }
  }

  async function approveSharedIndicator(indicatorId, button) {
    button.disabled = true;
    try {
      const result = await api("/api/v1/intelligence/indicators/" +
        encodeURIComponent(indicatorId) + "/approve", { method: "POST" });
      toast("Indicator approved: " + result.pattern_code);
      await refreshSharing();
    } catch (error) {
      toast("Indicator approval failed: " + error.message);
      button.disabled = false;
    }
  }

  function renderInvestigation(caseFile) {
    activeCase = caseFile;
    const alert = caseFile.alert || {};
    const brief = caseFile.investigator_summary || {};
    $("case-status-pill").textContent = String(alert.status || "CASE").toUpperCase();

    $("case-summary").innerHTML = (brief.facts || []).map((fact) =>
      "<p>" + escapeHtml(fact) + "</p>"
    ).join("") + (brief.limitations || []).map((item) =>
      '<p class="case-limitation">Note: ' + escapeHtml(item) + "</p>"
    ).join("");

    const timeline = caseFile.evidence_timeline || [];
    $("case-timeline").innerHTML = timeline.length ? timeline.map((event) => {
      const assessments = (event.assessments || []).map((assessment) =>
        assessment.module + " " + assessment.severity + " (" + assessment.priority_score + "/100)"
      ).join("; ");
      const attributes = JSON.stringify(event.attributes || {});
      return '<article class="case-event' + (event.is_trigger_event ? " trigger" : "") + '">' +
        '<div class="case-event-top"><strong>' + escapeHtml(event.event_type) +
        (event.is_trigger_event ? " · TRIGGER" : "") + '</strong><time>' +
        escapeHtml(new Date(event.occurred_at).toLocaleString()) + "</time></div>" +
        "<p>" + escapeHtml(attributes) + "</p>" +
        "<small>Event " + escapeHtml(event.event_id) +
        (assessments ? " · " + escapeHtml(assessments) : " · no stored assessment") + "</small>" +
      "</article>";
    }).join("") : '<div class="network-empty">No timeline events are available for this case.</div>';

    const checks = caseFile.recommended_checks || [];
    $("case-checks").innerHTML = checks.length ? checks.map((item) =>
      '<article class="case-check"><strong>' + escapeHtml(item.finding_code) +
      "</strong><p>" + escapeHtml(item.recommended_check) + "</p></article>"
    ).join("") : '<div class="network-empty">No mapped investigative checks for this detector finding.</div>';

    const edges = caseFile.graph_relationships || [];
    $("case-graph").innerHTML = edges.length ? edges.map((edge) =>
      '<article class="case-check"><strong>' + escapeHtml(edge.relationship_type) +
      "</strong><p>" + escapeHtml(edge.source_type) + " · " +
      escapeHtml(String(edge.source_node_id).slice(0, 14)) + "… → " +
      escapeHtml(edge.target_type) + " · " +
      escapeHtml(String(edge.target_node_id).slice(0, 14)) + "…</p><small>" +
      escapeHtml(new Date(edge.occurred_at).toLocaleString()) + "</small></article>"
    ).join("") : '<div class="network-empty">No graph edge is attached directly to this trigger event.</div>';

    const history = caseFile.status_history || [];
    $("case-history").innerHTML = history.length ? history.map((item) =>
      '<div class="case-history-row"><small>' + escapeHtml(new Date(item.created_at).toLocaleString()) +
      "</small><strong>" + escapeHtml(item.from_status || "created") + " → " +
      escapeHtml(item.to_status) + "</strong><span>" + escapeHtml(item.actor_id) +
      "</span><small>" + escapeHtml(item.reason || "") + "</small></div>"
    ).join("") : '<div class="network-empty">No workflow changes recorded.</div>';

    const notes = caseFile.case_notes || [];
    $("case-notes-list").innerHTML = notes.length ? notes.map((note) =>
      '<div class="case-note-item"><strong>' + escapeHtml(note.actor_id) + "</strong> · " +
      escapeHtml(note.note_text) + "<small>" +
      escapeHtml(new Date(note.created_at).toLocaleString()) + "</small></div>"
    ).join("") : '<div class="network-empty">No analyst notes have been added.</div>';

    const nextStatus = {
      new: "triaged",
      triaged: "investigating",
      investigating: "resolved",
      resolved: "investigating"
    };
    $("case-status-select").value = nextStatus[alert.status] || "investigating";
    $("case-status-reason").value = "";
    $("case-note-input").value = "";
    renderSharingCaseControls();
  }

  async function showAlert(alertId) {
    if (!apiKey) return;
    try {
      const responses = await Promise.all([
        api(`/api/v1/alerts/${encodeURIComponent(alertId)}`),
        api(`/api/v1/alerts/${encodeURIComponent(alertId)}/investigation`)
      ]);
      const alert = responses[0];
      const caseFile = responses[1];
      activeAlertId = alertId;
      renderAlerts();
      $("detail-empty").hidden = true;
      $("detail-content").hidden = false;
      $("detail-summary").innerHTML = `
        <div class="detail-stat"><span>Priority score</span><strong>${escapeHtml(alert.priority_score)} / 100</strong></div>
        <div class="detail-stat"><span>Severity</span><strong>${escapeHtml(alert.severity)}</strong></div>
        <div class="detail-stat"><span>Detector</span><strong>${escapeHtml(alert.detector_version)}</strong></div>
        <div class="detail-stat"><span>Review status</span><strong>${escapeHtml(alert.review_label || alert.status)}</strong></div>
      `;
      $("finding-list").innerHTML = (alert.findings || []).map((finding) => `
        <article class="finding-card">
          <strong>${escapeHtml(finding.title)}</strong>
          <p>${escapeHtml(finding.explanation)}</p>
          <small>${escapeHtml(finding.code)} · ${escapeHtml(finding.severity)} · evidence ${escapeHtml((finding.evidence_refs || []).join(", ") || "not supplied")}</small>
        </article>`).join("") || '<div class="detail-empty">No findings were returned.</div>';
      $("review-form").dataset.alertId = alertId;
      $("review-label").value = alert.review_label || "inconclusive";
      $("review-note").value = alert.review_note || "";
      $("review-form").querySelector("button").disabled = false;
      $("case-status-select").dataset.alertId = alertId;
      $("add-case-note").dataset.alertId = alertId;
      $("update-case-status").dataset.alertId = alertId;
      renderInvestigation(caseFile);
    } catch (error) {
      toast("Could not load investigator case: " + error.message);
    }
  }

  async function submitCaseNote() {
    const alertId = $("add-case-note").dataset.alertId;
    const noteText = $("case-note-input").value.trim();
    if (!alertId || !noteText) {
      toast("Select a case and enter a note first.");
      return;
    }
    const button = $("add-case-note");
    button.disabled = true;
    try {
      await api(`/api/v1/alerts/${encodeURIComponent(alertId)}/notes`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ note_text: noteText })
      });
      await showAlert(alertId);
      toast("Investigation note saved.");
    } catch (error) {
      toast("Could not save case note: " + error.message);
    } finally {
      button.disabled = false;
    }
  }

  async function updateCaseStatus() {
    const alertId = $("update-case-status").dataset.alertId;
    if (!alertId) return;
    const button = $("update-case-status");
    button.disabled = true;
    try {
      await api(`/api/v1/alerts/${encodeURIComponent(alertId)}/status`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          status: $("case-status-select").value,
          reason: $("case-status-reason").value
        })
      });
      await refreshAlerts();
      await showAlert(alertId);
      toast("Investigation case status updated.");
    } catch (error) {
      toast("Could not update case status: " + error.message);
    } finally {
      button.disabled = false;
    }
  }


  async function runScenario() {
    const scenario = scenarios[$("scenario-select").value];
    const batch = scenario.events || [{
      event_type: scenario.event_type,
      attributes: scenario.attributes
    }];
    $("run-scenario").disabled = true;
    $("run-result").textContent = "Submitting " + batch.length + " synthetic event(s) and evaluating transaction and network rules…";

    const results = [];
    try {
      for (let index = 0; index < batch.length; index += 1) {
        const item = batch[index];
        const payload = {
          event_id: uuid(),
          event_type: item.event_type,
          occurred_at: new Date(Date.now() - (batch.length - index) * 60000).toISOString(),
          source: "synthetic-evaluation-console",
          subject_ref: item.subject_ref || ("demo-subject-" + uuid().slice(0, 12)),
          attributes: item.attributes
        };
        const result = await api("/api/v1/events", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        results.push(result);
      }

      const bankAssessments = results.map((item) => item.assessment).filter(Boolean);
      const networkAssessments = results.map((item) => item.network_assessment).filter(Boolean);
      const latestBank = bankAssessments.at(-1);
      const latestNetwork = networkAssessments.at(-1);
      const networkFindings = networkAssessments.flatMap((item) => item.findings || []);
      const alertRef = results.slice().reverse().map((item) => (
        item.network_assessment?.alert?.alert_id || item.assessment?.alert?.alert_id
      )).find(Boolean);

      const summary = [];
      summary.push("<strong>" + batch.length + " synthetic event(s) accepted.</strong>");
      if (latestBank) {
        summary.push("Banking Shield: " + escapeHtml(latestBank.severity) +
          " · priority " + escapeHtml(latestBank.priority_score) + "/100.");
      }
      if (latestNetwork) {
        summary.push("Network Intelligence: " + escapeHtml(latestNetwork.severity) +
          " · priority " + escapeHtml(latestNetwork.priority_score) +
          "/100 · " + networkFindings.length + " finding(s) in this batch.");
      }
      if (alertRef) {
        summary.push('<span class="result-alert">Investigation alert created: ' +
          escapeHtml(alertRef) + '</span>');
        activeAlertId = alertRef;
      } else {
        summary.push('<span class="result-benign">No network or banking alert was created for this batch.</span>');
      }
      $("run-result").innerHTML = summary.join("<br>");

      await Promise.all([refreshAlerts(), refreshNetwork()]);
      if (alertRef) await showAlert(alertRef);
      toast("Synthetic scenario batch submitted.");
    } catch (error) {
      $("run-result").textContent = "Submission failed: " + error.message;
      toast("Scenario failed: " + error.message);
    } finally {
      $("run-scenario").disabled = false;
    }
  }

  async function submitReview(event) {
    event.preventDefault();
    const alertId = $("review-form").dataset.alertId;
    if (!alertId) return;
    const button = $("review-form").querySelector("button");
    button.disabled = true;
    try {
      await api(`/api/v1/alerts/${encodeURIComponent(alertId)}/feedback`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          label: $("review-label").value,
          note: $("review-note").value
        })
      });
      await refreshAlerts();
      await refreshNetwork();
      await showAlert(alertId);
      toast("Analyst feedback recorded.");
    } catch (error) {
      toast(`Review could not be saved: ${error.message}`);
    } finally {
      button.disabled = false;
    }
  }

  $("connect-form").addEventListener("submit", connect);
  $("scenario-select").addEventListener("change", updateScenarioSummary);
  $("run-scenario").addEventListener("click", runScenario);
  $("refresh-alerts").addEventListener("click", refreshAlerts);
  $("refresh-network").addEventListener("click", refreshNetwork);
  $("refresh-sharing").addEventListener("click", refreshSharing);
  $("share-indicator-form").addEventListener("submit", submitSharedIndicator);
  $("query-intelligence-form").addEventListener("submit", querySharedIntelligence);
  $("sharing-indicators").addEventListener("click", (event) => {
    const button = event.target.closest("[data-indicator-approve]");
    if (button) approveSharedIndicator(button.dataset.indicatorApprove, button);
  });
  $("alert-list").addEventListener("click", (event) => {
    const button = event.target.closest("[data-alert-id]");
    if (button) showAlert(button.dataset.alertId);
  });
  $("review-form").addEventListener("submit", submitReview);
  $("add-case-note").addEventListener("click", submitCaseNote);
  $("update-case-status").addEventListener("click", updateCaseStatus);
  updateScenarioSummary();
})();
