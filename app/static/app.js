// Interfaz de AutoShorts: JavaScript sin librerías ni build, rápido y fácil de mantener.
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const fmt = (ts) => new Date(ts * 1000).toLocaleString("es-ES", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const hm = (ts) => new Date(ts * 1000).toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit" });
const dayLabel = (ts) => new Date(ts * 1000).toLocaleDateString("es-ES", { weekday: "short", day: "numeric", month: "short" });
const toLocalInput = (ts) => { const d = new Date(ts * 1000); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); };
const ic = (n, cls = "i") => `<svg class="${cls}"><use href="#i-${esc(n)}"/></svg>`;
const pf = (p, cls = "") => `<span class="pf ${esc(p)} ${esc(cls)}" title="${esc(PLAT[p] || p)}"><svg><use href="#p-${esc(p)}"/></svg></span>`;
const PLAT = { youtube: "YouTube", tiktok: "TikTok", instagram: "Instagram", facebook: "Facebook" };
const PLATFORMS = Object.keys(PLAT);
const ST = { pending: "Pendiente", running: "Subiendo", processing: "Procesando", done: "Publicado", error: "Error", cancelled: "Cancelado", ok: "Conectada", reauth: "Reconectar" };
const SST = { paused: "Pausada", waiting: "Activa", running: "Generando", queued: "En cola hoy", error: "Error", late: "Llegó tarde", preview: "Vista previa lista" };
const DAYS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"];
const store = {
  get: (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } },
  set: (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};

let S = null;      // último /api/state
let CAT = null;    // países, idiomas y textos por defecto
let files = [];
let fileUrls = []; // object URLs activos para liberar memoria
let uploading = false;
let POSTS = {};
let stateBusy = false;

const country = (c) => CAT?.countries.find((x) => x.code === c);
const flag = (c) => (c ? country(c)?.flag || "🏳️" : "🌍");
const cname = (c) => (c ? country(c)?.name || c : "Global");
const lname = (l) => CAT?.languages.find((x) => x.code === l)?.name || l;
const accById = (id) => S?.accounts.find((a) => a.id === id);

async function api(path, opts = {}) {
  const o = { ...opts, headers: { "x-autoshorts": "1", ...(opts.headers || {}) } };
  if (o.json !== undefined) { o.body = JSON.stringify(o.json); o.headers["content-type"] = "application/json"; delete o.json; }
  const r = await fetch(path, o);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `Error del servidor (HTTP ${r.status})`);
  return data;
}
function toast(msg, ms = 3500, err = false) {
  const d = document.createElement("div"); d.textContent = msg; if (err) d.className = "err";
  $("#toast").append(d); setTimeout(() => d.remove(), ms);
}
const fail = (e) => toast(e?.message || "No se pudo completar la acción. Inténtalo de nuevo.", 6000, true);
async function withBusy(btn, label, fn) {
  if (!btn) return fn();
  const prev = btn.innerHTML;
  btn.disabled = true; btn.classList.add("loading");
  if (label) btn.textContent = label;
  try { return await fn(); }
  finally { btn.disabled = false; btn.classList.remove("loading"); btn.innerHTML = prev; }
}
const rel = (ts) => {
  const m = Math.round((ts * 1000 - Date.now()) / 60000), a = Math.abs(m);
  const t = a < 60 ? `${a} min` : a < 1440 ? `${Math.round(a / 60)} h` : `${Math.round(a / 1440)} d`;
  return a < 1 ? "ahora" : m > 0 ? `en ${t}` : `hace ${t}`;
};
function avatar(a, sm = false) {
  const safeAvatar = a.avatar ? safeHref(a.avatar) : "#";
  const img = safeAvatar !== "#" ? `<img class="avatar ${sm ? "sm" : ""}" src="${esc(safeAvatar)}" referrerpolicy="no-referrer" alt="">`
    : `<span class="avatar ${sm ? "sm" : ""}">${esc((a.name || "?")[0].toUpperCase())}</span>`;
  return `<span class="av-wrap">${img}${pf(a.platform)}</span>`;
}
function safeHref(url) {
  try {
    const u = new URL(url, location.origin);
    return ["http:", "https:"].includes(u.protocol) ? u.href : "#";
  } catch { return "#"; }
}
function hasAnyCreds() {
  const st = S?.settings || {};
  return Boolean((st.youtube_client_id && st.youtube_client_secret)
    || (st.tiktok_client_key && st.tiktok_client_secret)
    || (st.meta_app_id && st.meta_app_secret));
}

// Hora de pared en una zona horaria -> timestamp (para prever automatizaciones en el calendario).
function tzOffset(ms, tz) {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: tz, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
    .formatToParts(new Date(ms)).map((x) => [x.type, x.value]));
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - ms;
}
function zoned(y, m, d, h, mi, tz) { const guess = Date.UTC(y, m, d, h, mi); return (guess - tzOffset(guess - tzOffset(guess, tz), tz)) / 1000; }
function projectSeries(series, fromTs, toTs, takenBySeries) {
  const out = []; const [h, mi] = (series.publish_time || "09:00").split(":").map(Number);
  const days = new Set((series.weekdays || "").split(",").filter(Boolean).map(Number));
  const fmtParts = new Intl.DateTimeFormat("en-US", { timeZone: series.timezone, year: "numeric", month: "numeric", day: "numeric", weekday: "short" });
  const startDay = new Date(fromTs * 1000);
  const endMs = (toTs + 86400) * 1000;
  const cursor = new Date(Date.UTC(startDay.getUTCFullYear(), startDay.getUTCMonth(), startDay.getUTCDate() - 1, 12));
  for (; cursor.getTime() <= endMs; cursor.setUTCDate(cursor.getUTCDate() + 1)) {
    const parts = Object.fromEntries(fmtParts.formatToParts(cursor).map((x) => [x.type, x.value]));
    const wd = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].indexOf(parts.weekday);
    const ts = zoned(+parts.year, +parts.month - 1, +parts.day, h, mi, series.timezone);
    if (!days.has(wd) || ts < Math.max(fromTs, Date.now() / 1000) || ts > toTs) continue;
    if ((takenBySeries[series.id] || []).some((x) => Math.abs(x - ts) < 3600)) continue;
    if (!out.some((x) => x.ts === ts)) out.push({ ts, series });
  }
  return out;
}

// ---------- navegación ----------
function route() {
  const [path, query] = (location.hash.slice(1) || "panel").split("?");
  const [name, sub] = path.split("/");
  const validViews = new Set(["panel", "auto", "publicar", "programacion", "historial", "cuentas", "ajustes"]);
  const safeName = validViews.has(name) ? name : "panel";
  const view = safeName === "auto" && sub ? "serie" : safeName;
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === "v-" + view));
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.getAttribute("href") === "#" + safeName));
  const p = new URLSearchParams(query || "");
  if (safeName === "cuentas" && (p.get("error") || p.get("ok"))) {
    $("#acc-msg").innerHTML = p.get("error")
      ? `<div class="msg err">${ic("alert")}<div class="msg-body">${esc(p.get("error"))}</div></div>`
      : `<div class="msg ok">${ic("check")}<div class="msg-body">Cuenta conectada. Asígnale país e idioma abajo.</div></div>`;
    history.replaceState(null, "", "#cuentas");
  }
  if (safeName === "ajustes" && p.get("falta")) {
    toast(`Primero rellena las credenciales de ${PLAT[p.get("falta")] || "Meta"} en Ajustes → Plataformas`);
  }
  if (safeName === "ajustes") setPane(sub || "plataformas");
  window.scrollTo({ top: 0 });
  refreshView(view, sub);
}
const current = () => { const [n, sub] = (location.hash.slice(1) || "panel").split("?")[0].split("/"); return n === "auto" && sub ? ["serie", sub] : [n || "panel", sub]; };
function refreshView(view = current()[0], sub = current()[1]) {
  ({
    panel: loadPanel, auto: renderSeriesList, serie: () => openSeries(+sub), publicar: renderPicker,
    programacion: loadProgram, historial: loadHistory, cuentas: renderAccounts, ajustes: fillSettings,
  })[view]?.();
}

// ---------- estado ----------
async function loadState() {
  if (stateBusy) return;
  stateBusy = true;
  try {
    S = await api("/api/state");
    const busy = S.worker.current || S.series.some((s) => s.running);
    const cls = !S.worker.alive ? "bad" : busy ? "busy" : "ok";
    const text = !S.worker.alive ? "Planificador parado" : S.worker.current ? "Subiendo…" : S.series.some((s) => s.running) ? "Generando vídeo…" : "Activo";
    for (const w of [$("#worker"), $("#worker-m")]) { w.className = "worker " + cls; w.title = text; }
    $("#worker .w-text").textContent = text;
    $("#n-pending").textContent = S.counts.pending || "";
    $("#n-errors").textContent = S.counts.errors || "";
    $("#n-reauth").textContent = S.accounts.filter((a) => a.status === "reauth").length || "";
    $("#n-auto").textContent = S.series.filter((s) => s.enabled).length || "";
    $("#slot-hint").textContent = S.next_slots.length ? "Próximo hueco libre: " + fmt(S.next_slots[0]) : "Configura huecos en Ajustes → Publicación";
  } catch {
    for (const w of [$("#worker"), $("#worker-m")]) w.className = "worker bad";
    $("#worker .w-text").textContent = "Sin conexión";
  } finally {
    stateBusy = false;
  }
}

