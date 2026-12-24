// Het tabblad Aanbiedingen > Drank (drinks.py): bij elk avondeten van het weekmenu een alcoholvrije drank, en als de beheerder het
// aanzet een wijn of bier, met het product bij Albert Heijn (het assortiment van Gall & Gall bij AH). Daaronder de drankbonus van de
// week en je favoriete dranken: dat zijn gewone gevolgde producten (watched.js), dus volgen en loslaten gaat via watchedToggle.
// Het tabblad staat er alleen als Drank bij het weekmenu aanstaat (Instellingen > Koppelen > Mealie, saveDrinks in app.js).
// Laadt na watched.js en gebruikt state, jsonFetch, message, toast, escapeHtml, storeImage, formatPrice, formatDate, getWeekBounds,
// weekOffsetText, setPlanWeek, badge, mdiIcon, loadingHtml, confirmDialog, watchedToggle en watchedIs.

const drinks = { week: null, bonus: null, favorites: null, results: [], kind: "alcohol_free", loadId: 0, searchId: 0 };
const MDI_HEART = "M12,21.35L10.55,20.03C5.4,15.36 2,12.27 2,8.5C2,5.41 4.42,3 7.5,3C9.24,3 10.91,3.81 12,4.95C13.09,3.81 14.76,3 16.5,3C19.58,3 22,5.41 22,8.5C22,12.27 18.6,15.36 13.45,20.03L12,21.35Z";
const MDI_HEART_OUTLINE = "M12.1,18.55L12,18.65L11.89,18.55C7.14,14.24 4,11.39 4,8.5C4,6.5 5.5,5 7.5,5C9.04,5 10.54,6 11.07,7.36H12.93C13.46,6 14.96,5 16.5,5C18.5,5 20,6.5 20,8.5C20,11.39 16.86,14.24 12.1,18.55M16.5,3C14.76,3 13.09,3.81 12,4.95C10.91,3.81 9.24,3 7.5,3C4.42,3 2,5.41 2,8.5C2,12.27 5.4,15.36 10.55,20.03L12,21.35L13.45,20.03C18.6,15.36 22,12.27 22,8.5C22,5.41 19.58,3 16.5,3Z";
// De stijlen van drinks.WINE en drinks.ALCOHOL_FREE, met hun tekst.
const DRINK_STYLES = {
  white_crisp: "drinks.style.white_crisp",
  white_full: "drinks.style.white_full",
  white_light: "drinks.style.white_light",
  rose_dry: "drinks.style.rose_dry",
  red_light: "drinks.style.red_light",
  red_smooth: "drinks.style.red_smooth",
  red_full: "drinks.style.red_full",
  sparkling: "drinks.style.sparkling",
  beer_blond: "drinks.style.beer_blond",
  beer_wheat: "drinks.style.beer_wheat",
  af_white: "drinks.style.af_white",
  af_red: "drinks.style.af_red",
  af_rose: "drinks.style.af_rose",
  af_sparkling: "drinks.style.af_sparkling",
  af_beer: "drinks.style.af_beer",
  af_wheat: "drinks.style.af_wheat",
  sparkling_water: "drinks.style.sparkling_water",
};
// De soorten van drinks.drink_kind.
const DRINK_KINDS = {
  alcohol_free: "drinks.kind.alcohol_free",
  wine: "drinks.kind.wine",
  beer: "drinks.kind.beer",
  other: "drinks.kind.misc",
};
// Waar de keuze vandaan komt (drinks.choose).
const DRINK_SOURCES = { rule: "drinks.source.rule", ai: "drinks.source.ai", user: "drinks.source.user" };

function drinkStyleText(style) {
  return DRINK_STYLES[style] ? t(DRINK_STYLES[style]) : String(style || "");
}

function drinksWeek() {
  return getWeekBounds(state.weekOffset || 0);
}

