// De provider beheert alleen de identiteit; de lokale gebruiker en rol blijven van MealieShopper.
function renderOidcProfile() {
  const auth = state.auth || {};
  const linked = auth.oidcIdentities || [];
  $("#oidc-profile-box").hidden = !auth.authenticated;
  $("#oidc-link").hidden = !auth.oidc?.enabled;
  $("#oidc-identities").innerHTML = linked.map((identity) => `
    <div class="credential-row">
      <strong>${escapeHtml(identity.issuer)}</strong>
      <button class="button button--secondary" type="button" data-oidc-unlink="${escapeHtml(identity.issuer)}">${escapeHtml(t("oidc.unlink"))}</button>
    </div>`).join("");
  if (auth.oidcFeedback) message("#oidc-profile-message", auth.oidcFeedback);
  else if (new URL(window.location.href).searchParams.get("oidcLinked") === "1") message("#oidc-profile-message", t("oidc.linked"), "success");
}

function fillOidcSettings(data, base) {
  $("#oidc-enabled").checked = data.enabled;
  $("#oidc-issuer").value = data.issuerUrl;
  $("#oidc-client-id").value = data.clientId;
  $("#oidc-secret").value = "";
  $("#oidc-clear-secret").checked = false;
  $("#oidc-provider").value = data.providerName;
  $("#oidc-group-claim").value = data.groupClaim;
  $("#oidc-required-group").value = data.requiredGroup;
  $("#oidc-public-url").value = base || "";
  $("#oidc-callback").value = data.callbackUrl || "";
  $("#oidc-secret-note").textContent = t(data.secretConfigured ? "oidc.secret_saved" : "oidc.secret_empty");
  $("#oidc-source").textContent = t(data.source === "setting" ? "oidc.source_ui" : "oidc.source_env");
  $("#oidc-settings-fields").disabled = false;
}

async function loadOidcSettings() {
  if (!state.auth?.authenticated || !state.auth?.isOwner) return;
  try {
    const [data, base] = await Promise.all([jsonFetch("/api/server-settings/oidc"), jsonFetch("/api/server-settings")]);
    fillOidcSettings(data, base.publicBaseUrl);
    if (data.error) message("#oidc-settings-message", t("oidc.url_needed"));
  } catch (error) {
    $("#oidc-settings-fields").disabled = false;
    message("#oidc-settings-message", error.message);
  }
}

async function saveOidcSettings(event) {
  event.preventDefault();
  $("#oidc-settings-fields").disabled = true;
  message("#oidc-settings-message", "");
  try {
    const publicBaseUrl = $("#oidc-public-url").value.trim();
    const data = await jsonFetch("/api/server-settings/oidc", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: $("#oidc-enabled").checked,
        issuerUrl: $("#oidc-issuer").value.trim(),
        clientId: $("#oidc-client-id").value.trim(),
        clientSecret: $("#oidc-secret").value,
        clearSecret: $("#oidc-clear-secret").checked,
        providerName: $("#oidc-provider").value.trim(),
        groupClaim: $("#oidc-group-claim").value.trim(),
        requiredGroup: $("#oidc-required-group").value.trim(),
        ...(publicBaseUrl ? { publicBaseUrl } : {}),
      }),
    });
    fillOidcSettings(data, publicBaseUrl);
    message("#oidc-settings-message", t("oidc.saved"), "success");
    await refreshAuthStatus();
  } catch (error) {
    message("#oidc-settings-message", error.message);
  } finally {
    $("#oidc-settings-fields").disabled = false;
    $("#oidc-secret").value = "";
  }
}

$("#oidc-settings-form").addEventListener("submit", saveOidcSettings);
$("#oidc-public-url").addEventListener("input", () => {
  $("#oidc-callback").value = $("#oidc-public-url").value.trim().replace(/\/+$/, "") + "/api/auth/oidc/callback";
});
$("#oidc-env").addEventListener("click", async () => {
  if (!(await confirmDialog(t("oidc.env_confirm"), { danger: true }))) return;
  try {
    const data = await jsonFetch("/api/server-settings/oidc", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ resetToEnv: true }),
    });
    fillOidcSettings(data, $("#oidc-public-url").value);
    message("#oidc-settings-message", t("oidc.saved"), "success");
    await refreshAuthStatus();
  } catch (error) {
    message("#oidc-settings-message", error.message);
  }
});
$("#oidc-link").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const data = await withIdentityCheck((extra) => jsonFetch("/api/auth/oidc/link", {
      method: "POST", headers: { "Content-Type": "application/json", "X-OIDC-Action": "link" }, body: JSON.stringify(extra),
    }));
    window.location.assign(data.url);
  } catch (error) {
    message("#oidc-profile-message", error.message);
    button.disabled = false;
  }
});
$("#oidc-identities").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-oidc-unlink]");
  if (!button || !(await confirmDialog(t("oidc.unlink_confirm"), { danger: true }))) return;
  try {
    await jsonFetch("/api/auth/oidc/identity", {
      method: "DELETE", headers: { "Content-Type": "application/json", "X-OIDC-Action": "unlink" },
      body: JSON.stringify({ issuer: button.dataset.oidcUnlink }),
    });
    await refreshAuthStatus();
    message("#oidc-profile-message", t("oidc.unlinked"), "success");
  } catch (error) {
    message("#oidc-profile-message", error.message);
  }
});