// ---------- panel ----------
function renderOnboarding() {
  const el = $("#onboarding");
  if (!S) { el.hidden = true; return; }
  const credsOk = hasAnyCreds();
  const accsOk = S.accounts.length > 0;
  const doneOk = S.counts.done_week > 0 || S.counts.pending > 0;
  if (accsOk && doneOk) { el.hidden = true; return; }
  el.hidden = false;
  const step = (n, done, title, desc, href) => `<a class="onboard-step ${done ? "done" : ""}" href="${esc(href)}">
    <span class="o-num">${done ? ic("check") : n}</span>
    <div><b>${esc(title)}</b><span>${esc(desc)}</span></div></a>`;
  el.innerHTML = `<div class="card-head" style="margin:0"><h2>Primeros pasos</h2><span class="muted small">Configura AutoShorts en 3 pasos</span></div>
    <div class="onboard-steps">
      ${step(1, credsOk, "Añade credenciales", credsOk ? "Al menos una plataforma configurada." : "YouTube, TikTok o Meta en Ajustes.", "#ajustes/plataformas")}
      ${step(2, accsOk, "Conecta tus cuentas", accsOk ? `${S.accounts.length} cuenta(s) lista(s).` : "Inicia sesión por OAuth oficial.", "#cuentas")}
      ${step(3, doneOk, "Sube tu primer vídeo", doneOk ? "Ya hay actividad en la cola." : "Publica ahora o programa un hueco.", "#publicar")}
    </div>`;
}
function attentionItems() {
  const out = [];
  for (const a of S.accounts.filter((a) => a.status === "reauth")) out.push(["err", `${PLAT[a.platform]} · ${a.name}: el permiso caducó. Sus envíos esperan.`, `/connect/${a.platform}`, "Reconectar"]);
  for (const s of S.series.filter((s) => ["error", "late"].includes(s.status) && s.enabled)) out.push(["err", `${s.name}: ${s.message}`, `#auto/${s.id}`, "Revisar"]);
  for (const a of S.accounts.filter((a) => a.platform === "youtube" && a.status === "ok" && !(a.scopes || "").includes("youtube.force-ssl")))
    out.push(["info", `${a.name}: reconecta el canal una vez para poder cambiar desde aquí la visibilidad y los textos de vídeos ya publicados.`, "/connect/youtube", "Reconectar"]);
  if (S.counts.errors) out.push(["warn", `${S.counts.errors} envío(s) fallaron definitivamente.`, "#historial", "Ver"]);
  if (S.disk_free_gb < 5) out.push(["warn", `Quedan ${S.disk_free_gb} GB libres en disco.`, "#ajustes/sistema", "Liberar"]);
  return out;
}
async function loadPanel() {
  if (!S) return;
  const h = new Date().getHours();
  $("#greet").textContent = h < 6 ? "Buenas noches" : h < 13 ? "Buenos días" : h < 21 ? "Buenas tardes" : "Buenas noches";
  const active = S.series.filter((s) => s.enabled);
  $("#hello-title").textContent = active.length ? `${active.length} automatización${active.length > 1 ? "es" : ""} en marcha.` : "Tus Shorts salen solos.";
  const next = active.filter((s) => s.next_publish_at).sort((a, b) => a.next_publish_at - b.next_publish_at)[0];
  $("#hello-sub").textContent = next ? `La próxima: ${next.name}, ${fmt(next.next_publish_at)} (${rel(next.next_publish_at)}).`
    : "Programa vídeos verticales o automatiza series diarias en YouTube, TikTok, Instagram y Facebook.";

  renderOnboarding();
  $("#attention").innerHTML = attentionItems().map(([k, text, href, btn]) => `<div class="msg ${esc(k)}">${ic(k === "info" ? "info" : "alert")}
    <div class="msg-body">${esc(text)}</div><a class="btn sm" href="${esc(href)}">${esc(btn)}</a></div>`).join("");

  const on = S.accounts.filter((a) => a.enabled), reauth = S.accounts.filter((a) => a.status === "reauth").length;
  $("#k-pending").textContent = S.counts.pending; $("#k-done").textContent = S.counts.done_week;
  $("#k-accs").textContent = on.length;
  $("#k-accs-sub").textContent = reauth ? `${reauth} por reconectar` : PLATFORMS.map((p) => [p, on.filter((a) => a.platform === p).length]).filter(([, n]) => n).map(([p, n]) => `${n} ${PLAT[p]}`).join(" · ") || "ninguna todavía";
  $("#k-errors").textContent = S.counts.errors; $("#k-errors-sub").textContent = S.counts.errors ? "revisa el historial" : "todo en orden";
  $("#k-errors").closest(".kpi").classList.toggle("bad", !!S.counts.errors);
  $("#k-accs").closest(".kpi").classList.toggle("bad", !!reauth);

  $("#home-series").innerHTML = S.series.length ? S.series.map((s) => `<a class="series-mini" href="#auto/${s.id}">
      <span class="flag">${flag(s.country)}</span><span class="grow"><b class="ellipsis" style="display:block">${esc(s.name)}</b>
      <span class="muted small">${s.enabled && s.next_publish_at ? `Publica ${fmt(s.next_publish_at)} · se prepara ${esc(genLabel(s))} · ` : ""}${s.account_ids.length} cuenta(s)</span></span>
      <span class="badge ${esc(s.running ? "running" : s.enabled ? s.status : "paused")}">${esc(s.running ? "Generando" : s.enabled ? SST[s.status] || s.status : "Pausada")}</span></a>`).join("")
    : `<div class="empty"><b>Sin automatizaciones</b><p class="small">Opcional: conecta un generador externo.</p><a class="btn primary sm" href="#auto">Crear la primera</a></div>`;

  try {
    const [queue, logs] = await Promise.all([api("/api/posts?view=queue"), api("/api/logs?limit=7")]);
    queue.forEach((p) => (POSTS[p.id] = p));
    const now = Date.now() / 1000, taken = takenMap(queue);
    const items = [...queue.map((p) => ({ ts: p.scheduled_at, post: p })),
      ...active.flatMap((s) => projectSeries(s, now, now + 8 * 86400, taken).slice(0, 1))].sort((a, b) => a.ts - b.ts).slice(0, 7);
    $("#k-next").textContent = items.length ? "Siguiente " + rel(items[0].ts) : "Nada programado";
    $("#home-upcoming").innerHTML = items.length ? items.map(timelineRow).join("")
      : `<div class="empty"><div class="em-icon">${ic("cal")}</div><b>Nada programado</b><p class="small">Sube un vídeo o activa una automatización para verlo aquí.</p><a class="btn primary sm" href="#publicar">Programar vídeo</a></div>`;
    $("#home-activity").innerHTML = logs.length ? logs.map((r) => `<li class="lv-${esc(r.level)}"><span class="adot"></span>
        <span class="grow">${esc(String(r.msg || "").split("\n")[0])}</span><span class="faint tiny">${rel(r.ts)}</span></li>`).join("")
      : `<li class="muted small">Sin actividad todavía.</li>`;
  } catch (e) {
    $("#home-upcoming").innerHTML = `<div class="msg err">${ic("alert")}<div class="msg-body small">No se pudo cargar la cola: ${esc(e.message)}</div></div>`;
  }
}
function genLabel(s) {
  if (s.prepare_mode === "eve") return `la víspera a las ${s.prepare_time || "21:00"}`;
  const [h, m] = (s.publish_time || "09:00").split(":").map(Number), t = h * 60 + m - (s.prepare_minutes || 30);
  const v = ((t % 1440) + 1440) % 1440;
  return `a las ${String(Math.floor(v / 60)).padStart(2, "0")}:${String(v % 60).padStart(2, "0")}`;
}
const repeatLabel = (s) => { const d = (s.weekdays || "").split(",").filter(Boolean); return d.length === 7 ? "Todos los días" : d.length === 5 && !d.includes("5") && !d.includes("6") ? "De lunes a viernes" : "Cada " + d.map((x) => DAYS[x]).join(", "); };
const takenMap = (posts) => posts.reduce((m, p) => (p.series_id && (m[p.series_id] ||= []).push(p.scheduled_at), m), {});
function timelineRow(it) {
  const when = `<div class="t-when"><b>${hm(it.ts)}</b><span>${dayLabel(it.ts)}</span></div>`;
  if (it.series) {
    const s = it.series;
    return `<a class="tl" href="#auto/${s.id}">${when}<div><div class="t-title">${flag(s.country)} ${esc(s.name)}</div>
      <div class="t-meta"><span class="badge plain">${ic("refresh")} ${esc(repeatLabel(s))}</span><span class="badge plain">${ic("zap")} Se prepara ${esc(genLabel(s))}</span>${s.account_ids.map((id) => accById(id)).filter(Boolean).map((a) => pf(a.platform)).join("")}</div></div>
      <span class="faint small">${rel(it.ts)}</span></a>`;
  }
  const p = it.post;
  return `<a class="tl" href="#programacion">${when}<div><div class="t-title ellipsis">${esc(p.title || p.original_name)}</div>
    <div class="t-meta">${p.targets.map((t) => `<span class="badge ${esc(t.status)}">${esc(PLAT[t.platform])} · ${esc(t.account_name)}</span>`).join("")}</div></div>
    <span class="faint small">${rel(it.ts)}</span></a>`;
}
function bindDrop(el, onFiles) {
  el.addEventListener("dragover", (e) => { e.preventDefault(); el.classList.add("over"); });
  el.addEventListener("dragleave", () => el.classList.remove("over"));
  el.addEventListener("drop", (e) => { e.preventDefault(); el.classList.remove("over"); onFiles(e.dataTransfer.files); });
}
bindDrop($("#quick-drop"), (f) => { setFiles(f); location.hash = "#publicar"; });
$("#quick-files").addEventListener("change", (e) => { setFiles(e.target.files); location.hash = "#publicar"; });

// ---------- estrategia por país ----------
const STRATEGY = [
  ["youtube", "Una por idioma o por país", "YouTube recomienda por idioma e intereses. Un canal por idioma puede cubrir varios países; si cada vídeo va muy localizado, funciona mejor uno por país."],
  ["tiktok", "Una cuenta por país", "El feed «Para ti» es muy regional: cada cuenta suele rendir mejor centrada en una sola región e idioma."],
  ["instagram", "Una cuenta por país", "Los Reels orgánicos no se segmentan por país; separar por idioma o audiencia evita diluir la temática de la cuenta."],
  ["facebook", "Una página global puede bastar", "Las páginas permiten limitar un Reel por país mediante «Mostrar solo en el país de cada página» (experimental)."],
];
const strategyHtml = () => STRATEGY.map(([p, verdict, text]) => `<div class="strat"><div class="row">${pf(p)}${esc(PLAT[p])}</div>
  <div class="verdict">${esc(verdict)}</div><div class="muted">${esc(text)}</div></div>`).join("");

// ---------- automatizaciones ----------
function renderSeriesList() {
  if (!S || !CAT) return;
  $("#series-list").innerHTML = S.series.map((s) => {
    const accs = s.account_ids.map(accById).filter(Boolean);
    return `<a class="s-card" href="#auto/${s.id}">
      <div class="s-top"><span class="s-flag">${flag(s.country)}</span><div class="grow"><div class="s-name ellipsis">${esc(s.name)}</div>
        <div class="muted small">${esc(cname(s.country))} · ${esc(lname(s.language))}</div></div>
        <span class="badge ${esc(s.running ? "running" : s.enabled ? s.status : "paused")}">${esc(s.running ? "Generando" : s.enabled ? SST[s.status] || s.status : "Pausada")}</span></div>
      <div class="s-facts"><span>Prepara <b>${esc(genLabel(s).replace(/^a las /, ""))}</b></span><span>Publica <b>${esc(s.publish_time)}</b></span><span>Días <b>${s.weekdays.split(",").filter(Boolean).length === 7 ? "todos" : esc(s.weekdays.split(",").filter(Boolean).map((d) => DAYS[d]).join(" "))}</b></span>
        ${s.enabled && s.next_publish_at ? `<span>Próxima <b>${rel(s.next_publish_at)}</b></span>` : ""}</div>
      <div class="s-dest">${accs.length ? accs.map((a) => avatar(a, true)).join("") : `<span class="muted small">${ic("alert")} Sin cuentas destino</span>`}</div>
    </a>`;
  }).join("") + `<button class="s-card new" id="new-series-card"><div>${ic("plus")}<div style="margin-top:8px;font-weight:600">Nueva automatización</div><div class="small">Otro país, idioma o conjunto de cuentas</div></div></button>`;
  $("#new-series-card").onclick = openNewSeries;
}
function fillCountrySelect(sel, value) {
  sel.innerHTML = CAT.countries.map((c) => `<option value="${esc(c.code)}">${c.flag} ${esc(c.name)}</option>`).join("");
  sel.value = value;
}
function fillLanguageSelect(sel, countryCode, value) {
  const c = country(countryCode);
  const langs = [...new Set([...(c?.languages || []), ...CAT.languages.map((l) => l.code)])];
  sel.innerHTML = langs.map((l) => {
    const L = CAT.languages.find((x) => x.code === l);
    return `<option value="${esc(l)}">${esc(L?.name || l)}${c?.languages.includes(l) ? "" : " (otro)"}</option>`;
  }).join("");
  sel.value = value && langs.includes(value) ? value : c?.languages[0] || "es";
}
function readyHtml() {
  if (S?.generator_configured) {
    return `<div class="msg ok">${ic("check")}<div class="msg-body small">Generador externo detectado (<code>AUTOSHORTS_GENERATOR_SCRIPT</code>).</div></div>`;
  }
  return `<div class="msg info">${ic("info")}<div class="msg-body small">Puedes dejar configurada la serie ahora. Para ejecutarla automáticamente, define <code>AUTOSHORTS_GENERATOR_SCRIPT</code> en el entorno; mientras tanto, sube vídeos manualmente desde <b>Publicar</b>.</div></div>`;
}
function openNewSeries() {
  if (!S || !CAT) return;
  const d = $("#new-dialog");
  fillCountrySelect($("#nf-country"), "ES");
  const upd = () => {
    fillLanguageSelect($("#nf-language"), $("#nf-country").value, $("#nf-language").value);
    $("#nf-name").value = `Serie diaria · ${cname($("#nf-country").value)}`;
    $("#nf-ready").innerHTML = readyHtml();
  };
  $("#nf-country").onchange = () => { $("#nf-language").value = ""; upd(); };
  $("#nf-language").onchange = () => ($("#nf-ready").innerHTML = readyHtml());
  $("#nf-copy").innerHTML = `<option value="">Textos por defecto</option>` + S.series.map((s) => `<option value="${s.id}">Copiar de ${esc(s.name)}</option>`).join("");
  upd(); d.returnValue = ""; d.showModal();
  d.onclose = async () => {
    if (d.returnValue !== "ok") return;
    const f = $("#new-form").elements;
    try {
      const s = await api("/api/series", {
        method: "POST",
        json: {
          name: f.name.value, country: f.country.value, language: f.language.value,
          timezone: country(f.country.value)?.timezone || "UTC", copy_from: f.copy_from.value || null,
        },
      });
      await loadState(); location.hash = `#auto/${s.id}`; toast("Automatización creada: elige sus cuentas");
      setTimeout(() => $('#se-tabs [data-pane="destinos"]').click(), 50);
    } catch (e) { fail(e); }
  };
}
$("#new-series").onclick = openNewSeries;

