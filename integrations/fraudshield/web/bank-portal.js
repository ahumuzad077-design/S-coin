let apiKey = "";
let tenant = null;
let turnstileToken = "";
let turnstileWidgetId = null;
let applicationConfigReady = false;

const $ = (id) => document.getElementById(id);

const api = async (path, options = {}) => {
  const response = await fetch(path, {
    ...options,
    headers: {
      ...(options.body instanceof FormData ? {} : {"Content-Type": "application/json"}),
      ...(apiKey ? {"Authorization": "Bearer " + apiKey} : {}),
      ...(options.headers || {})
    }
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = body.detail;
    const reason = typeof detail === "string"
      ? detail
      : (detail?.message || detail?.code || body.message || "Request failed (" + response.status + ")");
    throw new Error(reason);
  }
  return body;
};

const message = (id, text, error = false) => {
  $(id).textContent = text || "";
  $(id).classList.toggle("error", error);
};

function clearPlatformConnectorSecret() {
  const value = document.getElementById("platformConnectorSecretValue");
  const variable = document.getElementById("platformConnectorSecretVariable");
  const panel = document.getElementById("platformConnectorSecret");
  if (value) value.textContent = "";
  if (variable) variable.textContent = "";
  if (panel) panel.classList.add("hidden");
}

function clearPlatformConnectorRotationSecret() {
  const secret = $("platformConnectorRotationValue");
  const environmentVariable = $("platformConnectorRotationVariable");
  const panel = $("platformConnectorRotationSecret");
  if (secret) secret.textContent = "";
  if (environmentVariable) environmentVariable.textContent = "";
  if (panel) panel.classList.add("hidden");
}

function clearAdapterKey() {
  const value = $("issuedKeyValue");
  const panel = $("issuedKey");
  if (value) value.textContent = "";
  if (panel) panel.classList.add("hidden");
  const curl = $("adapterCurlExample");
  const python = $("adapterPythonExample");
  if (curl) curl.textContent = "Generate a key to populate this example.";
  if (python) python.textContent = "Generate a key to populate this example.";
}

function buildAdapterExamples(apiKey) {
  const endpoint = window.location.origin + "/api/v1/events";
  const payload = {
    event_id: "replace-with-a-new-uuid-for-each-event",
    event_type: "banking.transaction",
    occurred_at: new Date().toISOString(),
    subject_ref: "opaque-customer-or-account-reference",
    attributes: {
      amount_minor: 125000,
      currency: "UGX",
      new_beneficiary: false,
      velocity_1h: 1,
      device_shared: false,
      geo_mismatch: false
    }
  };
  $("adapterEndpoint").textContent = endpoint;
  $("adapterCurlExample").textContent =
    "curl --fail-with-body -X POST '" + endpoint + "' \\\n" +
    "  -H 'Authorization: Bearer " + apiKey + "' \\\n" +
    "  -H 'Content-Type: application/json' \\\n" +
    "  --data '" + JSON.stringify(payload).replaceAll("'", "'\\''") + "'";
  const eventJsonLiteral = JSON.stringify(JSON.stringify(payload));
  $("adapterPythonExample").textContent =
    "import json, os, httpx\n\n" +
    "endpoint = os.environ['FRAUDSHIELD_EVENTS_URL']\n" +
    "api_key = os.environ['FRAUDSHIELD_ADAPTER_API_KEY']\n" +
    "event = json.loads(" + eventJsonLiteral + ")\n\n" +
    "with httpx.Client(timeout=2.0) as client:\n" +
    "    response = client.post(\n" +
    "        endpoint, json=event,\n" +
    "        headers={'Authorization': f'Bearer {api_key}'}\n" +
    "    )\n" +
    "    response.raise_for_status()\n" +
    "    print(response.json())";
}

window.addEventListener("pagehide", () => {
  clearPlatformConnectorSecret();
  clearPlatformConnectorRotationSecret();
  clearAdapterKey();
});

async function connect() {
  // Clear a previous operator's one-time secret before changing workspaces.
  clearPlatformConnectorSecret();
  clearPlatformConnectorRotationSecret();
  clearAdapterKey();
  clearPlatformProductionKey();
  const candidate = $("apiKey").value.trim();
  if (!candidate) {
    return message("authMessage", "Enter the credential supplied by Fraud Shield operations.", true);
  }

  apiKey = candidate;
  try {
    // Bank users and platform operators share the login page but have
    // separate server-authorised workspaces.
    try {
      tenant = await api("/api/v1/bank/me");
      $("platformWorkspace").classList.add("hidden");
      $("workspace").classList.remove("hidden");
      $("bankName").textContent = tenant.display_name;
      $("tenantId").textContent = tenant.tenant_id;
      $("onboardingStatus").textContent = tenant.onboarding_status.replaceAll("_", " ");
      $("bankStatus").textContent = "Sandbox tenant";
      $("bankStatus").classList.toggle("approved", tenant.onboarding_status === "approved");
      const sandboxAdmin = tenant.can_manage_credentials === true && tenant.onboarding_status === "sandbox";
      $("adapterCredentialPanel").classList.toggle("hidden", !sandboxAdmin);
      document.querySelector(".upload-box").classList.toggle("hidden", !sandboxAdmin);
      message("authMessage", "Authenticated to " + tenant.display_name + ".");
      await refreshWorkspace();
      return;
    } catch (bankError) {
      // A platform administrator has no bank profile; verify their privilege
      // against the protected platform listing endpoint.
      const applications = await api("/api/v1/platform/banks");
      tenant = null;
      $("workspace").classList.add("hidden");
      $("platformWorkspace").classList.remove("hidden");
      renderApplications(applications.items);
      await refreshConnectorApprovals();
      await refreshPlatformGatewayConnectors();
      message("authMessage", "Authenticated to Fraud Shield Platform Operations.");
    }
  } catch (error) {
    apiKey = "";
    tenant = null;
    $("workspace").classList.add("hidden");
    $("platformWorkspace").classList.add("hidden");
    message("authMessage", error.message, true);
  }
}

async function refreshWorkspace() {
  const [integration, credentials, connectorRequests, gatewayConnectors] = await Promise.all([
    api("/api/v1/bank/integration"),
    api("/api/v1/bank/credentials"),
    api("/api/v1/bank/gateway-connector-requests"),
    api("/api/v1/bank/gateway-connectors")
  ]);
  const integrationId = tenant?.integration_id || integration.integration_id;
  $("integrationId").textContent = integrationId || "Not assigned";
  if (integration.configured) {
    $("corePlatform").value = integration.core_banking_platform || "";
    $("coreVersion").value = integration.core_banking_version || "";
    $("connectionType").value = integration.connection_type || "rest_api";
    $("isoVersion").value = integration.iso8583_version || "";
    $("isoProfile").value = integration.iso8583_profile || "";
    message("integrationMessage", "Configuration saved · " + (integration.status || "configured").replaceAll("_", " "));
  }
  renderCredentials(credentials.items);
  renderBankConnectorRequests(connectorRequests.items);
  renderBankGatewayConnectors(gatewayConnectors.items);
}

function renderBankConnectorRequests(items) {
  const root = $("bankConnectorRequests");
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No gateway connector requests have been submitted.";
    root.append(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("article");
    row.className = "credential";
    const info = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.label + " · " + item.connector_id;
    const detail = document.createElement("small");
    detail.textContent = item.source_system + " · " +
      item.allowed_event_types.join(", ") + " · " +
      item.status.replaceAll("_", " ");

    const note = document.createElement("small");
    const requestStatus = item.request_status || item.status;
    if (item.status === "provisioned") {
      note.textContent = "Connector provisioned. The HMAC secret is not shown here; confirm runtime readiness below and use the secret delivered through your approved secure channel.";
    } else if (item.status === "expired") {
      note.textContent = "The connector lease has expired. Contact Fraud Shield platform operations for a reviewed renewal. Do not continue sending transactions to this connector.";
    } else if (item.status === "revoked") {
      note.textContent = "This connector has been revoked and can no longer authenticate events. Request a new connector if integration access is still required.";
    } else if (requestStatus === "approved_pending_provisioning") {
      note.textContent = "Approved for sandbox provisioning. Fraud Shield operations will provision the connector and securely exchange its HMAC secret with your authorised adapter contact.";
    } else if (requestStatus === "rejected") {
      note.textContent = item.review_note || "Request rejected by platform operations.";
    } else {
      note.textContent = "Submitted for review. No connector or HMAC secret has been created yet.";
    }
    info.append(title, detail, note);
    if (item.expires_at) {
      const expiry = document.createElement("small");
      expiry.textContent = "Connector lease expires " + item.expires_at;
      info.append(expiry);
    }
    row.append(info);
    root.append(row);
  }
}

function renderBankGatewayConnectors(items) {
  const root = $("bankGatewayConnectors");
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No gateway connectors have been provisioned for this bank yet. Submit a connector request above and wait for platform review and provisioning.";
    root.append(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("article");
    row.className = "credential";

    const info = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.connector_id + " · " + item.source_system;

    const state = document.createElement("span");
    state.className = "status" + (item.readiness_status === "ready_for_signed_sandbox_traffic" ? " approved" : "");
    state.textContent = item.readiness_status.replaceAll("_", " ");

    const detail = document.createElement("small");
    detail.textContent = "Allowed: " + item.allowed_event_types.join(", ") +
      " · " + (item.status === "expired"
        ? "Connector lease expired"
        : item.status === "revoked"
          ? "Connector revoked"
          : item.server_secret_configured
            ? "Fraud Shield HMAC secret loaded"
            : "Waiting for Fraud Shield runtime secret") +
      (item.expires_at ? " · expires " + item.expires_at : " · no expiry recorded");

    const history = document.createElement("small");
    history.textContent = item.last_seen_at
      ? "Last signed event received: " + item.last_seen_at
      : "No signed event has reached Fraud Shield yet.";

    const keyLifecycle = document.createElement("small");
    keyLifecycle.textContent = (item.active_secret_version
      ? "HMAC key version " + item.active_secret_version
      : "HMAC key version not yet tracked") +
      (item.rotation_pending
        ? " · rotation overlap expires " + item.rotation_expires_at
        : "") +
      (item.last_secret_rotated_at
        ? " · last rotated " + item.last_secret_rotated_at
        : "");

    info.append(title, state, detail, history, keyLifecycle);
    row.append(info);

    if (item.status === "active") {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = "Check readiness";
      button.addEventListener("click", async () => {
        button.disabled = true;
        button.textContent = "Checking…";
        try {
          const result = await api(
            "/api/v1/bank/gateway-connectors/" +
            encodeURIComponent(item.connector_id) + "/preflight"
          );
          state.textContent = result.status.replaceAll("_", " ");
          state.classList.toggle("approved", result.ready === true);
          detail.textContent = result.status === "expired"
            ? "Connector lease expired"
            : result.status === "revoked"
              ? "Connector revoked"
              : result.server_secret_configured
                ? "Fraud Shield HMAC secret loaded"
                : "Waiting for Fraud Shield runtime secret";
          history.textContent = (result.last_seen_at
            ? "Last signed event received: " + result.last_seen_at
            : "No signed event has reached Fraud Shield yet.") +
            (result.expires_at ? " · expires " + result.expires_at : "");
          keyLifecycle.textContent = (result.active_secret_version
            ? "HMAC key version " + result.active_secret_version
            : "HMAC key version not yet tracked") +
            (result.rotation_pending
              ? " · rotation overlap expires " + result.rotation_expires_at
              : "") +
            (result.last_secret_rotated_at
              ? " · last rotated " + result.last_secret_rotated_at
              : "");
          message("gatewayReadinessMessage", result.message, !result.ready);
        } catch (error) {
          message("gatewayReadinessMessage", error.message, true);
        } finally {
          button.disabled = false;
          button.textContent = "Check readiness";
        }
      });
      row.append(button);
    }
    root.append(row);
  }
}

function renderCredentials(items) {
  const root = $("credentialsList");
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No credentials have been issued for this bank yet.";
    root.append(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("div");
    row.className = "credential";
    const info = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.label + " · " +
      (item.credential_type === "bank_adapter" ? "bank adapter" : item.role);
    const detail = document.createElement("small");
    detail.textContent = item.status + " · created " + item.created_at +
      (item.source_system ? " · source " + item.source_system : "") +
      (item.permissions && item.permissions.length
        ? " · scope " + item.permissions.join(", ")
        : "") +
      (item.allowed_event_types && item.allowed_event_types.length
        ? " · event types " + item.allowed_event_types.join(", ")
        : "") +
      (item.expires_at ? " · expires " + item.expires_at : "");
    info.append(title, detail);
    row.append(info);

    if (item.status === "active") {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Revoke";
      button.addEventListener("click", async () => {
        if (!window.confirm("Revoke this credential? Existing integrations using it will stop authenticating.")) return;
        try {
          await api("/api/v1/bank/credentials/" + encodeURIComponent(item.credential_id) + "/revoke", {method:"POST"});
          await refreshWorkspace();
        } catch (error) {
          message("credentialMessage", error.message, true);
        }
      });
      row.append(button);
    }
    root.append(row);
  }
}

async function refreshApplications() {
  const result = await api("/api/v1/platform/banks");
  renderApplications(result.items);
}

function renderApplications(items) {
  const root = $("bankApplications");
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No bank applications have been created yet.";
    root.append(empty);
    return;
  }

  for (const bank of items) {
    const row = document.createElement("article");
    row.className = "bank-application";
    const info = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = bank.display_name + " · " + bank.country_code;
    const detail = document.createElement("small");
    detail.textContent = bank.legal_name + " · " + bank.core_banking_platform +
      " · Licence " + bank.licence_reference +
      (bank.core_banking_version ? " · " + bank.core_banking_version : "") +
      (bank.connection_type ? " · " + bank.connection_type : "") +
      (bank.iso8583_version ? " · ISO 8583 " + bank.iso8583_version : "") +
      (bank.iso8583_profile ? " · Profile " + bank.iso8583_profile : "");
    const stage = document.createElement("span");
    stage.className = "status";
    stage.textContent = bank.onboarding_status.replaceAll("_", " ");
    info.append(name, detail, stage);
    row.append(info);

    const actions = document.createElement("div");
    actions.className = "bank-actions";
    const next = {
      submitted: ["in_review", "Start review"],
      in_review: ["sandbox", "Approve sandbox access"],
      sandbox: ["approved", "Mark internally approved"]
    }[bank.onboarding_status];

    if (next) {
      const advance = document.createElement("button");
      advance.type = "button";
      advance.textContent = next[1];
      advance.addEventListener("click", () => updateBankStatus(bank.tenant_id, next[0]));
      actions.append(advance);
    }

    if (bank.onboarding_status === "approved") {
      const issueProduction = document.createElement("button");
      issueProduction.type = "button";
      issueProduction.className = "secondary";
      issueProduction.textContent = "Issue production key";
      issueProduction.addEventListener("click", () => issueProductionCredential(bank.tenant_id, bank.display_name));
      actions.append(issueProduction);
    }
    if (bank.onboarding_status === "sandbox") {
      const issue = document.createElement("button");
      issue.type = "button";
      issue.className = "secondary";
      issue.textContent = "Issue bank admin key";
      issue.addEventListener("click", () => issueBankAdminCredential(bank.tenant_id));
      actions.append(issue);
    }

    if (["submitted", "in_review", "sandbox"].includes(bank.onboarding_status)) {
      const reject = document.createElement("button");
      reject.type = "button";
      reject.className = "danger";
      reject.textContent = "Reject";
      reject.addEventListener("click", async () => {
        if (!window.confirm("Reject the application for " + bank.display_name + "?")) return;
        await updateBankStatus(bank.tenant_id, "rejected");
      });
      actions.append(reject);
    }

    row.append(actions);
    root.append(row);
  }
}

