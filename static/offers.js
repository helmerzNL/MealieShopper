// Het tabblad Aanbiedingen: de aanbiedingen van een winkel (AH Bonus, Picnic, Jumbo, Crisp, Lidl en Aldi) per categorie, en receptvoorstellen
// waarvan ingredienten in de aanbieding zijn. Alles komt uit een lokale kopie; die wordt elke dag ververst en kan de
// beheerder onder Instellingen > Koppelen meteen synchroniseren.
// Laadt na basket.js en gebruikt STORES, OFFER_ONLY_STORES, storeDisplayName, storeWithoutLink, offersOnlyStore, state, formatPrice, formatSyncTime, getWeekBounds, weekFrom, weekStartOf, weekOffsetText en setPlanWeek uit app.js.
//
// Bij AH staan ook je persoonlijke aanbiedingen (de Bonus Box) in de lijst, bovenaan en met een eigen label; met de schakelaar
// "Alleen Bonus Box" zie je alleen die. De schakelaar onthoudt deze browser.
//
// De week is die van het weekmenu (state.weekOffset): plan je volgende week, dan staan hier de aanbiedingen van volgende week, en kies
// je hier een andere week, dan gaat het weekmenu mee. Eerdere weken zijn er niet: verlopen aanbiedingen staan in de Prijsgeschiedenis.

// Lidl en Aldi hebben geen webwinkel: van hen zijn er alleen de aanbiedingen, zonder koppeling (OFFER_ONLY_STORES in app.js).
const OFFERS_STORES = ["ah", "picnic", "jumbo", "crisp", "lidl", "aldi"];
const OFFER_ROWS = 3; // zoveel rijen aanbiedingen staan er eerst; de knop Meer voegt er steeds zoveel toe
const OFFERS_PERSONAL_KEY = "ms-offers-personal";
const OFFERS_GOOD_KEY = "ms-offers-good";
const OFFERS_SORT_KEY = "ms-offers-sort";
const OFFERS_VIEW_KEY = "ms-offers-view";
const OFFERS_FILTERS_KEY = "ms-offers-filters"; // per winkel: "ms-offers-filters:ah"
const OFFERS_MORE_AHEAD = 800; // zoveel pixels voor het einde van de lijst komen de volgende rijen er al bij
const OFFERS_SORTS = ["best", "store", "discount", "unit", "lowest"];
const OFFERS_VIEWS = ["cards", "compact"];
const OFFER_COMPACT_ROWS = 8; // in de compacte weergave staan er per "rij" van de knop Meer zoveel regels
const offersState = {
  store: "ah", supported: true, offers: [], categories: [], courses: facetSelection(), recipes: [], rows: OFFER_ROWS, weekStart: "",
  personal: null, personalOnly: false, search: "", goodOnly: false, sort: "best", view: "cards", filters: null, shown: 0,
  // chosen: zelf een winkel gekozen (menu of adres); tot dan volgt de pagina de voorkeurssupermarkt (Instellingen, Voorkeuren).
  // waiting: de pagina wacht nog op de koppeling van die winkel, zodat niet eerst de aanbiedingen van AH voorbijflitsen.
  chosen: false, waiting: false,
};
try {
  offersState.personalOnly = localStorage.getItem(OFFERS_PERSONAL_KEY) === "1";
  offersState.goodOnly = localStorage.getItem(OFFERS_GOOD_KEY) === "1";
  const sort = localStorage.getItem(OFFERS_SORT_KEY);
  if (OFFERS_SORTS.includes(sort)) offersState.sort = sort;
  const view = localStorage.getItem(OFFERS_VIEW_KEY);
  if (OFFERS_VIEWS.includes(view)) offersState.view = view;
} catch {
  // Zonder opslag staan de schakelaars uit en is de volgorde die van de winkel.
}

// Wat je zocht blijft staan (sinds 4.13.0): de zoektekst staat in sessionStorage, zodat herladen en Terug uit de
// prijsgeschiedenis haar houden. Per tabblad van de browser, en weg als je het sluit. De categorieën horen sinds de lijsten met
// plus en min bij de filters (offersSaveFilters).
const OFFERS_FIND_KEY = "ms-offers-find";

function offersSavedFind() {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(OFFERS_FIND_KEY) || "null");
    return saved && typeof saved === "object" ? saved : {};
  } catch {
    return {};
  }
}

function offersSaveFind() {
  try {
    const find = { search: offersState.search, store: offersState.store };
    if (!find.search) window.sessionStorage.removeItem(OFFERS_FIND_KEY);
    else window.sessionStorage.setItem(OFFERS_FIND_KEY, JSON.stringify(find));
  } catch {
    // Zonder opslag geldt de keuze tot je de pagina herlaadt.
  }
}

offersState.search = typeof offersSavedFind().search === "string" ? offersSavedFind().search : "";

function offersRemember(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // De keuze geldt dan alleen tot je de pagina herlaadt.
  }
}

// De filters in de zijbalk: merken en categorieën (elk een lijst om te tonen en een om te verbergen, offers_facets.js), eerder gekocht, minimale korting (procent onder de gewone prijs, het getal van de badge),
// prijs per eenheid hooguit (in een eenheid), laagste prijs in een jaar (yearLow) en zelden in de aanbieding (minder dan zes keer per
// jaar, folderacties meegeteld). Per winkel onthouden, want merken verschillen per winkel.
function offersEmptyFilters() {
  return { brands: [], brandsOut: [], categories: [], categoriesOut: [], bought: false, minDiscount: 0, maxUnitPrice: { value: null, unit: "kg" }, yearLow: false, rare: false };
}

// De filters van de winkel van nu: wisselt de winkel (menu, adres of voorkeur), dan komen die van de nieuwe winkel.
function offersFilters() {
  if (!offersState.filters || offersState.filtersStore !== offersState.store) {
    offersState.filters = offersLoadFilters(offersState.store);
    offersState.filtersStore = offersState.store;
  }
  return offersState.filters;
}

function offersLoadFilters(store) {
  const empty = offersEmptyFilters();
  try {
    const saved = JSON.parse(localStorage.getItem(`${OFFERS_FILTERS_KEY}:${store}`) || "null");
    if (!saved || typeof saved !== "object") return empty;
    const texts = (value) => (Array.isArray(value) ? value.filter((item) => typeof item === "string") : []);
    return {
      brands: texts(saved.brands), // van voor de min-knop: wat toen gekozen was, is nu "alleen deze"
      brandsOut: texts(saved.brandsOut),
      categories: texts(saved.categories),
      categoriesOut: texts(saved.categoriesOut),
      bought: saved.bought === true,
      minDiscount: Number.isFinite(saved.minDiscount) ? Math.max(0, Math.min(75, saved.minDiscount)) : 0,
      maxUnitPrice: { value: Number.isFinite(saved.maxUnitPrice && saved.maxUnitPrice.value) ? saved.maxUnitPrice.value : null, unit: ["kg", "l", "stuk"].includes(saved.maxUnitPrice && saved.maxUnitPrice.unit) ? saved.maxUnitPrice.unit : "kg" },
      yearLow: saved.yearLow === true,
      rare: saved.rare === true,
    };
  } catch {
    return empty;
  }
}

function offersSaveFilters() {
  offersRemember(`${OFFERS_FILTERS_KEY}:${offersState.store}`, JSON.stringify(offersFilters()));
}

// Laat de aanbieding de filters door? Elk filter is een EN. Merken en categorieën: met een plus alleen die (een van de gekozen),
// een min wint altijd. Zonder badge voldoet een aanbieding niet aan een minimale korting, zonder
// prijs per eenheid niet aan een grens; een grens in een andere eenheid dan die van het product raakt het niet.
function offersFilterMatch(offer, filters) {
  if (filters.brands.length && !filters.brands.includes(offer.brand || "")) return false;
  if (filters.brandsOut.includes(offer.brand || "")) return false;
  if (filters.categories.length && !filters.categories.includes(offer.category || "")) return false;
  if (filters.categoriesOut.includes(offer.category || "")) return false;
  if (filters.bought && !(offer.bought || (offer.family && offer.family.bought))) return false; // een verpakking van de familie gekocht telt
  if (filters.minDiscount > 0 && !(offer.badge && typeof offer.badge.percent === "number" && offer.badge.percent >= filters.minDiscount)) return false;
  const limit = filters.maxUnitPrice;
  if (limit && typeof limit.value === "number") {
    const per = offer.unitPricePer;
    if (!per || typeof per.value !== "number") return false;
    if (per.unit === limit.unit && per.value > limit.value + 0.005) return false;
  }
  if (filters.yearLow && !(offer.yearLow && offer.yearLow.status === "lowest")) return false;
  if (filters.rare && !(offer.verdict && typeof offer.verdict.timesThisYear === "number" && offer.verdict.timesThisYear < OFFERS_OFTEN_PER_YEAR)) return false;
  return true;
}

// Zoals prices.OFTEN_PER_YEAR: vanaf zoveel keer per jaar komt een aanbieding vaak terug.
const OFFERS_OFTEN_PER_YEAR = 6;

// De aanbiedingen die de filters doorlaten, met de familieregel: een aanbieding blijft als een verpakking van dezelfde familie
// voldoet, en is dan gedempt (offersDimmed) als ze zelf niet voldoet. Zo zie je dat de 1000 g er is, ook als alleen de 300 g in de
// aanbieding is.
const offersDimmedIds = new Set();

function offersFilteredWithFamilies(list) {
  const filters = offersFilters();
  offersDimmedIds.clear();
  const passing = new Set();
  const families = new Set();
  list.forEach((offer) => {
    if (offersFilterMatch(offer, filters)) {
      passing.add(offer.id);
      if (offer.family && offer.family.key) families.add(offer.family.key);
    }
  });
  return list.filter((offer) => {
    if (passing.has(offer.id)) return true;
    if (offer.family && offer.family.key && families.has(offer.family.key)) {
      offersDimmedIds.add(offer.id);
      return true;
    }
    return false;
  });
}

function offersDimmed(offer) {
  return offersDimmedIds.has(offer.id);
}

// De merken in de lijst met het aantal, na de andere filters (niet het merkfilter zelf), op aantal en dan naam.
function offersBrandCounts(list) {
  const filters = { ...offersFilters(), brands: [], brandsOut: [] };
  const counts = new Map();
  list.forEach((offer) => {
    if (!offersFilterMatch(offer, filters)) return;
    const brand = offer.brand || "";
    if (brand) counts.set(brand, (counts.get(brand) || 0) + 1);
  });
  return [...counts.entries()].map(([brand, count]) => ({ brand, count })).sort((a, b) => b.count - a.count || a.brand.localeCompare(b.brand));
}

// Hetzelfde voor de categorieën: het aantal na de andere filters (niet het categoriefilter zelf), op aantal.
function offersCategoryCounts(list) {
  const filters = { ...offersFilters(), categories: [], categoriesOut: [] };
  const counts = new Map();
  list.forEach((offer) => {
    if (offer.category && offersFilterMatch(offer, filters)) counts.set(offer.category, (counts.get(offer.category) || 0) + 1);
  });
  return [...counts.entries()].map(([id, count]) => ({ id, count })).sort((a, b) => b.count - a.count || a.id.localeCompare(b.id));
}

// De actieve filters als verwijderbare chips. Een merk dat deze week niet in de lijst staat blijft een chip: nooit stil wissen.
function offersActiveFilterChips() {
  const filters = offersFilters();
  const excluded = (name) => t("offers.filters.excluded", { name });
  const chips = [
    ...filters.categories.map((id) => ({ key: `cat:${id}`, label: categoryLabel(id) })),
    ...filters.categoriesOut.map((id) => ({ key: `catOut:${id}`, label: excluded(categoryLabel(id)) })),
    ...filters.brands.map((brand) => ({ key: `brand:${brand}`, label: brand })),
    ...filters.brandsOut.map((brand) => ({ key: `brandOut:${brand}`, label: excluded(brand) })),
  ];
  if (filters.bought) chips.push({ key: "bought", label: t("offers.filters.bought") });
  if (filters.minDiscount > 0) chips.push({ key: "minDiscount", label: t("offers.filters.min_discount_chip", { percent: I18N.formatNumber(filters.minDiscount) }) });
  if (typeof filters.maxUnitPrice.value === "number") {
    chips.push({ key: "maxUnitPrice", label: t("offers.filters.max_unit_chip", { price: formatPrice(filters.maxUnitPrice.value), unit: offersUnitLabel(filters.maxUnitPrice.unit) }) });
  }
  if (filters.yearLow) chips.push({ key: "yearLow", label: t("offers.filters.year_low") });
  if (filters.rare) chips.push({ key: "rare", label: t("offers.filters.rare") });
  return chips;
}

function offersUnitLabel(unit) {
  return t({ kg: "offers.unit.kg", l: "offers.unit.l" }[unit] || "offers.unit.stuk");
}

function offersActiveFilterCount() {
  return offersActiveFilterChips().length;
}

// Alleen de persoonlijke aanbiedingen (de Bonus Box): als de schakelaar aan staat en de winkel ze heeft.
function offersPersonalOnly() {
  return offersState.personalOnly && Boolean(offersState.personal && offersState.personal.supported);
}

// De aanbiedingen die de schakelaars en het zoekveld doorlaten, in de volgorde van de winkel: de Bonus Box, het zoekveld (elk woord
// moet in de naam of het merk staan, zonder hoofdletters en accenten) en "alleen echt voordelig" (het oordeel is good).
// `search: false`: zonder het zoekveld, voor de teller "door de filters". offersBase is de lijst voor de filters van de zijbalk:
// daarover tellen de merken en de categorieën hun aantallen.
function offersBase({ search = true } = {}) {
  let shown = offersPersonalOnly() ? offersState.offers.filter((offer) => offer.personal) : offersState.offers;
  const term = search ? offersState.search.trim() : "";
  if (term) shown = shown.filter((offer) => matchesWords(offerSearchText(offer), term));
  if (offersState.goodOnly) shown = shown.filter((offer) => offer.verdict && offer.verdict.kind === "good");
  return shown;
}

function offersFiltered(options = {}) {
  return offersFilteredWithFamilies(offersBase(options));
}

// De tekst waarop het zoekveld zoekt (naam en merk, gevouwen), per aanbieding één keer berekend. Niet op de aanbieding zelf gezet:
// de lijst wordt vergeleken met het antwoord van de server om te zien of er iets veranderde (offersCache).
const offerSearchTexts = new WeakMap();

function offerSearchText(offer) {
  let text = offerSearchTexts.get(offer);
  if (text === undefined) {
    text = foldText(`${offer.title || ""} ${offer.brand || ""}`);
    offerSearchTexts.set(offer, text);
  }
  return text;
}