// --- editor ---
let SE = null, seDirty = false, REFS = null;
const SCRIPT = [
  ["hook_template", "Gancho inicial", "Primera frase para captar atención"],
  ["minimum_template", "Introducción", "Contexto del vídeo del día"],
  ["comparison_template", "Desarrollo principal", "Mensaje o resumen central"],
  ["product_template", "Detalle", "Información complementaria"],
  ["cta_template", "Cierre", "Llamada a la acción"],
];
const SCRIPT_VARS = ["topic", "headline", "summary", "detail", "cta", "weekday", "date"];
const TEXT_VARS = ["topic", "headline", "summary", "detail", "weekday", "date", "date_long", "country", "language", "publish_time", "link", "hashtags", "source"];
function sample(field) {
  const d = new Date();
  return ({
    date: d.toLocaleDateString("es-ES", { day: "2-digit", month: "2-digit", year: "numeric" }),
    date_long: d.toLocaleDateString("es-ES", { day: "numeric", month: "long", year: "numeric" }),
    weekday: d.toLocaleDateString("es-ES", { weekday: "long" }),
    country: cname(SE?.country),
    language: lname(SE?.language),
    publish_time: $("#se-time")?.value || SE?.publish_time || "09:00",
    topic: "Resumen diario",
    headline: "Lo más destacado de hoy en menos de 60 segundos.",
    summary: "Tres claves rápidas explicadas de forma clara.",
    detail: "Guarda este vídeo para tenerlo a mano.",
    cta: "Más información en el enlace del perfil.",
    source: "Fuente: https://example.com",
    hashtags: $('[data-c="hashtags"]')?.value || "#Shorts #Diario",
    link: playLink("youtube", SE?.country || "global") || "https://example.com",
  })[field] ?? `{${field}}`;
}
const fill = (tpl) => String(tpl || "").replace(/\{(\w+)\}/g, (_, k) => sample(k));
async function openSeries(id) {
  if (!CAT || !S) return;
  try { SE = await api(`/api/series/${id}`); } catch (e) { fail(e); location.hash = "#auto"; return; }
  if (!REFS) REFS = await api("/api/series/references").catch(() => ({ voices: [], default_voice: "", default_transcript: "" }));
  $("#se-title").textContent = SE.name;
  $("#se-sub").textContent = `${flag(SE.country)} ${cname(SE.country)} · ${lname(SE.language)} · se prepara ${genLabel(SE)} y se publica a las ${SE.publish_time} (${SE.timezone})`;
  $("#se-enabled").checked = !!SE.enabled;
  setSeriesStatus();
  $("#se-name").value = SE.name;
  fillCountrySelect($("#se-country"), SE.country);
  fillLanguageSelect($("#se-language"), SE.country, SE.language);
  $("#se-ready").innerHTML = readyHtml();
  $("#se-strategy").innerHTML = strategyHtml();
  $("#se-tz").innerHTML = [...new Set([SE.timezone, ...CAT.countries.map((c) => c.timezone)])].map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
  $("#se-tz").value = SE.timezone; $("#se-time").value = SE.publish_time; $("#se-prepare").value = SE.prepare_minutes;
  $(`input[name="se-mode"][value="${SE.prepare_mode || "same_day"}"]`).checked = true; $("#se-prep-time").value = SE.prepare_time || "21:00";
  syncMode();
  const days = new Set((SE.weekdays || "").split(","));
  $("#se-days").innerHTML = DAYS.map((d, i) => `<label><input type="checkbox" value="${i}" ${days.has(String(i)) ? "checked" : ""}><span>${esc(d)}</span></label>`).join("");
  renderSeriesAccounts(); renderSeriesPlatformOpts();
  $("#se-script").innerHTML = SCRIPT.map(([k, label, hint], i) => `<div class="script-line"><span class="n">${i + 1}</span>
    <label>${esc(label)}${hint ? ` <span class="hint">${esc(hint)}</span>` : ""}<input data-c="${esc(k)}"></label></div>`).join("");
  $("#se-vars-script").innerHTML = SCRIPT_VARS.map((v) => `<button type="button" class="chip var" data-var="${esc(v)}">{${esc(v)}}</button>`).join("");
  $("#se-vars-text").innerHTML = `<span class="muted small" style="align-self:center">Variables:</span>` + TEXT_VARS.map((v) => `<button type="button" class="chip var" data-var="${esc(v)}">{${esc(v)}}</button>`).join("");
  $("#se-voice").innerHTML = REFS.voices.length
    ? `<option value="">— predeterminada del generador —</option>` + REFS.voices.map((v) => `<option value="${esc(v)}">${esc(v.split("/").pop())}</option>`).join("")
    : `<option value="">Sin archivos WAV en AUTOSHORTS_VOICE_DIR</option>`;
  $$("[data-c]").forEach((el) => { el.value = SE.content[el.dataset.c] ?? ""; });
  if (SE.content.voice_reference && $("#se-voice").value !== SE.content.voice_reference && REFS.default_voice) {
    $("#se-voice").value = REFS.default_voice;
  }
  $("#se-transcript").placeholder = REFS.default_transcript || "";
  updateCounters(); syncMode(); setDirty(false); markTabs(); renderPhone();
  sheet = await api(`/api/series/${id}/sheet`).catch(() => ({}));
  phPreview = false;
  renderPhone();
}
let sheet = {}, phMode = "script", phPreview = false;
function setSeriesStatus() {
  const isRunning = !!(SE.running || SE.status === "running");
  const st = isRunning ? "running" : SE.enabled ? SE.status : "paused";
  $("#se-status").className = "badge " + esc(st); $("#se-status").textContent = SST[st] || st;
  const show = SE.message && (SE.enabled || isRunning || ["error", "preview", "queued"].includes(SE.status));
  const k = isRunning ? "info" : ["error", "late"].includes(SE.status) ? "err" : SE.status === "queued" ? "ok" : "info";
  $("#se-message").innerHTML = show ? `<div class="msg ${k}" style="margin-bottom:16px">${ic(k === "err" ? "alert" : "info")}<div class="msg-body small" style="white-space:pre-wrap">${esc(SE.message)}</div></div>` : "";
  const noGen = !S?.generator_configured;
  $("#se-preview-btn").disabled = isRunning || noGen;
  $("#se-test-btn").disabled = isRunning || noGen;
  $("#se-preview-btn").title = noGen ? "Define AUTOSHORTS_GENERATOR_SCRIPT para habilitar la generación" : "";
  $("#se-test-btn").title = noGen ? "Define AUTOSHORTS_GENERATOR_SCRIPT para habilitar la generación" : "Genera un vídeo y lo sube a YouTube en privado";
}
function accountGroups(list, sortCountry) {
  const groups = {};
  list.forEach((a) => (groups[a.country || ""] ||= []).push(a));
  return Object.entries(groups).sort(([a], [b]) => (a === sortCountry ? -2 : b === sortCountry ? 2 : 0) || (a === "" ? -1 : b === "" ? 1 : cname(a).localeCompare(cname(b))));
}
function accOption(a, checked) {
  const off = !a.enabled;
  return `<label class="acc-opt ${off ? "disabled" : ""}"><input type="checkbox" value="${a.id}" ${checked ? "checked" : ""} ${off ? "disabled" : ""}>
    ${avatar(a, true)}<span class="grow ellipsis">${esc(a.name || a.external_id)}<span class="sub">${esc(PLAT[a.platform])}${a.language ? " · " + esc(lname(a.language)) : ""}${a.status === "reauth" ? " · reconectar" : off ? " · pausada" : ""}</span></span>
    <span class="tick">${ic("check")}</span></label>`;
}
function renderSeriesAccounts(preserve = false) {
  const existing = $$("#se-accounts input");
  const sel = preserve && existing.length
    ? new Set(existing.filter((i) => i.checked).map((i) => +i.value))
    : new Set(SE.account_ids);
  const activeCountry = preserve ? ($("#se-country")?.value || SE.country) : SE.country;
  $("#se-accounts").innerHTML = S.accounts.length ? accountGroups(S.accounts, activeCountry).map(([c, list]) => `<div class="acc-group">
      <h4><span class="flag">${flag(c)}</span>${esc(cname(c))}${c && c !== activeCountry ? ` <span class="faint">· otro país</span>` : ""}</h4>
      <div class="acc-grid">${list.map((a) => accOption(a, sel.has(a.id))).join("")}</div></div>`).join("")
    : `<div class="empty"><b>No hay cuentas conectadas</b><a class="btn primary sm" href="#cuentas">Conectar cuentas</a></div>`;
}
function seriesPlatforms() { return new Set($$("#se-accounts input:checked").map((i) => accById(+i.value)?.platform)); }
function renderSeriesPlatformOpts() {
  const edited = Object.fromEntries($$("#se-platform-opts [data-o]").map((el) => [el.dataset.o, el.type === "checkbox" ? el.checked : el.value]));
  const plats = seriesPlatforms(), o = { ...SE.options, ...edited };
  const blocks = [];
  if (plats.has("youtube")) blocks.push(`<div class="plat-text"><div class="row">${pf("youtube")}YouTube</div><div class="field-row">
    <label>Visibilidad<select data-o="yt_privacy"><option value="public">Pública</option><option value="unlisted">Oculta</option><option value="private">Privada</option></select></label>
    <label>Categoría<select data-o="yt_category"><option value="22">Gente y blogs</option><option value="24">Entretenimiento</option><option value="26">Consejos y estilo</option><option value="27">Educación</option><option value="28">Ciencia y tecnología</option></select></label></div>
    <label>Etiquetas de búsqueda <span class="hint">frases separadas por comas; no se ven, ayudan a posicionar</span><input data-o="yt_tags" placeholder="resumen diario, video corto, novedades"></label>
    <label>Miniatura<select data-o="thumb_at"><option value="end">Último fotograma (cierre)</option><option value="start">Primer fotograma</option></select></label>
    <div class="opts-row"><label class="check"><input type="checkbox" data-o="yt_synthetic"> Avisar de contenido alterado o sintético</label><label class="check"><input type="checkbox" data-o="yt_kids"> Contenido para niños</label></div></div>`);
  if (plats.has("tiktok")) blocks.push(`<div class="plat-text"><div class="row">${pf("tiktok")}TikTok</div><div class="field-row">
    <label>Modo<select data-o="tt_mode"><option value="direct">Publicar directamente</option><option value="inbox">Borrador en la app</option></select></label>
    <label>Quién puede verlo<select data-o="tt_privacy"><option value="PUBLIC_TO_EVERYONE">Todos</option><option value="MUTUAL_FOLLOW_FRIENDS">Amigos</option><option value="FOLLOWER_OF_CREATOR">Seguidores</option><option value="SELF_ONLY">Solo yo</option></select></label></div>
    <label class="check"><input type="checkbox" data-o="tt_ai"> Marcar como hecho con IA</label></div>`);
  if (plats.has("instagram")) blocks.push(`<div class="plat-text"><div class="row">${pf("instagram")}Instagram</div>
    <label class="check"><input type="checkbox" data-o="ig_share_to_feed"> Mostrar también en el feed del perfil</label></div>`);
  if (plats.has("facebook")) blocks.push(`<div class="plat-text"><div class="row">${pf("facebook")}Facebook</div>
    <label class="check"><input type="checkbox" data-o="fb_geo"> Mostrar el Reel solo en el país de cada página <span class="faint small">(experimental)</span></label></div>`);
  $("#se-platform-opts").innerHTML = blocks.length ? `<h3>Opciones por plataforma</h3>${blocks.join("")}` : `<p class="muted small">Elige cuentas para ver las opciones de cada plataforma.</p>`;
  const defaults = { thumb_at: "end", yt_privacy: "public", yt_category: "28", tt_mode: "direct", tt_privacy: "PUBLIC_TO_EVERYONE", ig_share_to_feed: true, tt_ai: false, yt_synthetic: false, yt_tags: "" };
  $$("[data-o]").forEach((el) => { const v = o[el.dataset.o] ?? defaults[el.dataset.o]; el.type === "checkbox" ? (el.checked = !!v) : (el.value = v ?? el.value); });
}
function readSeriesForm() {
  return {
    name: $("#se-name").value.trim(), country: $("#se-country").value, language: $("#se-language").value, timezone: $("#se-tz").value,
    publish_time: $("#se-time").value, prepare_minutes: +$("#se-prepare").value, enabled: $("#se-enabled").checked ? 1 : 0,
    prepare_mode: $('input[name="se-mode"]:checked')?.value || "same_day", prepare_time: $("#se-prep-time").value || "21:00",
    weekdays: $$("#se-days input:checked").map((i) => +i.value), account_ids: $$("#se-accounts input:checked").map((i) => +i.value),
    options: { ...SE.options, ...Object.fromEntries($$("[data-o]").map((el) => [el.dataset.o, el.type === "checkbox" ? el.checked : el.value])) },
    content: Object.fromEntries($$("[data-c]").map((el) => [el.dataset.c, el.value])),
  };
}
function setDirty(v) {
  seDirty = v; $("#se-bar").classList.toggle("dirty", v);
  $("#se-bar-text").textContent = v ? "Cambios sin guardar" : SE?.updated_at ? `Guardado ${rel(SE.updated_at)}` : "Sin cambios";
}
function markTabs() {
  const f = readSeriesForm();
  const done = { general: !!f.name, destinos: f.account_ids.length > 0, horario: !!f.publish_time && f.weekdays.length > 0, guion: true, voz: true };
  $$("#se-tabs button").forEach((b) => b.classList.toggle("done", done[b.dataset.pane] && !b.classList.contains("on")));
}
function syncMode() {
  const mode = $('input[name="se-mode"]:checked')?.value || "same_day";
  $$("[data-mode-field]").forEach((el) => (el.hidden = el.dataset.modeField !== mode));
  const rec = $("#se-time").value === "09:00" && mode === "same_day" && +$("#se-prepare").value === 30 && $$("#se-days input:checked").length === 7;
  $("#se-recommend").classList.toggle("applied", rec);
  $("#se-apply-rec").textContent = rec ? "Aplicado" : "Aplicar"; $("#se-apply-rec").disabled = rec;
  updateTimeHint();
}
function updateTimeHint() {
  const [h, m] = ($("#se-time").value || "09:00").split(":").map(Number), tz = $("#se-tz").value;
  if (!Number.isFinite(h) || !Number.isFinite(m) || !tz) return;
  const n = new Date(), ts = zoned(n.getFullYear(), n.getMonth(), n.getDate(), h, m, tz);
  if (!Number.isFinite(ts)) return;
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone, mine = tz !== local ? ` (${esc(local)})` : "";
  if (($('input[name="se-mode"]:checked')?.value || "same_day") === "eve") {
    const [ph, pm] = ($("#se-prep-time").value || "21:00").split(":").map(Number);
    if (!Number.isFinite(ph) || !Number.isFinite(pm)) return;
    const gen = zoned(n.getFullYear(), n.getMonth(), n.getDate(), ph, pm, tz);
    if (!Number.isFinite(gen)) return;
    $("#se-time-hint").innerHTML = `La víspera a las <b>${hm(gen)}</b> prepara el vídeo del día siguiente y lo publica a las <b>${hm(ts)}</b>${mine}. Si el equipo estaba apagado, se recupera al arrancar.`;
  } else {
    const prep = +$("#se-prepare").value || 30;
    $("#se-time-hint").innerHTML = `Cada día activo empieza a preparar el vídeo a las <b>${hm(ts - prep * 60)}</b> y lo publica a las <b>${hm(ts)}</b>${mine}.`;
  }
}
$("#se-apply-rec").onclick = () => {
  $("#se-time").value = "09:00"; $('input[name="se-mode"][value="same_day"]').checked = true; $("#se-prepare").value = 30;
  $$("#se-days input").forEach((i) => (i.checked = true)); $("#se-tz").value = country($("#se-country").value)?.timezone || $("#se-tz").value;
  setDirty(true); markTabs(); syncMode(); toast("Horario aplicado: pulsa Guardar");
};
function updateCounters() { $$(".counter").forEach((c) => { const el = $("#" + c.dataset.count); if (!el) return; const n = fill(el.value).length; c.textContent = `${n}/${c.dataset.max}`; c.classList.toggle("over", n > +c.dataset.max); }); }
function renderPhone() {
  if (!SE) return;
  $$("#se-phone .ph-tabs button").forEach((b) => b.classList.toggle("on", b.dataset.ph === phMode));
  const screen = $("#se-phone");
  $$("video, .ph-script, .ph-overlay", screen).forEach((x) => x.remove());
  if (phMode === "video") {
    if (sheet.date) {
      const vq = phPreview ? `preview=1&t=${Date.now()}` : `t=${Date.now()}`;
      screen.insertAdjacentHTML("beforeend", `<video src="/api/series/${SE.id}/video?${vq}" controls playsinline></video>`);
      $("#ph-note").textContent = `Último vídeo generado: ${sheet.date}`;
    } else {
      screen.insertAdjacentHTML("beforeend", `<div class="ph-script"><span class="on">Aún no hay vídeo.</span><span style="font-size:13px;font-weight:450">Configura AUTOSHORTS_GENERATOR_SCRIPT y pulsa «Generar vista previa».</span></div>`);
      $("#ph-note").textContent = "Sin vídeo todavía";
    }
    return;
  }
  if (phMode === "social") {
    const real = sheet.SOCIAL && !seDirty;
    screen.insertAdjacentHTML("beforeend", `<div class="ph-overlay"><b>@canal · ${esc(cname(SE.country))}</b>${esc(real ? sheet.SOCIAL : fill($("#se-social-tpl").value)).replace(/\n/g, "<br>")}</div>`);
    $("#ph-note").textContent = real ? `Texto real del ${sheet.date}` : "Vista previa con datos de ejemplo";
    return;
  }
  const lines = SCRIPT.map(([k]) => fill($(`[data-c="${k}"]`)?.value));
  screen.insertAdjacentHTML("beforeend", `<div class="ph-script">${lines.map((l, i) => `<span data-l="${i}">${esc(l)}</span>`).join("")}</div>`);
  $("#ph-note").textContent = "Vista previa con datos de ejemplo";
  const focused = document.activeElement?.dataset?.c, idx = SCRIPT.findIndex(([k]) => k === focused);
  $(`.ph-script [data-l="${idx < 0 ? 0 : idx}"]`)?.classList.add("on");
}
$("#se-phone").addEventListener("click", (e) => { const b = e.target.closest("[data-ph]"); if (b) { phMode = b.dataset.ph; renderPhone(); } });
$("#se-tabs").onclick = (e) => {
  const b = e.target.closest("button"); if (!b) return;
  $$("#se-tabs button").forEach((x) => x.classList.toggle("on", x === b));
  $$("#v-serie .pane").forEach((p) => p.classList.toggle("on", p.dataset.pane === b.dataset.pane));
  if (b.dataset.pane === "guion") phMode = "script";
  markTabs(); renderPhone();
};
let lastField = null;
$("#v-serie").addEventListener("focusin", (e) => { if (e.target.matches("[data-c]")) { lastField = e.target; if (phMode === "script") renderPhone(); } });
$("#v-serie").addEventListener("input", (e) => {
  if (e.target.id === "se-enabled") return;
  setDirty(true); updateCounters(); markTabs();
  if (["se-time", "se-tz", "se-prepare", "se-prep-time"].includes(e.target.id) || e.target.name === "se-mode" || e.target.closest("#se-days")) syncMode();
  if (e.target.matches("[data-c]") && phMode !== "video") renderPhone();
});
$("#v-serie").addEventListener("change", (e) => {
  if (e.target.id === "se-country") { fillLanguageSelect($("#se-language"), e.target.value, ""); $("#se-tz").value = country(e.target.value)?.timezone || $("#se-tz").value; updateTimeHint(); renderSeriesAccounts(true); }
  if (["se-country", "se-language"].includes(e.target.id)) $("#se-ready").innerHTML = readyHtml();
  if (e.target.closest("#se-accounts")) renderSeriesPlatformOpts();
  if (e.target.id !== "se-enabled") { setDirty(true); markTabs(); }
});
$("#v-serie").addEventListener("click", (e) => {
  const v = e.target.closest("[data-var]")?.dataset.var; if (!v) return;
  const el = lastField && document.body.contains(lastField) ? lastField : $('[data-c="title_template"]');
  const [a, b] = [el.selectionStart ?? el.value.length, el.selectionEnd ?? el.value.length];
  el.value = el.value.slice(0, a) + `{${v}}` + el.value.slice(b); el.focus(); el.selectionStart = el.selectionEnd = a + v.length + 2;
  el.dispatchEvent(new Event("input", { bubbles: true }));
});
$("#se-pick-country").onclick = () => { $$("#se-accounts input:not(:disabled)").forEach((i) => { const a = accById(+i.value); i.checked = a?.country === $("#se-country").value; }); renderSeriesPlatformOpts(); setDirty(true); markTabs(); };
$("#se-pick-none").onclick = () => { $$("#se-accounts input").forEach((i) => (i.checked = false)); renderSeriesPlatformOpts(); setDirty(true); markTabs(); };
async function saveSeries(extra = {}) {
  const body = { ...readSeriesForm(), ...extra };
  SE = await api(`/api/series/${SE.id}`, { method: "PATCH", json: body });
  setDirty(false); await loadState(); setSeriesStatus();
  $("#se-title").textContent = SE.name; $("#se-sub").textContent = `${flag(SE.country)} ${cname(SE.country)} · ${lname(SE.language)} · se prepara ${genLabel(SE)} y se publica a las ${SE.publish_time} (${SE.timezone})`;
}
$("#se-save").onclick = () => withBusy($("#se-save"), "Guardando…", async () => { try { await saveSeries(); toast("Automatización guardada"); } catch (e) { fail(e); } });
$("#se-enabled").onchange = async (e) => {
  try { await saveSeries({ enabled: e.target.checked ? 1 : 0 }); toast(e.target.checked ? "Automatización activada" : "Automatización pausada"); }
  catch (err) { e.target.checked = !e.target.checked; fail(err); }
};
$("#se-delete").onclick = async () => {
  if (!confirm(`¿Eliminar «${SE.name}»? No borra vídeos ya publicados ni los que estén en cola.`)) return;
  try { await api(`/api/series/${SE.id}`, { method: "DELETE" }); await loadState(); location.hash = "#auto"; toast("Eliminada"); } catch (e) { fail(e); }
};
$("#se-preview-btn").onclick = async () => {
  try {
    if (seDirty) await saveSeries();
    await api(`/api/series/${SE.id}/run?queue=false`, { method: "POST" });
    SE.running = true; SE.status = "running"; SE.message = "Ejecutando generador para vista previa; no se publicará."; setSeriesStatus();
    toast("Generando vista previa…"); waitPreview(SE.id);
  } catch (e) { fail(e); }
};
$("#se-test-btn").onclick = async () => {
  if (!confirm("Se ejecutará el generador y el vídeo se subirá a YouTube en PRIVADO para revisarlo. ¿Seguir?")) return;
  try {
    if (seDirty) await saveSeries();
    await api(`/api/series/${SE.id}/run?test=true`, { method: "POST" });
    SE.running = true; SE.status = "running"; SE.message = "Ejecutando generador para prueba privada en YouTube."; setSeriesStatus();
    toast("Generando prueba privada…"); waitPreview(SE.id, 0, true);
  } catch (e) { fail(e); }
};
async function waitPreview(id, errs = 0, isTest = false) {
  const s = await api(`/api/series/${id}`).catch(() => null);
  if (current()[0] !== "serie" || SE?.id !== id) return;
  if (!s) {
    if (errs < 3) setTimeout(() => waitPreview(id, errs + 1, isTest), 5000);
    return;
  }
  if (s.running || s.status === "running") { setTimeout(() => waitPreview(id, 0, isTest), 5000); return; }
  SE.running = !!s.running; SE.status = s.status; SE.message = s.message; setSeriesStatus();
  sheet = await api(`/api/series/${id}/sheet`).catch(() => ({}));
  if (s.status === "preview") { phMode = "video"; phPreview = true; toast("Vista previa lista"); }
  else if (s.status === "queued") { phPreview = false; toast(isTest ? "Prueba privada en cola" : "Vídeo en cola", 4500); }
  else if (s.status === "error") { phPreview = false; toast(s.message || "Error al generar el vídeo", 6000, true); }
  else { phPreview = false; toast(s.message || "Proceso terminado"); }
  renderPhone();
}
window.addEventListener("beforeunload", (e) => { if (seDirty && current()[0] === "serie") e.preventDefault(); });
window.addEventListener("hashchange", (e) => {
  if (seDirty && e.oldURL.includes("#auto/") && !confirm("Hay cambios sin guardar en la automatización. ¿Salir sin guardar?")) {
    history.replaceState(null, "", new URL(e.oldURL).hash); return;
  }
  seDirty = false; route();
});