function drinksFavoriteButton(product) {
  const id = String(product.productId ?? product.id ?? "");
  if (!id) return "";
  const on = typeof watchedIs === "function" && watchedIs("ah", id);
  const label = escapeHtml(t(on ? "drinks.fav.remove" : "drinks.fav.add"));
  return `<button class="icon-button drinks-fav${on ? " is-on" : ""}" type="button" data-drinks-fav="${escapeHtml(id)}" aria-pressed="${on}" title="${label}" aria-label="${label}">${mdiIcon(on ? MDI_HEART : MDI_HEART_OUTLINE)}</button>`;
}

function drinksStoreLink(url) {
  if (!url) return "";
  const label = escapeHtml(t("offers.history.open", { store: STORES.ah?.name || "Albert Heijn" }));
  return `<a class="icon-button" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" title="${label}" aria-label="${label}">${mdiIcon(MDI_STORE)}</a>`;
}

// ---- het weekmenu

function drinksProductHtml(kindLabel, style, product) {
  // Zonder treffer in de stijl zoekt de server een terugvalstijl (alcoholvrij witbier → alcoholvrij bier): toon wat het werd.
  if (product?.style) style = product.style;
  const head = `<span class="drinks-pick__label">${escapeHtml(kindLabel)}</span><strong class="drinks-pick__style">${escapeHtml(drinkStyleText(style))}</strong>`;
  if (!product) return `<div class="drinks-pick">${head}<small class="muted">${escapeHtml(t("drinks.no_product"))}</small></div>`;
  const image = product.image ? `<img src="${escapeHtml(storeImage(product.image))}" alt="" loading="lazy" data-hide-on-error>` : '<span class="drinks-pick__noimg"></span>';
  const meta = product.unitSize || "";
  const bonus = product.bonus ? ` ${badge("bonus", product.offerLabel || t("drinks.bonus_badge"))}` : "";
  return `<div class="drinks-pick">
      ${head}
      <div class="drinks-pick__product">
        ${image}
        <div>
          <span class="drinks-pick__title">${escapeHtml(product.title)}</span>
          <small>${escapeHtml(meta)}${meta ? " · " : ""}<b>${escapeHtml(formatPrice(product.price))}</b>${bonus}</small>
        </div>
        <div class="drinks-pick__links">${drinksFavoriteButton(product)}${drinksStoreLink(product.url)}</div>
      </div>
    </div>`;
}

function drinksSelectHtml(meal, data) {
  const alcohol = data.alcohol;
  const options = (alcohol ? data.styles : data.alcoholFreeStyles) || [];
  const current = alcohol ? meal.style : meal.alcoholFree;
  const label = escapeHtml(t("drinks.other_choice"));
  const rule = `<option value="">${escapeHtml(t("drinks.choice_rule"))}</option>`;
  return `<label class="drinks-choice"><span>${label}</span>
      <select class="input" data-drinks-style="${escapeHtml(meal.slug)}" data-drinks-field="${alcohol ? "style" : "alcoholFree"}">
        ${rule}${options.map((style) => `<option value="${escapeHtml(style)}"${meal.source !== "rule" && style === current ? " selected" : ""}>${escapeHtml(drinkStyleText(style))}</option>`).join("")}
      </select></label>`;
}

function drinksMealHtml(meal, data) {
  const source = DRINK_SOURCES[meal.source] ? `<span class="badge badge--drinks-source">${escapeHtml(t(DRINK_SOURCES[meal.source]))}</span>` : "";
  const title = meal.recipeUrl
    ? `<a href="${escapeHtml(meal.recipeUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(meal.title)}</a>`
    : escapeHtml(meal.title);
  const picks = [drinksProductHtml(t("drinks.alcohol_free"), meal.alcoholFree, meal.products.alcoholFree)];
  if (data.alcohol) picks.push(drinksProductHtml(t("drinks.wine_or_beer"), meal.style, meal.products.wine));
  return `<li class="drinks-meal">
      <div class="drinks-meal__head">
        <span class="drinks-meal__day">${escapeHtml(formatDate(meal.date))}</span>
        <strong class="drinks-meal__title">${title}</strong>
        ${source}
      </div>
      ${meal.reason ? `<p class="muted drinks-meal__reason">${escapeHtml(meal.reason)}</p>` : ""}
      <div class="drinks-meal__picks">${picks.join("")}</div>
      ${drinksSelectHtml(meal, data)}
    </li>`;
}