async function refreshConnectorApprovals() {
  const result = await api("/api/v1/platform/gateway-connector-requests");
  renderPlatformConnectorRequests(result.items);
}

function renderPlatformConnectorRequests(items) {
  const root = $("platformConnectorRequests");
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No bank gateway connector requests are waiting.";
    root.append(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("article");
    row.className = "bank-application";
    const info = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.tenant_display_name + " · " + item.label;
    const detail = document.createElement("small");
    detail.textContent = item.connector_id + " · " + item.source_system +
      " · " + item.allowed_event_types.join(", ");
    const stage = document.createElement("span");
    stage.className = "status" + (item.status === "provisioned" ? " approved" : "");
    stage.textContent = item.status.replaceAll("_", " ");
    const note = document.createElement("small");
    note.textContent = item.review_note || ("Requested by " + item.requested_by + " · " + item.requested_at);
    info.append(title, detail, stage, note);
    if (item.expires_at) {
      const expiry = document.createElement("small");
      expiry.textContent = "Connector lease expires " + item.expires_at;
      info.append(expiry);
    }
    row.append(info);

    const requestStatus = item.request_status || item.status;
    if (requestStatus === "requested") {
      const actions = document.createElement("div");
      actions.className = "bank-actions";
      for (const decision of ["approve", "reject"]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = decision === "reject" ? "danger" : "secondary";
        button.textContent = decision === "approve" ? "Approve sandbox connector" : "Reject";
        button.addEventListener("click", () => decideConnectorRequest(item.request_id, decision));
        actions.append(button);
      }
      row.append(actions);
    } else if (
      requestStatus === "approved_pending_provisioning" &&
      !item.provisioned
    ) {
      const provision = document.createElement("button");
      provision.type = "button";
      provision.className = "secondary";
      provision.textContent = "Provision connector · show secret once";
      provision.addEventListener("click", () =>
        provisionConnectorRequest(item.request_id, item.connector_id)
      );
      row.append(provision);
    } else if (item.provisioned) {
      const provisioned = document.createElement("small");
      provisioned.textContent = item.status === "revoked"
        ? "Connector revoked · remove the primary and _NEXT runtime secret slots"
        : item.status === "expired"
          ? "Connector lease expired · renew if still authorised"
          : "Connector registered · HMAC secret is not retrievable";
      row.append(provisioned);
    }
    root.append(row);
  }
}

