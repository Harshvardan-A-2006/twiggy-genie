// Genie web app. No framework and no build step. All server text is inserted with textContent, never as HTML.
const $ = (selector, root = document) => root.querySelector(selector);

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}

async function api(method, path, body) {
  const response = await fetch("/api" + path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const invalid = Array.isArray(data.detail) ? `${data.detail[0].loc.at(-1)}: ${data.detail[0].msg}` : null;
    throw Object.assign(new Error(data.message || invalid || "The server didn't answer. Try again."), { status: response.status });
  }
  return data;
}

let meta, profile, live;

// --- Profile fields (used at sign-up and in the profile dialog) ---

function mountProfileFields(root, values = {}) {
  root.replaceChildren($("#profile-template").content.cloneNode(true));
  const city = $("[name=city]", root);
  city.append(...Object.keys(meta.cities).map((c) => new Option(c, c)));
  $(".allergens", root).append(...meta.allergens.map((a) => {
    const box = el("input", { type: "checkbox", name: "allergens", value: a, checked: values.allergens?.includes(a) });
    return el("label", {}, box, a.replace("_", " "));
  }));
  for (const key of ["city", "address", "diet", "budget"]) if (values[key]) $(`[name=${key}]`, root).value = values[key];
  root.location = values.lat ? { lat: values.lat, lng: values.lng } : null;
  const note = $(".location-note", root);
  city.onchange = () => { root.location = null; note.textContent = "Delivery times use the city centre."; };
  $(".use-location", root).onclick = () => {
    note.textContent = "Finding you…";
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => { root.location = { lat: coords.latitude, lng: coords.longitude }; note.textContent = "Using your location."; },
      () => { note.textContent = "Location is off, so delivery times use the city centre."; });
  };
}

function readProfileFields(root) {
  const value = (name) => $(`[name=${name}]`, root).value;
  return {
    city: value("city"), address: value("address"), diet: value("diet"),
    allergens: [...root.querySelectorAll("[name=allergens]:checked")].map((box) => box.value),
    budget: value("budget") ? Number(value("budget")) : null, ...(root.location || {}),
  };
}

// --- Welcome screen ---

let signingUp = true;

function showAuthMode() {
  $("#auth-title").textContent = signingUp ? "Create your account" : "Log in";
  $("#auth-submit").textContent = signingUp ? "Create account" : "Log in";
  $("#auth-switch").textContent = signingUp ? "I already have an account" : "Create an account";
  $("#signup-fields").hidden = $("#password-hint").hidden = !signingUp;
  $("#auth-form [name=password]").autocomplete = signingUp ? "new-password" : "current-password";
}

async function enter(path, body) {
  const error = $("#auth-form .error");
  error.textContent = "";
  try {
    profile = await api("POST", path, body);
    await openApp();
  } catch (e) { error.textContent = e.message; }
}

function showWelcome() {
  live?.close();
  $("#app").hidden = true;
  $("#welcome").hidden = false;
  mountProfileFields($("#signup-fields"));
  showAuthMode();
}

$("#auth-switch").onclick = () => { signingUp = !signingUp; showAuthMode(); };
$("#guest").onclick = () => enter("/auth/guest", readProfileFields($("#signup-fields")));
$("#auth-form").onsubmit = (event) => {
  event.preventDefault();
  const form = event.target;
  const login = { email: form.email.value, password: form.password.value };
  if (signingUp) enter("/auth/signup", { ...login, ...readProfileFields($("#signup-fields")) });
  else enter("/auth/login", login);
};

// --- Cart ---

const rupees = (n) => "₹" + n.toLocaleString("en-IN");
const spice = (n) => (n ? `spice ${n}/5` : "not spicy");

function dishLine(item, controls) {
  return el("div", { className: "line" },
    el("span", { className: `mark ${item.veg_type}`, title: { veg: "Vegetarian", egg: "Contains egg", nonveg: "Non-vegetarian" }[item.veg_type] }),
    el("span", { textContent: (controls ? "" : `${item.quantity} × `) + item.name }),
    el("span", { className: "price", textContent: rupees(item.line_total) }),
    el("span", { className: "meta", textContent: spice(item.spice_level) + (item.allergens.length ? `, contains ${item.allergens.join(", ").replaceAll("_", " ")}` : "") }),
    controls);
}