function renderDrinksWeek() {
  const week = drinksWeek();
  $("#drinks-week-range").textContent = week.label;
  $("#drinks-week-offset").textContent = weekOffsetText(state.weekOffset || 0);
  const data = drinks.week;
  const list = $("#drinks-meals");
  if (!data) return;
  $("#drinks-ai").hidden = !(data.ai && !isRegularUser());
  if (!data.meals.length) {
    list.innerHTML = `<li class="muted">${escapeHtml(t("drinks.no_meals"))}</li>`;
    return;
  }
  list.innerHTML = data.meals.map((meal) => drinksMealHtml(meal, data)).join("");
  if (data.searchError) message("#drinks-message", t("drinks.search_failed", { error: data.searchError }), "warning");
}

async function loadDrinksWeek() {
  const loadId = ++drinks.loadId;
  const week = drinksWeek();
  message("#drinks-message", "");
  $("#drinks-week-range").textContent = week.label;
  $("#drinks-week-offset").textContent = weekOffsetText(state.weekOffset || 0);
  $("#drinks-meals").innerHTML = `<li>${loadingHtml(t("drinks.loading"))}</li>`;
  try {
    const data = await jsonFetch(`/api/drinks/week?start=${week.start}&end=${week.end}`);
    if (loadId !== drinks.loadId) return;
    drinks.week = data;
    renderDrinksWeek();
  } catch (error) {
    if (loadId !== drinks.loadId) return;
    $("#drinks-meals").innerHTML = "";
    message("#drinks-message", error.message);
  }
}

// ---- de drankbonus

function drinksOfferHtml(offer) {
  const image = offer.image ? `<img src="${escapeHtml(storeImage(offer.image))}" alt="" loading="lazy" data-hide-on-error>` : '<span class="drinks-pick__noimg"></span>';
  const before = typeof offer.priceBefore === "number" && offer.priceBefore > (offer.price || 0) + 0.005 ? ` <s>${escapeHtml(formatPrice(offer.priceBefore))}</s>` : "";
  const percent = typeof offer.percent === "number" && offer.percent > 0 ? ` <span class="drinks-percent">−${escapeHtml(I18N.formatNumber(offer.percent))}%</span>` : "";
  const favorite = offer.favorite ? ` ${badge("watched", t("drinks.fav.badge"))}` : "";
  return `<article class="product-card drinks-card">
      ${image}
      <div class="drinks-card__body">
        <span class="drinks-card__title">${escapeHtml(offer.title)}</span>
        ${offer.unitSize ? `<small>${escapeHtml(offer.unitSize)}</small>` : ""}
        ${offer.promoLabel ? `<small class="bonus">${escapeHtml(offer.promoLabel)}</small>` : ""}
        <small class="product-card__price">${escapeHtml(formatPrice(offer.price))}${before}${percent}</small>
        ${favorite}
      </div>
      <div class="drinks-card__links">${drinksFavoriteButton({ productId: offer.id })}${drinksStoreLink(offer.url)}</div>
    </article>`;
}

function renderDrinksBonus() {
  const data = drinks.bonus;
  if (!data) return;
  const kinds = Object.keys(data.counts || {});
  if (!kinds.includes(drinks.kind)) drinks.kind = kinds[0] || "alcohol_free";
  $("#drinks-kinds").innerHTML = kinds
    .map((kind) => {
      const active = kind === drinks.kind;
      return `<button type="button" class="segmented__item${active ? " is-active" : ""}" data-drinks-kind="${kind}" aria-pressed="${active}">${escapeHtml(t(DRINK_KINDS[kind]))} <span class="offer-chip__count">${escapeHtml(I18N.formatNumber(data.counts[kind] || 0))}</span></button>`;
    })
    .join("");
  const items = (data.groups || {})[drinks.kind] || [];
  $("#drinks-bonus").innerHTML = items.length
    ? items.map(drinksOfferHtml).join("")
    : `<p class="muted">${escapeHtml(data.syncedAt ? t("drinks.bonus.none") : t("drinks.bonus.not_synced"))}</p>`;
}

