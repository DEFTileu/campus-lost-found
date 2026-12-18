// Texts live in locales/<language>.json; the server sends the community languages, default first.
const strings = await fetch("/api/texts").then((response) => response.json());

const telegram = window.Telegram?.WebApp;
const initData = telegram?.initData || "";
const languageOf = (code) => code?.toLowerCase().split(/[-_]/)[0];
let language = languageOf(telegram?.initDataUnsafe?.user?.language_code || navigator.language);
if (!Object.hasOwn(strings, language)) language = Object.keys(strings)[0];
const t = (key) => strings[language][key];
const screen = document.querySelector("#screen");
const feedback = document.querySelector("#feedback");
const navigation = document.querySelector("#navigation");
const home = document.querySelector("#home");
const mine = document.querySelector("#mine");
const adminNav = document.querySelector("#admin");
const fallbackBack = document.querySelector("#back");
const nativeBack = telegram?.isVersionAtLeast?.("6.1") ? telegram.BackButton : null;
const mainButton = initData ? telegram?.MainButton : null;

let me;
// Same rule as the bot: a canonical place is shown by its first alias from community.yaml.
const placeLabel = (place) => {
  const name = me?.community?.places?.[place]?.[0] || place;
  return name ? name[0].toUpperCase() + name.slice(1) : name;
};
let view;
let form;
let feedKind = "found";
const drafts = new Map();
let feedRequest = 0;
let busy = false;
let primary;
let ticketRequest = 0;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function skeleton(kind) {
  const root = element("div");
  root.setAttribute("aria-busy", "true");
  const shapes = element("div", null, "skeleton flow");
  shapes.setAttribute("aria-hidden", "true");
  root.append(element("span", t("loading"), "sr-only"), shapes);

  function group(className, ...parts) {
    const box = element("div", null, className);
    for (const part of parts) box.append(element("div", null, `placeholder ${part}`));
    return box;
  }

  if (kind === "stats") {
    const tiles = element("div", null, "tiles");
    for (let i = 0; i < 6; i++) tiles.append(group("tile flow", "number", "short"));
    const bars = group("card flow", "heading");
    for (let i = 0; i < 4; i++) bars.append(group("bar-row", "short", "track", "value"));
    shapes.append(tiles, bars);
  } else if (kind === "logs") {
    for (let i = 0; i < 5; i++) shapes.append(group("log-row", "heading", "short"));
  } else {
    if (kind === "start") {
      shapes.append(group("report-options", "action", "action"), group("tabs", "tab", "tab"));
    }
    for (let i = 0; i < 3; i++) {
      const card = element("div", null, "card");
      if (i === 0) card.append(element("div", null, "placeholder cover"));
      card.append(group("flow", "heading", "tag", "line", "short"));
      shapes.append(card);
    }
  }
  return root;
}

function button(key, action, className) {
  const node = element("button", t(key), className);
  node.type = "button";
  if (action) node.addEventListener("click", action);
  return node;
}

const paths = {
  expand: "M4 10V4h6 M14 4h6v6 M20 14v6h-6 M10 20H4v-6",
  plus: "M12 4v16M4 12h16",
  home: "M3 4h18v6H3z M3 14h8v6H3z M15 14h6v6h-6z",
  mine: "M8 5H5v16h14V5h-3 M8 3h8v4H8z M9 12h6 M9 16h4",
  admin: "M12 2 3 6v6q1 6 9 10 8-4 9-10V6z M8 12l3 3 5-6",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6",
  found: "M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5 M12 12v10 M8 4.5l9 5",
  pin: "M20 10q0 5-8 12-8-7-8-12a8 8 0 1 1 16 0 M15 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  next: "M9 6l6 6-6 6",
  broadcast: "M3 10h5l12-6v16L8 14H3z M6 14l2 6h3l-2-6",
  analytics: "M4 20V9 M12 20V3 M20 20V13",
  headphones: "M3 15V11a9 9 0 0 1 18 0v4 M3 13h5v8H5q-2 0-2-3z M21 13h-5v8h3q2 0 2-3z",
  bag: "M9 6V3h6v3 M4 11q0-5 5-5h6q5 0 5 5v10H4z M8 21v-7h8v7 M8 10h8",
  keys: "M14 14a6 6 0 1 0-4-4l-8 8v4h4v-3h3z M16 7h.1",
  id_card: "M2 5h20v14H2z M6 10h3v4H6z M13 10h5 M13 14h3",
  phone: "M6 2h12v20H6z M11 18h2",
  bottle: "M9 3h6v5l3 4v9H6v-9l3-4z M9 6h6 M7 14h10",
  clothing: "M8 3 2 7l3 5 2-1v10h10V11l2 1 3-5-6-4a4 4 0 0 1-8 0Z",
  jewelry: "M7 3h10l5 6-10 12L2 9z M2 9h20 M12 3 8 9l4 12 4-12z",
  laptop: "M4 16V4h16v12H4z M4 16l-2 4h20l-2-4",
  wallet: "M21 9V7H5a2 2 0 0 1 0-4h13v4 M3 5v14q0 2 2 2h16v-5 M22 11h-5a2 2 0 0 0 0 5h5z",
  charger: "M8 3v5 M16 3v5 M5 8h14v2a7 7 0 0 1-14 0z M12 17v5",
  stationery: "M3 16 17 2l5 5L8 21l-6 1z M14 5l5 5 M3 16l5 5",
  clock: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 6v6l4 2",
};

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", Object.hasOwn(paths, name) ? paths[name] : paths.found);
  svg.append(path);
  return svg;
}

function searchBox(key, update) {
  const box = element("label", null, "search");
  const input = element("input");
  input.type = "search";
  input.maxLength = 120;
  input.placeholder = t(key);
  input.setAttribute("aria-label", t(key));
  let timer;
  input.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (box.isConnected || trail.some(s => s.nodes.includes(box))) update(input.value.trim());
    }, 230);
  };
  box.append(icon("search"), input);
  return box;
}

function localizeShell() {
  document.documentElement.lang = language;
  home.textContent = t("home");
  mine.textContent = t("mine");
  adminNav.textContent = t("admin");
  for (const nav of [home, mine, adminNav]) nav.prepend(icon(nav.id));
  fallbackBack.textContent = t("back");
  fallbackBack.prepend(icon("next"));
}

// Follow Telegram's light or dark theme (the system one outside Telegram) and paint its chrome to match.
function paintTelegram() {
  const light = telegram?.colorScheme ? telegram.colorScheme === "light" : matchMedia("(prefers-color-scheme: light)").matches;
  document.documentElement.dataset.theme = light ? "light" : "dark";
  const style = getComputedStyle(document.documentElement);
  const color = (name) => style.getPropertyValue(name).trim();
  if (telegram?.isVersionAtLeast?.("6.1")) {
    telegram.setHeaderColor(color("--bg"));
    telegram.setBackgroundColor(color("--bg"));
  }
  mainButton?.setParams({ color: color("--accent"), text_color: color("--on-accent") });
}