function drawCart(cart) {
  const count = cart.items.reduce((sum, i) => sum + i.quantity, 0);
  $("#cart-brief").textContent = count ? `${count} item${count > 1 ? "s" : ""}, ${rupees(cart.total)}` : "empty";
  if (!count) {
    $("#cart").replaceChildren(el("p", { textContent: "Nothing here yet. Ask Genie for a dish and it will appear on this ticket." }));
    return;
  }
  const change = (item, quantity) => async () => {
    try { drawCart(await api("POST", "/cart/items", { dish_id: item.dish_id, quantity, mode: "set" })); }
    catch (e) { addGenie().words.textContent = e.message; }
  };
  $("#cart").replaceChildren(el("div", {},
    el("p", { className: "from", textContent: `${cart.restaurant_name}, about ${cart.eta_minutes} min` }),
    ...cart.items.map((item) => dishLine(item, el("span", { className: "qty" },
      el("button", { textContent: "−", ariaLabel: `One less ${item.name}`, onclick: change(item, item.quantity - 1) }),
      el("span", { textContent: item.quantity }),
      el("button", { textContent: "+", ariaLabel: `One more ${item.name}`, onclick: change(item, item.quantity + 1) })))),
    el("p", { className: "total" }, el("span", { textContent: "Total" }), el("span", { textContent: rupees(cart.total) })),
    cart.over_budget ? el("p", { className: "warn", textContent: `Above your usual budget of ${rupees(cart.default_budget)}` }) : null,
    el("div", { className: "row" }, el("button", { className: "primary", textContent: "Review order", onclick: () => send("checkout") }))));
}

// --- Chat ---

const log = $("#log");
const scroll = () => { log.scrollTop = log.scrollHeight; };

function addMine(text) {
  $(".empty", log)?.remove();
  log.append(el("p", { className: "me", textContent: text }));
}

function addGenie(text = "") {
  $(".empty", log)?.remove();
  const words = el("p", { className: "words", textContent: text });
  const node = el("div", { className: "genie" }, words);
  log.append(node);
  return { node, words };
}

const TOOL_LABELS = {
  search_restaurants: "Searched restaurants", get_menu: "Read a menu", add_to_cart: "Changed the cart", view_cart: "Checked the cart",
  preview_order: "Prepared the order", place_order: "Placed the order", track_order: "Checked the order", cancel_order: "Cancelled the order",
};

function traceStep(trace, event) {
  if (event.type === "tool_call") {
    const args = Object.entries(event.args).filter(([k, v]) => v !== "" && k !== "confirmation_id")
      .map(([k, v]) => `${k.replaceAll("_", " ")}: ${v}`).join("; ");
    const item = el("li", {}, el("span", { textContent: TOOL_LABELS[event.name] || event.name }), el("small", { textContent: args }));
    trace.items[event.n] = item;
    $("ol", trace.node).append(item);
  } else {
    const item = trace.items[event.n];
    item.classList.toggle("refused", !event.ok);
    item.firstChild.textContent += event.ok ? `: ${event.summary} (${event.ms} ms)` : `: refused. ${event.summary.replace(/confirmation_id=\S+/, "a new confirmation")}`;
  }
  const n = Object.keys(trace.items).length;
  $("summary", trace.node).textContent = `${n} step${n > 1 ? "s" : ""}`;
}

function confirmButtons() {
  const row = el("div", { className: "row confirm" });
  row.append(el("button", { className: "primary", textContent: "Yes, place order", onclick: () => send("yes") }),
    el("button", { textContent: "Not yet", onclick: () => send("no") }));
  return row;
}

function previewSlip(preview) {
  const { cart } = preview;
  return el("div", { className: "slip" },
    el("h3", { textContent: "Order preview" }), el("p", { textContent: `${cart.restaurant_name} to ${preview.deliver_to}` }),
    ...cart.items.map((item) => dishLine(item)),
    el("p", { className: "total" }, el("span", { textContent: "Total" }), el("span", { textContent: rupees(cart.total) })),
    cart.over_budget ? el("p", { className: "warn", textContent: `Above your usual budget of ${rupees(cart.default_budget)}` }) : null,
    confirmButtons());
}