async function loadDrinksBonus() {
  message("#drinks-bonus-message", "");
  $("#drinks-bonus").innerHTML = loadingHtml();
  try {
    drinks.bonus = await jsonFetch(`/api/drinks/bonus?week=${drinksWeek().start}`);
    renderDrinksBonus();
  } catch (error) {
    $("#drinks-bonus").innerHTML = "";
    message("#drinks-bonus-message", error.message);
  }
}

// ---- favorieten

function drinksFavoriteHtml(product) {
  const image = product.image ? `<img src="${escapeHtml(storeImage(product.image))}" alt="" loading="lazy" data-hide-on-error>` : '<span class="watched-result__noimg"></span>';
  const state_ = product.inBonus
    ? `${badge("bonus", product.promoLabel || t("drinks.bonus_badge"))}${product.validUntil ? ` <small>${escapeHtml(t("drinks.until", { date: formatDate(product.validUntil.slice(0, 10)) }))}</small>` : ""}`
    : `<small>${escapeHtml(t("drinks.fav.not_in_bonus"))}</small>`;
  return `<li class="watched-result drinks-fav-item${product.inBonus ? " is-bonus" : ""}">
      ${image}
      <div>
        <strong>${escapeHtml(product.title)}</strong>
        <small>${escapeHtml([t(DRINK_KINDS[product.kind] || "drinks.kind.misc"), product.unitSize].filter(Boolean).join(" · "))} · ${escapeHtml(formatPrice(product.price))}</small>
        <span>${state_}</span>
      </div>
      <div class="drinks-pick__links">${drinksFavoriteButton(product)}${drinksStoreLink(product.url)}</div>
    </li>`;
}

function renderDrinksFavorites() {
  const data = drinks.favorites;
  if (!data) return;
  $("#drinks-favorites").innerHTML = data.products.length
    ? data.products.map(drinksFavoriteHtml).join("")
    : `<li class="muted">${escapeHtml(t("drinks.fav.none"))}</li>`;
}

async function loadDrinksFavorites() {
  message("#drinks-fav-message", "");
  try {
    drinks.favorites = await jsonFetch(`/api/drinks/favorites?week=${drinksWeek().start}`);
    renderDrinksFavorites();
  } catch (error) {
    message("#drinks-fav-message", error.message);
  }
}

function renderDrinksResults() {
  $("#drinks-results").innerHTML = drinks.results
    .map((product) => {
      const image = product.image ? `<img src="${escapeHtml(storeImage(product.image))}" alt="" loading="lazy" data-hide-on-error>` : '<span class="watched-result__noimg"></span>';
      const bonus = product.onOffer ? ` ${badge("bonus", product.offerLabel || t("drinks.bonus_badge"))}` : "";
      return `<li class="watched-result">
          ${image}
          <div>
            <strong>${escapeHtml(product.title)}</strong>
            <small>${escapeHtml([t(DRINK_KINDS[product.kind] || "drinks.kind.misc"), product.unitSize].filter(Boolean).join(" · "))} · ${escapeHtml(formatPrice(product.price))}${bonus}</small>
          </div>
          <div class="drinks-pick__links">${drinksFavoriteButton(product)}</div>
        </li>`;
    })
    .join("");
}

async function searchDrinks() {
  const query = $("#drinks-search").value.trim();
  const searchId = ++drinks.searchId;
  message("#drinks-fav-message", "");
  if (!query) {
    drinks.results = [];
    renderDrinksResults();
    return;
  }
  $("#drinks-results").innerHTML = `<li class="muted">${escapeHtml(t("watched.searching"))}</li>`;
  try {
    const data = await jsonFetch(`/api/drinks/search?${new URLSearchParams({ q: query })}`);
    if (searchId !== drinks.searchId) return;
    drinks.results = data.products || [];
    renderDrinksResults();
    if (!drinks.results.length) $("#drinks-results").innerHTML = `<li class="muted">${escapeHtml(t("drinks.fav.no_results", { query }))}</li>`;
  } catch (error) {
    if (searchId !== drinks.searchId) return;
    $("#drinks-results").innerHTML = "";
    message("#drinks-fav-message", error.message);
  }
}