async function refreshPlatformGatewayConnectors() {
  const result = await api("/api/v1/platform/gateway-connectors");
  renderPlatformGatewayConnectors(result.items);
}

function renderPlatformGatewayConnectors(items) {
  const root = $("platformGatewayConnectors");
  root.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "No gateway connectors have been provisioned.";
    root.append(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("article");
    row.className = "bank-application";
    const info = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = item.tenant_display_name + " · " + item.connector_id;
    const detail = document.createElement("small");
    detail.textContent = item.source_system + " · " +
      (item.expires_at ? "expires " + item.expires_at : "no expiry recorded");
    const stage = document.createElement("span");
    stage.className = "status" + (item.status === "active" ? " approved" : "");
    stage.textContent = item.status.replaceAll("_", " ");
    const activity = document.createElement("small");
    activity.textContent = (item.server_secret_configured
      ? "Runtime HMAC secret loaded"
      : "Runtime HMAC secret not detected") +
      (item.rotation_overlap_active ? " · rotation overlap active" : "") +
      (item.last_seen_at ? " · last signed event " + item.last_seen_at : " · no signed event received");
    const keyLifecycle = document.createElement("small");
    keyLifecycle.textContent = (item.active_secret_version
      ? "Active HMAC key v" + item.active_secret_version
      : "HMAC key version not tracked") +
      (item.rotation_pending
        ? " · candidate v" + item.next_secret_version + " overlap expires " + item.rotation_expires_at
        : "") +
      (item.last_secret_rotated_at
        ? " · last rotated " + item.last_secret_rotated_at
        : "");
    info.append(title, stage, detail, activity, keyLifecycle);
    row.append(info);

    if (item.registered_status === "active" && ["active", "expired"].includes(item.status)) {
      const actions = document.createElement("div");
      actions.className = "bank-actions";
      const renew = document.createElement("button");
      renew.type = "button";
      renew.className = "secondary";
      renew.textContent = item.status === "expired" ? "Restore for 90 days" : "Renew 90 days";
      renew.addEventListener("click", () => renewPlatformGatewayConnector(item.connector_id));
      const revoke = document.createElement("button");
      revoke.type = "button";
      revoke.className = "danger";
      revoke.textContent = "Revoke connector";
      revoke.addEventListener("click", () => revokePlatformGatewayConnector(item.connector_id));
      actions.append(renew);
      if (item.status === "active" && item.rotation_pending) {
        const finalize = document.createElement("button");
        finalize.type = "button";
        finalize.className = "secondary";
        finalize.textContent = "Finalise key rotation";
        finalize.addEventListener("click", () =>
          finalizePlatformGatewayConnectorRotation(item.connector_id)
        );
        actions.append(finalize);
      } else if (item.status === "active" && item.server_secret_configured) {
        const rotate = document.createElement("button");
        rotate.type = "button";
        rotate.className = "secondary";
        rotate.textContent = "Rotate HMAC key";
        rotate.addEventListener("click", () =>
          rotatePlatformGatewayConnector(item.connector_id)
        );
        actions.append(rotate);
      }
      actions.append(revoke);
      row.append(actions);
    }
    root.append(row);
  }
}