// De sorteerkeuze. Winkelvolgorde is de lijst zoals hij is. Hoogste korting: de badge aflopend, gemeten voor claim bij gelijk, zonder
// badge onderaan. Laagste prijs per eenheid: eerst kilo, dan liter, dan stuk (zoals het userscript), daarbinnen oplopend, zonder
// eenheid onderaan. Laagste ooit eerst: de trede van het prijslabel, daarbinnen op korting. Stabiel: bij gelijk blijft de winkelvolgorde.
const OFFER_UNIT_ORDER = { kg: 0, l: 1, stuk: 2 };
const OFFER_LABEL_ORDER = { lowest_ever: 0, lowest_12m: 1, lowest_6m: 2, lowest_seen: 3 };

function offerDiscountKey(offer) {
  const badge = offer.badge;
  if (!badge || typeof badge.percent !== "number") return [1, 0, 1];
  return [0, -badge.percent, { history: 0, dated: 1 }[badge.source] ?? 2];
}

// Beste eerst: wat nu op of onder de laagste prijs van de afgelopen twaalf maanden staat (prices.yearLow) en per eenheid niet
// duurder is dan een andere verpakking van hetzelfde product, op korting en dan op prijs per eenheid. Daarna de rest op korting,
// daarbinnen hoe weinig het boven de laagste van het jaar zit.
function offerBestKey(offer) {
  const low = offer.yearLow || {};
  const cheaper = offer.verdict && offer.verdict.cheaperPack;
  const percent = offer.badge && typeof offer.badge.percent === "number" ? offer.badge.percent : -1;
  const above = typeof low.above === "number" ? low.above : 999;
  const perUnit = offer.unitPricePer && typeof offer.unitPricePer.value === "number" ? offer.unitPricePer.value : 999;
  return [low.status === "lowest" && !cheaper ? 0 : 1, -percent, above, perUnit];
}

function offerSortKey(offer) {
  if (offersState.sort === "best") return offerBestKey(offer);
  if (offersState.sort === "discount") return offerDiscountKey(offer);
  if (offersState.sort === "unit") {
    const per = offer.unitPricePer;
    return per && typeof per.value === "number" ? [0, OFFER_UNIT_ORDER[per.unit] ?? 3, per.value] : [1, 3, 0];
  }
  if (offersState.sort === "lowest") {
    const kind = offer.priceLabel && offer.priceLabel.kind;
    return [OFFER_LABEL_ORDER[kind] ?? 4, ...offerDiscountKey(offer)];
  }
  return [0];
}

// Verpakkingsfamilies (prices.family): de aanbiedingen van hetzelfde product in zijn verpakkingen op een kaart. De kop van de groep
// is haar eerste aanbieding in de sorteervolgorde die niet per eenheid duurder is dan een andere verpakking, anders gewoon de
// eerste, en de groep staat op de plek van die kop. In winkelvolgorde blijft de groep bij haar eerste aanbieding staan.
function offerFamilies(sorted) {
  const byKey = new Map();
  sorted.forEach((offer, index) => {
    const key = offer.family && offer.family.key ? offer.family.key : `id:${offer.id}`;
    let group = byKey.get(key);
    if (!group) {
      group = { key, head: offer, offers: [], packs: (offer.family && offer.family.packs) || [], at: index };
      byKey.set(key, group);
    }
    group.offers.push(offer);
  });
  const groups = [...byKey.values()];
  if (offersState.sort === "store") return groups;
  groups.forEach((group) => {
    // De kop: de eerste aanbieding die door de filters komt en niet per eenheid duurder is dan een andere verpakking.
    const live = group.offers.filter((offer) => !offersDimmed(offer));
    const pool = live.length ? live : group.offers;
    const head = pool.find((offer) => !(offer.verdict && offer.verdict.cheaperPack)) || pool[0];
    group.head = head;
    group.at = sorted.indexOf(head);
    group.offers = [head, ...group.offers.filter((offer) => offer !== head)];
  });
  return groups.sort((a, b) => a.at - b.at);
}

// Het aantal kaarten in een lijst: een verpakkingsfamilie telt als een.
function offersCardCount(list) {
  return offerFamilies(list).length;
}

// De eenheden die in de aanbiedingen van de week voorkomen, in de vaste volgorde, voor de keuzelijst bij "Prijs per eenheid".
function offersUnitsInList(list) {
  return ["kg", "l", "stuk"].filter((unit) => list.some((offer) => offer.unitPricePer && offer.unitPricePer.unit === unit));
}

// De eenheid voor de keuzelijst: de onthouden eenheid als die voorkomt, of als er een grens in staat (die nooit stil van eenheid
// wisselt), anders de eerste die er is (of kg).
function offersUnitChoice(filters, units) {
  const unit = filters.maxUnitPrice && filters.maxUnitPrice.unit;
  if (units.includes(unit) || (unit && typeof filters.maxUnitPrice.value === "number")) return unit;
  return units[0] || "kg";
}

// "duurder per kilo dan 1000 g": de aanbieding is per eenheid duurder dan een andere verpakking van hetzelfde product.
function offerPackWarning(offer) {
  const pack = offer.verdict && offer.verdict.cheaperPack;
  if (!pack) return "";
  return t("offers.pack.pricier_than", { size: pack.unitSize || pack.title || "", unit: t({ kg: "offers.unit.kg", l: "offers.unit.l" }[(pack.unitPrice || {}).unit] || "offers.unit.stuk") });
}

// Is `pack` per eenheid duurder dan `other`? Met dezelfde marge als de server (prices.PACK_MARGIN, uit /api/offers als `packMargin`,
// anders twee procent): binnen de marge is het gelijk, en dan zegt de kaart niets.
function offerPackPricier(pack, other) {
  const margin = typeof offersState.packMargin === "number" ? offersState.packMargin : 0.02;
  if (!pack || !other || !pack.unitPrice || !other.unitPrice || pack.unitPrice.unit !== other.unitPrice.unit) return false;
  if (typeof pack.unitPrice.value !== "number" || typeof other.unitPrice.value !== "number") return false;
  return other.unitPrice.value * (1 + margin) < pack.unitPrice.value;
}

// De regels van de verpakkingen onder een kaart: maat, prijs, prijs per eenheid, een punt voor "in de aanbieding", de goedkoopste
// per eenheid vet. Een regel die per eenheid duurder is dan de goedkoopste krijgt de melding. Niets bij een verpakking.
function offerPackRows(offer) {
  const family = offer.family || {};
  const packs = family.packs || [];
  const note = family.unknownPacks ? `<small class="muted offer-packs__note">${escapeHtml(t("offers.pack.unknown"))}</small>` : "";
  if (packs.length < 2) return note;
  const cheapest = packs.find((pack) => pack.cheapest);
  const rows = packs
    .map((pack) => {
      const member = offerById(pack.productId);
      const pricier = cheapest && !pack.cheapest && offerPackPricier(pack, cheapest);
      const cls = ["offer-pack", pack.cheapest ? "offer-pack--cheapest" : "", pack.onOffer ? "offer-pack--offer" : "", member && offersDimmed(member) ? "offer-pack--dimmed" : ""].filter(Boolean).join(" ");
      const warning = pricier && pack.onOffer ? `<small class="offer-pack__warning">${escapeHtml(t("offers.pack.pricier_than", { size: cheapest.unitSize || "", unit: t({ kg: "offers.unit.kg", l: "offers.unit.l" }[cheapest.unitPrice.unit] || "offers.unit.stuk") }))}</small>` : "";
      return `<li class="${cls}" data-zoom="${escapeHtml(pack.productId)}">
        <span class="offer-pack__size">${pack.onOffer ? '<i class="offer-pack__dot" aria-hidden="true"></i>' : ""}${escapeHtml(pack.unitSize || "")}</span>
        <span class="offer-pack__price">${escapeHtml(formatPrice(pack.price))}</span>
        <span class="offer-pack__unit">${escapeHtml(offerPerUnitText(pack.unitPrice))}${pack.cheapest ? ` <b>${escapeHtml(t("offers.pack.cheapest"))}</b>` : ""}</span>
        ${warning}
      </li>`;
    })
    .join("");
  return `<ul class="offer-packs" aria-label="${escapeHtml(t("offers.pack.list"))}">${rows}</ul>${note}`;
}

function offersSorted(list) {
  if (offersState.sort === "store") return list;
  const keyed = list.map((offer, index) => ({ offer, index, key: offerSortKey(offer) }));
  keyed.sort((a, b) => {
    for (let at = 0; at < Math.max(a.key.length, b.key.length); at += 1) {
      const diff = (a.key[at] ?? 0) - (b.key[at] ?? 0);
      if (diff) return diff;
    }
    return a.index - b.index;
  });
  return keyed.map((item) => item.offer);
}

// Het label van een persoonlijke aanbieding: groen als ze geactiveerd is, geel als dat nog moet in de app van de winkel.
function offerPersonalBadge(offer) {
  if (!offer.personal) return "";
  const state = offer.activated === true ? "on" : offer.activated === false ? "off" : "";
  const text = t(state === "on" ? "offers.personal.badge_on" : state === "off" ? "offers.personal.badge_off" : "offers.personal.badge");
  return `<small class="offer-card__personal${state ? ` offer-card__personal--${state}` : ""}">${escapeHtml(text)}</small>`;
}

// De week van de aanbiedingen: die van het weekmenu, maar nooit een eerdere dan deze (staat het weekmenu op vorige week, dan deze week).
function offersWeekOffset() {
  return Math.max(0, state.weekOffset);
}

// De aanbiedingen lopen per week van maandag t/m zondag (de bonusweek van AH), ook als het weekmenu op een andere dag begint.
// Bij een weekmenu-week hoort de bonusweek waar haar middelste dag in valt: die overlapt het meest (za 7 t/m vr 13 nov: ma 9 t/m zo 15 nov).
function bonusWeekOf(planWeek) {
  return weekFrom(weekStartOf(new Date(`${planWeek.days[3]}T00:00:00`), 1));
}

function offersWeek() {
  return bonusWeekOf(getWeekBounds(offersWeekOffset()));
}

// De week begint nu op een andere dag (zie applyWeekStart). Hoort er daardoor een andere bonusweek bij, dan die opnieuw laden.
function offersWeekStartChanged() {
  if (offersState.weekStart && offersState.weekStart !== offersWeek().start) showOffers();
  else renderOffersWeek();
}

// Zolang niet bekend is op welke dag de week begint, wacht de pagina (showOffers). Is het niet binnen een paar seconden bekend,
// dan laadt hij toch, met maandag: een trage of kapotte Mealie-status mag de aanbiedingen niet tegenhouden.
const OFFERS_WEEK_START_WAIT = 3000;

function offersWeekStartKnown() {
  clearTimeout(offersState.weekStartTimer);
  offersState.weekStartTimer = 0;
  if (offersState.waitingWeek && offersTabActive()) showOffers();
}

function renderOffersWeek() {
  const offset = offersWeekOffset();
  const week = offersWeek();
  document.querySelectorAll(".offers-week").forEach((bar) => {
    bar.querySelector(".offers-week__range").textContent = week.label;
    bar.querySelector(".offers-week__offset").textContent = weekOffsetText(offset);
    bar.querySelector('[data-offers-week="-1"]').disabled = offset === 0;
    bar.querySelector("[data-offers-week-today]").hidden = offset === 0;
  });
}

function offersChangeWeek(step) {
  const offset = Math.max(0, offersWeekOffset() + step);
  if (offset === state.weekOffset) return;
  setPlanWeek(offset);
  showOffers();
  if (typeof routerSync === "function") routerSync({ replace: true }); // de week in het adres (app.js, weekParam)
}

// De winkels die op Aanbiedingen te kiezen zijn. In de prijsgeschiedenis zijn dat ze allemaal: daar staan ook prijzen uit
// een prijsarchief of van kassabonnen, van een winkel waar je geen account aan gekoppeld hebt.
function offersStores() {
  return OFFERS_STORES.filter((key) => offersHistoryActive() || storeWithoutLink(key) || state.linkedStores[key]);
}

function offersTabActive() {
  return Boolean(document.querySelector("#offers.is-active"));
}

function offersHistoryActive() {
  return Boolean(document.querySelector("#offers-history.is-active"));
}

// Aanbiedingen opent met de voorkeurssupermarkt, tot je zelf een winkel kiest; is die (nog) niet gekoppeld, dan met AH. Wacht
// een adres nog op een koppeling (router.pending), dan beslist dat adres. Staat de pagina niet open, dan laadt er niets: dat
// doet showOffers bij het openen.
function offersFollowPreferred() {
  if (offersState.chosen || (typeof router !== "undefined" && router.pending)) return;
  const store = defaultStoreOf(offersStores());
  if (store === offersState.store) return;
  if (offersTabActive()) {
    offersSwitchStore(store, { chosen: false });
    return;
  }
  offersState.store = store;
  offersState.courses = facetSelection();
  if (typeof offerHistoryStoreChanged === "function") offerHistoryStoreChanged();
}

// De winkelkeuze is het eerste uitklapmenu in de subtabbalk, zoals bij Winkels; met maar een winkel valt er niets te kiezen.
function renderOffersStore() {
  const menu = $("#offers-store-menu");
  if (!menu) return;
  const available = offersStores();
  if (!available.includes(offersState.store)) offersState.store = defaultStoreOf(available); // ontkoppeld
  offersFollowPreferred();
  menu.hidden = available.length < 2;
  $("#offers-store-name").textContent = storeDisplayName(offersState.store);
  $("#offers-store-list").innerHTML = available
    .map(
      (key) =>
        `<a class="subtab-menu__item${offersState.store === key ? " is-active" : ""}" data-store="${key}" href="${escapeHtml(offersPath(offersHistoryActive() ? "history" : "", { store: offersStoreParam(key) }))}" data-nav>${escapeHtml(storeDisplayName(key))}</a>`
    )
    .join("");
  if (typeof routerRetry === "function") routerRetry();
  // Wachtte de pagina op de koppeling van de voorkeurssupermarkt en is die nu bekend: alsnog laden (een adres dat erop wachtte,
  // deed dat hierboven al).
  if (offersState.waiting && preferredSupermarketKnown() && offersTabActive() && !(typeof router !== "undefined" && router.applying)) showOffers();
}

// `chosen`: de gebruiker koos de winkel zelf (menu of adres); anders is het de voorkeurssupermarkt (offersFollowPreferred).
function offersSwitchStore(store, { chosen = true } = {}) {
  offersState.chosen = chosen;
  offersState.store = offersStores().includes(store) ? store : "ah";
  offersState.courses = facetSelection();
  showOffers();
  if (typeof offerHistoryStoreChanged === "function") offerHistoryStoreChanged();
  if (typeof routerSync === "function") routerSync();
}