function loadDrinks() {
  loadDrinksWeek();
  loadDrinksBonus();
  loadDrinksFavorites();
}

// Een favoriet aan- of uitzetten, waar de knop ook staat; daarna de lijsten met de nieuwe stand.
async function toggleDrinkFavorite(button) {
  const id = button.dataset.drinksFav;
  const known =
    drinks.results.find((product) => String(product.productId) === id) ||
    (drinks.favorites?.products || []).find((product) => String(product.productId) === id) ||
    Object.values(drinks.bonus?.groups || {}).flat().map((offer) => ({ ...offer, productId: offer.id })).find((offer) => String(offer.productId) === id) ||
    (drinks.week?.meals || []).flatMap((meal) => Object.values(meal.products)).find((product) => product && String(product.productId) === id) ||
    null;
  button.disabled = true;
  try {
    await watchedToggle("ah", id, known ? { title: known.title, unitSize: known.unitSize, price: known.price, image: known.image } : null);
    renderDrinksResults();
    renderDrinksWeek();
    await Promise.all([loadDrinksFavorites(), loadDrinksBonus()]);
  } catch (error) {
    button.disabled = false;
    message("#drinks-fav-message", error.message);
  }
}

$("#offers-drinks").addEventListener("click", (event) => {
  const fav = event.target.closest("[data-drinks-fav]");
  if (fav) {
    toggleDrinkFavorite(fav);
    return;
  }
  const kind = event.target.closest("[data-drinks-kind]");
  if (kind) {
    drinks.kind = kind.dataset.drinksKind;
    renderDrinksBonus();
    return;
  }
  const week = event.target.closest("[data-drinks-week]");
  if (week) {
    setPlanWeek((state.weekOffset || 0) + Number(week.dataset.drinksWeek));
    loadDrinks();
  }
});
$("#drinks-meals").addEventListener("change", async (event) => {
  const select = event.target.closest("[data-drinks-style]");
  if (!select) return;
  select.disabled = true;
  try {
    await jsonFetch("/api/drinks/style", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ recipe: select.dataset.drinksStyle, [select.dataset.drinksField]: select.value }),
    });
    toast(t("common.saved"));
    await loadDrinksWeek();
  } catch (error) {
    select.disabled = false;
    message("#drinks-message", error.message);
  }
});
$("#drinks-reload").addEventListener("click", loadDrinks);
$("#drinks-ai").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const week = drinksWeek();
  button.disabled = true;
  message("#drinks-message", t("drinks.ai_busy"), "info");
  try {
    const result = await jsonFetch("/api/drinks/ai", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ start: week.start, end: week.end }),
    });
    message("#drinks-message", t("drinks.ai_done", { chosen: I18N.formatNumber(result.chosen || 0), meals: I18N.formatNumber(result.meals || 0) }), "success");
    await loadDrinksWeek();
  } catch (error) {
    message("#drinks-message", error.message);
  } finally {
    button.disabled = false;
  }
});
$("#drinks-notes").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  if (!(await confirmDialog(t("drinks.notes_confirm"), { confirm: t("drinks.notes") }))) return;
  const week = drinksWeek();
  button.disabled = true;
  message("#drinks-message", t("drinks.notes_busy"), "info");
  try {
    const result = await jsonFetch("/api/drinks/mealie-notes", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ start: week.start, end: week.end }),
    });
    const text = t("drinks.notes_done", { changed: I18N.formatNumber(result.changed || 0), recipes: I18N.formatNumber(result.recipes || 0) });
    message("#drinks-message", result.failed ? `${text} ${t("drinks.notes_failed", { failed: I18N.formatNumber(result.failed) })}` : text, result.failed ? "warning" : "success");
  } catch (error) {
    message("#drinks-message", error.message);
  } finally {
    button.disabled = false;
  }
});
$("#drinks-search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  searchDrinks();
});
document.querySelector('.subtab[data-subtab="offers-drinks"]').addEventListener("click", loadDrinks);
window.addEventListener("ms:languagechange", () => {
  renderDrinksWeek();
  renderDrinksBonus();
  renderDrinksFavorites();
  renderDrinksResults();
});
