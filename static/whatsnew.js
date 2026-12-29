// Wat is er nieuw: wat er in een versie veranderde, geschreven bij de wijziging zelf (changelog/<X.Y.Z>.json) en gelezen van
// /api/whats-new, in de taal van de app. Het venster opent één keer per browser, de eerste keer dat een nieuwe versie draait, voor
// iedereen die is ingelogd. De knoppen onder Over en bij de updatecheck tonen alles nog eens.
// Volgt shared/guidelines/whats-new.md van Flux76HQ/App-Guidance. De teksten gaan er als tekst in (textContent), nooit als HTML.

const whatsNew = { seenKey: "ms_whatsnew_seen", started: false, waitMs: 1500 };
const WHATSNEW_VERSION = /^\d+\.\d+\.\d+$/;
const WHATSNEW_TYPES = ["new", "improved", "fix"];

function whatsNewSeen() {
  try {
    const version = localStorage.getItem(whatsNew.seenKey) || "";
    return WHATSNEW_VERSION.test(version) ? version : "";
  } catch (error) {
    return "";
  }
}

// Geeft terug of het bewaren lukte. Zonder opslag tonen we de popup niet: hij zou dan bij elke pagina terugkomen.
function whatsNewRemember(version) {
  try {
    localStorage.setItem(whatsNew.seenKey, version);
    return localStorage.getItem(whatsNew.seenKey) === version;
  } catch (error) {
    return false;
  }
}

function whatsNewElement(tag, text, className = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function whatsNewDay(date) {
  const day = new Date(`${date}T12:00:00`);
  if (Number.isNaN(day.getTime())) return "";
  return day.toLocaleDateString(I18N.locale(), { day: "numeric", month: "long", year: "numeric" });
}

function whatsNewRelease({ version, date, entries }) {
  const section = whatsNewElement("section", "", "whatsnew-release");
  const heading = whatsNewElement("h4", `v${version}`);
  const day = whatsNewDay(date);
  if (day) heading.append(whatsNewElement("span", ` · ${day}`));
  section.append(heading);
  for (const type of WHATSNEW_TYPES) {
    const items = entries.filter((entry) => entry.type === type);
    if (!items.length) continue;
    const list = whatsNewElement("ul", "");
    list.append(...items.map((entry) => whatsNewElement("li", entry.text)));
    section.append(whatsNewElement("h5", t(`whatsnew.${type}`)), list);
  }
  return section;
}

function whatsNewShow(versions, title) {
  const dialog = $("#whatsnew-dialog");
  if (dialog.open) return;
  $("#whatsnew-title").textContent = title;
  $("#whatsnew-body").replaceChildren(...versions.map(whatsNewRelease));
  dialog.showModal();
  dialog.scrollTop = 0;
  $("#whatsnew-title").focus({ preventScroll: true }); // de knop staat onderaan: de focus daarop zou een lange lijst laten verspringen
}

// Een ander venster (een recept uit het adres, de kookstand) gaat voor: wachten tot het dicht is.
async function whatsNewWaitForDialogs() {
  while (document.querySelector("dialog[open]")) await new Promise((resolve) => setTimeout(resolve, whatsNew.waitMs));
}

// Na het inloggen, één keer per geladen pagina. Is de server niet te bereiken, dan gebeurt er niets.
async function startWhatsNew() {
  if (whatsNew.started) return;
  whatsNew.started = true;
  const seen = whatsNewSeen();
  let data;
  try {
    data = await jsonFetch(seen ? `/api/whats-new?since=${seen}` : "/api/whats-new?limit=1");
  } catch (error) {
    return;
  }
  const current = data?.current || "";
  if (!WHATSNEW_VERSION.test(current) || seen === current) return;
  // Een nieuwe installatie: er is niets veranderd voor wie net begint.
  if (typeof onboardingVisible === "function" && onboardingVisible()) {
    whatsNewRemember(current);
    return;
  }
  // Nog niets onthouden: alleen de versie die nu draait, niet een oudere als daar niets over geschreven is.
  const versions = (data.versions || []).filter((release) => seen || release.version === current);
  if (versions.length) await whatsNewWaitForDialogs();
  if (whatsNewSeen() === current) return; // een ander tabblad was eerder
  // Onthouden bij het tonen, niet bij het sluiten: herladen terwijl hij openstaat toont hem niet nog eens.
  if (whatsNewRemember(current) && versions.length) whatsNewShow(versions, t("whatsnew.title_after", { version: `v${current}` }));
}

async function openWhatsNew(event) {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const data = await jsonFetch("/api/whats-new");
    if (data.versions?.length) whatsNewShow(data.versions, t("whatsnew.title"));
    else toast(t("whatsnew.none"));
  } catch (error) {
    toast(`${t("whatsnew.failed")} ${error.message}`, "error");
  } finally {
    button.disabled = false;
  }
}

document.querySelectorAll("[data-whatsnew-open]").forEach((button) => button.addEventListener("click", openWhatsNew));
$("#whatsnew-close").addEventListener("click", () => $("#whatsnew-dialog").close());
$("#whatsnew-dialog").addEventListener("click", (event) => {
  if (event.target === event.currentTarget) event.currentTarget.close();
});