const errorByStatus = {
  401: "expiredSession", 403: "forbidden", 409: "stale", 422: "invalid", 429: "limited",
};

async function request(path, body) {
  const headers = { "X-Telegram-Init-Data": initData };
  const options = { headers, cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error(t("offline"));
  }
  if (!response.ok) throw new Error(t(errorByStatus[response.status] || "error"));
  return response;
}

async function api(path, body) {
  return (await request(path, body)).json();
}

function notice(message = "", isError = false) {
  feedback.textContent = message;
  feedback.hidden = !message;
  feedback.dataset.error = String(isError);
  if (isError) feedback.scrollIntoView({ block: "nearest" });
}

function setBusy(value, message = "") {
  busy = value;
  screen.setAttribute("aria-busy", String(value));
  document.querySelectorAll("button, input, textarea").forEach((control) => {
    control.disabled = value;
  });
  if (value) {
    mainButton?.disable();
    if (message) notice(message);
  } else {
    mainButton?.enable();
  }
}

async function perform(action, message) {
  if (busy) return;
  notice();
  setBusy(true, message);
  try {
    await action();
  } catch (error) {
    notice(error.message || t("error"), true);
  } finally {
    setBusy(false);
  }
}

function show(next, title) {
  if (["feed", "mine", "admin", "match"].includes(next)) trail.length = 0;
  view = next;
  primary = undefined;
  mainButton?.hide();
  const needsBack = ["form", "confirm", "match", "detail"].includes(next);
  if (needsBack) nativeBack?.show();
  else nativeBack?.hide();
  fallbackBack.hidden = !needsBack || Boolean(nativeBack);
  navigation.hidden = !me || ["form", "confirm", "detail"].includes(next);
  home.removeAttribute("aria-current");
  mine.removeAttribute("aria-current");
  adminNav.removeAttribute("aria-current");
  if (next === "admin") adminNav.setAttribute("aria-current", "page");
  if (next === "feed") home.setAttribute("aria-current", "page");
  if (next === "mine" || next === "match") mine.setAttribute("aria-current", "page");
  screen.dataset.view = next;
  const heading = element("h1", title);
  heading.tabIndex = -1;
  if (next === "start") heading.className = "sr-only";
  screen.replaceChildren(heading);
  heading.focus({ preventScroll: true });
  notice();
  window.scrollTo(0, 0);
}

function setPrimary(key, action) {
  primary = action;
  if (mainButton) {
    mainButton.setText(t(key));
    mainButton.show();
  }
}

function failure(panel, error, retry) {
  panel.replaceChildren(
    element("p", error.message || t("error"), "empty"),
    button("retry", retry, "quiet"),
  );
}

function dateText(value) {
  const date = new Date(value + "T00:00:00Z");
  const thisYear = date.getUTCFullYear() === new Date().getUTCFullYear();
  return new Intl.DateTimeFormat(language, thisYear
    ? { day: "numeric", month: "short", timeZone: "UTC" }
    : { dateStyle: "medium", timeZone: "UTC" }).format(date);
}

function dateRange(data) {
  const { date_from: start, date_to: end } = data;
  if (!start) return end ? dateText(end) : "";
  return end && end !== start ? [dateText(start), dateText(end)].join(" – ") : dateText(start);
}

// Photos need the Mini App credentials, so they load as blobs instead of a plain <img src>.
function photo(key, label = t("photo")) {
  const frame = element("span", null, "photo");
  const image = element("img");
  image.alt = label;
  frame.append(image);
  request(`/api/photos/${encodeURIComponent(key)}`)
    .then((response) => response.blob())
    .then((blob) => {
      const url = URL.createObjectURL(blob);
      image.addEventListener("load", () => URL.revokeObjectURL(url), { once: true });
      image.src = url;
    })
    .catch(() => {
      frame.classList.add("broken");
      image.replaceWith(element("span", t("photoError"), "unavailable"));
    });
  return frame;
}

// Keep the actual list, including its query, loaded pages and keyboard focus.
const trail = [];
function rememberScreen() {
  trail.push({ view, nodes: [...screen.children], y: window.scrollY, focus: document.activeElement });
}

function restoreScreen() {
  const previous = trail.pop();
  show(previous.view, "");
  screen.replaceChildren(...previous.nodes);
  previous.focus?.focus({ preventScroll: true });
  window.scrollTo(0, previous.y);
}

function itemName(data) {
  return data.item === "🔒" ? t("safeTitle") : data.item;
}

function ticketStage(ticket, pairs) {
  if (ticket.status === "closed") {
    return ticket.close_reason === "returned" ? "returned" : ticket.close_reason === "expired" ? "expired" : "closed";
  }
  const connected = pairs.find(([m]) => m.state === "connected")?.[0];
  if (connected?.disputed_at) return "disputed";
  if (connected?.handed_at) return ticket.kind === "lost" ? "confirmReceipt" : "receipt";
  if (connected) return "connected";
  if (["pending", "hidden"].includes(ticket.moderation)) return ticket.moderation;
  if (pairs.some(([m]) => m.state === "accepted")) return "accepted";
  if (pairs.some(([m]) => m.state === "claimed")) return ticket.kind === "found" ? "claimReview" : "claimed";
  if (ticket.status === "stale_check") return "stale_check";
  if (pairs.some(([m]) => ["notified", "silent"].includes(m.state))) return "notified";
  if (ticket.shelf) return "stored";
  const latest = pairs[0]?.[0].state;
  if (latest === "declined") return "claimDeclined";
  if (latest === "expired") return "claimExpired";
  return ticket.kind === "found" ? "noClaim" : "noMatch";
}

function contactRow(contact, incoming) {
  const row = element("div", null, "contact-row");
  const link = element("a", contact);
  if (/^@[A-Za-z0-9_]+$/.test(contact)) link.href = "https://t.me/" + contact.slice(1);
  else if (/^\+?\d+$/.test(contact)) link.href = "tel:" + contact;
  row.append(element("span", t(incoming ? "ownerContact" : "finderContact")), link);
  return row;
}

