"use strict";

const $ = (selector) => document.querySelector(selector);
const phone = matchMedia("(max-width: 759px)");
let state = null;
let busy = false;
let extras = []; // cards and errors shown below the saved messages

// All text reaches the page through textContent, never as HTML.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((child) => child != null));
  return node;
}

async function api(path, body) {
  let response;
  try {
    response = await fetch(`api/${path}`, {
      method: body ? "POST" : "GET",
      headers: { "X-Vesper": "1", ...(body && { "Content-Type": "application/json" }) },
      body: body && JSON.stringify(body),
    });
  } catch {
    throw new Error("Vesper cannot be reached. Check the connection.");
  }
  const data = await response.json().catch(() => ({}));
  if (response.status === 401) showLogin();
  if (!response.ok) throw new Error(data.error || "Something went wrong.");
  return data;
}

function toast(text) {
  $("#toast").textContent = text;
  $("#toast").classList.add("on");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => $("#toast").classList.remove("on"), 4000);
}

async function act(work, done) {
  try {
    await work();
    if (done) toast(done);
  } catch (error) {
    toast(error.message);
  }
  await refresh();
}

// Times use the time zone from config.yaml, whatever this device is set to.
const format = (iso, options) =>
  new Intl.DateTimeFormat("en-US", { timeZone: state.timezone, ...options }).format(new Date(iso));
const clock = (iso) =>
  format(iso, { hour: "numeric", minute: "2-digit", hour12: true }).toLowerCase();
function day(iso) {
  const date = (value) => Date.parse(format(value, { year: "numeric", month: "2-digit", day: "2-digit" }));
  const days = Math.round((date(iso) - date(state.now)) / 86400000);
  const near = { "-1": "Yesterday", 0: "Today", 1: "Tomorrow" }[days];
  return near || format(iso, { weekday: "short", day: "numeric", month: "short" });
}

// Drawing

function drawModels() {
  const pick = (model) => act(() => api("model", { model }));
  if (state.models.length <= 3) {
    $("#models").replaceChildren(
      el("div", { className: "switch" }, ...state.models.map(({ key, name }) => {
        const button = el("button", { type: "button", className: "key", textContent: key, title: name });
        button.setAttribute("aria-pressed", key === state.model);
        button.onclick = () => pick(key);
        return button;
      })),
    );
  } else {
    const select = el("select", { id: "model-select" }, ...state.models.map(({ key }) =>
      el("option", { value: key, textContent: key, selected: key === state.model })));
    select.setAttribute("aria-label", "Model");
    select.onchange = () => pick(select.value);
    $("#models").replaceChildren(select);
  }
  $("#model-list").replaceChildren(...state.models.map((m) => {
    const status = !state.ollama ? "Ollama is offline" : m.installed ? "Installed" : "Not installed in Ollama";
    return el("li", {}, el("div", {}, el("b", { className: "key", textContent: m.key }),
      el("span", { textContent: [m.name, m.description, status].filter(Boolean).join(", ") })));
  }));
}