// ---------- publicar ----------
function renderPicker() {
  if (!S) return;
  const box = $("#acc-pick");
  const prev = new Set($$("input", box).filter((i) => i.checked).map((i) => +i.value));
  const sel = prev.size ? prev : new Set(store.get("accSel", []));
  box.innerHTML = S.accounts.length ? accountGroups(S.accounts, null).map(([c, list]) => `<div class="acc-group">
      <h4><span class="flag">${flag(c)}</span>${esc(cname(c))}<button class="sm ghost" data-pickc="${esc(c)}">Todas</button></h4>
      <div class="acc-grid">${list.map((a) => accOption(a, sel.has(a.id) && a.enabled)).join("")}</div></div>`).join("")
    : `<div class="empty"><b>Aún no hay cuentas conectadas</b><p class="small">Conecta YouTube, TikTok, Instagram o Facebook para publicar aquí.</p><a class="btn primary sm" href="#cuentas">Conectar cuenta</a></div>`;
  const countries = [...new Set(S.accounts.map((a) => a.country || ""))];
  $("#pick-country").innerHTML = `<option value="">Elegir por país…</option>` + countries.map((c) => `<option value="${esc(c || "_")}">${flag(c)} ${esc(cname(c))}</option>`).join("");
  onPick();
}
function pickedAccounts() { return $$("#acc-pick input:checked").map((i) => accById(+i.value)).filter(Boolean); }
function onPick() {
  const accs = pickedAccounts(), plats = new Set(accs.map((a) => a.platform));
  $$(".plat-text").forEach((el) => (el.hidden = !plats.has(el.dataset.plat)));
  $("#pick-summary").textContent = accs.length ? `${accs.length} cuenta(s): ` + PLATFORMS.filter((p) => plats.has(p)).map((p) => `${accs.filter((a) => a.platform === p).length} ${PLAT[p]}`).join(", ") : "Elige en qué cuentas se publica.";
  updateFlow();
}
$("#acc-pick").addEventListener("change", onPick);
$("#acc-pick").addEventListener("click", (e) => {
  const c = e.target.dataset.pickc; if (c === undefined) return;
  $$("#acc-pick input:not(:disabled)").forEach((i) => { if ((accById(+i.value)?.country || "") === c) i.checked = true; }); onPick();
});
$("#pick-country").onchange = (e) => {
  const c = e.target.value === "_" ? "" : e.target.value; if (!e.target.value) return;
  $$("#acc-pick input:not(:disabled)").forEach((i) => (i.checked = (accById(+i.value)?.country || "") === c)); e.target.value = ""; onPick();
};
$("#pick-none").onclick = () => { $$("#acc-pick input").forEach((i) => (i.checked = false)); onPick(); };
function updateFlow() {
  const step = !files.length ? 1 : !pickedAccounts().length ? 2 : 3;
  $$(".flow-step").forEach((s) => { const n = +s.dataset.step; s.classList.toggle("done", n < step); s.classList.toggle("active", n === step || (step >= 3 && n >= 3)); });
  const when = $("input[name=when]:checked").value, accs = pickedAccounts();
  const whenTxt = when === "now" ? "en cuanto se suban" : when === "slot" ? (files.length > 1 ? "cada uno en su siguiente hueco libre" : "en el siguiente hueco libre") : $("#at").value ? fmt(new Date($("#at").value) / 1000) : "elige fecha y hora";
  $("#summary").innerHTML = `<div class="row"><span class="muted">Vídeos</span><b>${files.length || "—"}</b></div>
    <div class="row"><span class="muted">Cuentas</span><b>${accs.length || "—"}</b></div>
    <div class="row"><span class="muted">Envíos en total</span><b>${files.length * accs.length || "—"}</b></div>
    <div class="row"><span class="muted">Cuándo</span><b>${esc(whenTxt)}</b></div>`;
  $("#send").disabled = uploading || !files.length || !accs.length;
  $("#send").lastChild.textContent = files.length > 1 ? `Publicar ${files.length} vídeos` : "Publicar";
  $("#send-hint").textContent = !files.length ? "Añade al menos un vídeo" : !accs.length ? "Elige al menos una cuenta" : "";
}
function revokeFileUrls() {
  fileUrls.forEach((u) => { try { URL.revokeObjectURL(u); } catch {} });
  fileUrls = [];
}
function setFiles(list, preserved = null) {
  if (uploading) return;
  revokeFileUrls();
  files = [...list].filter((f) => f.type.startsWith("video/") || /\.(mp4|mov|webm|m4v)$/i.test(f.name));
  if (list.length && !files.length) toast("Ningún archivo compatible. Usa MP4, MOV, WebM o M4V.", 4500, true);
  const showPerTitle = files.length > 1 || (preserved && preserved.some((p) => p?.title));
  $("#filelist").innerHTML = files.map((f, i) => {
    const u = URL.createObjectURL(f);
    fileUrls.push(u);
    return `<div class="file"><video src="${u}" muted preload="metadata"></video>
      <div class="grow"><div class="f-name ellipsis">${esc(f.name)}</div><div class="faint small">${(f.size / 1e6).toFixed(1)} MB</div>
      ${showPerTitle ? `<input data-ftitle="${i}" value="${esc(preserved?.[i]?.title || "")}" placeholder="Título propio (vacío = título general o nombre)">` : ""}
      <div class="small" data-fprog="${i}">${preserved?.[i]?.error ? `<span style="color:var(--err)">✕ <span class="err-msg">${esc(preserved[i].error)}</span></span>` : ""}</div></div><button class="icon ghost" data-rmfile="${i}" title="Quitar">${ic("trash")}</button></div>`;
  }).join("");
  if (files.length > 1 && $("input[name=when]:checked").value === "now") { $("input[name=when][value=slot]").checked = true; onWhen(); }
  updateFlow();
}
$("#filelist").addEventListener("click", (e) => {
  if (uploading) return;
  const i = e.target.closest("[data-rmfile]")?.dataset.rmfile;
  if (i === undefined) return;
  const idx = +i;
  const snap = files.map((_, j) => ({
    title: $(`[data-ftitle="${j}"]`)?.value || "",
    error: $(`[data-fprog="${j}"] .err-msg`)?.textContent || "",
  }));
  files.splice(idx, 1);
  snap.splice(idx, 1);
  setFiles(files, snap);
});
bindDrop($("#drop"), setFiles);
$("#files").addEventListener("change", (e) => setFiles(e.target.files));
function onWhen() { $("#at").hidden = $("input[name=when]:checked").value !== "at"; updateFlow(); }
$$("input[name=when]").forEach((r) => r.addEventListener("change", onWhen));
$("#at").addEventListener("input", updateFlow);
document.addEventListener("input", (e) => { if (e.target.closest("#v-publicar, #v-serie")) $$(`.counter[data-count="${CSS.escape(e.target.id)}"]`).forEach(() => updateCounters()); });