async function revokePlatformGatewayConnector(connectorId) {
  const enteredReason = window.prompt(
    "Why are you revoking " + connectorId + "? Enter the actual incident, exposure, retirement or access-change reason (at least 5 characters)."
  );
  if (enteredReason === null) return;
  const reviewNote = enteredReason.trim();
  if (reviewNote.length < 5 || reviewNote.length > 1000) {
    message(
      "platformGatewayLifecycleMessage",
      "A revocation reason of 5–1000 characters is required. The connector has not been revoked.",
      true
    );
    return;
  }

  const approved = window.confirm(
    "Revoke " + connectorId + " immediately? Signed events will stop being accepted. " +
    "Reason: " + reviewNote + ". You must also remove the primary and _NEXT secret variables from the runtime secret manager."
  );
  if (!approved) return;
  try {
    const result = await api(
      "/api/v1/platform/gateway-connectors/" +
      encodeURIComponent(connectorId) + "/revoke",
      {
        method: "POST",
        body: JSON.stringify({review_note: reviewNote})
      }
    );
    message(
      "platformGatewayLifecycleMessage",
      "Connector revoked. Remove both primary and _NEXT secret variables from the runtime secret manager. " +
      result.message
    );
    await refreshPlatformGatewayConnectors();
    await refreshConnectorApprovals();
  } catch (error) {
    message("platformGatewayLifecycleMessage", error.message, true);
  }
}