function summaryCard(data, pairs = null) {
  const waiting = pairs?.some(([m]) => m.state === "connected" && m.handed_at);
  const name = itemName(data);
  const open = element("button", null, "listing");
  open.type = "button";
  open.onclick = () => showDetail(data, pairs, waiting);
  const cover = data.photo_keys?.[0];
  const art = cover ? photo(cover, "") : element("span", null, "illustration");
  if (!cover) {
    art.dataset.category = data.item_category;
    art.append(icon(data.item_category));
  }
  const copy = element("span", null, "listing-copy");
  const where = placeLabel(data.place_text);
  const when = dateRange(data);
  if (pairs) {
    const stage = ticketStage(data, pairs);
    open.dataset.stage = stage;
    copy.append(element("span", t(stage), "reason"));
  }
  copy.append(element("strong", name));
  if (where) {
    const location = element("span", where, "location");
    location.prepend(icon("pin"));
    copy.append(location);
  }
  const kind = pairs ? t(data.kind === "found" ? "foundItem" : "lostItem") : "";
  if (kind || when) copy.append(element("span", [kind, when].filter(Boolean).join(" · "), "when"));
  open.append(art, copy, icon("next"));
  return open;
}

function enablePreview(frame) {
  const image = frame.querySelector("img");
  const expand = button("expandPhoto", () => {
    const viewer = element("dialog", null, "viewer");
    viewer.setAttribute("aria-label", image.alt);
    const close = button("back", () => viewer.close());
    viewer.append(image, close);
    screen.append(viewer);
    viewer.onclose = () => {
      frame.prepend(image);
      viewer.remove();
    };
    viewer.showModal();
  }, "expand-photo");
  expand.prepend(icon("expand"));
  expand.setAttribute("aria-haspopup", "dialog");
  image.addEventListener("load", () => frame.append(expand), { once: true });
}

function showDetail(data, pairs, waiting) {
  const own = pairs !== null;
  rememberScreen();
  const name = itemName(data);
  const number = (own ? data.id : data.ticket_id)?.slice(0, 8);
  show("detail", name);
  const title = screen.querySelector("h1");
  const kind = t(data.kind === "found" ? "foundItem" : "lostItem");
  const line = element("div", null, "ticket-line");
  line.append(element("b", kind), element("span", number ? "#" + number : ""));
  title.before(line);
  if (data.photo_keys?.length) {
    const gallery = element("div", null, "gallery");
    gallery.tabIndex = 0;
    gallery.setAttribute("aria-label", t("photo"));
    data.photo_keys.forEach((key, i) => {
      const frame = photo(key, name + " " + (i + 1));
      if (data.photo_keys.length > 1) frame.append(element("span", (i + 1) + " / " + data.photo_keys.length, "caption"));
      enablePreview(frame);
      gallery.append(frame);
    });
    line.before(gallery);
  }
  const facts = element("dl", null, "ticket-facts glass");
  function fact(symbol, label, value) {
    const row = element("div");
    const term = element("dt", t(label));
    term.prepend(icon(symbol));
    row.append(term, element("dd", value || t("unknown")));
    facts.append(row);
  }
  const category = t("category_" + data.item_category);
  if (category && category.toLowerCase() !== name.toLowerCase()) {
    fact(data.item_category, "categoryLabel", category);
  }
  if (data.item !== "🔒") fact("pin", "placeLabel", placeLabel(data.place_text));
  fact("clock", "date", dateRange(data));
  if (own) {
    if (data.created_at) fact("mine", "createdLabel", new Intl.DateTimeFormat(language, { dateStyle: "medium" }).format(new Date(data.created_at)));
    fact("mine", "statusLabel", t(ticketStage(data, pairs)));
    if (data.shelf) fact("found", "desk", t("stored"));
    if (data.moderation && data.moderation !== "visible") fact("admin", "publicationLabel", t(data.moderation));
  }
  screen.append(facts);
  const attrs = own && data.attributes;
  const marks = attrs && [attrs.brand, attrs.model, ...(attrs.colors || []), ...(attrs.marks || [])].filter(Boolean).join(", ");
  for (const [label, value] of [["description", data.original_text], ["details", marks]]) {
    if (!value || value === name) continue;
    const section = element("section", null, "glass narrative");
    section.append(element("h2", t(label)), element("p", value));
    screen.append(section);
  }
  if (own) {
    if (pairs.length) {
      screen.append(element("h2", t("matches")), ...pairs.map(pair =>
        matchCard(pair, data.kind === "found", "", data)));
    }
    ticketActions(data, waiting, screen);
  } else {
    const opposite = data.kind === "found" ? "lost" : "found";
    const action = button(opposite === "lost" ? "newLost" : "newFound", () => startForm(opposite), "task");
    screen.append(element("p", t("matchingHint"), "hint"), action);
  }
}

function card(data, status) {
  const entry = element("article", null, "card");
  const cover = data.photo_keys?.[0];
  const title = element("div", null, "card-title");
  const name = itemName(data);
  title.append(element("h3", name));
  const metadata = [placeLabel(data.place_text), dateRange(data), data.has_photo && !cover ? t("withPhoto") : ""]
    .filter(Boolean).join(" · ");
  if (metadata) title.append(element("p", metadata, "chip"));
  if (cover) {
    const figure = photo(cover, name);
    figure.classList.add("cover");
    figure.append(title);
    entry.append(figure);
  } else {
    entry.append(title);
  }
  if (status) entry.append(element("span", t(status) || status, `pill ${status}`));
  if (data.original_text && data.original_text !== data.item) {
    entry.append(element("p", data.original_text, "note"));
  }
  return entry;
}

function reportChooser() {
  const sheet = element("dialog", null, "chooser");
  sheet.setAttribute("aria-label", t("newReport"));
  let startY;
  const handle = button("dismiss", (event) => {
    if (!event.detail || Math.abs(event.clientY - startY) < 8) dismiss();
  }, "sheet-handle");
  handle.setAttribute("aria-label", t("dismiss"));
  handle.textContent = "";
  sheet.append(handle, element("h2", t("newReport")));

  function dismiss() {
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      sheet.close();
      return;
    }
    const slide = sheet.animate(
      [{ transform: getComputedStyle(sheet).transform }, { transform: "translateY(100%)" }],
      { duration: 175, easing: "ease-in" },
    );
    slide.onfinish = () => sheet.close();
    sheet.addEventListener("close", () => slide.cancel(), { once: true });
  }

  // Native dialogs receive backdrop clicks on the dialog itself, just like padding.
  sheet.onclick = (event) => {
    if (event.target !== sheet) return;
    const bounds = sheet.getBoundingClientRect();
    const { clientX: x, clientY: y } = event;
    if (x < bounds.left || x > bounds.right || y < bounds.top || y > bounds.bottom) dismiss();
  };

  handle.onpointerdown = (event) => {
    if (!event.isPrimary || event.button !== 0) return;
    handle.setPointerCapture(event.pointerId);
    startY = event.clientY;
  };
  handle.onpointermove = (event) => {
    if (!handle.hasPointerCapture(event.pointerId)) return;
    sheet.style.transform = `translateY(${Math.max(0, event.clientY - startY)}px)`;
  };
  handle.onpointerup = (event) => {
    if (!handle.hasPointerCapture(event.pointerId)) return;
    if (event.clientY - startY >= 48) dismiss();
    sheet.style.transform = "";
  };
  handle.onpointercancel = () => { sheet.style.transform = ""; };
  for (const kind of ["lost", "found"]) {
    const choice = button(kind, () => {
      sheet.close();
      startForm(kind);
    }, "report");
    choice.prepend(icon(kind === "lost" ? "search" : "found"));
    choice.append(icon("next"));
    sheet.append(choice);
  }
  sheet.onclose = () => {
    if (view === "feed" && !sheet.open) nativeBack?.hide();
  };
  return sheet;
}