const OPT_IDS = ["yt_privacy", "yt_category", "yt_kids", "thumb_at", "tt_mode", "tt_privacy", "tt_no_comment", "tt_no_duet", "tt_no_stitch", "tt_ai", "ig_share_to_feed", "fb_geo"];
function readOptions() { return Object.fromEntries(OPT_IDS.map((id) => { const el = $("#" + id); return [id, el.type === "checkbox" ? el.checked : el.value]; })); }
function restoreOptions() { const o = store.get("opts", {}); OPT_IDS.forEach((id) => { if (id in o) { const el = $("#" + id); el.type === "checkbox" ? (el.checked = o[id]) : (el.value = o[id]); } }); }
function uploadOne(fd, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", "/api/posts"); x.setRequestHeader("x-autoshorts", "1");
    x.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    x.onload = () => { let d = {}; try { d = JSON.parse(x.responseText); } catch {} x.status < 300 ? resolve(d) : reject(new Error(d.detail || `Error HTTP ${x.status}`)); };
    x.onerror = () => reject(new Error("Sin conexión con el servidor local"));
    x.send(fd);
  });
}
$("#send").onclick = async () => {
  const ids = pickedAccounts().map((a) => a.id);
  const when = $("input[name=when]:checked").value;
  const at = when === "at" ? new Date($("#at").value).getTime() / 1000 : 0;
  if (when === "at" && !(at > Date.now() / 1000)) return toast("Elige una fecha y hora futuras", 4000, true);
  const opts = readOptions(); store.set("opts", opts); store.set("accSel", ids);
  const batch = files.slice();
  uploading = true;
  $("#send").disabled = true;
  $("#send").lastChild.textContent = "Subiendo…";
  $("#files").disabled = true;
  $$("[data-rmfile]").forEach((b) => (b.disabled = true));
  let ok = 0;
  const failed = [];
  try {
    for (const [i, f] of batch.entries()) {
      const fd = new FormData();
      const perTitle = $(`[data-ftitle="${i}"]`)?.value.trim() || "";
      fd.append("file", f);
      fd.append("title", perTitle || $("#title").value.trim() || f.name.replace(/\.[^.]+$/, ""));
      for (const k of ["description", "tags", "tiktok_caption", "instagram_caption", "facebook_caption"]) fd.append(k, $("#" + k).value);
      fd.append("account_ids", ids.join(","));
      fd.append("schedule_mode", when); fd.append("scheduled_at", at); fd.append("options", JSON.stringify(opts));
      const prog = $(`[data-fprog="${i}"]`);
      try {
        const r = await uploadOne(fd, (p) => { if (prog) prog.innerHTML = `<span class="bar" style="margin-top:6px"><i style="width:${Math.round(p * 100)}%"></i></span>`; });
        if (prog) prog.innerHTML = `<span style="color:var(--ok)">✓ En cola para ${esc(fmt(r.scheduled_at))}</span>` + (r.warnings?.length ? `<div style="color:var(--warn)">⚠ ${esc(r.warnings.join(" · "))}</div>` : "");
        ok++;
      } catch (e) {
        failed.push({ file: f, title: perTitle, error: e.message });
        if (prog) prog.innerHTML = `<span style="color:var(--err)">✕ <span class="err-msg">${esc(e.message)}</span></span>`;
      }
    }
  } finally {
    uploading = false;
    $("#files").disabled = false;
    $$("[data-rmfile]").forEach((b) => (b.disabled = false));
  }
  if (ok > 0 && failed.length > 0) {
    setFiles(failed.map((x) => x.file), failed);
    toast(`${ok} vídeo(s) en cola; ${failed.length} falló/fallaron y siguen listos para reintentar.`, 6000, true);
  }
  updateFlow();
  if (ok === batch.length && batch.length > 0) {
    toast(ok > 1 ? `${ok} vídeos en cola` : "Vídeo en cola");
    setTimeout(() => {
      if (uploading) return;
      if (files.length === batch.length && files.every((x, i) => x === batch[i])) {
        files = []; $("#files").value = ""; $("#title").value = "";
        ["tiktok_caption", "instagram_caption", "facebook_caption"].forEach((k) => ($("#" + k).value = ""));
        setFiles([]);
      }
    }, 3500);
  }
  loadState();
};