// De voorwaarden van een aanbieding: vanaf hoeveel stuks, wat een stuk dan kost en tot wanneer ze geldt.
function offerConditionsText(offer) {
  const parts = [];
  // Moet de aanbieding nog beginnen, en dat pas na de maandag van de gekozen week (Jumbo wisselt op woensdag), dan staat erbij vanaf wanneer.
  const from = offer.validFrom ? new Date(`${String(offer.validFrom).slice(0, 10)}T12:00:00`) : null;
  const startsLater = offer.validity === "upcoming" && offersState.weekStart && String(offer.validFrom).slice(0, 10) > offersState.weekStart;
  if (from && !Number.isNaN(from.getTime()) && startsLater) {
    parts.push(t("offers.valid_from", { date: `${weekdayShort(from)} ${from.getDate()} ${monthShort(from)}` }));
  }
  if (offer.minQuantity > 1) parts.push(t("offers.min_quantity", { count: offer.minQuantity }));
  if (offer.unitPrice && offer.mechanic !== "fixed" && offer.unitPrice !== offer.price) {
    parts.push(t("offers.unit_price", { price: formatPrice(offer.unitPrice) }));
  }
  const until = offer.validUntil ? new Date(`${String(offer.validUntil).slice(0, 10)}T12:00:00`) : null;
  if (until && !Number.isNaN(until.getTime())) {
    parts.push(t("offers.valid_until", { date: until.toLocaleDateString(I18N.locale(), { day: "numeric", month: "short" }) }));
  }
  return parts.join(" \u00b7 ");
}

// De prijs per kilo, liter of stuk ("€ 5,00/kg"); `unit` is kg, l of stuk.
function offerPerUnitText(perUnit) {
  if (!perUnit || typeof perUnit.value !== "number") return "";
  const unit = { kg: "offers.unit.kg", l: "offers.unit.l" }[perUnit.unit] || "offers.unit.stuk";
  return t("offers.per_unit", { price: formatPrice(perUnit.value), unit: t(unit) });
}

// De chips onder de prijs (#178): komt de aanbieding vaak terug, en is een andere verpakking per eenheid goedkoper. Het oordeel zelf
// (echt voordelig, klein voordeel, niet goedkoper) zit in de badge op het plaatje. Zie prices.annotate.
// De laagste prijs van het afgelopen jaar (prices.yearLow): groen als de prijs van nu die is, anders hoeveel erboven en wanneer die
// laagste het laatst gold. Niets zonder een jaar aan prijzen.
function offerYearLowLine(offer) {
  const low = offer.yearLow;
  if (!low || !low.status || low.status === "unknown") return null;
  if (low.status === "lowest") {
    if (offer.priceLabel && offer.priceLabel.kind === "lowest_ever") return null; // "laagste prijs ooit" zegt dit al, en meer
    return { cls: "verdict verdict--year-low", text: t("offers.label.year_low"), title: t("offers.label.year_low_title", { month: offerMonthText(low.month, true) }) };
  }
  return {
    cls: "verdict verdict--year-above",
    text: t("offers.label.year_above", { amount: formatPrice(low.above), month: offerMonthText(low.month) }),
    title: t("offers.label.year_above_title", { price: formatPrice(low.price), month: offerMonthText(low.month, true) }),
  };
}

function offerVerdictLines(offer) {
  const verdict = offer.verdict;
  if (!verdict) return [];
  const lines = [];
  // Een gewone prijs van meer dan een jaar oud (judged false) geeft geen oordeel, maar de app toont wel wat ze nog weet. Noemt de
  // aanbieding een van-prijs, dan staat de gestippelde badge van de winkel erboven (prices._verdict_of) en deze regel eronder.
  if (verdict.regular && verdict.regular.judged === false) {
    lines.push({ cls: "verdict verdict--regular-old", text: t("offers.verdict.regular_old", offerRegularSourceParams(verdict.regular)) });
  }
  const yearLow = offerYearLowLine(offer);
  if (yearLow) lines.push(yearLow);
  if (verdict.often) {
    lines.push({ cls: "verdict verdict--often", text: t("offers.label.often", { count: verdict.timesThisYear }), title: t("offers.verdict.often", { count: verdict.timesThisYear }) });
  }
  const pack = verdict.cheaperPack;
  if (pack && pack.unitPrice) {
    lines.push({
      cls: "verdict verdict--pack",
      text: t("offers.verdict.cheaper_pack", { title: [pack.title, pack.unitSize].filter(Boolean).join(" "), price: offerPerUnitText(pack.unitPrice) }),
    });
  }
  return lines;
}

// De waarden voor de tekst over een gewone prijs met herkomst: de prijs, de bron (bestelling, kassabon ...) en de dag.
function offerRegularSourceParams(regular) {
  return { price: formatPrice(regular.price), source: t(`offers.regular.source.${regular.source}`), date: offerDateText(regular.day) };
}

// De uitleg bij de badge: het oordeel, de gewone prijs waarmee vergeleken is (de laagste van 30 dagen, of met bron en datum), en de
// claim van de winkel als die hoger is. Kent de app geen gewone prijs, dan is het getal de claim van de winkel en zegt de uitleg dat,
// en is de bekende prijs te oud voor een oordeel, dan zegt ze dat. Kent ze wel een, maar is de
// prijs ervoor van de winkel lager (badge.known, prices._stated_is_stricter), dan telt de winkel en noemt de uitleg de hogere prijs
// met zijn bron en datum. Een regel van een aankoop heeft geen oordeel, alleen { badge: { percent, source } }: dan het percentage met
// het oordeel dat bij dat getal hoort, zonder de vergelijkingsprijs en zonder "30 dagen" (die gewone prijs kan tot een jaar ouder
// zijn dan de aankoop).
function offerBadgeTitle(offer) {
  const badge = offer.badge;
  const verdict = offer.verdict || { kind: badge.percent >= 20 ? "good" : badge.percent >= 1 ? "small" : "none" };
  // Alleen de claim van de winkel, en die niet opgepompt: dan zegt de uitleg dat de app geen (lagere) gewone prijs kent.
  if (badge.source === "store" && !badge.inflated) {
    if (badge.known) return t("offers.badge.title_store_lower", { percent: badge.percent, ...offerRegularSourceParams(badge.known) });
    // De bekende gewone prijs is ouder dan een jaar: de regel "Te oud voor een oordeel" staat eronder met prijs en datum.
    if (offer.verdict && offer.verdict.regular && offer.verdict.regular.judged === false) return t("offers.badge.title_store_old", { percent: badge.percent });
    return t("offers.badge.title_store", { percent: badge.percent });
  }
  // Een gewone prijs met bron en datum (dated): de prijs en zijn datum staan er zelf bij. Is hij ouder dan 30 dagen (niet fresh), of
  // is het een regel van een aankoop, dan zegt de uitleg niet "de laatste 30 dagen" maar "de gewone prijs" of "de laatst bekende".
  const sourced = badge.source === "dated" && Boolean(badge.regular);
  const windowless = !offer.verdict || (sourced && badge.regular.fresh !== true);
  const kinds = windowless
    ? { good: "offers.verdict.good_dated", small: "offers.verdict.small_dated", none: "offers.verdict.none_dated" }
    : { good: "offers.verdict.good", small: "offers.verdict.small", none: "offers.verdict.none" };
  const kind = kinds[verdict.kind];
  const parts = [kind ? t(kind, { percent: badge.percent }) : ""];
  if (sourced) parts.push(t("offers.verdict.reference_dated", offerRegularSourceParams(badge.regular)));
  else if (typeof verdict.lowestRegular === "number") parts.push(t("offers.verdict.reference", { price: formatPrice(verdict.lowestRegular) }));
  if (badge.inflated && typeof offer.priceBefore === "number") {
    parts.push(t(windowless ? "offers.verdict.inflated_dated" : "offers.verdict.inflated", { before: formatPrice(offer.priceBefore), price: formatPrice(verdict.lowestRegular) }));
  }
  return parts.filter(Boolean).join(" ");
}

// De kortingsbadge op het plaatje, naar het oordeel (sinds 4.8.0; daarvoor de vijf kleuren van het userscript): good (echt
// voordelig, 20% of meer), small (een klein voordeel) en none: de winkel noemt het een actie, maar het is niet goedkoper dan de
// gewone prijs, en dan staat er "Geen korting" in plaats van "0%". Met een stippelrand als het getal de claim van de winkel is in
// plaats van een gemeten verschil; niets als er geen oordeel is. Het oordeel komt van de server (prices.annotate); een regel van een
// aankoop heeft alleen { percent, source }, dan volgt het uit het getal zoals in offerBadgeTitle. `extraClass`
// "offer-badge--inline" zet hem in de tekst (een regel van een aankoop) in plaats van op een plaatje.
function offerBadge(offer, extraClass = "") {
  const badge = offer.badge;
  if (!badge || typeof badge.percent !== "number") return "";
  const verdict = offer.verdict && ["good", "small", "none"].includes(offer.verdict.kind) ? offer.verdict.kind : "";
  const kind = verdict || (badge.percent >= 20 ? "good" : badge.percent >= 1 ? "small" : "none");
  const cls = `offer-badge offer-badge--${kind}${badge.source === "store" || badge.source === "dated" ? " offer-badge--store" : ""}${extraClass ? ` ${extraClass}` : ""}`;
  const text = badge.percent > 0 ? `-${badge.percent}%` : t("offers.badge.none");
  return `<span class="${cls}" title="${escapeHtml(offerBadgeTitle(offer))}">${escapeHtml(text)}</span>`;
}

// "mei" of "mei 2025": de maand uit "YYYY-MM", met het jaar erbij als het niet dit jaar is (of altijd, voor een tooltip).
function offerMonthText(month, withYear = false) {
  const date = new Date(`${month}-15T12:00:00`);
  if (Number.isNaN(date.getTime())) return month;
  const name = monthShort(date);
  return !withYear && date.getFullYear() === new Date().getFullYear() ? name : `${name} ${date.getFullYear()}`;
}

function offerDateText(day) {
  const date = new Date(`${String(day).slice(0, 10)}T12:00:00`);
  return Number.isNaN(date.getTime()) ? String(day) : `${date.getDate()} ${monthShort(date)} ${date.getFullYear()}`;
}

// Het prijslabel uit de geschiedenis (prices.price_label): groen voor de laagste prijs ooit, in 12 of in 6 maanden, grijs voor
// "laagste sinds we meten" en "was al eens lager".
function offerPriceLabel(offer) {
  const label = offer.priceLabel;
  if (!label || !label.kind) return null;
  const green = "offer-label offer-label--green";
  const grey = "offer-label offer-label--grey";
  // Met een jaar aan prijzen uit alle bronnen (yearLow: ook aankopen en folderacties) staat het oordeel over het jaar al in die
  // regel. "Laagste in 12 mnd" ernaast zegt hetzelfde twee keer, en naast "boven de laagste" spreekt een groen label haar tegen.
  const year = offer.yearLow && offer.yearLow.status && offer.yearLow.status !== "unknown" ? offer.yearLow.status : null;
  if (label.kind === "lowest_ever") return year === "above" ? null : { cls: green, text: t("offers.label.lowest_ever"), title: "" };
  if (label.kind === "lowest_12m") return year ? null : { cls: green, text: t("offers.label.lowest_12m"), title: "" };
  if (label.kind === "lowest_6m") return year ? null : { cls: green, text: t("offers.label.lowest_6m"), title: "" };
  if (label.kind === "lowest_seen") {
    return { cls: grey, text: t("offers.label.lowest_seen", { month: offerMonthText(label.month) }), title: t("offers.label.lowest_seen_title", { date: offerDateText(label.coveredSince) }) };
  }
  if (label.kind === "lower_before") {
    // Met een jaar aan prijzen zegt de regel van yearLow het preciezer dan "was al eens lager in 2010".
    if (offer.yearLow && offer.yearLow.status && offer.yearLow.status !== "unknown") return null;
    const params = { price: formatPrice(label.price), month: offerMonthText(label.month) };
    return { cls: grey, text: t("offers.label.lower_before", params), title: t("offers.label.lower_before_title", { ...params, month: offerMonthText(label.month, true) }) };
  }
  return null;
}

function offerPriceLabelHtml(offer) {
  const label = offerPriceLabel(offer);
  return label ? `<span class="${label.cls}"${label.title ? ` title="${escapeHtml(label.title)}"` : ""}>${escapeHtml(label.text)}</span>` : "";
}

// Een aanbieding in je mandje met een knop (sinds 4.13.0), bij een winkel zonder min, aantal en plus (offerCartSlot). Alleen bij een winkel met een mandje die gekoppeld is, en alleen bij een echt
// product van de webwinkel: de Bonus Box als geheel (bonusbox-...) en een folderregel zonder product hebben geen productnummer
// dat het mandje kent. Albert Heijn en Crisp kennen alleen nummers.
function offerStoreLinked(store) {
  return store === "ah" ? state.ahConnected === true : Boolean(state.linkedStores?.[store]);
}

// Het productnummer zoals het mandje van de winkel het kent, of "" als de aanbieding er geen heeft. Albert Heijn schrijft een
// product op de site als wi123456; het mandje wil alleen het getal.
function offerCartId(store, offer) {
  const id = String(offer?.id ?? "").trim();
  if (!id || id.startsWith("bonusbox-")) return "";
  if (store === "ah") return /^(?:wi)?\d+$/.test(id) ? id.replace(/^wi/, "") : "";
  if (store === "crisp") return /^\d+$/.test(id) ? id : "";
  return id;
}

function offerCartable(store, offer, linked = offerStoreLinked(store)) {
  return Object.hasOwn(STORES, store) && linked && Boolean(offerCartId(store, offer));
}

// Zoveel gaan er in het mandje: het aantal dat de actie vraagt (2 voor 3 euro: twee), anders één.
function offerCartMinimum(offer) {
  const min = Number(offer?.minQuantity);
  return Number.isInteger(min) && min > 1 && min <= 12 ? min : 1;
}

function offerCartButton(offer, className = "") {
  if (!offerCartable(offersState.store, offer)) return "";
  const label = escapeHtml(t("offers.cart.add", { store: storeDisplayName(offersState.store) }));
  return `<button class="icon-button${className ? ` ${className}` : ""}" type="button" data-offer-cart="${escapeHtml(offer.id)}" title="${label}" aria-label="${label}">${mdiIcon(MDI_CART_PLUS)}</button>`;
}