function showFeed() {
  show("feed", t("title"));
  const header = element("header", null, "feed-header");
  const sheet = reportChooser();
  const add = button("addReport", () => {
    sheet.showModal();
    nativeBack?.show();
  }, "create");
  add.setAttribute("aria-haspopup", "dialog");
  add.setAttribute("aria-label", t("newReport"));
  add.prepend(icon("plus"));
  header.append(screen.querySelector("h1"), add);
  const tabs = element("div", null, "tabs");
  tabs.classList.add("feed-tabs");
  const list = element("section", null, "flow");
  list.setAttribute("aria-label", t("home"));
  list.setAttribute("aria-live", "polite");
  const choices = {
    lost: button("lostTab", () => load("lost")),
    found: button("foundTab", () => load("found")),
  };
  tabs.append(choices.found, choices.lost);
  let query = "";
  const search = searchBox("search", (value) => { query = value; load(feedKind); });
  list.classList.add("listings");
  screen.append(header, search, tabs, list, sheet);

  async function load(kind, offset = 0) {
    feedKind = kind;
    for (const [key, choice] of Object.entries(choices)) {
      choice.setAttribute("aria-pressed", String(key === kind));
    }
    const id = ++feedRequest;
    if (!offset) list.replaceChildren(skeleton("cards"));
    try {
      const params = new URLSearchParams({kind, q: query, offset, limit: 21});
      const cards = await api(`/api/feed?${params}`);
      if (id !== feedRequest) return;
      if (!offset) list.replaceChildren();
      list.querySelector(".more")?.remove();
      for (const item of cards.slice(0, 20)) list.append(summaryCard(item));
      if (cards.length > 20) list.append(button("more", () => load(kind, offset + 20), "quiet more"));
      if (!list.children.length) {
        list.append(element("p", t(query ? "noResults" : kind === "lost" ? "emptyLost" : "emptyFound"), "empty"));
        if (query) list.append(button("clearSearch", () => {
          search.querySelector("input").value = query = "";
          load(kind);
        }, "quiet"));
      }
    } catch (error) {
      if (id === feedRequest) failure(list, error, () => load(kind));
    }
  }

  load(feedKind);
}

function startForm(kind) {
  rememberScreen();
  form = drafts.get(kind) || { kind, files: [], publish: me.community.channel?.publish_by_default ?? true };
  drafts.set(kind, form);
  drawForm();
}

function field(tag, key, value, type) {
  const label = element("label", t(key));
  const input = element(tag);
  if (type) input.type = type;
  if (value != null) input.value = value;
  label.append(input);
  return [label, input];
}

function photoData(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",", 2)[1]);
    reader.onerror = () => reject(new Error(t("photoError")));
    reader.readAsDataURL(file);
  });
}

function drawForm() {
  show("form", t(form.kind === "lost" ? "newLost" : "newFound"));
  const editor = element("form", null, "form");
  const [description, text] = field("textarea", "describe", form.text);
  text.placeholder = t("describeHint");
  text.required = true;
  text.rows = 3;
  const [places, place] = field("input", "place", form.place, "text");
  place.placeholder = t("placeHint");
  const suggestions = element("datalist");
  suggestions.id = "places";
  for (const place of Object.keys(me.community.places || {})) {
    suggestions.append(new Option(placeLabel(place)));
  }
  place.setAttribute("list", suggestions.id);
  const dates = element("div", null, "dates");
  const [dateFrom, from] = field("input", "dateFrom", form.from, "date");
  const [dateTo, to] = field("input", "dateTo", form.to, "date");
  dates.append(dateFrom, dateTo);
  const dateFields = element("div");
  dateFields.append(dates, element("p", t("dateHint"), "hint"));

  const photos = element("input", null, "sr-only");
  photos.type = "file";
  photos.accept = "image/*";
  photos.multiple = true;
  const addPhoto = element("label", null, "photo add");
  addPhoto.title = t("choosePhoto");
  addPhoto.append(element("span", "+"), element("span", t("choosePhoto")), photos);
  const strip = element("div", null, "photos picker");
  const photoBlock = element("div");
  photoBlock.append(element("p", t("photo"), "label"), strip, element("p", t("photoHint"), "hint"));
  function updatePhotos() {
    strip.replaceChildren(...form.files.map((file, index) => {
      const tile = element("div", null, "photo");
      const image = element("img");
      const url = URL.createObjectURL(file);
      image.alt = file.name;
      image.addEventListener("load", () => URL.revokeObjectURL(url), { once: true });
      image.src = url;
      const remove = element("button", "×", "remove");
      remove.type = "button";
      remove.setAttribute("aria-label", t("removePhoto") + " " + (index + 1));
      remove.addEventListener("click", () => {
        form.files.splice(index, 1);
        updatePhotos();
      });
      tile.append(image, remove);
      return tile;
    }));
    if (form.files.length < 3) strip.append(addPhoto);
  }
  photos.addEventListener("change", () => {
    const selected = [...form.files, ...photos.files];
    photos.value = "";
    if (selected.length > 3 || selected.some((file) => file.size > 8 * 1024 * 1024)) {
      notice(t("photoLimit"), true);
      return;
    }
    form.files = selected;
    notice();
    updatePhotos();
  });
  updatePhotos();

  const publish = element("input");
  publish.type = "checkbox";
  publish.checked = form.publish;
  publish.setAttribute("role", "switch");
  const publication = element("label", null, "check");
  publication.append(document.createTextNode(t("publication")), publish);

  const submit = button("preview", null, "primary");
  submit.type = "submit";
  const itemBlock = element("section", null, "glass fields");
  itemBlock.append(description, photoBlock);
  const locationBlock = element("section", null, "glass fields");
  locationBlock.append(places, suggestions, dateFields);
  editor.append(itemBlock, locationBlock, publication, submit);
  photoBlock.append(element("p", t("privacy"), "hint"));
  place.enterKeyHint = "done";
  editor.addEventListener("input", () => {
    Object.assign(form, {text: text.value, place: place.value, from: from.value, to: to.value, publish: publish.checked});
    to.setCustomValidity("");
  });
  screen.append(editor);
  setPrimary("preview", () => editor.requestSubmit());

  editor.addEventListener("submit", (event) => {
    event.preventDefault();
    const reportText = text.value.trim();
    if (!reportText) {
      notice(t("invalid"), true);
      text.focus();
      return;
    }
    if (from.value && to.value && from.value > to.value) {
      to.setCustomValidity(t("dateOrder"));
      to.reportValidity();
      to.focus();
      return;
    }
    Object.assign(form, {
      text: text.value, place: place.value, from: from.value, to: to.value, publish: publish.checked,
    });
    perform(async () => {
      const start = form.from || form.to || null;
      const end = form.to || start;
      const reply = await api("/api/drafts", {
        kind: form.kind,
        text: reportText,
        place_text: form.place.trim() || null,
        date_from: start,
        date_to: end,
        date_status: !start ? "unknown" : start === end ? "exact" : "range",
        publish_to_channel: form.publish,
        photos: await Promise.all(form.files.map(photoData)),
      });
      if (reply.kind !== "confirm" || !reply.draft || !reply.confirm_token) {
        throw new Error(reply.text || t("error"));
      }
      showConfirmation(reply);
    }, t("processing"));
  });
}