// ---------- plantillas ----------
let TPLS = [];
async function loadTemplates() {
  try {
    TPLS = await api("/api/templates");
    $("#tpl").innerHTML = `<option value="">— ninguna —</option>` + TPLS.map((t) => `<option value="${t.id}">${esc(t.name)}</option>`).join("");
    $("#tpls").innerHTML = TPLS.length ? TPLS.map((t) => `<div class="tplrow"><div class="grow"><b>${esc(t.name)}</b><div class="faint small ellipsis">${esc(t.tags)}</div></div>
      <button class="sm" data-tedit="${t.id}">${ic("edit")}</button><button class="sm ghost danger" data-tdel="${t.id}">${ic("trash")}</button></div>`).join("")
      : `<p class="muted small">Guarda descripciones y hashtags que repites para rellenarlos con un clic al publicar.</p>`;
  } catch (e) {
    $("#tpls").innerHTML = `<div class="msg err small">${ic("alert")}<div class="msg-body">${esc(e.message)}</div></div>`;
  }
}
$("#tpl").onchange = () => {
  const t = TPLS.find((t) => t.id == $("#tpl").value); if (!t) return;
  for (const k of ["title", "description", "tags", "tiktok_caption"]) if (t[k]) $("#" + k).value = t[k];
  updateCounters();
};
$("#tpls").onclick = async (e) => {
  const b = e.target.closest("button"); if (!b) return;
  const ed = b.dataset.tedit, del = b.dataset.tdel;
  if (ed) {
    const t = TPLS.find((t) => t.id == ed); if (!t) return;
    $("#tpl-id").value = t.id; $("#tpl-head").textContent = "Editar plantilla";
    for (const k of ["name", "title", "description", "tags", "tiktok_caption"]) $("#tpl-" + k).value = t[k] || "";
  }
  if (del && confirm("¿Borrar esta plantilla?")) {
    try { await api("/api/templates/" + del, { method: "DELETE" }); toast("Plantilla borrada"); loadTemplates(); }
    catch (err) { fail(err); }
  }
};
$("#tpl-new").onclick = () => { $("#tpl-id").value = ""; $("#tpl-head").textContent = "Nueva plantilla"; ["name", "title", "description", "tags", "tiktok_caption"].forEach((k) => ($("#tpl-" + k).value = "")); };
$("#tpl-save").onclick = () => withBusy($("#tpl-save"), "Guardando…", async () => {
  const b = { id: +$("#tpl-id").value || null };
  for (const k of ["name", "title", "description", "tags", "tiktok_caption"]) b[k] = $("#tpl-" + k).value;
  if (!b.name.trim()) return toast("Ponle un nombre a la plantilla", 3500, true);
  try {
    const r = await api("/api/templates", { method: "POST", json: b });
    $("#tpl-id").value = r.id; toast("Plantilla guardada"); loadTemplates();
  } catch (e) { fail(e); }
});

// ---------- programación e historial ----------
function postHtml(p) {
  const pending = p.targets.some((t) => ["pending", "running", "processing"].includes(t.status));
  const series = p.series_id && S?.series.find((s) => s.id === p.series_id);
  const targets = p.targets.map((t) => {
    const st = t.status; let extra = "";
    if (st === "pending" && t.account_status === "reauth") extra = `<span class="badge reauth">esperando reconexión</span>`;
    if (st === "pending" && !t.account_enabled) extra = `<span class="badge off">cuenta pausada</span>`;
    if (st === "pending" && t.next_try_at > Date.now() / 1000) extra += `<span class="faint small">reintento ${rel(t.next_try_at)}</span>`;
    const bar = t.progress != null ? `<span class="bar" style="width:90px"><i style="width:${Math.round(t.progress * 100)}%"></i></span>` : "";
    const btns = (["error", "cancelled"].includes(st) ? `<button class="sm" data-retry="${t.id}">${ic("refresh")}Reintentar</button>` : "")
      + (["pending", "error"].includes(st) ? `<button class="sm ghost" data-cancel="${t.id}">Cancelar</button>` : "");
    return `<div class="target">${pf(t.platform)}<span class="t-name">${esc(t.account_name)}</span>
      <span class="badge ${esc(st)}">${esc(ST[st] || st)}${t.attempts > 1 ? ` · ${t.attempts}` : ""}</span>${bar}${extra}
      <span class="t-act">${st === "done" && t.platform === "youtube" && t.remote_id ? `<select class="sm vis" data-vis="${t.id}" title="Visibilidad en YouTube">
        ${[["public", "Pública"], ["unlisted", "Oculta"], ["private", "Privada"]].map(([v, l]) => `<option value="${v}" ${(p.options?.yt_privacy || "public") === v ? "selected" : ""}>${l}</option>`).join("")}</select>` : ""}
        ${t.url ? `<a class="btn sm ghost" href="${esc(safeHref(t.url))}" target="_blank" rel="noopener">${ic("ext")}Ver</a>` : ""}${btns}</span>
      ${t.error ? `<div class="t-err ${st === "done" ? "note" : ""}">${esc(t.error)}</div>` : ""}</div>`;
  }).join("");
  return `<div class="post">${p.video_exists ? `<video src="/video/${p.id}" preload="none" controls muted playsinline></video>` : `<div class="novideo">vídeo<br>borrado</div>`}
    <div class="grow"><div class="p-title">${esc(p.title || p.original_name)}</div>
    <div class="p-when">${ic("cal")}${fmt(p.scheduled_at)} · ${rel(p.scheduled_at)}${p.duration ? ` · ${Math.round(p.duration)} s` : ""}${series ? ` · <span class="badge plain">${flag(series.country)} ${esc(series.name)}</span>` : ""}</div>
    <div class="targets">${targets}</div></div>
    <div class="p-actions">${pending ? `<button class="sm" data-now="${p.id}">${ic("send")}Publicar ya</button>` : ""}<button class="sm" data-edit="${p.id}">${ic("edit")}Editar</button>
    <button class="sm ghost danger" data-del="${p.id}">${ic("trash")}Eliminar</button></div></div>`;
}
function projectedHtml(it) {
  const s = it.series, accs = s.account_ids.map(accById).filter(Boolean);
  return `<div class="post" style="border-style:dashed"><div class="novideo">${ic("zap")}<br>prevista</div>
    <div class="grow"><div class="p-title">${flag(s.country)} ${esc(s.name)}</div>
    <div class="p-when">${ic("cal")}Próxima: ${fmt(it.ts)} · ${rel(it.ts)} · ${esc(repeatLabel(s).toLowerCase())} · se prepara ${esc(genLabel(s))}</div>
    <div class="targets">${accs.map((a) => `<div class="target">${pf(a.platform)}<span class="t-name">${esc(a.name)}</span><span class="badge pending">Prevista</span></div>`).join("")}</div></div>
    <div class="p-actions"><a class="btn sm" href="#auto/${s.id}">${ic("edit")}Ajustar</a></div></div>`;
}
let progMode = store.get("progMode", "list");
$("#prog-mode").onclick = (e) => { const m = e.target.closest("button")?.dataset.mode; if (!m) return; progMode = m; store.set("progMode", m); loadProgram(); };
async function loadProgram() {
  if (!S) return;
  $$("#prog-mode button").forEach((b) => b.classList.toggle("on", b.dataset.mode === progMode));
  $("#prog-list").hidden = progMode !== "list"; $("#prog-cal").hidden = progMode !== "cal";
  if (progMode === "cal") return loadCalendar();
  try {
    const ps = await api("/api/posts?view=queue"); ps.forEach((p) => (POSTS[p.id] = p));
    const now = Date.now() / 1000, taken = takenMap(ps);
    const items = [...ps.map((p) => ({ ts: p.scheduled_at, post: p })), ...S.series.filter((s) => s.enabled).flatMap((s) => projectSeries(s, now, now + 8 * 86400, taken).slice(0, 1))].sort((a, b) => a.ts - b.ts);
    $("#queue").innerHTML = items.length ? items.map((it) => (it.post ? postHtml(it.post) : projectedHtml(it))).join("")
      : `<div class="card empty"><div class="em-icon">${ic("cal")}</div><b>Nada programado</b><p class="small">Sube vídeos o activa una automatización.</p><a class="btn primary sm" href="#publicar">Publicar vídeo</a></div>`;
  } catch (e) {
    $("#queue").innerHTML = `<div class="msg err">${ic("alert")}<div class="msg-body small">${esc(e.message)}</div></div>`;
  }
}
let histFilter = "";
$("#hist-filter").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; histFilter = b.dataset.f; $$("#hist-filter button").forEach((x) => x.classList.toggle("on", x === b)); loadHistory(); };
async function loadHistory() {
  try {
    let ps = await api("/api/posts?view=history"); ps.forEach((p) => (POSTS[p.id] = p));
    if (histFilter) ps = ps.filter((p) => p.targets.some((t) => t.status === histFilter));
    $("#history").innerHTML = ps.length ? ps.map(postHtml).join("") : `<div class="card empty"><div class="em-icon">${ic("clock")}</div><b>${histFilter ? "Nada con este filtro" : "Aún no hay historial"}</b><p class="small">${histFilter ? "Prueba otro filtro arriba." : "Aquí aparecerán tus publicaciones enviadas y cualquier error."}</p></div>`;
  } catch (e) {
    $("#history").innerHTML = `<div class="msg err">${ic("alert")}<div class="msg-body small">${esc(e.message)}</div></div>`;
  }
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-now], button[data-retry], button[data-cancel], button[data-del], button[data-edit]"); if (!b) return;
  const d = b.dataset;
  try {
    if (d.now) { await api(`/api/posts/${d.now}/now`, { method: "POST" }); toast("Publicando ahora…"); }
    else if (d.retry) { await api(`/api/targets/${d.retry}/retry`, { method: "POST" }); toast("Reintentando…"); }
    else if (d.cancel) { await api(`/api/targets/${d.cancel}/cancel`, { method: "POST" }); toast("Envío cancelado"); }
    else if (d.del) { if (!confirm("¿Eliminar esta publicación de AutoShorts y su vídeo local? No borra lo ya publicado en las plataformas.")) return;
      await api(`/api/posts/${d.del}`, { method: "DELETE" }); toast("Publicación eliminada"); }
    else if (d.edit) return openEdit(POSTS[d.edit]);
    await loadState(); refreshView();
  } catch (err) { fail(err); }
});
document.addEventListener("change", async (e) => {
  const id = e.target.dataset?.vis; if (!id) return;
  e.target.disabled = true;
  try {
    const r = await api(`/api/targets/${id}/remote`, { method: "POST", json: { privacy: e.target.value } });
    toast({ public: "Ahora es pública en YouTube", unlisted: "Ahora es oculta en YouTube", private: "Ahora es privada en YouTube" }[r.privacy]);
  } catch (err) { fail(err); }
  finally { refreshView(); }
});
function openEdit(p) {
  if (!p) return;
  const f = $("#edit-form"), keys = ["title", "description", "tags", "tiktok_caption", "instagram_caption", "facebook_caption"];
  for (const k of keys) f.elements[k].value = p[k] || "";
  f.elements.when.value = toLocalInput(p.scheduled_at);
  const dur = p.duration || 0, currentThumb = String(p.options?.thumb_at ?? "end");
  const seenThumbs = new Set(["start", "end"]);
  const seenLabels = new Set(["Inicio", "Final"]);
  const midMoments = dur >= 0.05
    ? [.2, .4, .6, .8].map((k) => {
      const sec = dur * k;
      return [sec.toFixed(2), `${Math.round(sec)} s`];
    }).filter(([v, l]) => {
      if (seenThumbs.has(v) || seenLabels.has(l)) return false;
      seenThumbs.add(v);
      seenLabels.add(l);
      return true;
    })
    : [];
  const moments = p.video_exists ? [["start", "Inicio"], ...midMoments, ["end", "Final"]] : [];
  let chosen = currentThumb;
  $("#thumb-strip").innerHTML = moments.length ? moments.map(([v, l]) => `<button type="button" data-thumb="${esc(v)}" class="${v === chosen ? "on" : ""}">
      <img src="/api/posts/${p.id}/frame?at=${encodeURIComponent(v)}&w=360" alt="Fotograma ${esc(l)}"><span>${esc(l)}</span></button>`).join("")
    : `<p class="muted small">El vídeo local ya no existe: no se puede elegir otra miniatura.</p>`;
  $("#thumb-strip").onclick = (e) => { const b = e.target.closest("[data-thumb]"); if (!b) return; chosen = b.dataset.thumb;
    $$("#thumb-strip button").forEach((x) => x.classList.toggle("on", x === b)); };
  f.onsubmit = (e) => {
    if (e.submitter?.value === "cancel") return;
    const ts = new Date(f.elements.when.value).getTime() / 1000;
    if (!f.elements.when.value || !Number.isFinite(ts) || ts <= 0) {
      e.preventDefault();
      toast("Elige una fecha y hora válidas", 4000, true);
    }
  };
  $("#edit").returnValue = "";
  $("#edit").showModal();
  $("#edit").onclose = async () => {
    if ($("#edit").returnValue !== "ok") return;
    const b = Object.fromEntries(keys.map((k) => [k, f.elements[k].value]));
    b.scheduled_at = new Date(f.elements.when.value).getTime() / 1000;
    const textChanged = b.title !== (p.title || "") || b.description !== (p.description || "") || b.tags !== (p.tags || "");
    try {
      await api(`/api/posts/${p.id}`, { method: "PATCH", json: b });
      const live = textChanged ? p.targets.filter((t) => t.status === "done" && t.platform === "youtube" && t.remote_id) : [];
      let synced = 0;
      let allRemoteOk = true;
      for (const t of live) {
        const ok = await api(`/api/targets/${t.id}/remote`, { method: "POST", json: { sync_text: true } }).then(() => true, (err) => { fail(err); return false; });
        if (ok) synced++;
        else allRemoteOk = false;
      }
      const retry = p.targets.some((t) => (t.error || "").includes("Miniatura no aplicada"));
      if (moments.length && (chosen !== currentThumb || retry)) {
        const thumbOk = await api(`/api/posts/${p.id}/thumbnail`, { method: "POST", json: { at: chosen } }).then(() => true, (err) => { fail(err); return false; });
        if (!thumbOk) allRemoteOk = false;
      }
      toast(synced > 0 && allRemoteOk ? "Guardado y actualizado en YouTube" : "Guardado"); refreshView();
    } catch (e) { fail(e); }
  };
}
let calMonth = new Date(); calMonth.setDate(1);
async function loadCalendar() {
  if (!S) return;
  const y = calMonth.getFullYear(), m = calMonth.getMonth();
  const first = new Date(y, m, 1), start = new Date(first); start.setDate(1 - ((first.getDay() + 6) % 7));
  const end = new Date(start); end.setDate(start.getDate() + 42);
  $("#cal-title").textContent = first.toLocaleDateString("es-ES", { month: "long", year: "numeric" });
  try {
    const ps = await api(`/api/calendar?start=${start / 1000}&end=${end / 1000}`);
    const taken = takenMap(ps);
    const byDay = {};
    ps.forEach((p) => (byDay[new Date(p.scheduled_at * 1000).toDateString()] ||= []).push({ ts: p.scheduled_at, post: p }));
    S.series.filter((s) => s.enabled).flatMap((s) => projectSeries(s, start / 1000, end / 1000, taken))
      .forEach((it) => (byDay[new Date(it.ts * 1000).toDateString()] ||= []).push(it));
    const today = new Date().toDateString();
    let html = ["L", "M", "X", "J", "V", "S", "D"].map((d) => `<div class="dow">${d}</div>`).join("");
    for (let d = new Date(start); d < end; d.setDate(d.getDate() + 1)) {
      const evs = (byDay[d.toDateString()] || []).sort((a, b) => a.ts - b.ts).map((it) => {
        if (it.series) return `<a class="ev auto" href="#auto/${it.series.id}" title="${esc(it.series.name)} (prevista)">${hm(it.ts)} ${flag(it.series.country)} ${esc(it.series.name)}</a>`;
        const sts = it.post.targets.map((t) => t.status);
        const cls = sts.includes("error") ? "error" : sts.every((s) => s === "done" || s === "cancelled") ? "done" : "pending";
        return `<span class="ev ${cls}" title="${esc(it.post.title)}">${hm(it.ts)} ${esc(it.post.title || it.post.original_name)}</span>`;
      }).join("");
      html += `<div class="day ${d.getMonth() !== m ? "other" : ""} ${d.toDateString() === today ? "today" : ""}"><b>${d.getDate()}</b>${evs}</div>`;
    }
    $("#cal").innerHTML = html;
  } catch (e) {
    $("#cal").innerHTML = `<div class="msg err" style="grid-column:1/-1">${ic("alert")}<div class="msg-body small">${esc(e.message)}</div></div>`;
  }
}
$("#cal-prev").onclick = () => { calMonth.setMonth(calMonth.getMonth() - 1); loadCalendar(); };
$("#cal-next").onclick = () => { calMonth.setMonth(calMonth.getMonth() + 1); loadCalendar(); };
$("#cal-today").onclick = () => { calMonth = new Date(); calMonth.setDate(1); loadCalendar(); };