// Zet de aanbieding in het mandje van de winkel (nooit een bestelling) en meldt het met een toast. De route is die van de
// controlelijst (/api/<winkel>/cart) met het product-id erbij, dus zonder zoeken; zonder `remember`, want dit is geen keuze bij een
// ingrediënt.
async function addOfferToCart(button) {
  const store = offersState.store;
  const offer = offerById(button.dataset.offerCart);
  if (!offer || !offerCartable(store, offer)) return;
  const quantity = offerCartMinimum(offer);
  setBusy(button, true);
  try {
    const data = await jsonFetch(`/api/${STORES[store].api}/cart`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [{ query: offer.title, productId: offerCartId(store, offer), quantity, title: offer.title, price: offer.price || 0, unitSize: offer.unitSize || null }],
      }),
    });
    if (!data.added) throw new Error(t("offers.cart.failed", { store: storeDisplayName(store) }));
    const added = tn("offers.cart.added", quantity, { title: offer.title, store: storeDisplayName(store) });
    const amend = store === "jumbo" ? jumboAmendNote(data.cart?.amendOrderId) : ""; // in een open Jumbo-bestelling (#367)
    toast(amend ? `${added} ${amend}` : added);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

// Het mandje bij een aanbieding: waar de winkel een exact aantal kent, min, aantal en plus (offers_cart.js). Jumbo kent dat
// niet en houdt de knop die de aanbieding erin zet.
function offerCartSlot(offer, className = "") {
  return offerCartAvailable(offersState.store) ? offerCartControl(offer) : offerCartButton(offer, className);
}

// De titel van een aanbieding: de link naar haar prijsgeschiedenis. Naar de winkel gaat het winkelicoon (offerStoreLink).
function offerTitleLink(offer) {
  return `<a class="offer-card__link" href="${escapeHtml(priceHistoryPath(offersState.store, offer.title, offer.id))}" data-route><strong>${escapeHtml(offer.title)}</strong></a>`;
}

// Het winkelicoon: de aanbieding bij de winkel zelf, in een nieuw tabblad. Zonder adres van de winkel geen icoon.
function offerStoreLink(offer) {
  if (!safeUrl(offer.url)) return "";
  const label = escapeHtml(t("offers.history.open", { store: storeDisplayName(offersState.store) }));
  return `<a class="icon-button offer-card__store" href="${escapeHtml(safeUrl(offer.url))}" target="_blank" rel="noopener noreferrer" title="${label}" aria-label="${label}">${mdiIcon(MDI_STORE)}</a>`;
}

// Prijs volgen (watched.js): de app bewaart dan elke nacht de gewone prijs, de maat, de verpakking en de afbeelding, ook als de
// actie voorbij is. Alleen bij een echt product (watchedFollowableId). Als icoon op de kaart en in de rij, als tekstknop in het venster
// (`text`). Een gevolgd product heeft aria-pressed="true".
function offerWatchButton(offer, { text = false, className = "" } = {}) {
  if (typeof watchedFollowableId !== "function" || !watchedFollowableId(offersState.store, offer.id)) return "";
  const on = watchedIs(offersState.store, watchedFollowableId(offersState.store, offer.id));
  const label = escapeHtml(t(on ? "watched.card.unfollow" : "watched.follow_price"));
  const attrs = `type="button" data-offer-watch="${escapeHtml(offer.id)}" aria-pressed="${on}"`;
  if (text) return `<p class="ohc-watch">${on ? `${watchedBadge()} ` : ""}<button class="link-button" ${attrs}>${label}</button></p>`;
  return `<button class="icon-button offer-watch${on ? " is-watched" : ""}${className ? ` ${className}` : ""}" ${attrs} title="${label}" aria-label="${label}">${mdiIcon(MDI_EYE)}</button>`;
}

// Na volgen of loslaten: elke knop van deze aanbieding (kaart, rij en venster) krijgt de nieuwe stand.
function offerWatchSync(offer) {
  for (const button of document.querySelectorAll("[data-offer-watch]")) {
    if (button.dataset.offerWatch !== String(offer.id)) continue;
    const holder = button.closest(".ohc-watch");
    if (holder) holder.outerHTML = offerWatchButton(offer, { text: true });
    else button.outerHTML = offerWatchButton(offer, { className: [...button.classList].filter((cls) => cls !== "icon-button" && cls !== "offer-watch" && cls !== "is-watched").join(" ") });
  }
}

async function offerToggleWatch(button) {
  const offer = offerById(button.dataset.offerWatch);
  if (!offer) return;
  button.disabled = true;
  try {
    await watchedToggle(offersState.store, offer.id, { title: offer.title, brand: offer.brand, unitSize: offer.unitSize, image: offer.image, url: offer.url });
    offerWatchSync(offer);
  } catch (error) {
    button.disabled = false;
    toast(error.message, "error");
  }
}

// De rij onderaan de kaart: Vergelijk verpakkingen (een knop), Prijsgeschiedenis en de winkel (twee links) als icoonknoppen rechts,
// zoals in de compacte rij (sinds 4.8.0; daarvoor twee onderstreepte links op elke kaart). De tekst staat in aria-label en title.
function offerCardFoot(offer) {
  // Vergelijk verpakkingen zoekt bij de winkel; bij een winkel met alleen aanbiedingen (Lidl, Aldi) kan dat niet.
  const compareLabel = escapeHtml(t("offers.compare.open"));
  const historyLabel = escapeHtml(t("offers.card.history"));
  const compare = offer.unitPricePer && !offersOnlyStore(offersState.store)
    ? `<button class="icon-button offer-card__compare" type="button" data-compare="${escapeHtml(offer.id)}" title="${compareLabel}" aria-label="${compareLabel}">${mdiIcon(MDI_COMPARE_HORIZONTAL)}</button>`
    : "";
  const history = `<a class="icon-button offer-card__history" href="${escapeHtml(priceHistoryPath(offersState.store, offer.title, offer.id))}" data-route title="${historyLabel}" aria-label="${historyLabel}">${mdiIcon(MDI_CHART_LINE)}</a>`;
  return `<div class="offer-card__foot">${offerCartSlot(offer, "offer-card__cart")}${compare}${offerWatchButton(offer)}${history}${offerStoreLink(offer)}</div>`;
}

// Het plaatje van een aanbieding met de badge en het prijslabel erop (of kaal, in de compacte rij). Zonder plaatje een leeg vlak
// van dezelfde hoogte. De link naar de prijsgeschiedenis zit alleen om het plaatje (de titel is de link voor schermlezers), de badge en het
// label staan ernaast, zodat een schermlezer ze wel leest. `withLabel` false: de kaart zet het prijslabel bij de andere inzichten
// onder de prijs (sinds 4.8.0), alleen de badge staat dan op het plaatje.
function offerThumb(offer, extraClass = "", bare = false, withLabel = true) {
  const image = offer.image ? `<img src="${escapeHtml(storeImage(offer.image))}" alt="" loading="lazy" data-hide-on-error>` : mdiIcon(MDI_IMAGE_OUTLINE, "mdi offer-card__thumb-icon");
  const overlay = bare ? "" : `${offerBadge(offer)}${withLabel ? offerPriceLabelHtml(offer) : ""}`;
  const link = `<a class="offer-card__thumb-link" href="${escapeHtml(priceHistoryPath(offersState.store, offer.title, offer.id))}" data-route tabindex="-1" aria-hidden="true">${image}</a>`;
  return `<div class="offer-card__thumb${offer.image ? "" : " offer-card__thumb--empty"}${extraClass ? ` ${extraClass}` : ""}" data-zoom="${escapeHtml(offer.id)}">${link}${overlay}</div>`;
}

// De prijs op de kaart: wat een stuk met de actie kost, met daarnaast doorgestreept de laagste gewone prijs van 30 dagen als die uit
// een verse meting of aankoop komt (badge history), anders de "van"-prijs van de winkel. Een oudere prijs staat hier niet: zonder zijn
// datum zou hij er als de prijs van nu uitzien. Bij een actie met een minimumaantal noemt AH geen prijs ervoor maar de gewone prijs
// als prijs (prices._stated_regular): die is dan de "van"-prijs. Zelfde regel in de kop van de popup (offerHistoryHead).
function offerPriceHtml(offer) {
  const now = typeof offer.unitPrice === "number" && offer.unitPrice > 0 ? offer.unitPrice : offer.price;
  if (!now) return "";
  const verdict = offer.verdict || {};
  const stated = typeof offer.priceBefore === "number" ? offer.priceBefore : typeof offer.price === "number" && offer.price > now ? offer.price : null;
  const fresh = offer.badge && offer.badge.source === "history" && typeof verdict.lowestRegular === "number";
  const before = fresh ? verdict.lowestRegular : stated;
  const was = before && before > now + 0.005 ? ` <s>${escapeHtml(formatPrice(before))}</s>` : "";
  return `<small class="product-card__price">${escapeHtml(formatPrice(now))}${was}</small>`;
}

function offerProductCard(offer) {
  const meta = [offer.brand, offer.unitSize].filter(Boolean).join(" · ");
  const title = offerTitleLink(offer);
  const perUnit = offerPerUnitText(offer.unitPricePer);
  const conditions = offerConditionsText(offer);
  // De inzichten in één rij onder de prijs: het prijslabel (laagste ooit, in 12 maanden ...) en de chips van het oordeel.
  const insights = offerPriceLabelHtml(offer) + offerVerdictLines(offer)
    .map((line) => `<small class="${line.cls}"${line.title ? ` title="${escapeHtml(line.title)}"` : ""}>${escapeHtml(line.text)}</small>`)
    .join("");
  const chips = insights ? `<div class="offer-insights">${insights}</div>` : "";
  return `
    <article class="product-card offer-card" data-offer="${escapeHtml(offer.id)}" tabindex="0">
      ${offerThumb(offer, "", false, false)}
      <div class="offer-card__body">
        ${title}
        ${meta ? `<small>${escapeHtml(meta)}</small>` : ""}
        ${offer.promoLabel ? `<small class="bonus">${escapeHtml(offer.promoLabel)}</small>` : ""}
        ${offerPersonalBadge(offer)}
        ${conditions ? `<small>${escapeHtml(conditions)}</small>` : ""}
        ${offerPriceHtml(offer)}
        ${perUnit ? `<small class="offer-card__per-unit">${escapeHtml(perUnit)}</small>` : ""}
        ${chips}
        ${offerPackRows(offer)}
      </div>
      ${offerCardFoot(offer)}
    </article>`;
}

// De compacte weergave: één regel per aanbieding, met de badge als eigen kolom, de titel met inhoud en actie, de prijs, de prijs per
// eenheid, het prijslabel (of de chip "n× dit jaar") en drie iconen voor Vergelijk verpakkingen, Prijsgeschiedenis en de winkel.
function offerProductRow(offer) {
  const title = offerTitleLink(offer);
  const promo = offer.promoLabel ? `<b class="offer-row__promo">${escapeHtml(offer.promoLabel)}</b>` : "";
  const meta = [offer.unitSize ? escapeHtml(offer.unitSize) : "", promo].filter(Boolean).join(" · ");
  const perUnit = offerPerUnitText(offer.unitPricePer);
  const label = offerPriceLabel(offer);
  const often = offerVerdictLines(offer).find((line) => line.cls.includes("verdict--often"));
  const warning = offerPackWarning(offer);
  const history = warning
    ? `<small class="verdict verdict--pack">${escapeHtml(warning)}</small>`
    : label
    ? `<span class="${label.cls}"${label.title ? ` title="${escapeHtml(label.title)}"` : ""}>${escapeHtml(label.text)}</span>`
    : often ? `<small class="${often.cls}" title="${escapeHtml(often.title)}">${escapeHtml(often.text)}</small>` : "";
  const compare = offer.unitPricePer && !offersOnlyStore(offersState.store)
    ? `<button class="icon-button" type="button" data-compare="${escapeHtml(offer.id)}" title="${escapeHtml(t("offers.compare.open"))}" aria-label="${escapeHtml(t("offers.compare.open"))}">${mdiIcon(MDI_COMPARE_HORIZONTAL)}</button>`
    : "";
  const chart = `<a class="icon-button" href="${escapeHtml(priceHistoryPath(offersState.store, offer.title, offer.id))}" data-route title="${escapeHtml(t("offers.card.history"))}" aria-label="${escapeHtml(t("offers.card.history"))}">${mdiIcon(MDI_CHART_LINE)}</a>`;
  return `
    <article class="product-card offer-row" data-offer="${escapeHtml(offer.id)}" tabindex="0">
      ${offerThumb(offer, "offer-row__thumb", true)}
      <span class="offer-row__badge">${offerBadge(offer)}</span>
      <div class="offer-row__product">${title}${meta ? `<small>${meta}</small>` : ""}${offerPersonalBadge(offer)}</div>
      <span class="offer-row__price">${offerPriceHtml(offer)}</span>
      <small class="offer-row__unit">${escapeHtml(perUnit)}</small>
      <span class="offer-row__history">${history}</span>
      <div class="offer-row__links">${offerCartSlot(offer)}${compare}${offerWatchButton(offer)}${chart}${offerStoreLink(offer)}</div>
    </article>`;
}

function offerRowHead() {
  const cells = ["", t("offers.row.discount"), t("offers.row.product"), t("offers.row.price"), t("offers.row.unit"), t("offers.row.history"), ""];
  return `<div class="offer-row offer-row--head" aria-hidden="true">${cells.map((cell) => `<span>${escapeHtml(cell)}</span>`).join("")}</div>`;
}

// ---- De popup met de prijsgeschiedenis: met een muis bij het aanwijzen van een kaart (na een korte pauze, zoals de hovers bij de
// aankopen in popover.js), zonder muis opent een tik op het plaatje hetzelfde als venster. De inhoud is de prijsgeschiedenis
// van offers_history.js (kop, kerncijfers, grafiek met de periodeknoppen, de laatste aankopen) plus een link naar de volledige
// pagina. Het product komt per product van /api/prices/history?product=..., een keer, en blijft in het geheugen van de pagina.
// Bij een verpakkingsfamilie wissel je met knoppen van verpakking zonder de popup te sluiten.