function addPhotos(container, keys) {
  if (!keys?.length) return;
  const gallery = element("div", null, "photos");
  gallery.append(...keys.map((key, index) => photo(key, t("photo") + " " + (index + 1))));
  container.append(gallery);
}

function showConfirmation(reply) {
  show("confirm", t("understood"));
  const draft = reply.draft;
  const fields = draft.fields;
  const attrs = fields.attributes || {};
  const properties = [
    ["item", fields.item], ["place", placeLabel(fields.place_text)], ["date", dateRange(fields)],
    ["details", [attrs.brand, attrs.model, ...(attrs.colors || []), ...(attrs.marks || [])]
      .filter(Boolean).join(", ")],
    ["original", draft.original_text],
  ];
  addPhotos(screen, draft.photo_keys);
  const facts = element("div", null, "facts");
  for (const [key, value] of properties) {
    const fact = element("div", null, `fact fact-${key}`);
    fact.append(element("span", t(key)), element("b", value || t("unknown")));
    facts.append(fact);
  }
  screen.append(facts, element("p", t(draft.publish_to_channel ? "both" : "feedOnly"), "hint"));
  if (fields.conflicts?.length) {
    const warning = element("section", null, "conflicts");
    const list = element("ul");
    list.append(...fields.conflicts.map((conflict) => element("li", conflict)));
    warning.append(element("h2", t("review")), list);
    screen.append(warning);
  }
  const path = `/api/drafts/${encodeURIComponent(draft.id)}`;
  const save = () => perform(async () => {
    const result = await api(`${path}/save`, {
      version: draft.version, confirm_token: reply.confirm_token,
    });
    if (result.kind !== "saved") throw new Error(result.text || t("error"));
    drafts.delete(form.kind);
    form = undefined;
    await showMine();
    notice(t("saved"));
  }, t("processing"));
  const fixDraft = () => perform(async () => {
    const result = await api(`${path}/fix`, { version: draft.version });
    if (result.kind === "error") throw new Error(result.text || t("error"));
    drawForm();
  });
  const actions = element("div", null, "actions");
  actions.append(button("fix", fixDraft), button("save", save, "primary"));
  screen.append(actions);
  setPrimary("save", save);
}

function sameID(first, second) {
  return first.replaceAll("-", "").toLowerCase() === second.replaceAll("-", "").toLowerCase();
}

function confirmReturn(action) {
  if (telegram?.isVersionAtLeast?.("6.2") && telegram.showConfirm) {
    telegram.showConfirm(t("confirmReturned"), (yes) => { if (yes) action(); });
  } else if (window.confirm(t("confirmReturned"))) {
    action();
  }
}

function ticketAction(path, body, matchID, doneKey = "updated") {
  return () => perform(async () => {
    await api(path, body);
    await showMine(matchID);
    notice(t(doneKey));
  });
}

function actionRow(container, ...buttons) {
  const row = element("div", null, "actions");
  row.append(...buttons);
  container.append(row);
}

function ticketActions(ticket, waiting, entry) {
  const path = `/api/tickets/${encodeURIComponent(ticket.id)}`;
  if (ticket.status !== "closed") {
    const actions = [];
    if (!waiting && !ticket.shelf && ticket.status === "open") actions.push(button("ownClose", () => {
      if (window.confirm(t("ownClose") + "?")) ticketAction(`${path}/close`, {reason:"owner_closed",confirmed:true})();
    }, "quiet"));
    if (ticket.status === "stale_check") {
      actions.push(
        button("keepLooking", ticketAction(`${path}/still-looking`, { yes: true })),
        button("stopLooking", ticketAction(`${path}/still-looking`, { yes: false })),
      );
    }
    if (actions.length) actionRow(entry, ...actions);
  }
}

// `own` is my side of the pair: its photo goes next to theirs so the owner can compare.
function matchCard([match, other], incoming, currentID, own) {
  const mine = own?.photo_keys?.[0];
  const theirs = other.photo_keys?.[0];
  const entry = card(mine && theirs ? { ...other, photo_keys: [], has_photo: false } : other, match.state);
  entry.classList.add("match");
  if (mine && theirs) {
    const pair = element("div", null, "pair");
    for (const [key, label] of [[mine, "yours"], [theirs, "other"]]) {
      const figure = photo(key, t(label));
      figure.append(element("span", t(label), "caption"));
      pair.append(figure);
    }
    entry.prepend(pair);
  }
  const path = `/api/matches/${encodeURIComponent(match.id)}`;
  if (!incoming && other.claimable !== false && ["notified", "silent"].includes(match.state)) {
    entry.append(element("p", t("maybeYours"), "lede"));
    actionRow(entry, button("claim", ticketAction(`${path}/claim`, {}, currentID), "primary claim"));
  }
  if (incoming && match.state === "claimed") {
    actionRow(entry,
      button("accept", ticketAction(`${path}/respond`, { accept: true }, currentID, "contactBot")),
      button("decline", ticketAction(`${path}/respond`, { accept: false }, currentID)),
    );
  }
  if (match.state === "connected" && own) {
    if (match.contact) entry.append(contactRow(match.contact, incoming));
    if (match.disputed_at) entry.append(element("p", t("disputed"), "note"));
    const canAct = incoming ? !match.handed_at && !own.shelf : Boolean(match.handed_at);
    if (canAct) {
      actionRow(entry, button(incoming ? "handed" : "received", () => confirmReturn(
        ticketAction(`/api/tickets/${own.id}/close`, { reason:"returned", confirmed:true }, currentID),
      ), "claim"));
      if (!incoming && !match.disputed_at) {
        actionRow(entry, button("dispute", ticketAction(`${path}/dispute`, {}, currentID, "disputed"), "quiet"));
      }
    } else {
      entry.append(element("p", t(own.shelf ? "stored" : incoming ? "receipt" : "waitFinder"), "note"));
    }
  }
  if (match.state === "accepted") {
    entry.append(element("p", t("contactBot"), "hint"));
  }
  return entry;
}

