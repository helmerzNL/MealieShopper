// Een blijvende melding per winkel, ook als een achtergrondtaak de storing vaststelt.
const connectorStatus = { started: false, busy: false, timer: null, generation: 0, outages: [], signature: "", failed: false };
const CONNECTOR_NAMES = { ah: "Albert Heijn", picnic: "Picnic", jumbo: "Jumbo", crisp: "Crisp", lidl: "Lidl", aldi: "Aldi" };

function renderConnectorStatus() {
  const box = $("#connector-outages");
  const texts = connectorStatus.outages.map(({ store, reasons }) => {
    const name = CONNECTOR_NAMES[store];
    if (!name) return "";
    const messages = reasons.map((reason) => {
      const key = reason === "auth" ? "connector.auth" : reason === "unreachable" ? "connector.unreachable" : "connector.unavailable";
      return t(key);
    });
    return t("connector.banner", { store: name, problem: [...new Set(messages)].join(" ") });
  }).filter(Boolean);
  const signature = JSON.stringify(texts);
  if (signature !== connectorStatus.signature) {
    box.replaceChildren(...texts.map((text) => {
      const item = document.createElement("div");
      item.className = "message warning";
      item.textContent = text;
      return item;
    }));
    connectorStatus.signature = signature;
  }
  box.hidden = !connectorStatus.started || texts.length === 0;
}

function stopConnectorStatus() {
  connectorStatus.started = false;
  connectorStatus.generation += 1;
  clearTimeout(connectorStatus.timer);
  connectorStatus.outages = [];
  renderConnectorStatus();
}

function startConnectorStatus() {
  if (connectorStatus.started) return;
  connectorStatus.started = true;
  connectorStatus.generation += 1;
  queueConnectorStatus(0);
}

function queueConnectorStatus(delay = 250) {
  if (!connectorStatus.started) return;
  clearTimeout(connectorStatus.timer);
  connectorStatus.timer = setTimeout(loadConnectorStatus, delay);
}

async function loadConnectorStatus() {
  if (!connectorStatus.started || connectorStatus.busy) return;
  if (document.hidden) {
    queueConnectorStatus(30000);
    return;
  }
  const generation = connectorStatus.generation;
  connectorStatus.busy = true;
  try {
    const data = await jsonFetch("/api/connectors/status");
    if (generation !== connectorStatus.generation) return;
    connectorStatus.outages = data.outages;
    connectorStatus.failed = false;
    renderConnectorStatus();
  } catch (error) {
    // Een mislukte statusaanvraag is geen herstel: de laatst bekende melding blijft staan.
    if (generation === connectorStatus.generation && !connectorStatus.failed) {
      console.warn("Connector status:", error.message);
      connectorStatus.failed = true;
    }
  } finally {
    connectorStatus.busy = false;
    queueConnectorStatus(generation === connectorStatus.generation ? 30000 : 0);
  }
}

window.addEventListener("ms:languagechange", renderConnectorStatus);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) queueConnectorStatus(0);
});