// ---------- cuentas ----------
let accFilter = "";
function renderAccounts() {
  if (!S || !CAT) return;
  const counts = Object.fromEntries(PLATFORMS.map((p) => [p, S.accounts.filter((a) => a.platform === p).length]));
  $("#acc-filter").innerHTML = `<button class="chip ${accFilter ? "" : "on"}" data-af="">Todas · ${S.accounts.length}</button>` +
    PLATFORMS.map((p) => `<button class="chip ${accFilter === p ? "on" : ""}" data-af="${p}">${pf(p)}${PLAT[p]} · ${counts[p]}</button>`).join("");
  const list = S.accounts.filter((a) => !accFilter || a.platform === accFilter);
  const countryOpts = (v) => `<option value="">🌍 Global</option>` + CAT.countries.map((c) => `<option value="${esc(c.code)}" ${c.code === v ? "selected" : ""}>${c.flag} ${esc(c.name)}</option>`).join("");
  const langOpts = (v) => `<option value="">Idioma…</option>` + CAT.languages.map((l) => `<option value="${esc(l.code)}" ${l.code === v ? "selected" : ""}>${esc(l.name)}</option>`).join("");
  $("#acc-list").innerHTML = list.length ? accountGroups(list, "ES").map(([c, accs]) => `<div class="country-block">
    <h3><span class="flag">${flag(c)}</span>${esc(cname(c))}<span class="faint small">${accs.length}</span></h3>
    <div class="accs">${accs.map((a) => {
      const series = S.series.filter((s) => s.account_ids.includes(a.id));
      const exp = a.platform === "tiktok" && a.refresh_expires_at ? `Permiso hasta ${new Date(a.refresh_expires_at * 1000).toLocaleDateString("es-ES")} (se renueva solo)` : "";
      return `<div class="acc ${a.enabled ? "" : "off"}"><div class="a-head">${avatar(a)}
        <div class="grow"><div class="a-name ellipsis">${esc(a.name || "(sin nombre)")}${a.nickname ? ` <span class="faint">@${esc(a.nickname)}</span>` : ""}</div>
        <div class="a-sub">${esc(PLAT[a.platform])} · sincronizada ${a.synced_at ? rel(a.synced_at) : "nunca"}</div></div>
        <span class="badge ${esc(a.enabled ? a.status : "off")}">${esc(a.enabled ? ST[a.status] || a.status : "Pausada")}</span></div>
        <div class="stats">${Object.entries(a.stats || {}).filter(([, v]) => v != null).map(([k, v]) => `<span>${esc(k)}<b>${esc(v !== "" && !isNaN(Number(v)) ? Number(v).toLocaleString("es-ES") : v)}</b></span>`).join("")}</div>
        ${series.length ? `<div class="chips">${series.map((s) => `<a class="chip" href="#auto/${s.id}">${ic("zap")}${esc(s.name)}</a>`).join("")}</div>` : ""}
        ${exp ? `<div class="faint tiny">${esc(exp)}</div>` : ""}${a.last_error ? `<div class="small" style="color:var(--err)">${esc(a.last_error)}</div>` : ""}
        <div class="a-foot"><select data-acountry="${a.id}" title="País">${countryOpts(a.country)}</select><select data-alang="${a.id}" title="Idioma">${langOpts(a.language)}</select>
          <span class="grow"></span>
          <button class="sm" data-kit="${a.id}" title="Biografía y enlaces para el perfil">${ic("link")}Perfil</button>
          <button class="sm icon ghost" data-sync="${a.id}" title="Sincronizar">${ic("refresh")}</button>
          ${a.status === "reauth" ? `<a class="btn sm primary" href="/connect/${esc(a.platform)}">Reconectar</a>` : ""}
          <button class="sm icon ghost" data-toggle="${a.id}" data-on="${a.enabled ? 0 : 1}" title="${a.enabled ? "Pausar" : "Activar"}">${ic(a.enabled ? "pause" : "play")}</button>
          <button class="sm icon ghost" data-rename="${a.id}" title="Renombrar">${ic("edit")}</button>
          <button class="sm icon ghost danger" data-remove="${a.id}" title="Quitar">${ic("trash")}</button></div></div>`;
    }).join("")}</div></div>`).join("")
    : `<div class="card empty"><div class="em-icon">${ic("users")}</div><b>${accFilter ? "Ninguna cuenta de " + esc(PLAT[accFilter]) : "Aún no hay cuentas conectadas"}</b><p class="small">Añade credenciales en Ajustes y conecta tu primera cuenta por OAuth.</p><button class="primary sm" data-open-connect>Conectar cuenta</button></div>`;
  $("#acc-strategy").innerHTML = strategyHtml();
}
$("#acc-filter").onclick = (e) => { const b = e.target.closest("[data-af]"); if (!b) return; accFilter = b.dataset.af; renderAccounts(); };
$("#v-cuentas").addEventListener("change", async (e) => {
  const id = e.target.dataset.acountry || e.target.dataset.alang; if (!id) return;
  const body = e.target.dataset.acountry ? { country: e.target.value } : { language: e.target.value };
  if (e.target.dataset.acountry && e.target.value) { const a = accById(+id); if (a && !a.language) body.language = country(e.target.value)?.languages?.[0] || ""; }
  try { await api(`/api/accounts/${id}`, { method: "PATCH", json: body }); await loadState(); renderAccounts(); toast("Cuenta actualizada"); } catch (err) { fail(err); }
});
$("#v-cuentas").addEventListener("click", async (e) => {
  const b = e.target.closest("button"); if (!b) return; const d = b.dataset;
  try {
    if (d.kit) return openKit(accById(+d.kit));
    if (d.sync) {
      b.disabled = true;
      try {
        const r = await api(`/api/accounts/${d.sync}/sync`, { method: "POST" });
        toast(r.ok ? "Cuenta sincronizada" : "Fallo al sincronizar: " + (r.account?.last_error || ""), 4500, !r.ok);
      } finally { b.disabled = false; }
    }
    else if (d.toggle) await api(`/api/accounts/${d.toggle}`, { method: "PATCH", json: { enabled: +d.on } });
    else if (d.rename) { const n = prompt("Nombre para mostrar", accById(+d.rename)?.name || ""); if (!n || !n.trim()) return; await api(`/api/accounts/${d.rename}`, { method: "PATCH", json: { name: n.trim() } }); }
    else if (d.remove) { if (!confirm("¿Quitar la cuenta? Se borran también sus envíos pendientes.")) return; await api(`/api/accounts/${d.remove}`, { method: "DELETE" }); }
    else return;
    await loadState(); renderAccounts();
  } catch (err) { fail(err); }
});
function openConnect() {
  if (!S) return;
  const st = S.settings;
  const opts = [
    ["youtube", ["youtube"], "YouTube", "Un canal por conexión; para varios, repite y elige otro canal de marca.", !!(st.youtube_client_id && st.youtube_client_secret)],
    ["tiktok", ["tiktok"], "TikTok", "Una cuenta por conexión. Cierra sesión en tiktok.com para añadir otra.", !!(st.tiktok_client_key && st.tiktok_client_secret)],
    ["meta", ["instagram", "facebook"], "Instagram y Facebook", "Un solo login importa todas tus páginas y sus Instagram profesionales.", !!(st.meta_app_id && st.meta_app_secret)],
  ];
  $("#connect-opts").innerHTML = opts.map(([k, pfs, name, text, ready]) => `<a class="connect-opt" href="${ready ? "/connect/" + k : "#ajustes/plataformas"}">
    <span class="co-pfs">${pfs.map((p) => pf(p, "lg")).join("")}</span><span class="grow"><b>${esc(name)}</b><div class="muted small">${esc(ready ? text : "Primero añade sus credenciales en Ajustes → Plataformas.")}</div></span>
    ${ready ? ic("right") : `<span class="badge off">Configurar</span>`}</a>`).join("");
  $("#connect").showModal();
}
window.openConnect = openConnect;
$("#connect-btn").onclick = openConnect;
document.addEventListener("click", (e) => {
  const closeBtn = e.target.closest("[data-close-dialog]");
  if (closeBtn) { closeBtn.closest("dialog")?.close(""); return; }
  if (e.target.closest("[data-open-connect]")) openConnect();
});
$("#connect-opts").addEventListener("click", (e) => { if (e.target.closest("a")?.getAttribute("href")?.startsWith("#")) $("#connect").close(); });
$("#paste-btn").onclick = () => withBusy($("#paste-btn"), "Conectando…", async () => {
  const url = $("#paste-url").value.trim();
  if (!url || !url.includes("code=")) return toast("Pega la URL completa con ?code=…", 4000, true);
  try {
    await api(`/api/${$("#paste-plat").value}/paste`, { method: "POST", json: { url } });
    toast("Cuenta conectada"); $("#paste-url").value = ""; $("#connect").close(); await loadState(); renderAccounts();
  } catch (e) { fail(e); }
});