async function showMine(matchID = "") {
  const id = ++ticketRequest;
  show(matchID ? "match" : "mine", t(matchID ? "match" : "mine"));
  const panel = element("section", null, "flow");
  panel.setAttribute("aria-live", "polite");
  panel.append(skeleton("cards"));
  screen.append(panel);
  try {
    const { tickets, matches, incoming_claims: incoming } = await api("/api/tickets");
    if (id !== ticketRequest || !panel.isConnected) return;
    panel.replaceChildren();
    const own = (id) => tickets.find((ticket) => sameID(ticket.id, id));
    const outgoing = (pair, id = "") => matchCard(pair, false, id, own(pair[0].lost_id));
    const claimed = (pair, id = "") => matchCard(pair, true, id, own(pair[0].found_id));
    if (matchID) {
      const pair = matches.find(([match]) => sameID(match.id, matchID));
      const claim = incoming.find(([match]) => sameID(match.id, matchID));
      panel.append(pair ? outgoing(pair, matchID) : claim ? claimed(claim, matchID)
        : element("p", t("matchMissing"), "empty"));
      return;
    }
    if (!tickets.length) panel.append(element("p", t("emptyMine"), "empty"));
    for (const ticket of tickets) {
      const found = ticket.kind === "found";
      const pairs = (found ? incoming : matches).filter(([m]) =>
        (found ? m.found_id : m.lost_id) === ticket.id);
      const entry = element("article", null, "my-ticket");
      entry.append(summaryCard(ticket, pairs));
      for (const [match] of pairs) {
        if (match.state === "connected" && match.contact) entry.append(contactRow(match.contact, found));
      }
      panel.append(entry);
    }
  } catch (error) {
    if (id === ticketRequest && panel.isConnected) failure(panel, error, () => showMine(matchID));
  }
}

const adminRequest = { id: 0 };

function count(rows, test = () => true) {
  return rows.filter(test).reduce((total, row) => total + row.n, 0);
}

function tile(label, value) {
  const node = element("div", null, "tile");
  node.append(element("b", String(value)), element("span", label));
  return node;
}

// Horizontal bars as HTML rows: [label, value, max, className]
function barRows(rows) {
  const list = element("div", null, "bars");
  for (const [label, value, max, className] of rows) {
    const row = element("div", null, "bar-row");
    const track = element("div", null, "bar-track");
    const fill = element("div", null, `bar ${className || ""}`);
    fill.style.width = `${max ? Math.max(value ? 3 : 0, (value / max) * 100) : 0}%`;
    track.append(fill);
    row.append(element("span", label, "bar-label"), track, element("span", String(value), "bar-value"));
    list.append(row);
  }
  return list;
}

function section(titleKey, ...children) {
  const block = element("section", null, "card flow");
  block.append(element("h2", t(titleKey)), ...children);
  return block;
}

function drawStats(panel, data) {
  const open = (kind) => count(data.tickets, (r) => r.kind === kind && r.status !== "closed");
  const tiles = element("div", null, "tiles");
  tiles.append(
    tile(t("openLost"), open("lost")),
    tile(t("openFound"), open("found")),
    tile(t("returnedTotal"), data.returns.n),
    tile(t("claimRate"), data.claim_rate == null ? "—" : `${Math.round(data.claim_rate * 100)}%`),
    tile(t("users"), data.users.total),
    tile(t("active7d"), data.users.active_7d),
  );
  const days = data.daily.slice(-14);
  const peak = Math.max(1, ...days.map((d) => Math.max(d.lost, d.found)));
  const daily = element("div", null, "flow");
  for (const day of days) {
    const label = new Intl.DateTimeFormat(language, { day: "numeric", month: "short", timeZone: "UTC" })
      .format(new Date(day.day + "T00:00:00Z"));
    daily.append(barRows([[label, day.lost, peak, "lost"], ["", day.found, peak, "found"]]));
  }
  const legend = element("p", `${t("lostTab")} / ${t("foundTab")}`, "meta legend");
  const f = data.funnel;
  const funnel = barRows([
    [t("judgedMatch"), f.judged_match, f.judged_match],
    [t("claimedStep"), f.claimed, f.judged_match],
    [t("connectedStep"), f.connected, f.judged_match],
    [t("returnedStep"), f.returned, f.judged_match],
  ]);
  const cats = data.categories.slice(0, 8);
  const catMax = Math.max(1, ...cats.map((c) => c.n));
  const categories = cats.length
    ? barRows(cats.map((c) => [`${c.category} · ${t(c.kind === "lost" ? "lostTab" : "foundTab")}`, c.n, catMax]))
    : element("p", t("noData"), "empty");
  const health = element("dl", null, "details");
  const pending = count(data.queue, (r) => r.status === "pending");
  const dead = count(data.queue, (r) => r.status === "dead");
  const sent = count(data.messages, (r) => r.status === "sent");
  const failed = count(data.messages, (r) => ["unknown", "blocked", "failed"].includes(r.status));
  for (const [key, value] of [["queuePending", pending], ["queueDead", dead], ["messagesSent", sent],
    ["messagesFailed", failed], ["unreachable", data.users.unreachable],
    ["medianReturn", data.returns.median_hours == null ? "—" : `${Math.round(data.returns.median_hours)} ${t("hours")}`]]) {
    health.append(element("dt", t(key)), element("dd", String(value)));
  }
  const errors = data.errors.length
    ? element("ul", null, "log")
    : element("p", t("noErrors"), "empty");
  for (const e of data.errors) errors.append(logRow(e));
  panel.replaceChildren(
    tiles,
    section("perDay", legend, daily),
    section("funnel", funnel, element("p", t("claimRateHint"), "meta")),
    section("openByCategory", categories),
    section("health", health, errors),
  );
}

function logLabel(action) {
  const [group, state] = action.split(".");
  const known = t(`log_${group}_${state}`);
  if (known) return known;
  return `${t(`log_${group}`) || group}: ${t(state) || state}`;
}