const OFFER_POPUP_WIDTH = 640;
const OFFER_POPUP_MIN_SCREEN = 860; // smaller: geen popup bij hover, wel het venster bij een tik (het breekpunt van het menu links)
const OFFER_POPUP_PURCHASES = 8;
// Hoe lang de muis op een kaart moet staan voor de popup komt, en hoe lang als er al een popup open is (dan verspringt hij). Kort:
// de muis gaat door de popup heen, dus een popup die te vroeg komt zit niet in de weg. Met het toetsenbord blijft POPOVER_DELAY.
const OFFER_POPUP_DELAY = 100;
const OFFER_POPUP_SWITCH = 40;
const offerZoomCache = new Map(); // winkel|id -> belofte van het product uit /api/prices/history
const offerPopupProducts = new Map(); // winkel:id -> het geladen product, voor de periodeknoppen (offers_history.js)
// `ranges`: de periodekeuze van de grafiek per product, binnen deze popup (de pagina Prijsgeschiedenis heeft haar eigen).
// `quiet`: de kaart die de focus terugkreeg van Escape; zolang de focus in die kaart blijft, gaat de popup niet opnieuw open.
// `byKeyboard`: de wachtende popup komt van een focus, niet van de muis (de scroll die een focus geeft annuleert hem dan niet).
const offerPopup = { timer: 0, hideTimer: 0, id: "", anchor: null, ranges: {}, quiet: null, byKeyboard: false };

function offerZoomFinePointer() {
  return window.matchMedia("(hover: hover) and (pointer: fine)").matches;
}

function offerPopupAllowed() {
  return offerZoomFinePointer() && window.innerWidth >= OFFER_POPUP_MIN_SCREEN;
}

async function loadOfferZoomHistory(store, id) {
  const key = `${store}|${id}`;
  if (!offerZoomCache.has(key)) {
    offerZoomCache.set(
      key,
      jsonFetch(`/api/prices/history?store=${encodeURIComponent(store)}&product=${encodeURIComponent(id)}`)
        .then((data) => (data.products && data.products[0]) || null)
        .then((product) => {
          if (product) offerPopupProducts.set(`${store}:${id}`, product);
          return product;
        })
        .catch(() => {
          offerZoomCache.delete(key); // de volgende hover probeert het opnieuw
          return false; // de popup is een extraatje: zonder geschiedenis blijft de kop staan, met een regel erbij
        })
    );
  }
  return offerZoomCache.get(key);
}

// Het geladen product van een popup, voor de periodeknoppen van de grafiek (offers_history.js zoekt hier als de klik in de popup valt).
function offerPopupProduct(key) {
  return offerPopupProducts.get(key) || null;
}

// De aanbieding als product voor de kop van de popup, zolang de geschiedenis nog laadt.
function offerAsProduct(store, offer) {
  return {
    store, productId: String(offer.id), title: offer.title || "", brand: offer.brand || "", unitSize: offer.unitSize || "", image: offer.image || "",
    url: offer.url || "", onOfferNow: true, episodes: [], purchases: [], observed: [], lineOffers: [], savedImages: [],
  };
}

// De inhoud van de popup en van het venster: de kop van de prijsgeschiedenis (compact), de verpakkingen als knoppen bij een familie,
// de kerncijfers, de grafiek met haar legenda en de laatste aankopen, en de link naar de volledige prijsgeschiedenis. Zonder product (nog aan het
// laden, of mislukt) alleen de kop en een laadregel.
// `preview` (de popup bij een muis): alleen om naar te kijken, want de muis gaat door de popup heen. Dan geen verpakkingsknoppen,
// periodeknoppen of links; het venster op een aanraakscherm houdt ze.
function offerPopupHtml(offer, product, packs, activeId = null, { preview = false } = {}) {
  const store = offersState.store;
  // Zonder verpakkingsknoppen zegt de kop welke verpakking dit is, ook als de prijsgeschiedenis er geen noemt.
  const shown = product ? { ...product, unitSize: product.unitSize || offer.unitSize || "" } : offerAsProduct(store, offer);
  // Twee verpakkingen met dezelfde maat (twee keer "3 stuks") krijgen de prijs erbij, anders alleen de maat.
  const sizesRepeat = packs.some((pack) => packs.filter((other) => other.unitSize === pack.unitSize).length > 1);
  const buttonText = (pack) => `${pack.unitSize || pack.productId}${sizesRepeat && typeof pack.price === "number" ? ` \u00b7 ${formatPrice(pack.price)}` : ""}`;
  const buttons = !preview && packs.length > 1
    ? `<div class="offer-popup__packs" role="group" aria-label="${escapeHtml(t("offers.popup.packs"))}">${packs
        .map((pack) => `<button type="button" class="offer-chip offer-chip--small${String(pack.productId) === String(activeId) ? " is-active" : ""}" data-popup-pack="${escapeHtml(pack.productId)}" aria-pressed="${String(pack.productId) === String(activeId)}">${escapeHtml(buttonText(pack))}</button>`)
        .join("")}</div>`
    : "";
  // `product`: het product uit de prijsgeschiedenis, null zolang het laadt, false als het laden mislukte.
  const body = product
    ? `${offerHistoryStats(product)}${offerHistoryChartBlock(product, { width: OFFER_POPUP_WIDTH - 32, ranges: offerPopup.ranges, buttons: !preview })}${offerHistoryLegend(product)}${offerHistoryPurchasesTable(product, { limit: OFFER_POPUP_PURCHASES })}`
    : `<p class="muted offer-popup__loading">${escapeHtml(t(product === false ? "offers.popup.none" : "offers.popup.loading"))}</p>`;
  return `<div class="offer-popup__inner">
      ${offerHistoryHead(shown, { compact: true, offer, links: !preview })}
      ${offer.badge ? `<p class="muted offer-popup__verdict">${escapeHtml(offerBadgeTitle(offer))}</p>` : ""}
      ${buttons}
      ${preview ? "" : offerWatchButton(offer, { text: true })}
      ${body}
      ${preview ? "" : `<p class="offer-popup__foot"><a href="${escapeHtml(priceHistoryPath(store, shown.title, shown.productId))}" data-route>${escapeHtml(t("offers.popup.full_history"))}</a></p>`}
    </div>`;
}

function offerById(id) {
  return offersState.offers.find((offer) => String(offer.id) === String(id)) || null;
}

// De verpakkingen van de familie van een aanbieding, voor de knoppen in de popup; een product van een verpakking dat zelf geen
// aanbieding is (de 1000 g tegen gewone prijs) krijgt een kale aanbieding uit de familieregel.
function offerPopupPacks(offer) {
  return (offer.family && offer.family.packs) || [];
}

function offerForPack(offer, packId) {
  const found = offerById(packId);
  if (found) return found;
  const pack = offerPopupPacks(offer).find((item) => String(item.productId) === String(packId));
  // Een verpakking die zelf geen aanbieding is: de prijs van de verpakking, zonder de actietekst, de oude prijs en de Bonus Box van de aanbieding.
  return pack
    ? { ...offer, id: pack.productId, unitSize: pack.unitSize, price: pack.price, title: pack.title || offer.title, priceBefore: null, promoLabel: "", personal: false, activated: null }
    : offer;
}

function hideOfferPopup() {
  const box = $("#offer-popup");
  if (box.hidden && !offerPopup.timer) return; // bij elke scroll: niets te doen als de popup al dicht is
  clearTimeout(offerPopup.timer);
  clearTimeout(offerPopup.hideTimer);
  offerPopup.timer = 0;
  offerPopup.hideTimer = 0;
  offerPopup.id = "";
  offerPopup.anchor = null;
  box.hidden = true;
  box.innerHTML = "";
}

// Eerst op volle breedte meten (de hoogte hangt van de breedte af), dan de plek en de breedte zetten en bij een smallere popup
// de hoogte nog een keer meten voor de plek binnen de onderrand.
function placeOfferPopup(box, anchor) {
  const rect = anchor.getBoundingClientRect();
  const viewport = { width: window.innerWidth, height: window.innerHeight };
  box.style.width = "";
  let spot = offerPopupPlace(rect, { width: box.offsetWidth || OFFER_POPUP_WIDTH, height: box.offsetHeight }, viewport);
  if (spot.width < box.offsetWidth) {
    box.style.width = `${spot.width}px`;
    spot = offerPopupPlace(rect, { width: spot.width, height: box.offsetHeight }, viewport);
  }
  box.style.left = `${spot.left}px`;
  box.style.top = `${spot.top}px`;
}

// Toont de popup voor een aanbieding bij een kaart: eerst de kop (die staat al in de aanbieding), de rest zodra het product er is.
function showOfferPopup(anchor, offer, packId = null) {
  const box = $("#offer-popup");
  const shownId = String(packId || offer.id);
  const shown = offerForPack(offer, shownId);
  const packs = offerPopupPacks(offer);
  if (offerPopup.anchor !== anchor) offerPopup.ranges = {}; // een andere kaart: de periodekeuze begint opnieuw
  box.innerHTML = offerPopupHtml(shown, offerPopupProducts.get(`${offersState.store}:${shownId}`) || null, packs, shownId, { preview: true });
  box.hidden = false;
  offerPopup.id = shownId;
  offerPopup.anchor = anchor;
  box.dataset.offer = String(offer.id);
  placeOfferPopup(box, anchor);
  loadOfferZoomHistory(offersState.store, shownId).then((product) => {
    if (box.hidden || offerPopup.id !== shownId || offerPopup.anchor !== anchor) return;
    box.innerHTML = offerPopupHtml(shown, product, packs, shownId, { preview: true });
    placeOfferPopup(box, anchor);
  });
}

function scheduleOfferPopup(anchor, packId = null, { byKeyboard = false } = {}) {
  const offer = offerById(anchor.dataset.offer);
  if (!offer) return;
  clearTimeout(offerPopup.hideTimer);
  offerPopup.hideTimer = 0;
  const shownId = String(packId || offer.id);
  if (offerPopup.id === shownId && offerPopup.anchor === anchor) return;
  clearTimeout(offerPopup.timer);
  offerPopup.byKeyboard = byKeyboard;
  loadOfferZoomHistory(offersState.store, shownId); // alvast ophalen: de popup staat er dan meteen met de grafiek
  const delay = byKeyboard ? POPOVER_DELAY : $("#offer-popup").hidden ? OFFER_POPUP_DELAY : OFFER_POPUP_SWITCH;
  offerPopup.timer = setTimeout(() => {
    offerPopup.timer = 0;
    showOfferPopup(anchor, offer, packId);
  }, delay);
}

function delayHideOfferPopup() {
  clearTimeout(offerPopup.timer);
  offerPopup.timer = 0;
  clearTimeout(offerPopup.hideTimer);
  offerPopup.hideTimer = setTimeout(hideOfferPopup, POPOVER_GRACE);
}

// Escape: de popup dicht, en stond de focus erin, dan terug naar de kaart zonder dat die focus de popup opnieuw opent.
function hideOfferPopupFromKeyboard() {
  const box = $("#offer-popup");
  const anchor = offerPopup.anchor;
  const inside = !box.hidden && anchor && box.contains(document.activeElement);
  hideOfferPopup();
  if (inside) {
    offerPopup.quiet = anchor;
    anchor.focus();
  }
}

// De popup hangt achteraan in de pagina, dus Tab vanaf de kaart zou hem nooit bereiken: Tab voorbij de laatste knop van de kaart
// (of vanaf een kale kaart) gaat de open popup in, Shift+Tab vanaf de popup of zijn eerste link terug naar die plek, en Tab
// voorbij de laatste link van de popup naar de volgende kaart. Geeft het element dat de focus krijgt, of null als Tab zijn gang gaat.
function offerPopupTabTarget(event, box) {
  if (event.key !== "Tab" || box.hidden || !offerPopup.anchor) return null;
  const anchor = offerPopup.anchor;
  const cardStops = offerFocusables(anchor);
  const popupStops = offerFocusables(box);
  const cardEnd = cardStops[cardStops.length - 1] || anchor;
  if (!popupStops.length) return null; // de popup bij een muis heeft niets om naartoe te gaan: Tab gaat naar de volgende kaart
  if (!event.shiftKey && event.target === cardEnd) return box;
  if (event.shiftKey && (event.target === box || event.target === popupStops[0])) return cardEnd;
  if (!event.shiftKey && popupStops.length && event.target === popupStops[popupStops.length - 1]) return anchor.nextElementSibling || null;
  return null;
}

function offerFocusables(root) {
  return Array.from(root.querySelectorAll('a[href]:not([tabindex="-1"]), button:not([disabled]), [tabindex]:not([tabindex="-1"])'));
}

// Scrollen van de pagina (niet in de popup zelf) haalt de popup weg: de kaart staat dan ergens anders. Een popup die na een
// focus nog wacht blijft wachten: het is de focus zelf die de kaart in beeld scrolt.
function offerPopupScrolled(box, insidePopup) {
  if (insidePopup) return;
  if (box.hidden && offerPopup.byKeyboard) return;
  hideOfferPopup();
}

// Focus of muis die van de kaart naar de popup gaat (of andersom) telt niet als vertrek.
function offerPopupKeepsFocus(anchor, to) {
  return Boolean(to && (anchor.contains(to) || $("#offer-popup").contains(to)));
}

// Zonder muis: dezelfde inhoud als venster.
function openOfferZoomDialog(offer, packId = null) {
  const dialog = $("#offer-zoom-dialog");
  const body = $("#offer-zoom-dialog-body");
  const shownId = String(packId || offer.id);
  const shown = offerForPack(offer, shownId);
  const packs = offerPopupPacks(offer);
  if (body.dataset.offer !== String(offer.id)) offerPopup.ranges = {}; // een andere aanbieding: de periodekeuze begint opnieuw
  body.dataset.offer = String(offer.id);
  body.innerHTML = offerPopupHtml(shown, offerPopupProducts.get(`${offersState.store}:${shownId}`) || null, packs, shownId);
  if (!dialog.open) dialog.showModal();
  loadOfferZoomHistory(offersState.store, shownId).then((product) => {
    if (!dialog.open || body.dataset.offer !== String(offer.id)) return;
    body.innerHTML = offerPopupHtml(shown, product, packs, shownId);
  });
}

// Hoeveel producten er in een rij van het raster passen; een verborgen raster geeft de ruwe waarde, dan gokken we.
function offerColumns() {
  const columns = getComputedStyle($("#offers-products")).gridTemplateColumns;
  return columns.includes("(") ? 3 : Math.max(1, columns.split(" ").filter(Boolean).length);
}

// Alias: de chips en het label wonen sinds 3.8 in categories.js.
const offerCategoryLabel = categoryLabel;

// De categorieën staan als lijst in de zijbalk (offers_facets.js), met het aantal en een plus en een min per regel.
function renderOfferCategories() {
  renderOfferFacet("category");
}