const STEPS = { PLACED: "Placed", ACCEPTED: "Accepted", PREPARING: "Cooking", OUT_FOR_DELIVERY: "On the way", DELIVERED: "Delivered" };
const orderCards = {};

// One card per order. The live stream calls this again on every status change.
function showOrder(order) {
  const names = Object.keys(STEPS), at = names.indexOf(order.status), cancelled = order.status === "CANCELLED";
  const steps = cancelled ? [el("li", { className: "cancelled done", textContent: "Cancelled" })] : names.map((name, i) =>
    el("li", { className: i < at || at === names.length - 1 ? "done" : i === at ? "done now" : "", textContent: STEPS[name] }));
  const card = el("div", { className: "slip" },
    el("h3", { textContent: order.order_id }), el("p", { textContent: `${order.restaurant_name}, ${rupees(order.total)}` }),
    el("ul", { className: "steps" }, ...steps),
    order.can_cancel ? el("div", { className: "row" }, el("button", { className: "link", textContent: "Cancel order", onclick: async () => {
      try { showOrder(await api("POST", `/orders/${order.order_id}/cancel`)); } catch (e) { addGenie(e.message); scroll(); }
    } })) : null);
  if (orderCards[order.order_id]) orderCards[order.order_id].replaceWith(card);
  else { $(".empty", log)?.remove(); log.append(card); scroll(); }
  orderCards[order.order_id] = card;
}

let busy = false;

async function send(text) {
  if (busy || !text.trim()) return;
  busy = $("#send").disabled = true;
  for (const row of log.querySelectorAll(".confirm")) row.remove();   // old previews can't be confirmed any more
  addMine(text);
  const { node, words } = addGenie();
  const trace = { node: el("details", { className: "trace", open: true }, el("summary", { textContent: "Thinking" }), el("ol")), items: {} };
  node.prepend(trace.node);
  scroll();
  try {
    const response = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message: text }) });
    if (!response.ok) throw new Error();
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const parts = buffer.split("\n\n");
      buffer = parts.pop();
      for (const part of parts) if (part.startsWith("data: ")) handle(JSON.parse(part.slice(6)), node, words, trace);
      scroll();
    }
  } catch { words.textContent += " I lost the connection. Check your cart, then try again."; }
  trace.node.open = false;
  if (!Object.keys(trace.items).length) trace.node.remove();
  words.textContent = words.textContent.trim();
  speak(words.textContent);
  busy = $("#send").disabled = false;
  scroll();
  loadChips();
}

function handle(event, node, words, trace) {
  if (event.type === "text") words.textContent += event.delta;
  else if (event.type.startsWith("tool_")) traceStep(trace, event);
  else if (event.type === "cart") drawCart(event.cart);
  else if (event.type === "preview") { drawCart(event.preview.cart); node.append(previewSlip(event.preview)); }
  else if (event.type === "confirm_again") node.append(confirmButtons());
  else if (event.type === "order" || event.type === "order_status") showOrder(event.order);
}

async function loadChips() {
  const { usual, chips } = await api("GET", "/suggestions");
  const buttons = chips.map((text) => el("button", { textContent: text, onclick: () => send(text) }));
  if (usual?.is_open) buttons.unshift(el("button", { textContent: `Your usual ${usual.dish_name}?`, onclick: () => send("order my usual") }));
  $("#chips").replaceChildren(...buttons);
}

$("#composer").onsubmit = (event) => {
  event.preventDefault();
  if (busy) return;
  const text = $("#message").value;
  $("#message").value = "";
  send(text);
};

// --- Voice: speech in and out, using the browser's own engines ---

const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
let speaking = false;