function logRow(entry) {
  const row = element("li", null, "log-row");
  const when = new Intl.DateTimeFormat(language, { dateStyle: "short", timeStyle: "short" })
    .format(new Date(entry.at));
  const who = entry.actor_tg_id ? `#${entry.actor_tg_id}` : t("system");
  const d = entry.details || {};
  const extra = [d.item, d.kind && t(d.kind === "lost" ? "lostTab" : "foundTab"), d.template, d.reason && (t(d.reason) || d.reason),
    d.consumer, d.error, d.message_id && entry.action === "system.channel_manual" && "#" + d.message_id].filter(Boolean).join(" · ");
  row.append(element("b", logLabel(entry.action)), element("span", `${when} · ${who}`, "meta"));
  if (extra) row.append(element("span", extra, "meta"));
  return row;
}

async function drawLogs(panel, filter = "", before = null, list = null) {
  const query = new URLSearchParams({ limit: "40" });
  if (filter) query.set("action", filter);
  if (before) query.set("before", String(before));
  const rows = await api(`/api/admin/logs?${query}`);
  if (!list) {
    const select = element("select", null, "filter");
    select.setAttribute("aria-label", t("logFilter"));
    for (const value of ["", "admin", "ticket", "match", "message", "user", "system"]) {
      const option = element("option", t(value ? `log_${value}` : "logAll"));
      option.value = value;
      option.selected = value === filter;
      select.append(option);
    }
    select.addEventListener("change", () => perform(() => drawLogs(panel, select.value)));
    list = element("ul", null, "log");
    panel.replaceChildren(select, list);
  }
  panel.querySelector(".more")?.remove();
  if (!rows.length && !list.children.length) list.append(element("li", t("noData"), "empty"));
  list.append(...rows.map(logRow));
  if (rows.length === 40) {
    const more = button("more", () => perform(() => drawLogs(panel, filter, rows.at(-1).id, list)), "quiet more");
    panel.append(more);
  }
}

function reviewSummary(row) {
  const summary = element("summary");
  const heading = element("div", null, "review-heading");
  const art = row.cover_key ? photo(row.cover_key) : element("span", null, "item-mark");
  if (!row.cover_key) art.append(icon(row.item_category));
  const info = element("div", null, "review-info");
  const type = element("span", t("review_" + row.kind), "review-kind " + row.kind);
  const reference = element("span", "#" + row.id.slice(0, 8), "meta");
  const when = new Intl.DateTimeFormat(language, { dateStyle: "short", timeStyle: "short" })
    .format(new Date(row.created_at));
  info.append(type, reference, element("h3", row.item),
    element("span", t(row.source) + " · " + when, "meta"));
  heading.append(art, info, icon("next"));
  const reason = element("p", null, "review-reason");
  reason.append(icon("admin"), t("review_" + (row.review_reason ?? "legacy")) || t("review_unknown"));
  summary.append(heading, reason);
  return summary;
}

function workSummary(row) {
  const summary = element("summary");
  const reason = row.status === "closed" ? "closed" : row.moderation === "pending" ? "pending" : row.attention ||
    (row.status === "stale_check" ? "stale_check" : row.shelf ? "stored" : row.moderation);
  const mark = element("span", null, "item-mark " + reason);
  mark.append(icon(reason === "pending" ? "admin" : row.attention || reason === "stale_check" ? "clock" : "found"));
  const info = element("div");
  info.append(element("span", t(reason), "reason"), element("h3", row.item),
    element("span", [row.shelf || placeLabel(row.place_text), "#" + row.id.slice(0, 8)].filter(Boolean).join(" · "), "meta"));
  summary.append(mark, info, icon("next"));
  return summary;
}

function workRow(row, refresh, tab) {
  const review = tab === "queue" && row.moderation === "pending";
  const entry = element("details", null, review ? "" : "work");
  const summary = review ? reviewSummary(row) : workSummary(row);
  const body = element("div", null, "flow work-body");
  const path = "/api/admin/tickets/" + row.id;
  const inspect = button("showOriginal", () => perform(async () => {
    const detail = await api(path);
    if (detail.version !== row.version) throw new Error(t("stale"));
    const original = element("div", null, "flow");
    original.append(element("p", detail.original_text || row.item));
    addPhotos(original, detail.photo_keys);
    inspect.replaceWith(original);
  }), "quiet");
  const context = review ? [row.shelf, placeLabel(row.place_text)] :
    [t(row.kind === "found" ? "foundTab" : "lostTab"), dateText(row.created_at.slice(0, 10)), t(row.moderation)];
  if (context.some(Boolean)) body.append(element("p", context.filter(Boolean).join(" · "), "meta"));
  body.append(inspect);
  if (row.source === "channel" && !row.channel_message_id) body.append(element("p", t("manualPost"), "hint"));
  const command = (label, action, resolution) => button(label, () => {
    const walkIn = action === "release" && !row.connected;
    const value = action === "receive" || walkIn ? input.value.trim() : "";
    if ((action === "receive" || walkIn) && !value) return input.reportValidity();
    if (!window.confirm(t(label) + "?\n" + row.item + (value ? "\n" + value : ""))) return;
    perform(async () => {
      await api(path, {action, version: row.version, previous_shelf: row.shelf,
        shelf: action === "receive" ? value : "", reason: walkIn ? value : "",
        ...(resolution ? {...row.handover, resolution} : {})});
      await refresh();
      notice(t("updated"));
    });
  }, "task");
  const canPublish = row.item_category !== "id_card";
  if (row.moderation === "pending" && (!review || canPublish)) body.append(element("p", t("maskHint"), "hint"));
  if (review) {
    if (canPublish) actionRow(body, command("mask", "masked"));
  } else {
    const options = [];
    if (row.moderation !== "masked") options.push(command("mask", "masked"));
    if (row.moderation !== "hidden") options.push(command("hideReport", "hidden"));
    if (row.moderation !== "visible" && canPublish) options.push(command("allow", "visible"));
    actionRow(body, ...options);
  }
  const input = element("input", null, "filter");
  if (row.handover) {
    body.append(element("p", t(row.handover.disputed_at ? "disputed" : "receipt"), "hint"));
    actionRow(body, command("resolveReturn", "resolve", "returned"), command("undoHandover", "resolve", "undo"));
  } else if (row.kind === "found" && row.status !== "closed" && (!row.shelf || !row.connected)) {
    const action = row.shelf ? "release" : "receive";
    input.placeholder = t(row.shelf ? "releaseReason" : "shelf");
    input.setAttribute("aria-label", input.placeholder);
    input.required = true;
    input.pattern = ".*\\S.*";
    input.maxLength = row.shelf ? 300 : 60;
    const custody = element("details", null, "custody");
    custody.append(element("summary", t(action)), input, command(action, action));
    body.append(custody);
  } else if (row.shelf && row.status !== "closed") {
    body.append(row.connected === 1 ? command("release", "release") : element("p", t("needPair"), "hint"));
  }
  entry.append(summary, body);
  if (!review) return entry;
  const card = element("article", null, "work review");
  card.append(entry);
  const publish = canPublish ? command("publish", "visible") : command("mask", "masked");
  actionRow(card, publish, command("hide", "hidden"));
  return card;
}