// `append`: alleen de rijen die erbij komen (offersShowMore). De kaarten die er al staan blijven staan, zodat een lange lijst niet
// bij elke stap opnieuw wordt opgebouwd en de plaatjes niet opnieuw laden.
function renderOfferGrid({ append = false } = {}) {
  const shown = offersSorted(offersFiltered());
  const compact = offersState.view === "compact";
  const grid = $("#offers-products");
  grid.classList.toggle("product-grid--compact", compact); // eerst de klasse, dan pas de kolommen meten
  const limit = offersState.rows * (compact ? OFFER_COMPACT_ROWS : offerColumns());
  // In de kaartenweergave een kaart per verpakkingsfamilie (offerFamilies), in de compacte weergave een regel per verpakking.
  const units = compact ? shown : offerFamilies(shown).map((group) => group.head);
  const from = append ? Math.min(offersState.shown, limit) : 0;
  const cards = units.slice(from, limit).map(compact ? offerProductRow : offerProductCard).join("");
  if (append) grid.insertAdjacentHTML("beforeend", cards);
  else grid.innerHTML = compact && units.length ? offerRowHead() + cards : cards;
  offersState.shown = Math.min(units.length, limit);
  $("#offers-more").hidden = units.length <= limit;
  if (!append) offersWatchMore();
  // Weggefilterd tot nul (sinds 4.10.4): een leeg raster zegt niets, dus staat het er, met de weg terug. Niet als de winkel
  // deze week geen aanbiedingen heeft: dat zegt de statusregel erboven al.
  const empty = $("#offers-empty");
  if (empty) empty.hidden = Boolean(units.length) || !offersState.offers.length;
}

// "Alles tonen" onder een leeg raster: het zoekveld, de categorie, de filters en de twee schakelaars terug naar alles.
function offersShowAll() {
  offersState.search = "";
  offersSaveFind();
  offersState.filters = offersEmptyFilters();
  offersSaveFilters();
  offersState.goodOnly = false;
  offersRemember(OFFERS_GOOD_KEY, "0");
  if (offersState.personalOnly) {
    $("#offers-personal-only").checked = false;
    offersTogglePersonal(false);
  }
  offersRedraw();
  $("#offers-search").focus();
}

// "Geldig ma 26 okt t/m zo 1 nov": de looptijd die de meeste aanbiedingen delen, of niets als de winkel er geen geeft.
function offersPeriodText(period) {
  if (!period) return "";
  const from = new Date(`${String(period.from).slice(0, 10)}T12:00:00`);
  const until = new Date(`${String(period.until).slice(0, 10)}T12:00:00`);
  if (Number.isNaN(from.getTime()) || Number.isNaN(until.getTime())) return "";
  const day = (date) => `${weekdayShort(date)} ${date.getDate()} ${monthShort(date)}`;
  return t("offers.period", { from: day(from), until: day(until) });
}

// De schakelaar "Alleen Bonus Box", alleen bij een winkel met persoonlijke aanbiedingen (AH). Ernaast: hoeveel je er hebt geactiveerd,
// of waarom er geen zijn (geen koppeling, of het ophalen mislukte; dan staan die van de vorige keer er nog).
function renderOffersPersonal() {
  const info = offersState.personal;
  const show = Boolean(offersState.supported && info && info.supported);
  $("#offers-personal").hidden = !show;
  if (!show) return;
  const input = $("#offers-personal-only");
  input.checked = offersState.personalOnly;
  input.disabled = !info.linked && !info.count;
  $("#offers-personal-label").textContent = info.count ? t("offers.personal.switch_count", { count: I18N.formatNumber(info.count) }) : t("offers.personal.switch");
  const personal = offersState.offers.filter((offer) => offer.personal);
  const known = personal.filter((offer) => offer.activated === true || offer.activated === false);
  let note = "";
  if (!info.linked) note = t("offers.personal.unlinked");
  else if (info.error) note = t("offers.personal.error", { error: info.error });
  else if (known.length) note = t("offers.personal.activated", { count: I18N.formatNumber(known.filter((offer) => offer.activated).length), total: I18N.formatNumber(known.length) });
  else if (!personal.length && offersPersonalOnly()) note = t("offers.personal.none");
  $("#offers-personal-note").textContent = note;
  $("#offers-personal-note").hidden = !note;
}

function offersTogglePersonal(on) {
  offersState.personalOnly = on;
  offersState.rows = OFFER_ROWS;
  try {
    localStorage.setItem(OFFERS_PERSONAL_KEY, on ? "1" : "0");
  } catch {
    // De keuze geldt dan alleen tot je de pagina herlaadt.
  }
  renderOffersPersonal();
  renderOfferCategories();
  renderOfferGrid();
}

// De zijbalk: de merken met hun aantal, de schakelaars en de grenzen zoals ze staan, de teller op de knop en de actieve chips.
function renderOffersFilters() {
  const filters = offersFilters();
  renderOfferFacet("brand");
  $("#offers-filter-bought").checked = filters.bought;
  $("#offers-filter-year-low").checked = filters.yearLow;
  $("#offers-filter-rare").checked = filters.rare;
  $("#offers-filter-discount").value = String(filters.minDiscount);
  $("#offers-filter-discount-out").textContent = filters.minDiscount > 0 ? t("offers.filters.min_discount_value", { percent: I18N.formatNumber(filters.minDiscount) }) : t("offers.filters.min_discount_any");
  const price = $("#offers-filter-unit-price");
  if (document.activeElement !== price) price.value = typeof filters.maxUnitPrice.value === "number" ? String(filters.maxUnitPrice.value) : "";
  const unit = $("#offers-filter-unit");
  const units = offersUnitsInList(offersState.offers);
  const chosen = offersUnitChoice(filters, units);
  const options = units.includes(chosen) ? units : [...units, chosen];
  unit.innerHTML = options.map((name) => `<option value="${name}"${name === chosen ? " selected" : ""}>${escapeHtml(t("offers.filters.per_unit", { unit: offersUnitLabel(name) }))}</option>`).join("");
  const count = offersActiveFilterCount();
  $("#offers-filters-count").textContent = count ? ` (${I18N.formatNumber(count)})` : "";
  const active = $("#offers-active-filters");
  active.hidden = !count;
  active.innerHTML = count
    ? offersActiveFilterChips()
        .map((chip) => `<button class="offer-chip offer-chip--small is-active" type="button" data-remove="${escapeHtml(chip.key)}" aria-label="${escapeHtml(t("offers.filters.remove", { filter: chip.label }))}">${escapeHtml(chip.label)} <span aria-hidden="true">&times;</span></button>`)
        .join("") + `<button class="link-button" type="button" data-remove="all">${escapeHtml(t("offers.filters.clear"))}</button>`
    : "";
}

// De werkbalk: het zoekveld, de schakelaar "alleen echt voordelig" en de sorteerchips, zoals de keuzes nu staan.
function renderOffersTools() {
  $("#offers-search").value = offersState.search;
  $("#offers-good-only").checked = offersState.goodOnly;
  renderOffersFilters();
  $("#offers-sort").value = offersState.sort;
  $("#offers-view").querySelectorAll("[data-view]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.view === offersState.view));
  });
}

// Na een keuze in de werkbalk: terug naar de eerste rijen en de categorieën en het raster opnieuw tekenen.
function offersRedraw() {
  hideOfferPopup();
  offersState.rows = OFFER_ROWS;
  renderOffersTools();
  renderOffersStatusGood();
  renderOfferCategories();
  renderOfferGrid();
}

// Achter de status ("631 aanbiedingen, opgehaald op ..."): hoeveel daarvan echt voordelig zijn, als die schakelaar aan staat.
function renderOffersStatusGood() {
  const status = $("#offers-status");
  const base = status.dataset.base || "";
  if (!base) return;
  // Over dezelfde aanbiedingen als het totaal ervoor: niet binnen het zoekveld of de Bonus Box, die telt het totaal ook niet.
  const good = offersState.goodOnly ? offersState.offers.filter((offer) => offer.verdict && offer.verdict.kind === "good").length : 0;
  const parts = [base];
  if (offersState.goodOnly) parts.push(t("offers.status.good", { count: I18N.formatNumber(good) }));
  // Met een filter of schakelaar: hoeveel kaarten er door de filters en de schakelaars komen (een verpakkingsfamilie telt als een),
  // van alle kaarten van de week. Niet binnen het zoekveld.
  if (offersActiveFilterCount() || offersState.goodOnly || offersPersonalOnly()) {
    const shown = offersCardCount(offersFiltered({ search: false }));
    parts.push(t("offers.status.filtered", { shown: I18N.formatNumber(shown), total: I18N.formatNumber(offersCardCount(offersState.offers)) }));
  }
  status.textContent = parts.join(" ");
}

function renderOffers(data) {
  offersState.supported = data.supported;
  offersState.offers = data.offers || [];
  offersState.packMargin = typeof data.packMargin === "number" ? data.packMargin : offersState.packMargin;
  offersState.categories = data.categories || [];
  offersState.personal = data.personal || null;
  offersState.rows = OFFER_ROWS;
  const status = $("#offers-status");
  if (!data.supported) {
    status.textContent = t("offers.unsupported", { store: storeDisplayName(offersState.store) });
    offersState.offers = [];
    offersState.categories = [];
  } else {
    status.textContent = data.syncedAt ? tn("offers.status", data.total, { when: formatSyncTime(data.syncedAt) }) : t("offers.never");
  }
  const periodText = data.supported ? offersPeriodText(data.period) : "";
  $("#offers-period").textContent = periodText;
  $("#offers-period").hidden = !periodText;
  renderOffersWeekNotes(data);
  renderOffersNote();
  status.dataset.base = data.supported ? status.textContent : "";
  renderOffersStatusGood();
  renderOffersPersonal();
  renderOffersTools();
  renderOfferCategories();
  renderOfferGrid();
}

// Onder het aantal: wat er buiten de gekozen week valt. Aanbiedingen die pas later beginnen (de bonus van volgende week, die AH in het
// weekend al doorgeeft) met een knop naar de week erna; voor een andere week dan deze de aanbiedingen zonder looptijd, die de winkel
// alleen voor vandaag doorgeeft; en een lege week die nog niet bekend is.
function renderOffersWeekNotes(data) {
  const later = data.supported && data.syncedAt ? data.later || 0 : 0;
  $("#offers-later").hidden = !later;
  $("#offers-later-text").textContent = later ? tn("offers.later", later) : "";
  if (!data.supported || !data.syncedAt || !data.week || data.week.current) return;
  const notes = [];
  if (!data.total) notes.push(t("offers.week.empty"));
  if (data.undated) notes.push(tn("offers.undated", data.undated, { store: storeDisplayName(offersState.store) }));
  if (notes.length) $("#offers-status").textContent += ` ${notes.join(" ")}`;
}

function offersShowMore() {
  offersState.rows += OFFER_ROWS;
  renderOfferGrid({ append: true });
}

// De lijst loopt vanzelf door: komt het einde in de buurt (de knop Meer, OFFERS_MORE_AHEAD pixels vooruit), dan komen de volgende
// rijen erbij, zo vaak als nodig om het scherm te vullen. Zonder IntersectionObserver blijft de knop Meer gewoon een knop.
let offersMoreObserver = null;

function offersAutoMore() {
  const button = $("#offers-more");
  // offsetParent: een pagina die niet open staat meet alles op nul en zou anders de hele lijst inladen.
  for (let guard = 0; guard < 200 && !button.hidden && button.offsetParent && button.getBoundingClientRect().top < window.innerHeight + OFFERS_MORE_AHEAD; guard += 1) {
    offersShowMore();
  }
}

// Na een nieuwe lijst opnieuw kijken: een waarnemer meldt zich alleen als er iets verandert, en op een groot scherm staat de knop
// na de eerste rijen al in beeld.
function offersWatchMore() {
  if (typeof IntersectionObserver === "undefined") return;
  const button = $("#offers-more");
  if (!offersMoreObserver) {
    offersMoreObserver = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) offersAutoMore();
    }, { rootMargin: `0px 0px ${OFFERS_MORE_AHEAD}px 0px` });
  }
  offersMoreObserver.unobserve(button);
  offersMoreObserver.observe(button);
}

// De lijst van de vorige winkel maakt plaats voor een draaiend icoon zolang de aanbiedingen van de gekozen winkel binnenkomen.
// Bij een winkel met alleen aanbiedingen een korte uitleg boven de lijst: geen webwinkel, dus geen mandje of koppeling; bij Lidl ook wat
// "met Lidl Plus" betekent.
function renderOffersNote() {
  const note = $("#offers-note");
  if (!note) return;
  const store = offersState.store;
  if (!offersOnlyStore(store)) {
    note.hidden = true;
    note.textContent = "";
    return;
  }
  const parts = [t("offers.note.offers_only", { store: storeDisplayName(store) })];
  if (store === "lidl") parts.push(t("offers.note.lidl_plus"));
  note.textContent = parts.join(" ");
  note.hidden = false;
}

function renderOffersLoading(storeName = storeDisplayName(offersState.store)) {
  $("#offers-status").textContent = "";
  if ($("#offers-note")) $("#offers-note").hidden = true;
  $("#offers-period").hidden = true;
  $("#offers-later").hidden = true;
  $("#offers-personal").hidden = true;
  $("#offers-products").innerHTML = "";
  $("#offers-products").setAttribute("aria-busy", "true");
  $("#offers-more").hidden = true;
  if ($("#offers-empty")) $("#offers-empty").hidden = true;
  const box = $("#offers-loading");
  box.innerHTML = `${mdiIcon(MDI_LOADING, "offers-loading__icon")}<span>${escapeHtml(t("offers.loading", { store: storeName }))}</span>`;
  box.hidden = false;
}

function endOffersLoading() {
  $("#offers-loading").hidden = true;
  $("#offers-products").removeAttribute("aria-busy");
}

// Wisselt iemand tijdens het laden van winkel, dan telt alleen de laatste aanvraag; een traag antwoord van de vorige winkel wordt genegeerd.
let offersLoadId = 0;
// De laatst geladen lijst per winkel en week. Wissel je terug naar een winkel of week die je al zag, dan staat die lijst er meteen en controleren
// we op de achtergrond of er iets veranderd is; alleen bij een andere lijst wordt het scherm vernieuwd. De browser doet hetzelfde met een ETag (304).
const offersCache = {};

// De aanvraag die nog loopt, per winkel en week. Opent de pagina, dan vragen het openen van het scherm en het openen van het subtab
// allebei de lijst op; de tweede wacht dan op het antwoord van de eerste in plaats van hem nog eens op te vragen.
let offersFetch = null;

function offersRequest(key, url) {
  if (offersFetch && offersFetch.key === key) return offersFetch.promise;
  const promise = jsonFetch(url).finally(() => {
    if (offersFetch && offersFetch.promise === promise) offersFetch = null;
  });
  offersFetch = { key, promise };
  return promise;
}