// Splitting on a captured pattern puts the links at the odd positions.
const withLinks = (text) => text.split(/(https?:\/\/[^\s<>"']+)/).map((part, index) =>
  index % 2 ? el("a", { href: part, textContent: part, target: "_blank", rel: "noopener noreferrer" }) : part);

function drawLog() {
  const log = $("#log");
  const items = state.messages.map((m) => m.role === "user"
    ? el("p", { className: "me", textContent: m.text })
    : el("div", { className: "reply" }, el("p", {}, ...withLinks(m.text)),
        el("small", { textContent: `${m.model[0].toUpperCase()}${m.model.slice(1)}, ${clock(m.at)}` })));
  items.push(...extras);
  if (!items.length) {
    items.push(el("p", { className: "empty", textContent: 'Ask anything, or write "remind me at 6 pm to call the client".' }));
  }
  log.replaceChildren(...items);
  log.scrollTop = log.scrollHeight;
}

function drawLists() {
  const each = (selector, make) => document.querySelectorAll(selector).forEach((list) =>
    list.replaceChildren(...make("actions" in list.dataset)));
  each(".reminder-list", (actions) => state.reminders.length
    ? state.reminders.map((r) => {
        const cancel = actions && el("button", { type: "button", textContent: "Cancel" });
        if (cancel) {
          cancel.setAttribute("aria-label", `Cancel reminder: ${r.text}`);
          cancel.onclick = () => act(() => api("cancel", { id: r.id }), "Reminder cancelled");
        }
        return el("li", {}, el("time", { textContent: clock(r.due) }),
          el("div", {}, el("b", { textContent: r.text }), el("span", { textContent: day(r.due) })), cancel || null);
      })
    : [el("li", { className: "muted", textContent: "Nothing waiting" })]);
  each(".task-list", (actions) => state.tasks.map((t) => {
    const last = t.running ? "Running now"
      : t.last ? `${day(t.last.at)} ${clock(t.last.at)}: ${t.last.status === "failed" ? "failed, " : ""}${t.last.detail}`
      : "Has not run yet";
    const run = actions && el("button", { type: "button", textContent: "Run", disabled: t.running });
    if (run) {
      run.setAttribute("aria-label", `Run ${t.name} now`);
      run.onclick = () => act(() => api("run", { task: t.name }), "Started. The result arrives in Telegram.");
    }
    return el("li", {}, el("time", { textContent: t.next ? clock(t.next) : "Off" }),
      el("div", {}, el("b", { textContent: t.description }), el("span", { textContent: last })), run || null);
  }));
  document.querySelectorAll(".meters").forEach((box) => box.replaceChildren(
    ...[["Memory", state.memory], ["Disk", state.disk]].map(([name, value]) => {
      const bar = el("progress", { max: 100, value });
      bar.setAttribute("aria-label", name);
      return el("div", {}, name, el("b", { textContent: `${value}%` }), bar);
    })));
}

function draw(withLog) {
  const hour = Number(format(state.now, { hour: "numeric", hourCycle: "h23" }));
  $("#greeting").textContent = hour < 5 || hour >= 17 ? "Good evening" : hour < 12 ? "Good morning" : "Good afternoon";
  $("#ollama").textContent = state.ollama ? "Ollama is online" : "Ollama is offline";
  $("#search").hidden = !state.search;
  drawModels();
  drawLists();
  if (withLog) drawLog();
}

async function refresh() {
  let next;
  try {
    next = await api("state");
  } catch {
    return;
  }
  // Redraw only what changed, so that focus and scrolling are left alone.
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const newLog = !state || !same(state.messages, next.messages);
  const { now: _a, messages: _b, ...before } = state || {};
  const { now: _c, messages: _d, ...after } = next;
  const changed = !same(before, after);
  if (state && busy) next.messages = state.messages;
  state = next;
  $("#login").hidden = true;
  $("#app").hidden = false;
  if (changed) draw(newLog && !busy);
  else if (newLog && !busy) drawLog();
}

// Views

function showView() {
  let view = location.hash.slice(1);
  if (!["chat", "today", "reminders", "tasks", "settings"].includes(view)) view = "chat";
  if (phone.matches && (view === "reminders" || view === "tasks")) view = "today";
  if (!phone.matches && view === "today") view = "reminders";
  document.body.dataset.view = view;
  document.querySelectorAll("[data-to]").forEach((link) =>
    link.dataset.to === view ? link.setAttribute("aria-current", "page") : link.removeAttribute("aria-current"));
  $("#log").scrollTop = $("#log").scrollHeight;
}

function showLogin() {
  state = null;
  extras = [];
  $("#log").replaceChildren();
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#password").focus();
}

// Chat

function proposalCard({ key, text, options }) {
  const card = el("section", { className: "card" });
  card.setAttribute("aria-label", "Confirm reminder");
  const when = (iso) => `${day(iso)} at ${clock(iso)}`;
  const decide = (choice, done) => async () => {
    extras = extras.filter((item) => item !== card);
    card.remove();
    await act(() => api("decide", { key, choice }), done);
  };
  const buttons = options.map((iso, index) => {
    const label = options.length > 1 ? when(iso) : "Create";
    const button = el("button", { type: "button", textContent: label, className: "primary" });
    button.onclick = decide(index, `Reminder set for ${when(iso)}`);
    return button;
  });
  const cancel = el("button", { type: "button", textContent: "Cancel" });
  cancel.onclick = decide(null, "Nothing was saved");
  card.append(
    el("div", {}, el("p", { className: "muted small", textContent: options.length > 1 ? "Morning or evening?" : `New reminder, ${when(options[0])}` }),
      el("b", { textContent: text })),
    el("div", { className: "row" }, ...buttons, cancel));
  return card;
}

async function send(text) {
  const search = $("#search").getAttribute("aria-pressed") === "true";
  $("#search").setAttribute("aria-pressed", "false");
  busy = true;
  $("#composer .primary").disabled = true;
  const question = el("p", { className: "me", textContent: text });
  const waiting = el("p", { className: "dots muted" });
  waiting.setAttribute("aria-label", "Vesper is writing");
  extras = [...extras.filter((item) => item.className === "card"), question, waiting];
  drawLog();
  try {
    const { proposal } = await api("chat", { text, search });
    // An answer is already saved, so it comes back with the next refresh.
    extras = extras.filter((item) => item !== waiting && (proposal || item !== question));
    if (proposal) extras.push(proposalCard(proposal));
  } catch (error) {
    extras = extras.filter((item) => item !== waiting);
    extras.push(el("p", { className: "error", textContent: error.message }));
  }
  busy = false;
  $("#composer .primary").disabled = false;
  if (!state) return; // signed out meanwhile
  await refresh();
  if (state) drawLog();
}

$("#search").onclick = ({ currentTarget: button }) => {
  button.setAttribute("aria-pressed", button.getAttribute("aria-pressed") !== "true");
  $("#message").focus();
};
const box = $("#message");
const grow = () => {
  box.style.height = "auto";
  box.style.height = `${box.scrollHeight}px`;
};
box.oninput = grow;
box.onkeydown = (event) => {
  // On a phone, Enter makes a new line, as in other chat apps.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !phone.matches) {
    event.preventDefault();
    $("#composer").requestSubmit();
  }
};
$("#composer").onsubmit = (event) => {
  event.preventDefault();
  const text = box.value.trim();
  if (!text || busy) return;
  box.value = "";
  grow();
  send(text);
};

// Forms

$("#login").onsubmit = async (event) => {
  event.preventDefault();
  $("#login-error").textContent = "";
  try {
    await api("login", { password: $("#password").value });
    $("#password").value = "";
    await refresh();
  } catch (error) {
    $("#login-error").textContent = error.message;
  }
};
$("#remind").onsubmit = (event) => {
  event.preventDefault();
  act(async () => {
    await api("remind", { when: $("#when").value, text: $("#what").value });
    event.target.reset();
  }, "Reminder set");
};
$("#clear").onclick = () => act(async () => {
  await api("clear", {});
  extras = [];
}, "Chat history cleared");
$("#logout").onclick = async () => {
  await api("logout", {}).catch(() => {});
  showLogin();
};

const theme = $("#theme");
const applyTheme = () => {
  if (theme.value) document.documentElement.dataset.theme = theme.value;
  else delete document.documentElement.dataset.theme;
};
try { theme.value = localStorage.getItem("theme") || ""; } catch { /* storage is blocked */ }
applyTheme();
theme.onchange = () => {
  applyTheme();
  try { localStorage.setItem("theme", theme.value); } catch { /* storage is blocked */ }
};

addEventListener("hashchange", showView);
phone.addEventListener("change", showView);
document.addEventListener("visibilitychange", () => { if (!document.hidden && state) refresh(); });
setInterval(() => { if (!document.hidden && state) refresh(); }, 10000);
showView();
refresh();