async function renewPlatformGatewayConnector(connectorId) {
  if (!window.confirm(
    "Renew " + connectorId + " for 90 days? This restores/extends the connector lease but does not rotate its HMAC secret."
  )) return;
  try {
    const result = await api(
      "/api/v1/platform/gateway-connectors/" +
      encodeURIComponent(connectorId) + "/renew",
      {
        method: "POST",
        body: JSON.stringify({
          validity_days: 90,
          review_note: "Sandbox connector lease renewed after platform operations review."
        })
      }
    );
    message(
      "platformGatewayLifecycleMessage",
      "Connector renewed through " + result.expires_at +
      ". HMAC secret unchanged; perform key rotation separately when due."
    );
    await refreshPlatformGatewayConnectors();
  } catch (error) {
    message("platformGatewayLifecycleMessage", error.message, true);
  }
}


async function rotatePlatformGatewayConnector(connectorId) {
  const reviewNote = window.prompt(
    "Enter the approved change ticket or reason for rotating " + connectorId + " (5–1000 characters)."
  );
  if (reviewNote === null) return;
  const note = reviewNote.trim();
  if (note.length < 5 || note.length > 1000) {
    message("platformGatewayLifecycleMessage", "A rotation reason of 5–1000 characters is required.", true);
    return;
  }
  if (!window.confirm(
    "Issue a one-time replacement HMAC key for " + connectorId + " with a 24-hour maximum overlap? " +
    "The current key stays active while the bank tests the replacement."
  )) return;

  try {
    const result = await api(
      "/api/v1/platform/gateway-connectors/" +
      encodeURIComponent(connectorId) + "/rotate",
      {
        method: "POST",
        body: JSON.stringify({overlap_minutes: 1440, review_note: note})
      }
    );
    $("platformConnectorRotationVariable").textContent = result.secret_environment_variable;
    $("platformConnectorRotationValue").textContent = result.hmac_secret;
    $("platformConnectorRotationSecret").classList.remove("hidden");
    message(
      "platformConnectorRotationMessage",
      "Candidate key version " + result.candidate_key_version +
      " issued once. Overlap expires at " + result.rotation_expires_at +
      ". Keep the primary key unchanged until the bank has tested the candidate."
    );
    $("platformConnectorRotationSecret").scrollIntoView({behavior: "smooth", block: "nearest"});
    message("platformGatewayLifecycleMessage", result.message);
    await refreshPlatformGatewayConnectors();
  } catch (error) {
    message("platformGatewayLifecycleMessage", error.message, true);
  }
}

async function finalizePlatformGatewayConnectorRotation(connectorId) {
  const confirmed = window.confirm(
    "Has the bank's authorised adapter operator switched to the candidate and successfully submitted an authorized bank-provided, redacted sandbox message, " +
    "and are both the primary and _NEXT runtime variables now set to the exact candidate value?"
  );
  if (!confirmed) return;
  const reviewNote = window.prompt(
    "Enter the bank-side test result or change ticket reference for " + connectorId + " (5–1000 characters)."
  );
  if (reviewNote === null) return;
  const note = reviewNote.trim();
  if (note.length < 5 || note.length > 1000) {
    message("platformGatewayLifecycleMessage", "A finalisation note of 5–1000 characters is required.", true);
    return;
  }

  try {
    const result = await api(
      "/api/v1/platform/gateway-connectors/" +
      encodeURIComponent(connectorId) + "/rotation/finalize",
      {
        method: "POST",
        body: JSON.stringify({bank_adapter_confirmed: true, review_note: note})
      }
    );
    clearPlatformConnectorRotationSecret();
    message(
      "platformGatewayLifecycleMessage",
      result.message + " Remove the _NEXT variable and reload the gateway runtime."
    );
    await refreshPlatformGatewayConnectors();
  } catch (error) {
    message("platformGatewayLifecycleMessage", error.message, true);
  }
}


async function provisionConnectorRequest(requestId, connectorId) {
  const confirmed = window.confirm(
    "Provision " + connectorId + "? A new HMAC secret will be shown once to this platform administrator. " +
    "You must copy it to the runtime secret manager and transfer it to the bank through an approved secure channel."
  );
  if (!confirmed) return;

  try {
    const result = await api(
      "/api/v1/platform/gateway-connector-requests/" +
      encodeURIComponent(requestId) + "/provision",
      { method: "POST", body: "{}" }
    );

    $("platformConnectorSecretVariable").textContent = result.secret_environment_variable;
    $("platformConnectorSecretValue").textContent = result.hmac_secret;
    $("platformConnectorSecretMessage").textContent =
      "Connector " + result.connector_id + " provisioned. Add the secret to the named runtime variable, then securely deliver it to the bank adapter operator.";
    $("platformConnectorSecret").classList.remove("hidden");
    message(
      "platformConnectorMessage",
      "Connector provisioned for " + result.tenant_id +
      ". Its secret is displayed once in the secure panel below."
    );

    await refreshConnectorApprovals();
    await refreshPlatformGatewayConnectors();
  } catch (error) {
    message("platformConnectorMessage", error.message, true);
  }
}