async function showOffers() {
  const loadId = ++offersLoadId;
  // In de prijsgeschiedenis alleen de winkelkeuze: de aanbiedingen van de week horen daar niet, en een winkel zonder
  // koppeling heeft er geen (/api/offers geeft dan een fout).
  if (offersHistoryActive()) {
    offersState.waiting = false;
    renderOffersStore();
    return;
  }
  // Is nog niet bekend of de voorkeurssupermarkt gekoppeld is, dan wachten we daarop (renderOffersStore laadt dan alsnog).
  offersState.waiting = !offersState.chosen && !preferredSupermarketKnown();
  renderOffersStore();
  if (loadId !== offersLoadId) return; // renderOffersStore wisselde naar de voorkeurssupermarkt en laadde die al
  renderOffersWeek();
  message("#offers-message", "");
  if (offersState.waiting) {
    renderOffersLoading(storeDisplayName(preferredSupermarket()));
    return;
  }
  // En op de eerste dag van de week (offersWeekStartKnown laadt dan alsnog), anders vraagt de pagina eerst de verkeerde week op.
  offersState.waitingWeek = !state.weekStartKnown;
  if (offersState.waitingWeek) {
    renderOffersLoading();
    if (!offersState.weekStartTimer) offersState.weekStartTimer = setTimeout(weekStartSettled, OFFERS_WEEK_START_WAIT);
    return;
  }
  const store = offersState.store;
  const week = offersWeek().start;
  const key = `${store}|${week}`;
  offersState.weekStart = week;
  loadOfferCart(store); // de aantallen in het mandje van deze winkel (offers_cart.js), naast de aanbiedingen zelf
  const cached = offersCache[key];
  if (cached) renderOffers(cached);
  else renderOffersLoading();
  try {
    const data = await offersRequest(key, `/api/offers?store=${encodeURIComponent(store)}&week=${encodeURIComponent(week)}`);
    if (loadId !== offersLoadId) return;
    endOffersLoading();
    if (!cached || JSON.stringify(cached) !== JSON.stringify(data)) renderOffers(data);
    offersCache[key] = data;
  } catch (error) {
    if (loadId !== offersLoadId) return;
    endOffersLoading();
    message("#offers-message", error.message);
  }
  showOfferRecipes();
}

// Het vinkje bij een koppeling die een AI heeft gevonden (zoeken) of goedgekeurd (beoordelen).
function offerAiBadge(item) {
  const label = item.ai === "search" ? t("aisearch.badge") : item.ai === "ok" ? t("aireview.badge") : "";
  return label ? `<span class="offer-ai" title="${escapeHtml(label)}" role="img" aria-label="${escapeHtml(label)}">${mdiIcon(MDI_CHECK_CIRCLE_OUTLINE)}</span>` : "";
}

function offerRecipeCard(recipe, index) {
  const matched = recipe.matched
    .map(
      (item, at) =>
        `<li>${escapeHtml(item.ingredient)} <button class="offer-match" type="button" data-recipe="${index}" data-match="${at}" aria-label="${escapeHtml(t("offers.product.open", { product: item.offer.title }))}">→ ${escapeHtml(item.offer.title)}</button>${offerAiBadge(item)}<button class="offer-flag" type="button" data-recipe="${index}" data-match="${at}" title="${escapeHtml(t("offers.report.label"))}" aria-label="${escapeHtml(t("offers.report.aria", { product: item.offer.title }))}">${mdiIcon(MDI_FLAG_OUTLINE)}</button></li>`
    )
    .join("");
  const saving = recipe.saving ? `<p class="bonus">${escapeHtml(t("offers.saving", { amount: formatPrice(recipe.saving) }))}</p>` : "";
  // Staat hetzelfde recept ook in een andere bron, dan is het één kaart en staat daar de andere bron bij.
  const alsoIn = recipe.alsoIn && recipe.alsoIn.length
    ? ` \u00b7 ${t("offers.also_in", { sources: recipe.alsoIn.map((source) => t(`offers.source.${source}`)).join(", ") })}`
    : "";
  const missing = recipe.missing && recipe.missing.length ? `<p class="muted">${escapeHtml(t("offers.recipe.missing", { list: recipe.missing.join(", ") }))}</p>` : "";
  return `
    <article class="recipe-card">
      ${recipe.image ? `<img src="${escapeHtml(storeImage(recipe.image))}" alt="${escapeHtml(recipe.title)}" loading="lazy" data-hide-on-error>` : ""}
      <h3>${escapeHtml(recipe.title)}</h3>
      <p class="muted">${escapeHtml(t("offers.match", { matched: recipe.matchedCount, total: recipe.ingredientCount }))}</p>
      <p class="muted">${escapeHtml(t("offers.recipe_from", { source: t(`offers.source.${recipe.source}`) }))}${alsoIn}</p>
      <ul class="offer-matches">${matched}</ul>
      ${missing}
      ${saving}
      ${safeUrl(recipe.url) ? `<div class="recipe-card__actions"><a class="button button--secondary" href="${escapeHtml(safeUrl(recipe.url))}" target="_blank" rel="noopener noreferrer">${escapeHtml(t("rsearch.open"))}</a></div>` : ""}
    </article>`;
}

// Het product dat aan een ingrediënt is gekoppeld, in een venster: zo zie je meteen of de koppeling klopt.
let offerDialogMatch = null;

function openOfferProduct(recipe, item) {
  const offer = item.offer;
  offerDialogMatch = item;
  $("#offer-product-title").textContent = offer.title;
  $("#offer-product-meta").textContent = [offer.brand, offer.unitSize].filter(Boolean).join(" \u00b7 ");
  $("#offer-product-label").textContent = [offer.personal ? t("offers.personal.badge") : "", offer.promoLabel].filter(Boolean).join(" \u00b7 ");
  const was = offer.priceBefore ? ` <s>${escapeHtml(formatPrice(offer.priceBefore))}</s>` : "";
  $("#offer-product-price").innerHTML = offer.price ? `<strong>${escapeHtml(formatPrice(offer.price))}</strong>${was}` : "";
  $("#offer-product-conditions").textContent = offerConditionsText(offer);
  const image = $("#offer-product-image");
  image.hidden = !offer.image;
  if (offer.image) image.src = storeImage(offer.image);
  else image.removeAttribute("src");
  $("#offer-product-match").textContent = t("offers.product.match", { ingredient: item.ingredient, recipe: recipe.title });
  const open = $("#offer-product-open");
  const offerUrl = safeUrl(offer.url);
  open.hidden = !offerUrl;
  open.textContent = t("offers.product.store", { store: storeDisplayName(offersState.store) });
  open.dataset.url = offerUrl;
  $("#offer-product-nopage").hidden = Boolean(offerUrl);
  $("#offer-product-dialog").showModal();
}

// De soorten gerecht als keuzelijst (facets.js): per soort een plus (alleen deze), een min (deze niet) en het aantal voorstellen.
function renderOfferCourses(courses) {
  const rows = facetRows(courses.map((course) => ({ value: course.id, count: course.count })), offersState.courses, { label: (id) => t(`offers.course.${id}`) });
  const panel = $("#offers-course-facets");
  panel.hidden = !rows.length;
  $("#offers-courses").innerHTML = facetListHtml("course", rows);
  facetPanelCount(panel, facetActive(offersState.courses));
}

function offerIndexSummary(sources) {
  return Object.entries(sources || {})
    .map(([name, info]) => {
      const label = t(`offers.source.${name}`);
      if (info.error) return `${label}: ${info.error}`;
      if (info.skipped) return `${label}: ${info.skipped}`;
      return `${label}: ${I18N.formatNumber(info.count)}`;
    })
    .join(" · ");
}

async function showOfferRecipes() {
  // Het subtabblad Recepten staat standaard verborgen (MEALIESHOPPER_OFFERS_RECIPES); dan is er niets te laden.
  if (document.querySelector('.subtab[data-subtab="offers-suggestions"]').hidden) return;
  const status = $("#offers-recipes-status");
  const list = $("#offers-recipes");
  message("#offers-recipes-message", "");
  $("#offers-recipes-heading").textContent = t("offers.recipes.heading", { store: storeDisplayName(offersState.store) });
  if (!offersState.supported) {
    status.textContent = "";
    list.innerHTML = "";
    $("#offers-course-facets").hidden = true;
    return;
  }
  try {
    const params = new URLSearchParams({ store: offersState.store, week: offersWeek().start });
    offersState.courses.shown.forEach((course) => params.append("course_in", course));
    offersState.courses.hidden.forEach((course) => params.append("course_out", course));
    const data = await jsonFetch(`/api/offers/recipes?${params}`);
    renderOfferCourses(data.courses || []);
    if (!data.indexedAt) {
      status.textContent = t("offers.recipes.never");
    } else if (!data.offersSyncedAt) {
      status.textContent = t("offers.recipes.no_offers");
    } else {
      status.textContent =
        (data.recipes.length ? tn("offers.recipes.count", data.total) : t("offers.recipes.none")) +
        ` · ${t("offers.recipes.indexed", { when: formatSyncTime(data.indexedAt) })} (${offerIndexSummary(data.sources)})`;
    }
    offersState.recipes = data.recipes;
    list.innerHTML = data.recipes.map(offerRecipeCard).join("");
    if (typeof renderOfferAi === "function") renderOfferAi(data.ai);
  } catch (error) {
    message("#offers-recipes-message", error.message);
  }
}

// Een koppeling als onjuist melden: ze komt niet meer terug, ook niet bij andere recepten met hetzelfde ingrediënt. Ongedaan maken kan direct.
async function reportOfferMismatch(item, undo = false) {
  const message_ = $("#offers-recipes-message");
  try {
    await jsonFetch("/api/offers/rejections", {
      method: undo ? "DELETE" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ store: offersState.store, ingredient: item.ingredient, offerId: item.offer.id }),
    });
    await showOfferRecipes();
    if (undo) return;
    message_.innerHTML = `<div class="message success message--action" role="status"><span>${escapeHtml(
      t("offers.report.done", { product: item.offer.title, ingredient: item.ingredient })
    )}</span><button class="inline-button" type="button" id="offers-report-undo">${escapeHtml(t("offers.report.undo"))}</button></div>`;
    $("#offers-report-undo").addEventListener("click", () => reportOfferMismatch(item, true));
  } catch (error) {
    message("#offers-recipes-message", error.message);
  }
}

async function offersIndexRecipes() {
  const button = $("#offers-index");
  message("#offers-recipes-message", "");
  setBusy(button, true, t("offers.recipes.indexing"));
  try {
    await jsonFetch("/api/offers/recipes/sync", { method: "POST" });
    await showOfferRecipes();
  } catch (error) {
    message("#offers-recipes-message", error.message);
  } finally {
    setBusy(button, false, t("offers.recipes.indexing"));
  }
}