function drawTools(panel) {
  for (const [key, next, symbol] of [["broadcast","broadcast","broadcast"],["analytics","stats","analytics"],
    ["journal","logs","mine"],["admins","admins","admin"]]) {
    const control = button(key, () => showAdmin(next), "tool");
    control.prepend(icon(symbol));
    control.append(icon("next"));
    panel.append(control);
  }
}

function compose(panel, access) {
  const target = element("select", null, "filter");
  target.setAttribute("aria-label", t("broadcast"));
  target.append(new Option(t("audience") + " · " + access.audience, "users"));
  if (access.channel) target.append(new Option(t("channel") + " · " + access.channel, "channel"));
  const message = element("textarea");
  message.maxLength = 4000;
  message.rows = 6;
  message.placeholder = t("message");
  message.setAttribute("aria-label", t("message"));
  const preview = button("previewSend", () => {
    if (!message.value.trim()) return message.focus();
    const payload = {id: crypto.randomUUID(), target: target.value, text: message.value.trim(), confirmed: true};
    const send = button("send", () => perform(async () => {
      const result = await api("/api/admin/broadcast", payload);
      panel.replaceChildren(element("p", t("queued") + (result.duplicate ? "" : " · " + result.queued), "empty"));
    }), "task");
    panel.replaceChildren(element("h2", target.selectedOptions[0].textContent),
      element("p", payload.text, "announcement"));
    actionRow(panel, button("fix", edit), send);
  }, "task");
  function edit() { panel.replaceChildren(target, message, preview); }
  edit();
}

async function showAdmin(tab = "queue") {
  const id = ++adminRequest.id;
  show("admin", t("adminTitle"));
  const tabs = element("div", null, "tabs sections");
  const names = ["queue", "records", "desk", "tools"];
  for (const key of names) {
    const choice = button(key, () => showAdmin(key));
    choice.setAttribute("aria-pressed", String(key === (names.includes(tab) ? tab : "tools")));
    tabs.append(choice);
  }
  const panel = element("section", null, "flow");
  panel.setAttribute("aria-live", "polite");
  screen.append(tabs, panel);
  let query = "", requestID = 0, includeClosed = false;
  async function load(offset = 0) {
    const serial = ++requestID;
    try {
      const params = new URLSearchParams({section: tab, q: query, offset});
      if (includeClosed) params.set("include_closed", "true");
      const rows = await api("/api/admin/work?" + params);
      if (serial !== requestID || !panel.isConnected) return;
      if (!offset) {
        panel.replaceChildren(element("h2", t(({queue:"attention",desk:"stored",records:"records"})[tab])));
      }
      panel.querySelector(".more")?.remove();
      for (const row of rows.slice(0,40)) panel.append(workRow(row, load, tab));
      if (rows.length > 40) panel.append(button("more", () => load(offset + 40), "quiet more"));
      if (!rows.length && !offset) panel.append(element("p", t(query ? "noResults" : tab === "queue" ? "noWork" : "noData"), "empty"));
      if (tab === "desk" && !offset) panel.append(button("receive", () => showAdmin("records"), "task"));
    } catch (error) {
      if (serial === requestID) failure(panel, error, () => load());
    }
  }
  try {
    if (names.includes(tab) && tab !== "tools") {
      if (tab === "records") {
        const toggle = button("includeClosed", () => {
          includeClosed = !includeClosed;
          toggle.setAttribute("aria-pressed", String(includeClosed));
          toggle.textContent = (includeClosed ? "✓ " : "") + t("includeClosed");
          load();
        }, "quiet");
        toggle.setAttribute("aria-pressed", "false");
        panel.before(toggle);
      }
      panel.before(searchBox("findRecord", value => { query = value; load(); }));
      panel.append(skeleton("logs"));
      await load();
    } else if (tab === "tools") {
      drawTools(panel);
    } else {
      const header = button("back", () => showAdmin("tools"), "quiet");
      header.textContent = "‹ " + t("tools");
      panel.before(header);
      panel.append(skeleton(tab));
      if (tab === "stats") {
        const data = await api("/api/admin/stats?days=14");
        if (id === adminRequest.id && panel.isConnected) drawStats(panel, data);
      } else if (tab === "logs") {
        await drawLogs(panel);
      } else {
        const access = await api("/api/admin/access");
        panel.replaceChildren();
        if (tab === "admins") panel.append(element("h2", t("admins")), ...access.admins.map(n => element("p", "#" + n)));
        else compose(panel, access);
      }
    }
  } catch (error) {
    if (id === adminRequest.id && panel.isConnected) failure(panel, error, () => showAdmin(tab));
  }
}

function back() {
  const sheet = screen.querySelector("dialog[open]");
  if (sheet) return sheet.close();
  if (busy) return;
  if (view === "confirm") drawForm();
  else if (view === "match") showMine();
  else if (trail.length) restoreScreen();
}

async function start() {
  localizeShell();
  show("start", t("title"));
  const panel = element("div");
  screen.append(panel);
  telegram?.ready();
  if (!initData) {
    panel.append(element("p", t("telegramOnly"), "empty"));
    return;
  }
  panel.append(skeleton("start"));
  try {
    me = await api("/api/me");
    const telegramLanguage = languageOf(telegram.initDataUnsafe?.user?.language_code);
    const communityLanguage = languageOf(me.language);
    if (Object.hasOwn(strings, telegramLanguage)) language = telegramLanguage;
    else if (Object.hasOwn(strings, communityLanguage)) language = communityLanguage;
    localizeShell();
    adminNav.hidden = !me.is_admin;
    const startParam = telegram.initDataUnsafe?.start_param
      || new URLSearchParams(location.search).get("tgWebAppStartParam") || "";
    const matchID = startParam.match(/^m_([a-f0-9-]{32,36})$/i)?.[1];
    if (matchID) showMine(matchID);
    else showFeed();
  } catch (error) {
    failure(panel, error, start);
  }
}

paintTelegram();
telegram?.onEvent?.("themeChanged", paintTelegram);
telegram?.expand();
nativeBack?.onClick(back);
fallbackBack.addEventListener("click", back);
mainButton?.onClick(() => { if (!busy) primary?.(); });
if (mainButton) document.body.classList.add("native-main");
home.addEventListener("click", showFeed);
mine.addEventListener("click", () => showMine());
adminNav.addEventListener("click", () => showAdmin());
start();