function hidePlatformConnectorSecret() {
  $("platformConnectorSecretValue").textContent = "";
  $("platformConnectorSecretVariable").textContent = "";
  $("platformConnectorSecret").classList.add("hidden");
  message("platformConnectorSecretMessage", "Secret hidden from this page. It cannot be retrieved again.");
}

async function decideConnectorRequest(requestId, decision) {
  const prompt = decision === "approve"
    ? "Approve this bank connector request for sandbox provisioning? The HMAC secret will only be generated after a separate Provision action."
    : "Reject this connector request?";
  if (!window.confirm(prompt)) return;
  try {
    const result = await api("/api/v1/platform/gateway-connector-requests/" +
      encodeURIComponent(requestId) + "/decision", {
        method: "POST",
        body: JSON.stringify({
          decision,
          review_note: decision === "approve"
            ? "Approved for sandbox provisioning by authorised platform operations."
            : "Rejected by authorised platform operations."
        })
      });
    message("platformConnectorMessage", result.message);
    await refreshConnectorApprovals();
  } catch (error) {
    message("platformConnectorMessage", error.message, true);
  }
}

async function updateBankStatus(tenantId, status) {
  try {
    await api("/api/v1/platform/banks/" + encodeURIComponent(tenantId) + "/status", {
      method: "PATCH",
      body: JSON.stringify({
        status,
        review_note: "Updated by an authorised Fraud Shield platform operator."
      })
    });
    message("platformMessage", "Onboarding stage updated to " + status.replaceAll("_", " ") + ".");
    await refreshApplications();
  } catch (error) {
    message("platformMessage", error.message, true);
  }
}

async function issueBankAdminCredential(tenantId) {
  try {
    const result = await api("/api/v1/platform/banks/" + encodeURIComponent(tenantId) + "/credentials", {
      method: "POST",
      body: JSON.stringify({
        actor_id: "bank-tenant-admin",
        role: "tenant_admin",
        label: "Initial bank sandbox administrator"
      })
    });
    $("platformIssuedKeyValue").textContent = result.api_key;
    $("platformIssuedKey").classList.remove("hidden");
    message("platformMessage", "Sandbox administrator key issued. It is shown once only; transfer it through an approved secure channel.");
  } catch (error) {
    message("platformMessage", error.message, true);
  }
}

async function loadApplicationConfig() {
  const button = $("publicApplicationSubmit");
  button.disabled = true;
  try {
    const response = await fetch("/api/v1/bank/portal-config", {headers: {"Accept": "application/json"}});
    const config = await response.json();
    if (!response.ok || config.applications_enabled !== true || !config.turnstile_site_key) throw new Error("Unavailable");
    applicationConfigReady = true;
    const render = () => {
      if (!window.turnstile || turnstileWidgetId !== null) return;
      turnstileWidgetId = window.turnstile.render("#turnstileWidget", {
        sitekey: config.turnstile_site_key,
        callback: (token) => { turnstileToken = token; button.disabled = !applicationConfigReady; },
        "expired-callback": () => { turnstileToken = ""; button.disabled = true; },
        "error-callback": () => { turnstileToken = ""; button.disabled = true; message("publicApplicationMessage", "Spam protection is unavailable. Please try again later.", true); }
      });
    };
    const waitForTurnstile = () => window.turnstile ? render() : window.setTimeout(waitForTurnstile, 150);
    waitForTurnstile();
    message("publicApplicationMessage", "Complete the spam-protection check to submit an application.");
  } catch {
    applicationConfigReady = false;
    button.disabled = true;
    message("publicApplicationMessage", "Application submission configuration is unavailable. Please try again later.", true);
  }
}
async function uploadIntegrationFiles(kind, inputId, buttonId) {
  const input = $(inputId);
  const files = Array.from(input.files || []);
  if (!files.length) return message("documentUploadMessage", "Choose one or more files first.", true);
  const allowed = new Set(["pdf", "txt", "json", "xml"]);
  if (files.length > 5 || files.some(file => !allowed.has(file.name.split(".").pop().toLowerCase()) || file.size > 5 * 1024 * 1024)) {
    return message("documentUploadMessage", "Upload up to 5 PDF, TXT, JSON, or XML files; each must be no larger than 5 MiB.", true);
  }
  const button = $(buttonId);
  button.disabled = true;
  try {
    const data = new FormData();
    data.append("kind", kind);
    files.forEach(file => data.append("files", file));
    const result = await api("/api/v1/bank/integration/documents", {method: "POST", body: data});
    message("documentUploadMessage", result.message || "Files uploaded to the authenticated sandbox integration.");
    input.value = "";
  } catch (error) {
    message("documentUploadMessage", error.message, true);
  } finally { button.disabled = false; }
}
async function issueProductionCredential(tenantId, displayName) {
  if (!window.confirm("Issue a production API key for " + displayName + "? This is a privileged, one-time credential. Transfer it only through the approved secure channel.")) return;
  clearPlatformProductionKey();
  try {
    const result = await api("/api/v1/platform/banks/" + encodeURIComponent(tenantId) + "/production-credentials", {method: "POST", body: "{}"});
    $("platformProductionKeyValue").textContent = result.api_key;
    $("platformProductionKey").classList.remove("hidden");
    message("platformMessage", "Production key issued once. It is held in page memory only; transfer through the approved secure channel.");
  } catch (error) { message("platformMessage", error.message, true); }
}
function clearPlatformProductionKey() {
  if ($("platformProductionKeyValue")) $("platformProductionKeyValue").textContent = "";
  if ($("platformProductionKey")) $("platformProductionKey").classList.add("hidden");
}