$("#offers-more").addEventListener("click", offersShowMore);
// Vergelijk verpakkingen: het venster staat in offers_history.js (openPackCompare).
$("#offers-products").addEventListener("click", (event) => {
  const button = event.target.closest("[data-compare]");
  if (button) openPackCompare(offersState.store, button.dataset.compare);
  const cart = event.target.closest("[data-offer-cart]");
  if (cart) addOfferToCart(cart);
  const watch = event.target.closest("[data-offer-watch]");
  if (watch) offerToggleWatch(watch);
});
$("#offers-recipes").addEventListener("click", (event) => {
  const button = event.target.closest(".offer-match, .offer-flag");
  if (!button) return;
  const recipe = offersState.recipes[Number(button.dataset.recipe)];
  const item = recipe && recipe.matched[Number(button.dataset.match)];
  if (!item) return;
  if (button.classList.contains("offer-flag")) reportOfferMismatch(item);
  else openOfferProduct(recipe, item);
});
$("#offer-product-report").addEventListener("click", () => {
  const item = offerDialogMatch;
  $("#offer-product-dialog").close();
  if (item) reportOfferMismatch(item);
});
$("#offer-product-open").addEventListener("click", (event) => {
  if (event.currentTarget.dataset.url) openProductPopup(event.currentTarget.dataset.url);
});
$("#offer-product-close").addEventListener("click", () => $("#offer-product-dialog").close());
// Een plaatje dat niet laadt verbergen we, en halen we niet weg (zoals data-hide-on-error doet): het venster gebruikt hetzelfde plaatje opnieuw.
$("#offer-product-image").addEventListener("error", (event) => {
  event.target.hidden = true;
});
// Een klik naast het venster (op de achtergrond) sluit het ook.
$("#offer-product-dialog").addEventListener("click", (event) => {
  if (event.target === event.currentTarget) event.currentTarget.close();
});
$("#offers-course-facets").addEventListener("click", async (event) => {
  const click = event.target.closest("[data-facet-clear]") ? null : facetClick(event);
  if (click) offersState.courses = facetToggled(offersState.courses, click.value, click.mode);
  else if (event.target.closest("[data-facet-clear]")) offersState.courses = facetSelection();
  else return;
  await showOfferRecipes();
  if (click) facetRefocus($("#offers-courses"), click);
});
$("#offers-personal-only").addEventListener("change", (event) => offersTogglePersonal(event.target.checked));
// Typen tekent de lijst niet bij elke toets opnieuw (sinds 4.10.4): elke keer rekende de pagina vier keer over alle
// aanbiedingen van de week. Na 250 ms stilte, zoals het zoekveld van de Prijsgeschiedenis en van de aankopen.
const OFFERS_INPUT_WAIT = 250;
let offersInputTimer = 0;
function offersRedrawSoon(redraw = offersRedraw) {
  clearTimeout(offersInputTimer);
  offersInputTimer = setTimeout(redraw, OFFERS_INPUT_WAIT);
}
$("#offers-search").addEventListener("input", (event) => {
  offersState.search = event.target.value;
  offersSaveFind();
  offersRedrawSoon();
});
$("#offers-empty-clear").addEventListener("click", offersShowAll);
$("#offers-good-only").addEventListener("change", (event) => {
  offersState.goodOnly = event.target.checked;
  offersRemember(OFFERS_GOOD_KEY, offersState.goodOnly ? "1" : "0");
  offersRedraw();
});
// De chips van de actieve filters (offersActiveFilterChips): het voorvoegsel van de sleutel en de lijst waar de waarde in staat.
const OFFER_CHIP_FIELDS = { brand: "brands", brandOut: "brandsOut", cat: "categories", catOut: "categoriesOut" };
// De zijbalk met filters: elke wijziging bewaart de filters voor deze winkel en tekent de lijst opnieuw.
function offersFilterChanged() {
  offersSaveFilters();
  offersRedraw();
}
for (const [id, key] of [["#offers-filter-bought", "bought"], ["#offers-filter-year-low", "yearLow"], ["#offers-filter-rare", "rare"]]) {
  $(id).addEventListener("change", (event) => {
    offersFilters()[key] = event.target.checked;
    offersFilterChanged();
  });
}
$("#offers-filter-discount").addEventListener("input", (event) => {
  const filters = offersFilters();
  filters.minDiscount = Math.max(0, Math.min(75, Number(event.target.value) || 0));
  // Het getal naast de schuif volgt meteen; de lijst pas als de schuif even stilstaat.
  $("#offers-filter-discount-out").textContent = filters.minDiscount > 0 ? t("offers.filters.min_discount_value", { percent: I18N.formatNumber(filters.minDiscount) }) : t("offers.filters.min_discount_any");
  offersRedrawSoon(offersFilterChanged);
});
$("#offers-filter-unit-price").addEventListener("input", (event) => {
  const value = Number(String(event.target.value).replace(",", "."));
  offersFilters().maxUnitPrice.value = event.target.value.trim() && Number.isFinite(value) && value > 0 ? value : null;
  offersRedrawSoon(offersFilterChanged);
});
$("#offers-filter-unit").addEventListener("change", (event) => {
  offersFilters().maxUnitPrice.unit = event.target.value;
  offersFilterChanged();
});
$("#offers-active-filters").addEventListener("click", (event) => {
  const button = event.target.closest("[data-remove]");
  if (!button) return;
  const key = button.dataset.remove;
  const filters = offersFilters();
  if (key === "all") offersState.filters = offersEmptyFilters();
  else if (OFFER_CHIP_FIELDS[key.split(":")[0]] && key.includes(":")) {
    const field = OFFER_CHIP_FIELDS[key.split(":")[0]];
    filters[field] = filters[field].filter((value) => value !== key.slice(key.indexOf(":") + 1));
  }
  else if (key === "minDiscount") filters.minDiscount = 0;
  else if (key === "maxUnitPrice") filters.maxUnitPrice.value = null;
  else filters[key] = false;
  offersFilterChanged();
});
$("#offers-filters-clear").addEventListener("click", () => {
  offersState.filters = offersEmptyFilters();
  offersFilterChanged();
});
// Het brede breekpunt van styles.css: vanaf 1200 px staat de filterzijbalk naast de kaarten, daaronder is hij een lade.
function offersFiltersWide(minWidth = 1200) {
  return window.matchMedia(`(min-width: ${minWidth}px)`);
}
// Op een smal scherm is de zijbalk een uitschuifpaneel: de knop Filters opent hem, de achtergrond, het kruisje en Escape sluiten hem.
function offersFiltersOpen(open) {
  const aside = $("#offers-filters");
  aside.classList.toggle("is-open", open);
  $("#offers-filters-backdrop").hidden = !open;
  $("#offers-filters-toggle").setAttribute("aria-expanded", String(open));
  document.body.classList.toggle("offers-filters-open", open);
  // Als lade (onder 1200 px) staat de dichte zijbalk buiten beeld: dan ook buiten de tabvolgorde en voor schermlezers.
  const drawerClosed = !offersFiltersWide().matches && !open;
  if (drawerClosed && aside.contains(document.activeElement)) $("#offers-filters-toggle").focus(); // niet op <body> belanden
  aside.inert = drawerClosed;
  aside.setAttribute("aria-hidden", String(drawerClosed));
}
offersFiltersOpen(false);
offersFiltersWide().addEventListener("change", () => offersFiltersOpen($("#offers-filters").classList.contains("is-open")));
$("#offers-filters-toggle").addEventListener("click", () => offersFiltersOpen(!$("#offers-filters").classList.contains("is-open")));
$("#offers-filters-close").addEventListener("click", () => offersFiltersOpen(false));
$("#offers-filters-backdrop").addEventListener("click", () => offersFiltersOpen(false));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && $("#offers-filters").classList.contains("is-open")) offersFiltersOpen(false);
});
// Sorteren is een keuzelijst (sinds 4.8.0; daarvoor vijf chips, een extra regel boven de categorieën).
$("#offers-sort").addEventListener("change", (event) => {
  if (!OFFERS_SORTS.includes(event.target.value)) return;
  offersState.sort = event.target.value;
  offersRemember(OFFERS_SORT_KEY, offersState.sort);
  offersRedraw();
});
// De popup: met een muis bij het aanwijzen van een kaart of een regel (een verpakkingsregel toont die verpakking), met het
// toetsenbord bij focus, en zonder hover-popup (aanraakscherm, of een venster smaller dan 860 px) opent een tik op het plaatje
// hetzelfde als venster.
function offerPopupAnchor(target) {
  const anchor = target.closest("[data-offer]"); // een kaart of een regel, niet de kopregel van de compacte lijst
  if (!anchor) return null;
  const pack = target.closest("[data-zoom]");
  return { anchor, packId: pack && pack.classList.contains("offer-pack") ? pack.dataset.zoom : null };
}
$("#offers-products").addEventListener("mouseover", (event) => {
  if (!offerPopupAllowed()) return;
  const found = offerPopupAnchor(event.target);
  if (found) scheduleOfferPopup(found.anchor, found.packId);
});
$("#offers-products").addEventListener("mouseout", (event) => {
  const found = offerPopupAnchor(event.target);
  if (!found || offerPopupKeepsFocus(found.anchor, event.relatedTarget)) return;
  delayHideOfferPopup();
});
$("#offers-products").addEventListener("focusin", (event) => {
  if (!offerPopupAllowed()) return;
  const found = offerPopupAnchor(event.target);
  if (!found || offerPopup.quiet === found.anchor) return; // na Escape blijft de popup dicht zolang de focus in die kaart is
  scheduleOfferPopup(found.anchor, found.packId, { byKeyboard: true });
});
$("#offers-products").addEventListener("focusout", (event) => {
  const found = offerPopupAnchor(event.target);
  if (!found) return;
  const to = event.relatedTarget;
  if (!to || !found.anchor.contains(to)) offerPopup.quiet = null;
  if (offerPopupKeepsFocus(found.anchor, to)) return; // tabben naar de popup zelf mag
  delayHideOfferPopup();
});
$("#offer-popup").addEventListener("focusout", (event) => {
  if (offerPopup.anchor && offerPopupKeepsFocus(offerPopup.anchor, event.relatedTarget)) return;
  delayHideOfferPopup();
});
document.addEventListener("keydown", (event) => {
  const target = offerPopupTabTarget(event, $("#offer-popup"));
  if (!target) return;
  event.preventDefault();
  target.focus();
});
$("#offers-products").addEventListener("click", (event) => {
  const thumb = event.target.closest("[data-zoom]");
  if (!thumb || offerPopupAllowed()) return; // zonder hover-popup (aanraakscherm of een smal venster) opent een tik het venster
  const found = offerPopupAnchor(event.target);
  const offer = found ? offerById(found.anchor.dataset.offer) : null;
  if (!offer) return;
  event.preventDefault();
  openOfferZoomDialog(offer, found.packId);
});
$("#offer-popup").addEventListener("mouseenter", () => {
  clearTimeout(offerPopup.hideTimer);
  offerPopup.hideTimer = 0;
  clearTimeout(offerPopup.timer); // onderweg van een verpakkingsregel naar de popup kruist de muis de kaart: die wissel telt niet
  offerPopup.timer = 0;
});
$("#offer-popup").addEventListener("mouseleave", (event) => {
  const to = event.relatedTarget;
  if (to && offerPopup.anchor && offerPopup.anchor.contains(to)) return;
  delayHideOfferPopup();
});
// Een andere verpakking in de popup of het venster: hetzelfde product, de geschiedenis van die verpakking.
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-popup-pack]");
  if (!button) return;
  const popup = button.closest("#offer-popup");
  const dialogBody = button.closest("#offer-zoom-dialog-body");
  const offer = offerById((popup || dialogBody || {}).dataset?.offer);
  if (!offer) return;
  if (popup && offerPopup.anchor) showOfferPopup(offerPopup.anchor, offer, button.dataset.popupPack);
  else if (dialogBody) openOfferZoomDialog(offer, button.dataset.popupPack);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") hideOfferPopupFromKeyboard();
});
document.addEventListener("scroll", (event) => {
  offerPopupScrolled($("#offer-popup"), event.target instanceof Node && $("#offer-popup").contains(event.target));
}, { capture: true, passive: true });
// De popup staat vast op het scherm en hangt onder <body>, want binnen de inhoud rekent position: fixed vanaf het vak dat scrolt.
document.body.appendChild($("#offer-popup"));
$("#offer-zoom-close").addEventListener("click", () => $("#offer-zoom-dialog").close());
$("#offer-zoom-dialog").addEventListener("click", (event) => {
  if (event.target === event.currentTarget) event.currentTarget.close();
  const watch = event.target.closest("[data-offer-watch]");
  if (watch) offerToggleWatch(watch);
});
$("#offers-view").addEventListener("click", (event) => {
  const button = event.target.closest("[data-view]");
  if (!button || !OFFERS_VIEWS.includes(button.dataset.view)) return;
  offersState.view = button.dataset.view;
  offersRemember(OFFERS_VIEW_KEY, offersState.view);
  offersRedraw();
});
let offersResizeFrame = 0;
window.addEventListener("resize", () => {
  if (!offersTabActive()) return;
  cancelAnimationFrame(offersResizeFrame);
  offersResizeFrame = requestAnimationFrame(renderOfferGrid);
});
$("#offers-index").addEventListener("click", offersIndexRecipes);
document.querySelectorAll(".offers-week").forEach((bar) =>
  bar.addEventListener("click", (event) => {
    const button = event.target.closest("[data-offers-week]");
    if (button && !button.disabled) offersChangeWeek(Number(button.dataset.offersWeek));
    if (event.target.closest("[data-offers-week-today]")) offersChangeWeek(-offersWeekOffset());
  })
);
$("#offers-later-show").addEventListener("click", () => offersChangeWeek(1));
$("#offers-store-list").addEventListener("click", (event) => {
  const item = event.target.closest("[data-store]");
  if (!item) return;
  setSubtabMenu($("#offers-store-menu"), false);
  offersSwitchStore(item.dataset.store);
});
window.addEventListener("ms:languagechange", () => {
  renderOffersStore();
  renderOffersWeek();
  if (offersTabActive()) showOffers();
});
renderOffersStore();
renderOffersWeek();

// ---- Instellingen > Koppelen: de aanbiedingen van alle winkels synchroniseren, en wat de dagelijkse taak deed.
const offersSync = { status: null, result: null };

function offersSyncStoreLine(store, info, failure) {
  const name = storeDisplayName(store);
  if (failure) return t("offers.sync.store.error", { store: name, error: failure });
  if (!info.linked) return t("offers.sync.store.skipped", { store: name });
  if (!info.syncedAt) return t("offers.sync.store.never", { store: name });
  return tn("offers.sync.store.ok", info.total, { store: name, when: formatSyncTime(info.syncedAt) }) + offersSyncPersonalText(info.personal);
}

// Bij AH: hoeveel aanbiedingen er uit je Bonus Box komen, of waarom het ophalen daarvan mislukte.
function offersSyncPersonalText(personal) {
  if (!personal || !personal.linked) return "";
  if (personal.error) return ` (${t("offers.sync.personal.error", { error: personal.error })})`;
  return personal.count ? ` (${tn("offers.sync.personal.count", personal.count)})` : "";
}

function renderOffersSync() {
  const status = offersSync.status;
  if (!status) return;
  const failures = {};
  for (const [store, info] of Object.entries((offersSync.result || status.lastResult || {}).stores || {})) {
    if (info.error) failures[store] = info.error;
  }
  $("#offers-sync-stores").innerHTML = OFFERS_STORES.map(
    (store) => `<li class="${failures[store] ? "offers-sync-list__failed" : ""}">${escapeHtml(offersSyncStoreLine(store, status.stores[store], failures[store]))}</li>`
  ).join("");
  const lines = [];
  if (status.enabled) {
    // Elke dag een ander tijdstip in het venster (offers_schedule.window), of precies op het begin als er geen spreiding is.
    const span = status.window || {};
    const key = span.from === span.until ? "offers.sync.schedule_at" : "offers.sync.schedule";
    lines.push(t(key, { from: span.from || "", until: span.until || "", next: formatSyncTime(status.nextRun) }));
  } else {
    lines.push(t("offers.sync.off"));
  }
  if (status.lastRun) {
    lines.push(t("offers.sync.last", { when: formatSyncTime(status.lastRun), trigger: t(status.lastTrigger === "scheduled" ? "offers.sync.trigger.scheduled" : "offers.sync.trigger.manual") }));
  }
  $("#offers-sync-schedule").textContent = lines.join(" ");
  applyStoreFold("offers", false); // inklapbaar onder Instellingen > Koppelen, standaard open (app.js)
}

async function loadOffersSyncStatus() {
  try {
    offersSync.status = await jsonFetch("/api/offers/status");
    renderOffersSync();
  } catch (error) {
    message("#offers-sync-message", error.message);
  }
}

const OFFERS_SYNC_POLL_MS = 3000;

async function offersSyncAll() {
  const button = $("#offers-sync-all");
  message("#offers-sync-message", "");
  setBusy(button, true, t("offers.sync.running"));
  // Het ophalen is één lang verzoek voor alle winkels. Intussen vraagt de pagina de stand op (sinds 4.12.0): de regel per winkel
  // springt bij zodra die winkel klaar is, en de melding telt mee. Een statusvraag die mislukt is geen fout van het ophalen.
  const before = Object.fromEntries(OFFERS_STORES.map((store) => [store, offersSync.status?.stores?.[store]?.syncedAt || ""]));
  const progress = setInterval(async () => {
    try {
      offersSync.status = await jsonFetch("/api/offers/status");
    } catch {
      return;
    }
    if (!button.classList.contains("is-busy")) return; // intussen klaar: de eindmelding staat er al
    renderOffersSync();
    const done = OFFERS_STORES.filter((store) => (offersSync.status.stores?.[store]?.syncedAt || "") !== before[store]).length;
    message("#offers-sync-message", t("offers.sync.progress", { done: I18N.formatNumber(done), total: I18N.formatNumber(OFFERS_STORES.length) }), "info");
  }, OFFERS_SYNC_POLL_MS);
  try {
    offersSync.result = await jsonFetch("/api/offers/sync-all", { method: "POST" });
    await loadOffersSyncStatus();
    const failed = Object.values(offersSync.result.stores).some((info) => info.error);
    message("#offers-sync-message", failed ? t("offers.sync.partial") : t("offers.sync.done"), failed ? "error" : "success");
    if (offersTabActive()) showOffers();
  } catch (error) {
    message("#offers-sync-message", error.message);
  } finally {
    clearInterval(progress);
    setBusy(button, false, t("offers.sync.running"));
  }
}

$("#offers-sync-all").addEventListener("click", offersSyncAll);
window.addEventListener("ms:languagechange", renderOffersSync);