if (Recognition) {
  const mic = $("#mic"), recognition = new Recognition();
  recognition.lang = "en-IN";
  recognition.interimResults = true;
  mic.hidden = false;
  mic.onclick = () => (mic.classList.contains("on") ? recognition.stop() : recognition.start());
  recognition.onstart = () => mic.classList.add("on");
  recognition.onend = () => mic.classList.remove("on");
  recognition.onerror = (e) => { if (e.error === "not-allowed") addGenie("Allow the microphone in your browser to speak your order."); };
  recognition.onresult = (event) => {
    const heard = [...event.results].map((r) => r[0].transcript).join("");
    $("#message").value = heard;
    if (event.results[event.results.length - 1].isFinal) { $("#message").value = ""; setSpeaking(true); send(heard); }
  };
}

function setSpeaking(on) {
  speaking = on && "speechSynthesis" in window;
  $("#speak").setAttribute("aria-pressed", speaking);
  $("#speak").textContent = speaking ? "Stop reading aloud" : "Read replies aloud";
  if (!speaking) window.speechSynthesis?.cancel();
}

function speak(text) {
  if (!speaking || !text) return;
  const speech = new SpeechSynthesisUtterance(text.replaceAll("₹", "rupees "));
  speech.lang = "en-IN";
  speechSynthesis.cancel();
  speechSynthesis.speak(speech);
}

$("#speak").hidden = !("speechSynthesis" in window);
$("#speak").onclick = () => setSpeaking(!speaking);

// --- Header actions ---

$("#new-chat").onclick = async () => { await api("DELETE", "/chat"); drawLog([]); };
$("#logout").onclick = async () => { await api("POST", "/auth/logout"); showWelcome(); };
for (const button of document.querySelectorAll("dialog .close")) button.onclick = () => button.closest("dialog").close();
$("#cart-toggle").onclick = () => $("#cart-toggle").setAttribute("aria-expanded", $(".ticket").classList.toggle("open"));

$("#open-profile").onclick = () => { mountProfileFields($("#profile [data-profile]"), profile); $("#profile .error").textContent = ""; $("#profile").showModal(); };
$("#profile-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    profile = await api("PUT", "/me", readProfileFields($("#profile [data-profile]")));
    $("#profile").close();
    drawCart(await api("GET", "/cart"));
    loadChips();
  } catch (e) { $("#profile .error").textContent = e.message; }
};

$("#open-connect").onclick = () => { $("#connection").hidden = true; $("#make-token").hidden = false; $("#connect").showModal(); };
$("#make-token").onclick = async () => {
  const { token } = await api("POST", "/me/mcp-token");
  const url = `${location.origin}/mcp`, header = `Bearer ${token}`;
  const args = ["-y", "mcp-remote", url, "--header", "Authorization:${AUTH}", ...(location.protocol === "http:" ? ["--allow-http"] : [])];
  $("#config-claude").textContent = JSON.stringify({ mcpServers: { twiggy: { command: "npx", args, env: { AUTH: header } } } }, null, 2);
  $("#config-cursor").textContent = JSON.stringify({ mcpServers: { twiggy: { url, headers: { Authorization: header } } } }, null, 2);
  $("#connection").hidden = false;
  $("#make-token").hidden = true;
};

// --- Start ---

function drawLog(messages) {
  for (const id of Object.keys(orderCards)) delete orderCards[id];
  log.replaceChildren();
  if (!messages.length) log.append(el("p", { className: "empty", textContent: "What are you hungry for?" }));
  for (const m of messages) m.role === "user" ? addMine(m.content) : addGenie(m.content);
  scroll();
}

async function openApp() {
  $("#welcome").hidden = true;
  $("#app").hidden = false;
  const [cart, history, orders] = await Promise.all([api("GET", "/cart"), api("GET", "/chat/history"), api("GET", "/orders")]);
  drawCart(cart);
  drawLog(history);
  for (const order of orders.reverse()) if (!["DELIVERED", "CANCELLED"].includes(order.status)) showOrder(order);
  live?.close();
  live = new EventSource("/api/orders/stream");  // also shows orders placed from Claude Desktop or Cursor
  live.onmessage = (e) => { showOrder(JSON.parse(e.data).order); };
  loadChips();
}

meta = await api("GET", "/meta");
try { profile = await api("GET", "/me"); await openApp(); } catch { showWelcome(); }