$("uploadDocumentationBtn").addEventListener("click", () => uploadIntegrationFiles("documentation", "documentationFiles", "uploadDocumentationBtn"));
$("uploadSampleBtn").addEventListener("click", () => uploadIntegrationFiles("redacted_sample", "sampleFiles", "uploadSampleBtn"));
$("connectBtn").addEventListener("click", connect);
$("apiKey").addEventListener("keydown", (event) => {
  if (event.key === "Enter") connect();
});

$("refreshBtn").addEventListener("click", () =>
  refreshWorkspace().catch(error => message("credentialMessage", error.message, true))
);

$("refreshGatewayConnectorsBtn").addEventListener("click", async () => {
  try {
    const result = await api("/api/v1/bank/gateway-connectors");
    renderBankGatewayConnectors(result.items);
    message("gatewayReadinessMessage", "Connector status refreshed.");
  } catch (error) {
    message("gatewayReadinessMessage", error.message, true);
  }
});

$("integrationForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const result = await api("/api/v1/bank/integration", {
      method: "PUT",
      body: JSON.stringify({
        connection_type: $("connectionType").value,
        core_banking_platform: $("corePlatform").value.trim(),
        core_banking_version: $("coreVersion").value.trim(),
        source_environment: "sandbox",
        iso8583_version: $("isoVersion").value.trim(),
        iso8583_profile: $("isoProfile").value.trim()
      })
    });
    message("integrationMessage", result.message);
  } catch (error) {
    message("integrationMessage", error.message, true);
  }
});

$("startApprovalBtn").addEventListener("click", () => {
  $("approvalPanel").scrollIntoView({behavior: "smooth", block: "start"});
  window.setTimeout(() => $("connectorId").focus(), 250);
  message(
    "connectorRequestMessage",
    "Choose the adapter details below and submit an authorised sandbox approval request. No production access is created by this action."
  );
});

$("publicBankApplicationForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("publicBankApplicationForm").querySelector("button[type=submit]");
  if (!applicationConfigReady || !turnstileToken) {
    return message("publicApplicationMessage", "Application submission configuration is unavailable. Please try again later.", true);
  }
  button.disabled = true;
  button.textContent = "Submitting…";
  $("publicApplicationResult").classList.add("hidden");
  try {
    const result = await api("/api/v1/bank/applications", {
      method: "POST",
      body: JSON.stringify({
        display_name: $("publicBankDisplayName").value.trim(),
        legal_name: $("publicBankLegalName").value.trim(),
        country_code: $("publicBankCountryCode").value.trim().toUpperCase(),
        licence_reference: $("publicBankLicenceReference").value.trim(),
        core_banking_platform: $("publicBankCorePlatform").value.trim(),
        core_banking_version: $("publicBankCoreVersion").value.trim(),
        connection_type: $("publicConnectionType").value,
        iso8583_version: $("publicIsoVersion").value.trim(),
        iso8583_profile: $("publicIsoProfile").value.trim(),
        turnstile_token: turnstileToken
      })
    });
    $("publicApplicationResult").replaceChildren();
    const received = document.createElement("strong");
    received.textContent = "Application received · review required";
    const reference = document.createElement("span");
    reference.textContent = "Application reference";
    const refCode = document.createElement("code");
    refCode.textContent = result.application_id || "Submitted";
    $("publicApplicationResult").append(received, reference, refCode);
    $("publicApplicationResult").classList.remove("hidden");
    message("publicApplicationMessage", result.message);
    $("publicBankApplicationForm").reset();
    $("publicBankCountryCode").value = "UGA";
    turnstileToken = "";
    if (window.turnstile && turnstileWidgetId !== null) window.turnstile.reset(turnstileWidgetId);
  } catch (error) {
    message("publicApplicationMessage", error.message, true);
  } finally {
    button.disabled = !applicationConfigReady || !turnstileToken;
    button.textContent = "Submit bank application";
  }
});

$("connectorRequestForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const allowedEventTypes = Array.from($("connectorEventTypes").selectedOptions)
      .map(option => option.value);
    const result = await api("/api/v1/bank/gateway-connector-requests", {
      method: "POST",
      body: JSON.stringify({
        connector_id: $("connectorId").value.trim().toLowerCase(),
        label: $("connectorLabel").value.trim(),
        source_system: $("connectorSourceSystem").value.trim().toLowerCase(),
        allowed_event_types: allowedEventTypes
      })
    });
    message("connectorRequestMessage", result.message);
    $("connectorRequestForm").reset();
    Array.from($("connectorEventTypes").options).forEach(option => {
      option.selected = true;
    });
    $("connectorApprovalAcknowledgement").checked = false;
    await refreshWorkspace();
  } catch (error) {
    message("connectorRequestMessage", error.message, true);
  }
});