// ---------- kit de perfil ----------
function playLink(platform, cc, medium = "short") {
  const base = (S?.settings.app_link || "").trim();
  if (!base || !base.includes("play.google.com")) return base;
  const camp = medium === "profile" ? "perfil" : "diario";
  return `${base}${base.includes("?") ? "&" : "?"}referrer=${encodeURIComponent(`utm_source=${platform}&utm_medium=${medium}&utm_campaign=${camp}_${(cc || "global").toLowerCase()}`)}`;
}
function openKit(a) {
  if (!S || !a) return;
  const series = S.series.find((s) => s.account_ids.includes(a.id));
  const when = series ? `cada día a las ${series.publish_time.replace(/^0/, "")}` : "cada semana";
  const link = playLink(a.platform, a.country || series?.country || "global", "profile");
  const linkBlock = link ? `\n${link}` : "";
  const kits = {
    youtube: [
      ["Descripción del canal", 1000, `Vídeos cortos ${when}.\n\nSuscríbete para no perderte las próximas publicaciones.${link ? "\n\nEnlace:\n" + link : ""}`, "YouTube Studio → Personalización → Información básica → Descripción"],
      ["Enlace del canal", 0, `Más información${linkBlock}`, "Personalización → Información básica → Enlaces → Añadir enlace"],
    ],
    tiktok: [
      ["Biografía", 80, `Vídeos cortos ${when}.\nMás en el enlace del perfil.`, "Editar perfil → Biografía"],
      ["Sitio web", 0, link || "Añade un enlace en Ajustes → Publicación", "Editar perfil → Sitio web (cuentas de empresa o +1.000 seguidores)."],
    ],
    instagram: [
      ["Biografía", 150, `Reels ${when}.\nMás info en el enlace del perfil.`, "Editar perfil → Presentación"],
      ["Enlace", 0, link || "Añade un enlace en Ajustes → Publicación", "Editar perfil → Enlaces → Añadir enlace externo"],
    ],
    facebook: [
      ["Presentación de la página", 101, `Vídeos cortos ${when}.`, "Página → Editar presentación"],
      ["Sitio web y botón", 0, link || "Añade un enlace en Ajustes → Publicación", "Configuración de la página → Sitio web"],
    ],
  }[a.platform] || [];
  $("#pk-title").textContent = `Perfil de ${a.name || PLAT[a.platform]}`;
  $("#pk-sub").textContent = `${PLAT[a.platform]} no permite editar la biografía por API: copia cada bloque y pégalo donde se indica.`;
  $("#pk-body").innerHTML = kits.map(([title, max, text, where], i) => `<div class="kit"><div class="k-head">${pf(a.platform)}${esc(title)}
      ${max ? `<span class="counter ${[...text].length > max ? "over" : ""}">${[...text].length}/${max}</span>` : ""}</div>
      <div class="kit-row"><pre id="kit-${i}">${esc(text)}</pre><button class="sm icon" data-copy="kit-${i}" title="Copiar">${ic("copy")}</button></div>
      <div class="where">${ic("info")} ${esc(where)}</div></div>`).join("");
  $("#profile-kit").showModal();
}
window.openKit = openKit;

// ---------- ajustes ----------
function setPane(name) {
  $$("#set-nav button").forEach((b) => b.classList.toggle("on", b.dataset.set === name));
  $$("#v-ajustes .pane").forEach((p) => p.classList.toggle("on", p.dataset.set === name));
  if (name === "registro") loadLogs();
  if (name === "plantillas") loadTemplates();
}
$("#set-nav").onclick = (e) => { const b = e.target.closest("button"); if (b) history.replaceState(null, "", "#ajustes/" + b.dataset.set), setPane(b.dataset.set); };
function fillSettings() {
  if (!S) return;
  $$("[data-s]").forEach((el) => { const v = S.settings[el.dataset.s] ?? ""; el.type === "checkbox" ? (el.checked = v === "1") : (el.value = v); });
  $("#yt-redirect").textContent = S.redirects.youtube; $("#tt-redirect").textContent = S.redirects.tiktok; $("#meta-redirect").textContent = S.redirects.meta;
  const st = S.settings, ok = { youtube: st.youtube_client_id && st.youtube_client_secret, tiktok: st.tiktok_client_key && st.tiktok_client_secret, meta: st.meta_app_id && st.meta_app_secret };
  $$("[data-cred]").forEach((b) => { const k = b.dataset.cred; b.className = "badge " + (ok[k] ? "ok" : "off"); b.textContent = ok[k] ? "Configurado" : "Sin configurar"; });
  $("#disk").textContent = `Espacio libre en disco: ${S.disk_free_gb} GB`;
  const sec = S.secrets;
  if (sec && $("#secrets-status")) {
    const src = sec.key_source === "env" ? "variable AUTOSHORTS_MASTER_KEY" : "archivo data/.secret.key (0600)";
    $("#secrets-status .msg-body").innerHTML = `Cifrado de secretos activo (<b>Fernet</b> · clave desde ${esc(src)}).`;
  }
}
$$("[data-save-settings]").forEach((btn) => (btn.onclick = () => {
  if (!S) return toast("Espera a que carguen los ajustes antes de guardar.", 4000, true);
  return withBusy(btn, "Guardando…", async () => {
    const b = Object.fromEntries($$("[data-s]").map((el) => [el.dataset.s, el.type === "checkbox" ? (el.checked ? "1" : "0") : el.value]));
    try { await api("/api/settings", { method: "POST", json: b }); toast("Ajustes guardados"); await loadState(); fillSettings(); } catch (e) { fail(e); }
  });
}));
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-copy]"); if (!b) return;
  const text = $("#" + b.dataset.copy)?.textContent || "";
  try {
    if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
    else {
      const ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    toast("Copiado");
  } catch { toast("No se pudo copiar automáticamente; selecciónalo y pulsa Ctrl+C.", 4500, true); }
});
let logLevel = "";
$("#log-level").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; logLevel = b.dataset.l; $$("#log-level button").forEach((x) => x.classList.toggle("on", x === b)); loadLogs(); };
async function loadLogs() {
  try {
    const rows = await api("/api/logs?level=" + encodeURIComponent(logLevel));
    $("#logs").innerHTML = rows.map((r) => `<tr class="lv-${esc(r.level)}"><td>${fmt(r.ts)}</td><td>${esc(r.level)}</td><td style="white-space:pre-wrap">${esc(r.msg)}</td></tr>`).join("") || `<tr><td class="muted">Sin entradas de registro.</td></tr>`;
  } catch (e) {
    $("#logs").innerHTML = `<tr><td style="color:var(--err)">${esc(e.message)}</td></tr>`;
  }
}

// ---------- tema ----------
function applyThemeIcon() {
  const dark = (document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark")) === "dark";
  $("#theme-btn use").setAttribute("href", dark ? "#i-sun" : "#i-moon");
  $("#theme-btn span").textContent = dark ? "Tema claro" : "Tema oscuro";
}
$("#theme-btn").onclick = () => {
  const dark = (document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark")) === "dark";
  document.documentElement.dataset.theme = dark ? "light" : "dark"; store.set("theme", document.documentElement.dataset.theme); applyThemeIcon();
};

// ---------- atajos ----------
document.addEventListener("keydown", (e) => {
  if (e.target.matches("input, textarea, select") || e.target.isContentEditable
      || e.target.closest("dialog") || document.querySelector("dialog[open]")
      || e.metaKey || e.ctrlKey || e.altKey) return;
  const go = { n: "#publicar", p: "#panel", a: "#auto", c: "#cuentas", g: "#programacion" }[e.key];
  if (go) { location.hash = go; e.preventDefault(); }
});

// ---------- arranque ----------
restoreOptions(); applyThemeIcon();
Promise.all([loadState(), api("/api/catalog").then((c) => (CAT = c))])
  .then(() => { loadTemplates(); route(); })
  .catch((e) => {
    toast("No se pudo iniciar la interfaz: " + (e?.message || "sin conexión"), 8000, true);
    route();
  });
setInterval(async () => {
  if (document.hidden) return;
  await loadState();
  const [v] = current();
  const typing = document.activeElement?.matches("input, textarea, select");
  const playing = $$("video").some((x) => !x.paused);
  if (playing || typing || document.querySelector("dialog[open]")) return;
  if (["panel", "programacion", "auto"].includes(v)) refreshView(v);
  else if (v === "cuentas") renderAccounts();
  else if (v === "serie" && SE) { const s = S?.series.find((x) => x.id === SE.id); if (s && !seDirty) { SE.running = !!s.running; SE.status = s.status; SE.message = s.message; setSeriesStatus(); } }
}, 5000);