$("adapterCredentialForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  clearAdapterKey();
  const button = $("adapterCredentialForm").querySelector("button[type=submit]");
  button.disabled = true;
  button.textContent = "Generating…";
  try {
    const result = await api("/api/v1/bank/adapter-credentials", {
      method: "POST",
      body: JSON.stringify({
        label: $("adapterCredentialLabel").value.trim(),
        source_system: $("adapterSourceSystem").value.trim().toLowerCase(),
        validity_days: Number($("adapterCredentialValidity").value)
      })
    });
    $("issuedKeyValue").textContent = result.api_key;
    $("issuedKey").classList.remove("hidden");
    buildAdapterExamples(result.api_key);
    message(
      "credentialMessage",
      "API key generated for " + result.source_system +
      ". Copy it into your bank adapter's approved secrets manager now. This key will not be retrievable after you hide it."
    );
    await refreshWorkspace();
  } catch (error) {
    message("credentialMessage", error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "Make my API key";
  }
});

$("copyKeyBtn").addEventListener("click", async () => {
  const value = $("issuedKeyValue").textContent;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    message("credentialMessage", "API key copied. Store it in your adapter's secret manager; it will not be shown again after this panel is hidden.");
  } catch {
    message("credentialMessage", "Clipboard access was blocked. Select and copy the key manually.", true);
  }
});

$("hideKeyBtn").addEventListener("click", () => {
  clearAdapterKey();
  message("credentialMessage", "Key hidden from this page. It cannot be retrieved again; generate a replacement if you did not save it.");
});

$("copyEndpointBtn").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("adapterEndpoint").textContent);
    message("credentialMessage", "HTTPS ingestion endpoint copied.");
  } catch {
    message("credentialMessage", "Clipboard access was blocked. Select and copy the endpoint manually.", true);
  }
});

$("copyAuthHeaderBtn").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText("Authorization: Bearer YOUR_FS_ADAPTER_KEY");
    message("credentialMessage", "Header template copied. Replace the placeholder in your server-side adapter configuration.");
  } catch {
    message("credentialMessage", "Clipboard access was blocked. Select and copy the header manually.", true);
  }
});

$("copyAdapterExampleBtn").addEventListener("click", async () => {
  const value = $("adapterCurlExample").textContent;
  if (value.startsWith("Generate a key")) return;
  try {
    await navigator.clipboard.writeText(value);
    message("credentialMessage", "cURL sandbox example copied. Treat the embedded key as a secret and never paste this command into shared logs or tickets.");
  } catch {
    message("credentialMessage", "Clipboard access was blocked. Select and copy the example manually.", true);
  }
});

$("copyAdapterPythonBtn").addEventListener("click", async () => {
  const value = $("adapterPythonExample").textContent;
  if (value.startsWith("Generate a key")) return;
  try {
    await navigator.clipboard.writeText(value);
    message("credentialMessage", "Python adapter example copied. Move the key into a server-side environment variable before running it.");
  } catch {
    message("credentialMessage", "Clipboard access was blocked. Select and copy the example manually.", true);
  }
});

$("bankApplicationForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const result = await api("/api/v1/platform/banks", {
      method: "POST",
      body: JSON.stringify({
        display_name: $("bankDisplayName").value.trim(),
        legal_name: $("bankLegalName").value.trim(),
        country_code: $("bankCountryCode").value.trim().toUpperCase(),
        licence_reference: $("bankLicenceReference").value.trim(),
        core_banking_platform: $("bankCorePlatform").value.trim()
      })
    });
    message("applicationMessage", "Bank application created. Tenant ID: " + result.tenant_id);
    $("bankApplicationForm").reset();
    $("bankCountryCode").value = "UGA";
    await refreshApplications();
  } catch (error) {
    message("applicationMessage", error.message, true);
  }
});

$("refreshConnectorRequestsBtn").addEventListener("click", () =>
  refreshConnectorApprovals().catch(error => message("platformConnectorMessage", error.message, true))
);

$("refreshPlatformGatewayConnectorsBtn").addEventListener("click", () =>
  refreshPlatformGatewayConnectors().then(() =>
    message("platformGatewayLifecycleMessage", "Connector inventory refreshed.")
  ).catch(error => message("platformGatewayLifecycleMessage", error.message, true))
);

$("refreshBanksBtn").addEventListener("click", () =>
  refreshApplications().catch(error => message("platformMessage", error.message, true))
);


$("copyPlatformConnectorSecretBtn").addEventListener("click", async () => {
  const value = $("platformConnectorSecretValue").textContent;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    message("platformConnectorSecretMessage", "Secret copied. Paste it directly into the runtime secret manager and do not save it elsewhere.");
  } catch {
    message("platformConnectorSecretMessage", "Clipboard access was blocked. Select and copy the secret manually.", true);
  }
});

$("hidePlatformConnectorSecretBtn").addEventListener("click", hidePlatformConnectorSecret);

$("copyPlatformConnectorRotationSecretBtn").addEventListener("click", async () => {
  const value = $("platformConnectorRotationValue").textContent;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    message("platformConnectorRotationMessage", "Candidate copied. Paste it directly into the _NEXT runtime secret variable and approved bank-side key-exchange channel.");
  } catch {
    message("platformConnectorRotationMessage", "Clipboard access was blocked. Select and copy the candidate manually.", true);
  }
});

$("hidePlatformConnectorRotationSecretBtn").addEventListener("click", clearPlatformConnectorRotationSecret);


$("copyPlatformKeyBtn").addEventListener("click", async () => {
  const value = $("platformIssuedKeyValue").textContent;
  try {
    await navigator.clipboard.writeText(value);
    message("platformMessage", "Key copied. Transfer it through the bank's approved secure credential channel.");
  } catch {
    message("platformMessage", "Clipboard access was blocked. Select and copy the key manually.", true);
  }
});

loadApplicationConfig();
