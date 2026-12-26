"use strict";
/* Поставки Ozon — интерфейс. Без внешних библиотек. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (v) => { const n = parseInt(String(v).replace(/\s/g, ""), 10); return isNaN(n) ? 0 : n; };
const fmt = (n) => Number(n || 0).toLocaleString("ru-RU");

let APP = { profile: null, profiles: [], clusters: null, shop: null };   // shop — магазин этой вкладки (X-Shop)
let D = null;            // черновик новой поставки
let PLAN = null;         // последний расчёт с сервера
let openBatch = null;    // id открытой партии
let pollTimer = null;
let selSlot = null;

/* ---------------- служебное ---------------- */
// ссылки на файлы магазина (этикетки, журналы) — с магазином этой вкладки
const shopQ = (sep = "?") => (APP.shop ? `${sep}shop=${encodeURIComponent(APP.shop)}` : "");
async function api(path, body) {
  const headers = { "Content-Type": "application/json" };
  if (APP.shop) headers["X-Shop"] = APP.shop;       // магазин этой вкладки, а не последний выбранный в браузере
  const r = await fetch(path, { method: "POST", headers, body: JSON.stringify(body || {}) });
  let js = {};
  try { js = await r.json(); } catch (e) { /* пусто */ }
  if (!r.ok) throw new Error(js.error || `Ошибка ${r.status}`);
  return js;
}
// ===== Единая шкала прогресса — одинаковая во всех программах Ozon (стили .pg в style.css) =====
// pgHtml({title, text, pct, elapsed, left, note, state, flat, stop}): pct — 0…100 или null (неизвестно: бегущая полоса);
// elapsed/left — секунды; state — "ok" | "err"; note — строка под полосой вместо «прошло…»; stop — HTML ссылки «Остановить».
const pgClock = (s) => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60; return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); };
const pgEsc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
function pgHtml(o) {
  const known = o.pct != null && o.pct > 0 || o.state === "ok";
  const pct = o.state === "ok" ? 100 : Math.max(0, Math.min(100, o.pct || 0));
  const t = o.note != null ? o.note : o.elapsed == null ? "" : o.state === "ok" ? "заняло " + pgClock(o.elapsed)
    : "прошло " + pgClock(o.elapsed) + (o.state === "err" ? "" : o.left != null && known ? " · осталось ~" + pgClock(o.left) : known && o.elapsed > 3 && pct >= 3 ? " · осталось ~" + pgClock(o.elapsed * (100 - pct) / pct) : "");   // ошибка — без «осталось»
  return `<div class="pg${o.flat ? " flat" : ""}${o.state ? " " + o.state : ""}" role="progressbar" aria-valuemin="0" aria-valuemax="100"${known ? ` aria-valuenow="${Math.floor(pct)}"` : ""}>
    <div class="pg-h"><b>${pgEsc(o.title || "Работаю")}</b><span>${pgEsc(o.text || "")}</span>${known ? `<b class="pg-pct">${Math.floor(pct)}%</b>` : ""}${o.stop || ""}</div>
    <div class="pg-bar${known ? "" : " indet"}"><i style="width:${known ? Math.max(1.5, pct).toFixed(1) : 34}%"></i></div>${t ? `<div class="pg-t">${pgEsc(t)}</div>` : ""}</div>`;
}
// pgWait(el, title, promise, text): ожидание одного ответа без счёта. Шкала появляется через 0,4 с (быстрый ответ — без мигания),
// «прошло» идёт каждую секунду. Возвращает результат promise; содержимое el после — забота вызывающего.
async function pgWait(el, title, promise, text) {
  const el0 = typeof el === "string" ? document.querySelector(el) : el;
  const t0 = Date.now();
  const draw = () => {
    if (!el0) return;
    const h = pgHtml({ title, text, pct: null, elapsed: (Date.now() - t0) / 1000, flat: true });
    el0.innerHTML = el0.tagName === "TABLE" ? `<tbody><tr><td>${h}</td></tr></tbody>` : h;      // в таблице — строкой
  };
  const show = setTimeout(draw, 400), tick = setInterval(() => { if (Date.now() - t0 > 400) draw(); }, 1000);
  try { return await promise; } finally { clearTimeout(show); clearInterval(tick); }
}
// ===== конец единой шкалы =====
// Долгий расчёт в фоне со шкалой: сервер считает в своём потоке и сообщает ход (товары, образцы, страницы
// Озона), страница спрашивает раз в 0,7 с. Шкалы всех идущих расчётов — в панели внизу экрана.
const JOBS = new Map();
const clockS = (s) => { s = Math.max(0, Math.round(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
function drawJobs() {
  let box = $("#jobBox");
  if (!box) { box = document.createElement("div"); box.id = "jobBox"; box.className = "job-box"; document.body.appendChild(box); }
  box.classList.toggle("hidden", !JOBS.size);
  box.innerHTML = [...JOBS.values()].map((j) => pgHtml({ title: j.title, text: j.text, pct: j.pct || null, elapsed: j.elapsed, left: j.left })).join("");
}
async function apiJob(path, body, title) {
  const { job } = await api(path, { ...(body || {}), _job: 1 });
  if (!job) throw new Error("Сервер не начал расчёт");
  const id = job;
  JOBS.set(id, { title: title || "Считаю", pct: 0, text: "", elapsed: 0, left: null });
  const shown = setTimeout(drawJobs, 400);             // быстрый расчёт — без мигания панели
  try {
    for (;;) {
      await new Promise((r) => setTimeout(r, 700));
      const st = await api("/api/job/status", { job: id });
      if (st.state === "done") return st.result;
      if (st.state === "error") throw new Error(st.error || "Ошибка расчёта");
      if (st.state === "gone") throw new Error("Расчёт прервался (сервер перезапустили?) — нажмите ещё раз");
      JOBS.set(id, { title: title || st.title, pct: st.pct, text: st.text, elapsed: st.elapsed, left: st.left });
      drawJobs();
    }
  } finally { clearTimeout(shown); JOBS.delete(id); drawJobs(); }
}
function toast(msg, err) {
  const t = $("#toast");
  t.textContent = msg; t.className = "toast" + (err ? " err" : "");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), err ? 7000 : Math.max(3000, String(msg).length * 60));
}
function confirmBox(html, yes = "Да", okOnly = false) {
  return new Promise((res) => {
    $("#modalBody").innerHTML = html; $("#modalYes").textContent = yes;
    $("#modalNo").classList.toggle("hidden", okOnly);
    $("#modal").classList.remove("hidden");
    const done = (v) => { $("#modal").classList.add("hidden"); $("#modalYes").onclick = $("#modalNo").onclick = null; res(v); };
    $("#modalYes").onclick = () => done(true); $("#modalNo").onclick = () => done(false);
  });
}
// текст из поля ввода в модальном окне запоминаем на лету
const promptBox = { _v: "" };
document.addEventListener("input", (e) => { if (e.target.id === "promptIn") promptBox._v = e.target.value; });
function lsGet(k) { try { return JSON.parse(localStorage.getItem(k)); } catch (e) { return null; } }
function lsSet(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* нет хранилища */ } }
const ymd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const addDays = (n) => { const d = new Date(); d.setDate(d.getDate() + n); return ymd(d); };
// «Новая партия»: пометка объёма образца — кончился, убран из долей, ненадёжно, цена менялась
const nbMark = (x, v) => {
  const i = (x.variants || {})[v] || {};
  const out = i.out != null ? ` <span class="${v === x.first_out ? "warn-text" : "muted"}" title="${i.out_how === "заказы" ? "Снимка остатков нет — доля объёма в заказах ниже 15% обычной 2 дня подряд при той же цене" : "Остаток меньше порога или меньше дня спроса в большинстве кластеров"}">· кончился на д${i.out}${v === x.first_out ? " — первым" : ""}</span>` : "";
  const cut = i.cut != null && !(i.out != null && i.out === i.cut) ? ` <span class="warn-text" title="С этого дня объём в доли не берётся — пропуск только для него">· убран с д${i.cut}${i.cut_why ? ": " + esc(i.cut_why) : ""}</span>` : "";
  const unr = i.unreliable ? ` <span class="warn-text" title="После исключений мало дней или заказов — не резали, но вес объёма в средней доле уменьшен вдвое">· ненадёжно (${esc(i.unreliable)})</span>` : "";
  const moved = i.moved != null && i.moved !== i.cut ? ` <span class="muted" title="Цена менялась больше чем на ±${(APP.profile.calc_rules || {}).share_price_pct || 10}% от стартовой (${i.start_price || "?"} ₽), но порядок цен объёмов не нарушен — только пометка">· цена менялась с д${i.moved}</span>` : "";
  const price = i.price_note ? ` <span class="warn-text" title="Цена объёма в образце — медиана по дням окна долей">· ${esc(i.price_note)}</span>` : "";
  return out + cut + unr + moved + price;
};
// «Новая партия»: журнал исключений образца — какой день или объём убран и по какому правилу
const nbLog = (x) => !x.log || !x.log.length ? "" : `<details class="nb-log"><summary class="small">Журнал исключений — ${esc(x.key)} (${x.log.length})</summary>
  <table class="grid small"><thead><tr><th>День</th><th>Объём</th><th>Что и почему</th></tr></thead><tbody>
  ${[...x.log].sort((p, q) => (p.d == null ? 1e9 : p.d) - (q.d == null ? 1e9 : q.d)).map((e) => `<tr><td data-l="День">${e.d == null ? "—" : "д" + e.d}</td><td data-l="Объём">${esc(e.v || "все")}</td><td class="full" data-l="Что">${esc(e.text)}</td></tr>`).join("")}
  </tbody></table></details>`;
// «Новая партия»: доли объёмов образца по дням от старта — где доля начинает проседать
const nbDaily = (x) => {
  if (!x.daily || !x.daily.length) return nbLog(x);
  const vs = Object.keys(x.shares);
  const cell = (c) => {
    if (!c) return "";
    const st = c.stock != null ? `<div class="muted">${fmt(c.stock)} шт · ${c.cl} кл.</div>` : "";
    return `<div style="${c.off ? "opacity:.45" : ""}" title="${c.off ? "в доли не взято" : ""}"><b>${c.share == null ? "—" : `${String(c.share).replace(".", ",")}%`}</b> <span class="muted">${fmt(c.q)}</span><div class="muted">${c.price ? fmt(c.price) + " ₽" : ""}</div>${st}</div>`;
  };
  return nbLog(x) + `<details class="nb-daily"><summary class="small">Доли объёмов по дням — ${esc(x.key)}</summary>
    <p class="muted small">Дни считаются от старта: д0 — день старта. В ячейке: доля объёма в заказах дня, штук; медианная цена продавца; остаток по кластерам — штук и в скольких кластерах есть (если есть снимок). Бледное — в доли не взято (см. журнал исключений).</p>
    <div class="scroll" style="max-height:50vh"><table class="grid small"><thead><tr><th>День</th><th class="r">Заказов</th>${vs.map((v) => `<th>${esc(v)}</th>`).join("")}<th>В доли</th></tr></thead><tbody>
    ${x.daily.map((d) => `<tr class="${d.use ? "" : "muted"}"><td class="full" data-l="День"><b>д${d.n}</b> <span class="muted">${esc(dmy(d.date).slice(0, 5))}</span></td><td class="r" data-l="Заказов">${fmt(d.total)}</td>${vs.map((v) => `<td data-l="${esc(v)}">${cell(d.v[v])}</td>`).join("")}<td data-l="В доли">${d.use ? "да" : esc(d.why || "нет")}</td></tr>`).join("")}
    </tbody></table></div></details>`;
};
const dmy = (d) => (d ? String(d).split("-").reverse().join(".") : "");
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

/* ---------------- вкладки ---------------- */
function showTab(name) {
  $$(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  $$(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + name));
  document.body.classList.toggle("on-new", name === "new");
  lsSet("tab", name);
  if (name === "batches") { if (openBatch) showBatch(openBatch); else loadBatches(); }
  if (name === "settings") renderSettings();
  if (name === "plan") loadPlan();
  if (name === "prices") loadPrices();
}
$$(".tabs button").forEach((b) => (b.onclick = () => { if (b.dataset.tab === "batches") closeBatch(); showTab(b.dataset.tab); }));

/* ---------------- загрузка ---------------- */
async function loadState() {
  const s = await api("/api/state");
  APP.profile = s.profile; APP.shop = s.profile.id; APP.profiles = s.profiles; APP.dataDir = s.data_dir; APP.server = !!s.server;
  document.body.classList.toggle("server", APP.server);
  APP.ver = { version: s.version, date: s.release_date, repo: s.repo, changes: s.changes || [] };
  $("#verFoot").textContent = `Поставки Ozon · версия ${s.version} от ${dmy(s.release_date)}`;
  document.title = `Поставки Ozon ${s.version}`;
  if (s.import_note) setTimeout(() => toast(`Настройки и ключи перенесены из прошлой версии: ${s.import_note}`), 600);
  $("#shopSel").innerHTML = s.profiles.map((p) => `<option value="${p.id}" ${p.id === s.active ? "selected" : ""}>${esc(p.name)}${p.demo ? " (демо)" : ""}</option>`).join("");
  $("#demoNote").classList.toggle("hidden", !APP.profile.demo);
  $("#keyNote").classList.toggle("hidden", APP.profile.demo || (APP.profile.client_id && APP.profile.api_key_set));
}
$("#shopSel").onchange = async (e) => {
  closeBatch();                                   // партия прежнего магазина больше не обновляется
  lsSet("tab", "new");
  await api("/api/profile/select", { id: e.target.value }); APP.shop = e.target.value;
  APP.clusters = null;
  await init();
  showTab("new"); scrollTo(0, 0);                 // всегда — на «Новую поставку»
};

async function loadClusters() {
  const P = APP.profile;
  if (!P.demo && !(P.client_id && P.api_key_set)) { APP.clusters = []; $("#clusterNote").textContent = "Кластеры загрузятся после ввода ключа API."; return; }
  try {
    const r = await api("/api/clusters");
    APP.clusters = r.clusters;
    $("#clusterNote").textContent = "";
    // привязываем города шаблонов к кластерам по ключевому слову
    let changed = false;
    for (const t of P.templates) for (const c of t.cities) {
      if (!c.cluster_id) {
        const m = (c.match || c.name || "").toLowerCase();
        const hit = findCluster(m);
        if (hit) { c.cluster_id = hit.id; c.cluster_name = hit.name; changed = true; }
      }
    }
    if (changed) await saveProfile({ templates: P.templates });
    await samaraAfterSaratov();
    if (D) bindRows();
  } catch (e) {
    APP.clusters = [];
    $("#clusterNote").innerHTML = `<span class="err-text">Не удалось загрузить кластеры: ${esc(e.message)}</span>`;
  }
}
function findCluster(m) {
  const n = (s) => String(s || "").toLowerCase().replace(/ё/g, "е").trim();
  const q = n(m); if (!q) return null;
  const L = APP.clusters || [];
  return L.find((x) => n(x.name) === q) || L.find((x) => n(x.name).startsWith(q)) || L.find((x) => n(x.name).includes(q)) || null;
}
async function saveProfile(part) {
  const r = await api("/api/profile/save", { profile: part });
  APP.profile = r.profile;
}

/* ================= НОВАЯ ПОСТАВКА ================= */
function draftKey() { return "draft:" + APP.profile.id; }
function newDraft() {
  const P = APP.profile;
  const tpl = P.templates.find((t) => t.name === P.template) || P.templates[0];
  const ts = P.timeslot || {};
  return {
    products: [], template: tpl ? tpl.name : "",
    rows: rowsFromTemplate(tpl), mode: "share",
    method: "remainder_city", remCity: "largest",
    tsmode: ts.mode || "auto",
    ts: { d1: addDays(ts.days_from ?? 2), t1: ts.time_from || "10:00" },
    passOn: !!(P.pass && P.pass.enabled), dropoff: P.dropoff || null, multi: false, cv: 2,
  };
}
function saveDraft() { lsSet(draftKey(), D); syncDraft(); }
// черновик, открытый с сервера (D.draft_id), сохраняется и туда — его видно с любого устройства
const syncDraft = debounce(async () => {
  if (!D || !D.draft_id) return;
  try { await api("/api/draft/save", { id: D.draft_id, title: D.draft_title, data: D }); } catch (e) { /* не критично */ }
}, 1500);
async function saveDraftAs(title) {
  const r = await api("/api/draft/save", { title, data: D });
  D.draft_id = r.id; D.draft_title = r.title; lsSet(draftKey(), D); renderDraftNote();
  return r;
}
function renderDraftNote() {
  const el = $("#draftNote"); if (!el) return;
  el.innerHTML = D && D.draft_id ? ` · черновик «<b>${esc(D.draft_title || "")}</b>» — сохраняется на сервере` : "";
}
$("#draftsBtn").onclick = async () => {
  let list = [];
  try { list = (await api("/api/drafts")).drafts; } catch (e) { return toast(e.message, true); }
  const cur = D.draft_id;
  const hasForm = prodsOf().length > 0;
  confirmBox(`<h3>Черновики</h3>
    <p class="muted small">Черновик хранится на сервере — его видно с любого устройства. Открытый черновик сохраняется сам при каждом изменении. После «Создать поставки» черновик удаляется.</p>
    ${list.length ? `<div class="scroll" style="max-height:50vh"><table class="grid"><tbody>${list.map((d) => `<tr><td class="full ttl"><b>${esc(d.title)}</b>${d.id === cur ? ' <span class="chip ok">открыт</span>' : ""}<div class="muted small">${esc(d.products.slice(0, 8).join(", "))}${d.products.length > 8 ? "…" : ""} · ${fmt(d.units)} шт${d.days ? ` · на ${d.days} дн.` : ""} · ${d.clusters} кластер.${d.no_sku ? ` · <span class="warn-text">без SKU: ${d.no_sku}</span>` : ""} · изменён ${esc(d.updated.slice(0, 16))}</div></td><td class="r full"><div class="acts">${d.id === cur ? "" : `<button class="btn soft sm" data-dropen="${esc(d.id)}">Открыть</button>`}<button class="btn ghost sm" data-drdel="${esc(d.id)}">Удалить</button></div></td></tr>`).join("")}</tbody></table></div>` : `<p class="muted">Сохранённых черновиков пока нет.</p>`}
    <div class="row" style="margin-top:12px">${cur ? "" : `<input id="drTitle" class="grow" placeholder="Название черновика" value="${esc(D.nb_hint ? "Новая партия: " + D.nb_hint : "")}"><button class="btn primary" id="drSave" ${hasForm ? "" : "disabled"}>Сохранить текущую форму</button>`}<button class="btn ghost" id="drFresh">Начать новую форму</button></div>`, "Закрыть", true);
};
document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-dropen],[data-drdel],#drSave,#drFresh");
  if (!t) return;
  const close = () => $("#modalYes").click();
  try {
    if (t.id === "drSave") {
      const title = ($("#drTitle").value || "").trim() || `Черновик ${new Date().toLocaleDateString("ru-RU")}`;
      await saveDraftAs(title); close(); toast(`Сохранено: «${title}»`);
    } else if (t.id === "drFresh") {
      if (!D.draft_id && prodsOf().length && !(await askAgain("Текущая форма не сохранена в черновики — очистить её?"))) return;
      D = newDraft(); saveDraft(); renderDraftNote(); close(); renderNew(); toast("Новая форма");
    } else if (t.dataset.dropen) {
      if (!D.draft_id && prodsOf().length && !(await askAgain("Текущая форма не сохранена в черновики — заменить её черновиком?"))) return;
      const d = (await api("/api/draft/load", { id: t.dataset.dropen })).draft;
      D = migrateDraft(Object.assign(newDraft(), d.data || {}, { draft_id: d.id, draft_title: d.title }));
      lsSet(draftKey(), D); close(); bindRows(); renderNew(); renderDraftNote(); toast(`Открыт черновик «${d.title}»`);
    } else if (t.dataset.drdel) {
      await api("/api/draft/delete", { id: t.dataset.drdel });
      if (D.draft_id === t.dataset.drdel) { delete D.draft_id; delete D.draft_title; lsSet(draftKey(), D); renderDraftNote(); }
      t.closest("tr").remove(); toast("Черновик удалён");
    }
  } catch (err) { toast(err.message, true); }
});
// второй вопрос поверх открытого окна — простое подтверждение браузера
const askAgain = async (q) => window.confirm(q);

function renderNew() {
  renderProducts(); renderDistControls(); renderShipping();
  replan();
}

/* ---- товары ---- */
function renderProducts() {
  const saved = APP.profile.products || {};
  $("#findSku").classList.toggle("hidden", !D.products.some((p) => isTmp(p.sku)));
  $("#nbRecalc").classList.toggle("hidden", !D.nb_qty || !D.products.length);
  renderDraftNote();
  $("#prodTable tbody").innerHTML = D.products.map((p, i) => {
    const s = saved[p.sku] || {};
    const name = p.name || s.name || "";
    const subs = (buyBoxes(p) ? 1 : 0) + (recOf(p) ? 1 : 0) + (stockHtml(recOf(p)) ? 1 : 0);
    return `<tr data-i="${i}"${subs ? ` class="sub${subs}"` : ""}>
      <td data-l="SKU Ozon"><input class="p-sku" value="${isTmp(p.sku) ? "" : esc(p.sku)}" placeholder="SKU или артикул"></td>
      <td class="full"><div class="pname" title="${esc(name)}">${name ? esc(name) : isTmp(p.sku) ? '<span class="muted">новая карточка — впишите SKU, когда создадите</span>' : (p.sku ? '<span class="muted">—</span>' : "")}${p.lookupErr ? ` <span class="err-text">${esc(p.lookupErr)}</span>` : ""}</div></td>
      <td data-l="Коротко"><input class="p-short" value="${esc(p.short || "")}" placeholder="${esc(shortGuess(name))}"></td>
      <td data-l="В коробке, шт"><input class="p-box" type="number" min="0" value="${p.box_size || ""}" placeholder="—"></td>
      <td class="c" data-l="Кратно"><input class="p-mult" type="checkbox" ${p.multiple ? "checked" : ""} ${p.box_size ? "" : "disabled"}></td>
      <td data-l="Закуплено, шт">${qtyCell(p)}</td>
      <td><button class="x" title="Убрать">×</button></td></tr>`;
  }).join("") || `<tr class="empty"><td colspan="7">Пока пусто. Нажмите «+ Товар» или вставьте список из Excel.</td></tr>`;
  loadRecs();
}
/* ---- рекомендованное количество: «По спросу» на N дней, N — по категории товара (Настройки → Расчёт по спросу) ---- */
let REC = {};
const REC_PEND = new Set();
const recKey = (p) => `${p.sku}|${p.box_size || 0}|${p.multiple ? 1 : 0}`;
const recOf = (p) => (/^\d+$/.test(p.sku || "") ? REC[recKey(p)] : null);
// товар в продаже (есть заказы в «Статистике Ozon») — рекомендация действует и распределение «По спросу» сразу
const recLive = (r) => !!r && r.sold !== false;
// поле «Закуплено»: рекомендация — серым внутри пустого поля, под полем — «рек. на N дн.»;
// подписи висят под полем (не сдвигают его), строка получает отступы — поле стоит посередине, как остальные
function qtyCell(p) {
  const r = recOf(p), bx = buyBoxes(p);
  const val = bx ? layoutText(bx) : p.auto ? "" : p.own ? String(p.qty || 0) : p.qty || "";   // рекомендация действует — поле пустое, число серым
  const subs = [];
  if (bx) subs.push(`<div class="muted">= ${fmt(p.qty)} шт, ${layoutCount(bx)} кор.</div>`);
  if (r) subs.push(recHtml(p, r));
  if (stockHtml(r)) subs.push(stockHtml(r));
  return `<div class="qty-box"><input class="p-qty" type="text" inputmode="numeric" value="${val}"${r ? ` placeholder="${fmt(r.qty)}"` : ""} title="Число штук или коробки закупки: 24×3+42+16×9 — 3 коробки по 24, одна на 42, 9 по 16. Коробки учитываются в «По спросу»">${subs.length ? `<div class="qty-sub small">${subs.join("")}</div>` : ""}</div>`;
}
function recHtml(p, r) {
  const tip = `Сколько купить, чтобы после прихода поставки в каждом кластере хватило на ${r.days} дн. (категория «${r.category}», дни — Настройки → Расчёт по спросу), с учётом того, что уже на Озоне и в пути${r.step > 1 ? `, кратно ${r.step}` : ""}. Серое число в пустом поле — рекомендация, она и действует: по ней сразу заполняется распределение. Впишите своё число — распределение пересчитается под него; очистите поле или нажмите на подпись — снова рекомендация`;
  const shown = !p.auto && (p.own || p.qty) && p.qty !== r.qty ? ` ${fmt(r.qty)} шт` : "";      // своё число вписано — рекомендацию показать в подписи
  const unk = r.stock_known === false ? ` <span class="warn-text" title="Снимка остатков товара нет — рекомендация посчитана так, будто на Озоне 0">· остаток неизвестен</span>` : "";
  return `<div class="muted" title="${esc(tip)}"><a href="#" class="p-rec" data-q="${r.qty}">${r.qty ? `рек.${shown} на ${r.days} дн.` : `хватает на ${r.days} дн.`}</a>${unk}</div>`;
}
// сколько товара сейчас на складах Озона (последний снимок «Статистики Ozon») и сколько едет туда
function stockHtml(r) {
  if (!r || r.stock_now == null) return "";
  const way = r.stock_way ? ` · в пути ${fmt(r.stock_way)}` : "";
  const tip = `Остаток товара на складах Озона по всем кластерам${r.stock_date ? ` на ${String(r.stock_date).slice(0, 10).split("-").reverse().join(".")}` : ""} (снимок «Статистики Ozon»)${r.stock_way ? "; в пути — заявки и товар, который едет на склады" : ""}`;
  return `<div class="muted" title="${esc(tip)}">в наличии ${fmt(r.stock_now)}${way}</div>`;
}
async function loadRecs() {
  if (applyRecs()) { saveDraft(); replan(); autoDist(); return renderProducts(); }   // рекомендация уже посчитана (тот же SKU и коробка)
  const need = D.products.filter((p) => /^\d+$/.test(p.sku || "") && !(recKey(p) in REC) && !REC_PEND.has(recKey(p)));
  if (!need.length) return;
  const keys = need.map(recKey);
  keys.forEach((k) => REC_PEND.add(k));
  try {
    if (!(APP.clusters || []).length) await loadClusters();
    const r = await apiJob("/api/demand/recommend", { products: need.map((p) => ({ sku: p.sku, box_size: p.box_size || null, multiple: !!p.multiple })),
      clusters: (APP.clusters || []).map((c) => ({ id: c.id, name: c.name })) });
    need.forEach((p, i) => { REC[keys[i]] = r.items[p.sku] || null; });
  } catch (e) { keys.forEach((k) => { REC[k] = null; }); }      // нет базы «Статистики Ozon» — просто без подсказки
  finally { keys.forEach((k) => REC_PEND.delete(k)); }
  if (applyRecs()) { saveDraft(); replan(); autoDist(); }
  renderProducts();
}
// «Закуплено» не вписано — действует рекомендация (p.auto: число остаётся серым); своё число — p.own
function applyRecs() {
  let ch = false;
  for (const p of D.products) {
    const k = recKey(p);
    if (!/^\d+$/.test(p.sku || "") || !(k in REC)) continue;
    const r = REC[k];
    if (!recLive(r)) { if (p.auto) { p.qty = 0; delete p.auto; ch = true; } continue; }
    if (!(p.auto || (!p.qty && !p.own && !buyBoxes(p)))) continue;
    if (!p.auto || p.qty !== r.qty) { p.qty = r.qty; p.auto = true; delete p.boxes; ch = true; }
  }
  return ch;
}
// своё количество (вписано руками / посчитано в окне) — рекомендация больше не подставляется
function ownQty(p, q) { p.qty = q; p.own = true; delete p.auto; }
// все товары считаются по спросу — распределение по кластерам сразу «По спросу» под «Закуплено»
// (рекомендованное или своё); хоть один без расчёта (новая карточка, нет продаж) — распределение как было
let AD_SEQ = 0;
const autoDist = debounce(async () => {
  const prods = prodsOf();
  if (!prods.length || prods.some((p) => !recLive(recOf(p))) || !prods.some((p) => p.qty > 0)) return;
  const sig = () => prodsOf().map((p) => `${p.sku}:${p.qty || 0}:${p.box_size || 0}:${p.multiple ? 1 : 0}`).join(",");
  const was = sig(), seq = ++AD_SEQ;
  try {
    if (!(APP.clusters || []).length) await loadClusters();
    const r = await fetchDemand(prods, D.dm_skip || []);
    if (seq !== AD_SEQ || sig() !== was) return;             // пока считалось, количество поменяли — посчитается заново
    applyDemand(r, "demand", true);
  } catch (e) { /* нет базы — распределение как было */ }
}, 500);
$("#prodTable").addEventListener("click", (e) => {
  const a = e.target.closest(".p-rec"); if (!a) return;
  e.preventDefault();
  const p = D.products[+a.closest("tr").dataset.i];
  if (p.auto && p.qty === +a.dataset.q) return;
  p.qty = +a.dataset.q; p.auto = true; delete p.own; delete p.boxes;    // вернуть рекомендацию
  saveDraft(); renderProducts(); replan(); autoDist();
});
function shortGuess(name) {
  const m = String(name || "").match(/(\d+\s?(ГБ|ТБ|GB|TB|Гб|Тб))/i);
  return m ? m[1].replace(/\s/, " ") : "";
}
// коробки закупки (24×3+42+16×9 — шт × коробок) — действуют, пока сходятся с «Закуплено»
const buyBoxes = (p) => (p.boxes && p.boxes.length && layoutTotal(p.boxes) === p.qty ? p.boxes : null);
// короткое имя для таблиц: «Коротко», иначе ГБ/ТБ из названия, иначе начало названия
function cutName(n, max = 22) { n = String(n || "").trim(); if (n.length <= max) return n; const c = n.slice(0, max); const i = c.lastIndexOf(" "); return (i > 10 ? c.slice(0, i) : c).replace(/[\s,.;:(-]+$/, "") + "…"; }
function shortLabel(p) { const s = APP.profile.products[p.sku] || {}; return p.short || s.short || shortGuess(p.name || s.name) || cutName(p.name || s.name) || p.sku; }
function prodLabel(p) { const s = APP.profile.products[p.sku] || {}; return p.short || shortGuess(p.name || s.name) || p.name || s.name || p.sku; }

$("#addProd").onclick = () => { D.products.push({ sku: "", qty: 0 }); saveDraft(); renderProducts(); $$("#prodTable .p-sku").pop()?.focus(); };
$("#prodTable").addEventListener("click", (e) => {
  if (!e.target.classList.contains("x")) return;
  const i = +e.target.closest("tr").dataset.i;
  D.products.splice(i, 1); saveDraft(); renderProducts(); replan(); autoDist();
});
$("#prodTable").addEventListener("change", async (e) => {
  const tr = e.target.closest("tr"); if (!tr || tr.dataset.i === undefined) return;
  const p = D.products[+tr.dataset.i];
  const t = e.target;
  if (t.classList.contains("p-sku")) {
    let v = t.value.trim();
    if (v && !/^\d+$/.test(v)) {                    // вписали артикул продавца — найти его SKU
      const r = await api("/api/products/search", { q: v }).catch(() => ({ items: [] }));
      const hit = (r.items || []).filter((x) => (x.offer_id || "").toLowerCase() === v.toLowerCase());
      if (hit.length === 1) v = hit[0].sku;
      else { toast(hit.length ? `Артикул «${v}» у нескольких товаров — выберите из списка` : `Артикул «${v}» не найден в магазине`, true); t.value = isTmp(p.sku) ? "" : p.sku; return; }
    }
    setSku(p, v);
    if (p.auto) { p.qty = 0; delete p.auto; }                 // рекомендация была для прошлого SKU
    const s = APP.profile.products[p.sku];
    if (s) { p.short = p.short || s.short || ""; p.box_size = s.box_size || p.box_size; p.multiple = s.multiple ?? p.multiple; p.name = s.name || ""; }
    renderProducts(); await lookup([p]);
  } else if (t.classList.contains("p-short")) { p.short = t.value.trim(); rememberProduct(p); }
  else if (t.classList.contains("p-box")) { p.box_size = num(t.value) || null; if (!p.box_size) p.multiple = false; else if (p.multiple === undefined) p.multiple = true; rememberProduct(p); renderProducts(); autoDist(); }
  else if (t.classList.contains("p-mult")) { p.multiple = t.checked; rememberProduct(p); renderProducts(); autoDist(); }
  else if (t.classList.contains("p-qty")) {
    let lay = null;
    try { lay = parseLayout(t.value); } catch (err) { toast(err.message, true); renderProducts(); return; }
    if (lay) { ownQty(p, layoutTotal(lay)); p.boxes = lay; }
    else if (!t.value.trim()) { p.qty = 0; delete p.own; delete p.auto; delete p.boxes; applyRecs(); }   // пусто — снова рекомендация
    else { ownQty(p, num(t.value)); delete p.boxes; }
    renderProducts(); autoDist();
  }
  saveDraft(); replan();
});
// поменять SKU товара; у новой карточки (~64 ГБ) количества в распределении переходят к настоящему SKU
function setSku(p, sku) {
  const old = p.sku;
  if (isTmp(old) && !sku) return;
  p.sku = sku; p.name = ""; p.lookupErr = "";
  if (isTmp(old) && sku) for (const r of D.rows) {
    if (r.fixed && old in r.fixed) { r.fixed[sku] = r.fixed[old]; delete r.fixed[old]; }
    if (r.layout && old in r.layout) { r.layout[sku] = r.layout[old]; delete r.layout[old]; }
  }
}
$("#findSku").onclick = async () => {
  const tmp = D.products.filter((p) => isTmp(p.sku));
  if (!tmp.length) return;
  const vOf = (p) => p.short || p.sku.slice(1);
  const btn = $("#findSku"); btn.disabled = true; btn.textContent = "Ищу…";
  // группы SKU «Статистики Ozon» (и без продаж — карточки только что созданы); поиск в Озоне — если доступен
  const [G, F] = await Promise.all([
    apiJob("/api/demand/groups", { with_empty: true }, "Группы SKU из «Статистики Ozon»").catch(() => ({ groups: [] })),
    // поиск в Озоне — не дольше 10 с (нет связи — окно всё равно открывается)
    Promise.race([apiJob("/api/products/find_new", { variants: tmp.map(vOf), hint: D.nb_hint || "", exclude: prodsOf().filter((p) => !isTmp(p.sku)).map((p) => p.sku) }).catch(() => null),
      new Promise((ok) => setTimeout(() => ok(null), 10000))]),
  ]).finally(() => { btn.disabled = false; btn.textContent = "Привязать SKU"; });
  const groups = (G.groups || []).filter((g) => !D.nb_kind || !g.kind || g.kind === D.nb_kind);
  const opts = (v) => ((F && F.options[v]) || []).map((x) => `<option value="${esc(x.sku)}">${esc(x.name)} · ${esc(x.created)}</option>`).join("");
  const ok = await confirmBox(`<h3>Привязать SKU к черновику</h3>
    <p class="muted small">Карточки новой партии созданы — выберите их группу SKU из «Статистики Ozon» (свежие сверху): объёмы сопоставятся по названию / артикулу. Что не сопоставилось — впишите SKU руками. Количества черновика перейдут на SKU («Закуплено»). Пока не все объёмы привязаны, создать поставки нельзя.</p>
    <label class="fld">Группа SKU<select id="fsGroup"><option value="">— выберите —</option>${groups.map((g) => `<option value="${esc(g.key)}">${esc(g.key)} — ${esc(g.name)} · ${g.skus.length} SKU${g.units ? "" : " · без продаж"}${g.first ? " · " + esc(dmy(g.first)) : ""}</option>`).join("")}</select></label>
    ${F && F.day ? `<p class="muted small">Поиск в Озоне: карточки, созданные ${esc(dmy(F.day))}, — подставлены, где группа не выбрана.</p>` : ""}
    <table class="grid" style="margin-top:8px"><tbody>${tmp.map((p, i) => `<tr><td class="ttl"><b>${esc(vOf(p))}</b>${p.qty ? ` <span class="muted small">${fmt(p.qty)} шт</span>` : ""}</td><td class="full"><input class="fs-sku" data-i="${i}" data-v="${esc(vOf(p))}" list="fsList${i}" inputmode="numeric" placeholder="SKU" value="${esc((F && F.pick[vOf(p)]) || "")}" style="width:100%"><datalist id="fsList${i}">${opts(vOf(p))}</datalist><div class="small fs-note" data-i="${i}"></div></td></tr>`).join("")}</tbody></table>`, "Привязать");
  if (!ok) return;
  const picks = [...document.querySelectorAll("#modalBody .fs-sku")].map((x) => x.value.trim());
  let n = 0;
  tmp.forEach((p, i) => { if (/^\d+$/.test(picks[i] || "")) { setSku(p, picks[i]); n++; } });
  const left = tmp.filter((p) => isTmp(p.sku)).map(vOf);
  if (D.nb_qty) for (const p of D.products) if (!isTmp(p.sku) && p.qty) D.nb_qty[p.sku] = D.nb_qty[p.sku] ?? p.qty;
  if (n) { saveDraft(); renderProducts(); await lookup(tmp.filter((p) => !isTmp(p.sku))); renderProducts(); replan(); }
  if (left.length) toast(`Привязано SKU: ${n}. Не привязаны: ${left.join(", ")} — впишите SKU, пока создать поставки нельзя`, true);
  else toast(`Привязано SKU: ${n} — все объёмы, количества перешли в «Закуплено»`);
};
document.addEventListener("change", async (e) => {         // группа SKU выбрана — сопоставить объёмы
  if (e.target.id !== "fsGroup" || !e.target.value) return;
  const ins = [...document.querySelectorAll("#modalBody .fs-sku")];
  let r;
  try { r = await api("/api/demand/bind", { group: e.target.value, variants: ins.map((x) => x.dataset.v) }); } catch (err) { return toast(err.message, true); }
  for (const x of ins) {
    const sku = r.pick[x.dataset.v] || "";
    x.value = sku;
    const note = document.querySelector(`#modalBody .fs-note[data-i="${x.dataset.i}"]`);
    note.innerHTML = sku ? "" : `<span class="warn-text">в группе нет ${esc(x.dataset.v)} — впишите SKU${r.extra.length ? ` (без пары в черновике: ${r.extra.map((y) => esc(`${y.sku}${y.variant ? " " + y.variant : ""}`)).join(", ")})` : ""}</span>`;
  }
});
const rememberProduct = debounce(async (p) => {
  if (!p.sku || isTmp(p.sku)) return;
  const prods = APP.profile.products || {};
  prods[p.sku] = Object.assign(prods[p.sku] || {}, { short: p.short || "", box_size: p.box_size || null, multiple: !!p.multiple });
  try { await saveProfile({ products: prods }); } catch (e) { /* не критично */ }
}, 400);

async function lookup(list) {
  const skus = list.filter((p) => /^\d+$/.test(p.sku)).map((p) => p.sku);
  if (!skus.length) return;
  try {
    const r = await api("/api/products", { skus });
    const st = await api("/api/state"); APP.profile = st.profile;
    for (const p of list) {
      const f = r.found[p.sku];
      if (f) { p.name = f.name; p.lookupErr = ""; } else if (p.sku) p.lookupErr = "не найден в магазине";
    }
  } catch (e) {
    for (const p of list) p.lookupErr = "";
    toast("Не удалось получить данные товаров: " + e.message, true);
  }
  saveDraft(); renderProducts(); replan();
}

/* ---- импорт готовой таблицы «кластеры × SKU» из Excel ---- */
$("#mxBtn").onclick = () => $("#mxBox").classList.toggle("hidden");
$("#mxClose").onclick = () => $("#mxBox").classList.add("hidden");
$("#mxTpl").onclick = async () => {
  try {
    if (!APP.clusters) await loadClusters();
    const d = {
      products: prodsOf().map((p) => ({ sku: p.sku, name: p.name, short: p.short, box_size: p.box_size })),
      clusters: D.rows.map((r) => rowName(r) || r.match).filter(Boolean),
      all_clusters: (APP.clusters || []).map((c) => c.name).sort((a, b) => a.localeCompare(b, "ru")),
    };
    const a = document.createElement("a");
    a.href = "/matrix-template.xlsx?d=" + encodeURIComponent(JSON.stringify(d)) + shopQ("&");
    document.body.appendChild(a); a.click(); a.remove();
    toast("Шаблон сохранён в «Загрузки»: в нём ваши товары и кластеры");
  } catch (e) { toast(e.message, true); }
};
$("#mxPick").onclick = () => $("#mxFile").click();
$("#mxFile").onchange = (e) => {
  const f = e.target.files[0]; e.target.value = "";
  if (f) importMatrix(f, true);
};
const MX_EXT = /\.(xlsx|csv|txt)$/i;
// таблица поставки: файл выбран кнопкой (ask — спросить перед заменой) или перетащен на окно программы
async function importMatrix(f, ask) {
  try {
    const data = await new Promise((res, rej) => { const r = new FileReader(); r.onload = () => res(String(r.result).split(",")[1] || ""); r.onerror = rej; r.readAsDataURL(f); });
    const t = await api("/api/matrix/import", { name: f.name, data });
    if (!APP.clusters) await loadClusters();
    const miss = t.rows.filter((r) => !findCluster(r.name)).map((r) => r.name);
    const units = t.products.reduce((a, p) => a + p.qty, 0);
    const filled = D.products.some((p) => p.sku);
    const ok = !(ask || filled || t.skipped.length) || await confirmBox(`<h3>Заполнить из таблицы?</h3><p>Товаров: <b>${t.products.length}</b>, кластеров: <b>${t.rows.length}</b>, всего <b>${fmt(units)}</b> шт. Текущие товары и распределение в форме будут заменены.</p>`
      + (miss.length ? `<p class="warn-text">Не найдены в Озоне: ${miss.map(esc).join(", ")}. Эти строки останутся в таблице с пометкой — поправьте название в файле или выберите кластер вручную.</p>` : "")
      + (t.skipped.length ? `<p class="muted small">Пропущено: ${t.skipped.map(esc).join("; ")}</p>` : ""), "Заполнить");
    if (!ok) return;
    const saved = APP.profile.products || {};
    D.products = t.products.map((p) => { const s = saved[p.sku] || {}; return { sku: p.sku, qty: p.qty, name: s.name || "", short: s.short || "", box_size: p.box_size || s.box_size || null, multiple: !!s.multiple }; });
    D.rows = t.rows.map((r) => {
      const hit = findCluster(r.name);
      const total = Object.values(r.cells).reduce((a, v) => a + v, 0);
      return { cluster_id: hit ? hit.id : null, cluster_name: hit ? hit.name : null, match: r.name, fixed: { ...r.cells }, src: "file", layout: { ...(r.layout || {}) },
               share: units ? Math.round(total / units * 1000) / 10 : 0 };
    });
    // доли округлены до десятых — остаток округления отдаём самому крупному кластеру, чтобы сумма была 100%
    const top = [...D.rows].sort((x, y) => y.share - x.share)[0];
    if (top) top.share = Math.round((top.share + 100 - D.rows.reduce((a, r) => a + r.share, 0)) * 10) / 10;
    D.mode = "share";
    saveDraft(); $("#mxBox").classList.add("hidden"); renderNew(); await lookup(D.products);
    toast(miss.length ? `Таблица «${f.name}» загружена. Не найдены в Озоне: ${miss.join(", ")}` : `Таблица «${f.name}» загружена: ${t.products.length} тов., ${t.rows.length} класт., ${fmt(units)} шт`, !!miss.length);
  } catch (err) { toast(err.message, true); }
}

// перетаскивание файла Excel на окно программы — сразу заполняет новую поставку
let dragDepth = 0;
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
window.addEventListener("dragenter", (e) => { if (!hasFiles(e)) return; dragDepth++; document.body.classList.add("drop-on"); });
window.addEventListener("dragleave", (e) => { if (!hasFiles(e)) return; if (--dragDepth <= 0) { dragDepth = 0; document.body.classList.remove("drop-on"); } });
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault(); dragDepth = 0; document.body.classList.remove("drop-on");
  const f = [...e.dataTransfer.files].find((x) => MX_EXT.test(x.name));
  if (!f) return toast("Перетащите файл Excel (.xlsx) или CSV с поставкой", true);
  if ($("#tab-new").classList.contains("hidden")) { closeBatch(); showTab("new"); }
  importMatrix(f, false);
});

$("#pasteBtn").onclick = () => { $("#pasteBox").classList.toggle("hidden"); $("#pasteText").focus(); };
$("#pasteCancel").onclick = () => $("#pasteBox").classList.add("hidden");
$("#pasteApply").onclick = async () => {
  const added = [];
  for (const line of $("#pasteText").value.split(/\r?\n/)) {
    const parts = line.trim().split(/[\t;,]+|\s{2,}|\s(?=\d)/).map((x) => x.trim()).filter(Boolean);
    if (parts.length < 1 || !/^\d{3,}$/.test(parts[0])) continue;
    const sku = parts[0], qty = num(parts[parts.length - 1] !== sku ? parts[parts.length - 1] : 0);
    const s = APP.profile.products[sku] || {};
    let p = D.products.find((x) => x.sku === sku);
    if (p) { p.qty = qty; delete p.auto; } else { p = { sku, qty, short: s.short || "", box_size: s.box_size || null, multiple: !!s.multiple, name: s.name || "" }; D.products.push(p); }
    added.push(p);
  }
  D.products = D.products.filter((p) => p.sku);
  $("#pasteText").value = ""; $("#pasteBox").classList.add("hidden");
  saveDraft(); renderProducts(); await lookup(added);
};

/* ---- распределение по кластерам: одна таблица ---- */
// D.rows: [{cluster_id, cluster_name, share, fixed}] — fixed: {sku: qty}, если количество в строке правили вручную
const prodsOf = () => D.products.filter((p) => p.sku);
// товар новой партии без карточки: SKU временный «~32 ГБ», пока не впишут настоящий
const isTmp = (sku) => String(sku || "").startsWith("~");
/* ---- свои коробки: раскладка «24×10+14+10» = 10 коробок по 24, одна на 14, одна на 10
   («шт × коробок», как пишет пользователь: «30×2» — две по 30; «2 по 30» — тоже две по 30) ---- */
function parseLayout(text) {
  const s = String(text || "").replace(/[\s\u00a0]/g, "");
  if (!s || !/[+*xх×]|по/i.test(s)) return null;           // просто число
  const out = [];
  for (const part of s.split("+")) {
    if (!part) continue;
    const m = part.match(/^(\d+)([*xх×]|по)(\d+)$/i);
    if (m) { const [n, q] = m[2].toLowerCase() === "по" ? [+m[1], +m[3]] : [+m[3], +m[1]]; if (n && q) out.push([n, q]); }
    else if (/^\d+$/.test(part)) { if (+part) out.push([1, +part]); }
    else throw new Error(`Не понял «${part}». Пишите так: 24×10+14+10 — 10 коробок по 24, одна на 14, одна на 10`);
  }
  if (!out.length) throw new Error("В раскладке нет ни одной коробки");
  return out;
}
const layoutTotal = (l) => (l || []).reduce((a, [n, q]) => a + n * q, 0);
const layoutCount = (l) => (l || []).reduce((a, [n]) => a + n, 0);
const layoutText = (l) => (l || []).map(([n, q]) => (n > 1 ? `${q}×${n}` : `${q}`)).join("+");
const cellLayout = (r, sku, qty) => { const l = r.fixed && r.layout && r.layout[sku]; return l && layoutTotal(l) === qty ? l : null; };
/* окно «Коробки»: по каждому товару строки «коробок × по шт». Возвращает {sku: [[n, q], …]} или null */
// opts.add — можно добавить товар (список opts.products: [{sku, name, box}]) и убрать товар целиком; opts.top — поля над товарами
async function boxEditor(title, items, note, opts = {}) {
  const row = (n, q) => `<div class="bx-r"><input type="number" min="0" class="bx-n" value="${n}"><span>коробок по</span><input type="number" min="0" class="bx-q" value="${q}"><span>шт</span><button class="x bx-del" title="Убрать строку">×</button></div>`;
  const sec = (it) => `<div class="bx-s" data-sku="${esc(it.sku)}">
      <div class="bx-h"><b>${esc(it.name)}</b> <span class="muted small">SKU ${esc(it.sku)}</span><span class="bx-t muted small"></span>${opts.add ? '<button class="link small bx-rm" title="Убрать этот товар из поставки">убрать товар</button>' : ""}</div>
      <div class="bx-rows">${(it.lines.length ? it.lines : [[1, 0]]).map(([n, q]) => row(n, q)).join("")}</div>
      <button class="link small bx-add">+ ещё размер коробки</button></div>`;
  const plist = opts.products || [];
  const addHtml = opts.add ? `<div class="bx-new"><b class="small">Добавить товар</b><div class="row">
      <select class="bx-pick"><option value="">— товар из партии или магазина —</option>${plist.map((p) => `<option value="${esc(p.sku)}">${esc(p.name)} · ${esc(p.sku)}</option>`).join("")}</select>
      <input class="bx-sku" inputmode="numeric" placeholder="или SKU" style="width:130px"><button class="btn soft sm bx-plus">+ Добавить</button></div></div>` : "";
  const html = `<h3>${title}</h3>${opts.top || ""}${note ? `<p class="muted small">${note}</p>` : ""}<div class="bx">` + items.map(sec).join("") + `</div>` + addHtml;
  const total = () => $$("#modalBody .bx-s").forEach((sec) => {
    const l = [...sec.querySelectorAll(".bx-r")].map((r) => [+r.querySelector(".bx-n").value || 0, +r.querySelector(".bx-q").value || 0]).filter(([n, q]) => n > 0 && q > 0);
    const it = items.find((x) => x.sku === sec.dataset.sku) || {};
    const t = layoutTotal(l);
    sec.querySelector(".bx-t").innerHTML = ` · ${layoutCount(l)} кор., <b>${fmt(t)}</b> шт` + (it.qty !== undefined && t !== it.qty ? ` <span class="warn-text">(было ${fmt(it.qty)})</span>` : it.qty === undefined && opts.add && items.length ? ' <span class="warn-text">новый</span>' : "");
  });
  const onClick = (e) => {
    if (e.target.classList.contains("bx-add")) { e.target.previousElementSibling.insertAdjacentHTML("beforeend", row(1, 0)); total(); }
    if (e.target.classList.contains("bx-del")) { e.target.closest(".bx-r").remove(); total(); }
    if (e.target.classList.contains("bx-rm")) { e.target.closest(".bx-s").remove(); total(); }
    if (e.target.classList.contains("bx-plus")) {
      const box = e.target.closest(".bx-new");
      const sku = (box.querySelector(".bx-sku").value || box.querySelector(".bx-pick").value || "").replace(/\D/g, "");
      if (!sku) return toast("Выберите товар или впишите SKU", true);
      if ($(`#modalBody .bx-s[data-sku="${sku}"]`)) return toast("Этот товар уже есть в поставке", true);
      const p = plist.find((x) => x.sku === sku) || {};
      $("#modalBody .bx").insertAdjacentHTML("beforeend", sec({ sku, name: p.name || `SKU ${sku}`, lines: [[1, p.box || 0]] }));
      box.querySelector(".bx-sku").value = ""; box.querySelector(".bx-pick").value = "";
      total();
    }
  };
  setTimeout(() => { $("#modalBody").addEventListener("click", onClick); $("#modalBody").addEventListener("input", total); total(); }, 0);
  const ok = await confirmBox(html, "Сохранить");
  $("#modalBody").removeEventListener("click", onClick); $("#modalBody").removeEventListener("input", total);
  if (!ok) return null;
  const out = {};
  $$("#modalBody .bx-s").forEach((sec) => {
    out[sec.dataset.sku] = [...sec.querySelectorAll(".bx-r")].map((r) => [+r.querySelector(".bx-n").value || 0, +r.querySelector(".bx-q").value || 0]).filter(([n, q]) => n > 0 && q > 0);
  });
  return out;
}
const totalOf = (row) => Object.values(row || {}).reduce((a, v) => a + (+v || 0), 0);
const purchaseTotal = () => prodsOf().reduce((a, p) => a + (p.qty || 0), 0);
// доли с точностью 0,1 так, чтобы вместе ровно target (метод наибольших остатков); can[i] — эту долю можно двигать
function round100(vals, can = vals.map(() => true), target = 100) {
  const out = vals.map((v, i) => (can[i] ? Math.floor(v * 10 + 1e-9) : Math.round(v * 10)));
  let left = Math.round(target * 10) - out.reduce((a, v) => a + v, 0);
  const idx = vals.map((v, i) => i).filter((i) => can[i]);
  if (!idx.length || Math.abs(left) > idx.length * 3) return vals.map((v) => Math.round(v * 10) / 10);
  const frac = (i) => vals[i] * 10 - Math.floor(vals[i] * 10 + 1e-9);
  idx.sort((a, b) => frac(b) - frac(a));
  for (let k = 0; left > 0; k++, left--) out[idx[k % idx.length]]++;
  idx.reverse();
  for (let k = 0; left < 0; k++) { const i = idx[k % idx.length]; if (out[i] > 0) { out[i]--; left++; } else if (k > idx.length * 4) break; }
  return out.map((v) => v / 10);
}
const pct = (v) => (Math.round(v * 10) / 10).toLocaleString("ru-RU");
const rowName = (r) => r.cluster_name || ((APP.clusters || []).find((c) => String(c.id) === String(r.cluster_id)) || {}).name || r.cluster_id;

function migrateDraft(d) {
  // старая форма: города + отдельный кластер + матрица с правками по ячейкам
  if (!d.rows) {
    d.rows = (d.cities || []).map((c) => {
      const row = { cluster_id: c.cluster_id || null, cluster_name: c.cluster_name || null, share: +c.share || 0, match: c.match || c.cluster_name || c.name, fixed: null };
      const key = c.cluster_id ? String(c.cluster_id) : "?" + c.name;
      if (d.edited && Object.keys(d.edited).some((k) => k.startsWith(key + "|")) && d.matrix && d.matrix[key]) row.fixed = { ...d.matrix[key] };
      return row;
    });
    delete d.cities; delete d.edited; delete d.matrix;
  }
  // до 1.11.1 правка количества меняла долю строки — возвращаем исходную, чтобы не сдвигались другие строки
  for (const r of d.rows) if (r.fixed && r.share_before !== undefined) r.share = r.share_before;
  // режим «Наборами» убран (1.13.2): наборы черновика превращаем в количества по ячейкам
  if (d.mode === "kits") {
    const defs = (d.kits && d.kits.defs) || [], alloc = (d.kits && d.kits.alloc) || {};
    for (const r of d.rows) {
      const a = alloc[r.cluster_id ? String(r.cluster_id) : "?" + (r.match || r.cluster_name || "")] || {}, cells = {};
      for (const k of defs) for (const [sku, q] of Object.entries(k.items || {})) cells[sku] = (cells[sku] || 0) + (+a[k.id] || 0) * (+q || 0);
      r.fixed = cells;
    }
  }
  d.mode = "share";
  delete d.kits;
  return d;
}
function rowsFromTemplate(t) {
  return (t ? t.cities : []).map((c) => ({ cluster_id: c.cluster_id || null, cluster_name: c.cluster_name || null, share: +c.share || 0, match: c.match || c.cluster_name || c.name, fixed: null }));
}
/* ---- порядок кластеров в таблице ----
   По умолчанию — как ниже. Если строки перетаскивали, порядок (ID кластеров) хранится в магазине
   (profile.cluster_order) и применяется везде: шаблоны, импорт, новые кластеры, порядок заявок. */
const DEFAULT_ORDER = ["москва", "екатеринбург", ["петербург", "спб"], "ростов", "казань", "воронеж", "уфа", "краснодар",
  "саратов", "самара", "невинномысск", "ярославль", "тюмень", "оренбург", "пермь", "тверь", "калининград"];
function defaultRank(name) {
  const n = String(name || "").toLowerCase().replace(/ё/g, "е");
  const i = DEFAULT_ORDER.findIndex((k) => [].concat(k).some((w) => n.includes(w)));
  return i < 0 ? DEFAULT_ORDER.length : i;
}
function clusterOrder() {
  // все кластеры Озона: сначала сохранённый порядок, остальные — по умолчанию (неизвестные — по алфавиту)
  const all = (APP.clusters || []).map((c) => ({ id: String(c.id), name: c.name }));
  const nameOf = new Map(all.map((c) => [c.id, c.name]));
  const saved = (APP.profile.cluster_order || []).map(String).filter((id) => nameOf.has(id));
  const inSaved = new Set(saved);
  const rest = all.filter((c) => !inSaved.has(c.id))
    .sort((a, b) => defaultRank(a.name) - defaultRank(b.name) || a.name.localeCompare(b.name, "ru")).map((c) => c.id);
  if (!saved.length) return rest;
  // кластер, которого нет в сохранённом порядке, встаёт после последнего кластера, что по умолчанию идёт раньше него
  const out = [...saved];
  for (const id of rest) {
    const r = defaultRank(nameOf.get(id));
    let at = 0;
    for (let i = out.length - 1; i >= 0; i--) if (defaultRank(nameOf.get(out[i])) <= r) { at = i + 1; break; }
    out.splice(at, 0, id);
  }
  return out;
}
async function samaraAfterSaratov() {
  // один раз: в уже сохранённом порядке кластеров Самара встаёт сразу под Саратов (новый порядок по умолчанию)
  const P = APP.profile, ord = (P.cluster_order || []).map(String);
  if (P.order_samara || !ord.length) return;
  const id = (w) => String(((APP.clusters || []).find((c) => c.name.toLowerCase().includes(w)) || {}).id || "");
  const sam = id("самар"), sar = id("саратов");
  if (sam && sar && ord.includes(sar)) { const o = ord.filter((x) => x !== sam); o.splice(o.indexOf(sar) + 1, 0, sam); try { await saveProfile({ cluster_order: o, order_samara: true }); } catch (e) { /* не страшно */ } }
  else { try { await saveProfile({ order_samara: true }); } catch (e) { /* не страшно */ } }
}
function sortRows() {
  const pos = new Map(clusterOrder().map((id, i) => [id, i]));
  const rank = (r) => (r.cluster_id && pos.has(String(r.cluster_id)) ? pos.get(String(r.cluster_id)) : 1e6 + defaultRank(r.cluster_name || r.match));
  D.rows = D.rows.map((r, i) => [r, i]).sort((a, b) => rank(a[0]) - rank(b[0]) || a[1] - b[1]).map((x) => x[0]);
}
async function moveRow(key, toIndex) {
  // строка key встаёт на место toIndex; новый порядок запоминается в магазине
  const from = D.rows.findIndex((r) => rowKey(r) === key);
  if (from < 0 || toIndex < 0 || toIndex >= D.rows.length || toIndex === from) return;
  const [r] = D.rows.splice(from, 1); D.rows.splice(toIndex, 0, r);
  const order = clusterOrder();
  const ids = D.rows.filter((x) => x.cluster_id && order.includes(String(x.cluster_id))).map((x) => String(x.cluster_id));
  const slots = ids.map((id) => order.indexOf(id)).sort((a, b) => a - b);
  ids.forEach((id, i) => { order[slots[i]] = id; });
  saveDraft(); renderDist();
  try { await saveProfile({ cluster_order: order }); } catch (e) { toast(e.message, true); }
  renderDistControls();
}

function bindRows() {
  // кластеры без ID (из старых шаблонов) — находим по названию; дубли убираем
  const seen = new Set();
  D.rows = D.rows.filter((r) => {
    if (!r.cluster_id && APP.clusters?.length) { const hit = findCluster(r.match || r.cluster_name || ""); if (hit) { r.cluster_id = hit.id; r.cluster_name = hit.name; } }
    if (r.cluster_id && !r.cluster_name) r.cluster_name = rowName(r);
    const k = String(r.cluster_id || "?" + (r.match || ""));
    if (seen.has(k)) return false; seen.add(k); return true;
  });
  // количества строки (прошлый расчёт «Новая партия» / «По спросу», файл) — для других товаров, а в шаге 1 теперь
  // иные: строка снова считается от своей доли, иначе кластер «занят», а штук 0 (не поставить свои доли)
  const skus = new Set(prodsOf().map((p) => String(p.sku)));
  if (skus.size) for (const r of D.rows) {
    if (r.fixed && !Object.keys(r.fixed).some((k) => skus.has(String(k)))) { r.fixed = null; delete r.src; delete r.share_before; }
  }
  for (const r of D.rows) if (!r.fixed) delete r.layout;      // строка снова считается от доли — свои коробки не нужны
  sortRows();
}
const rowKey = (r) => (r.cluster_id ? String(r.cluster_id) : "?" + (r.match || r.cluster_name || ""));

function renderDistControls() {
  const P = APP.profile;
  $("#tplSel").innerHTML = P.templates.map((t) => `<option ${t.name === D.template ? "selected" : ""}>${esc(t.name)}</option>`).join("");
  D.method = "remainder_city"; D.remCity = "largest";   // 3.4.0: остаток всегда весь в кластер с наибольшей долей
  const used = new Set(D.rows.map((r) => String(r.cluster_id)));
  const pos = new Map(clusterOrder().map((id, i) => [id, i]));
  const free = (APP.clusters || []).filter((c) => !used.has(String(c.id))).sort((a, b) => (pos.get(String(a.id)) ?? 1e6) - (pos.get(String(b.id)) ?? 1e6));
  $("#addCluster").innerHTML = free.length ? `<option value="">Добавить кластер…</option>` + free.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("") : `<option value="">Все кластеры уже в таблице</option>`;
  $("#distSub").textContent = "Меняйте доли или количество прямо в таблице — остальное пересчитается. Порядок кластеров — " + (matchMedia("(hover: none)").matches ? "стрелками ▲▼" : "перетаскиванием за ⠿");
  $("#orderReset").classList.toggle("hidden", !(P.cluster_order || []).length);
}

// откуда взялись количества строки (r.fixed), если их не вводили руками
const FIXED_SRC = { demand: ["по спросу", "Количество из расчёта «По спросу»"], newbatch: ["новая партия", "Количество из расчёта «Новая партия»"], file: ["из файла", "Количество из загруженного шаблона"], batch: ["из партии", "Количество как в прошлой партии"] };
function renderDist() {
  renderDistControls();
  const prods = prodsOf();
  const M = PLAN?.matrix || {};
  const buy = Object.fromEntries(prods.map((p) => [p.sku, p.qty || 0]));
  const tot = purchaseTotal();
  if (!prods.length || !D.rows.length) {
    $("#dist").innerHTML = `<tr class="empty"><td>Добавьте товары в шаге 1 и кластеры кнопкой «+ Кластер».</td></tr>`;
    $("#distWarn").innerHTML = ""; renderSummary(); return;
  }
  let h = `<thead><tr><th>Кластер Озона</th><th>Доля, %</th>${prods.map((p) => `<th title="${esc(p.name || "")}">${esc(prodLabel(p))}</th>`).join("")}<th>Всего</th><th>Коробок</th><th></th></tr></thead><tbody>`;
  const col = {}; let offCells = 0;
  // показанные доли = штуки строки / все распределённые штуки, округлены методом наибольших остатков — ровно 100,0%
  const units = D.rows.map((r) => totalOf(M[rowKey(r)] || {}));
  const uSum = units.reduce((a, v) => a + v, 0);
  const shownArr = uSum > 0 ? round100(units.map((u) => u / uSum * 100)) : D.rows.map((r) => +r.share || 0);
  for (const r of D.rows) {
    const k = rowKey(r); const row = M[k] || {};
    const rt = totalOf(row);
    const actual = tot ? rt / tot * 100 : 0;
    const i = D.rows.indexOf(r);
    // в поле — доля, которую вписали (строка считается от неё); у строки «вручную» / из расчёта — фактическая.
    // Факт после округления штук другой (мало штук, коробки, остаток) — подпись «факт N%» под полем
    const shareShown = r.fixed ? shownArr[i] : +r.share || 0;
    const factNote = !r.fixed && uSum > 0 && Math.abs(shownArr[i] - shareShown) >= 0.5
      ? `<div class="muted small" title="Сколько вышло штук от всех распределённых — после округления">факт ${pct(shownArr[i])}%</div>` : "";
    h += `<tr data-k="${esc(k)}"><td class="cl" title="${esc(rowName(r))}"><div class="clw"><span class="mv"><span class="grip" draggable="true" title="Перетащите, чтобы поменять порядок">⠿</span><span class="ud"><button data-up="${esc(k)}" ${i ? "" : "disabled"} title="Выше">▲</button><button data-dn="${esc(k)}" ${i < D.rows.length - 1 ? "" : "disabled"} title="Ниже">▼</button></span></span><span class="cln">${esc(rowName(r))}</span>${r.cluster_id ? "" : ' <span class="err-text">не найден в Озоне</span>'}${r.fixed ? `<span class="manual" data-reset="${esc(k)}" title="${esc(FIXED_SRC[r.src] ? FIXED_SRC[r.src][1] : "Количество задано вручную")}. Нажмите, чтобы снова считать от доли">${FIXED_SRC[r.src] ? FIXED_SRC[r.src][0] : "вручную"} ↺</span>` : ""}</div></td>
      <td data-l="Доля, %"><input class="share" type="number" min="0" step="0.5" value="${+shareShown.toFixed(1)}" data-share="${esc(k)}">${factNote}</td>`;
    for (const p of prods) {
      const v = row[p.sku] ?? 0;
      col[p.sku] = (col[p.sku] || 0) + v;
      const skuShare = buy[p.sku] ? v / buy[p.sku] * 100 : 0;
      const off = rt > 0 && buy[p.sku] && Math.abs(skuShare - actual) > 0.5;
      if (off) offCells++;
      const lay = cellLayout(r, p.sku, v);
      h += `<td data-l="${esc(prodLabel(p))}"><input type="text" inputmode="numeric" value="${v}" data-c="${esc(k)}" data-s="${esc(p.sku)}" ${lay ? `data-lay="${esc(layoutText(lay))}"` : ""} class="${off ? "off" : ""} ${lay ? "lay" : ""}" title="${lay ? `Свои коробки: ${esc(layoutText(lay))} (${layoutCount(lay)} кор.). Можно ввести раскладку, например 24×10+14+10 (10 коробок по 24)` : off ? `Доля по этому SKU ${pct(skuShare)}%, а по кластеру ${pct(actual)}%` : "Число или раскладка по коробкам: 24×10+14+10 — 10 коробок по 24, одна на 14, одна на 10"}"></td>`;
    }
    h += `<td class="tot" data-l="Всего">${fmt(rt)}</td><td class="boxes" data-l="Коробок"><button class="bx-open" data-bx="${esc(k)}" title="Коробки этого кластера: задать свои размеры">${fmt((PLAN?.boxes || {})[k] || 0)}</button></td><td><button class="x" data-del="${esc(k)}" title="Убрать кластер">×</button></td></tr>`;
  }
  const allTot = prods.reduce((a, p) => a + (col[p.sku] || 0), 0);
  const shSum = D.rows.reduce((a, r, i) => a + (r.fixed ? shownArr[i] : +r.share || 0), 0);
  const shOk = Math.abs(shSum - 100) < 0.05 || !D.rows.some((r) => !r.fixed);
  h += `</tbody><tfoot>
    <tr><td class="lbl">Сумма долей</td><td class="${shOk ? "ok-mark" : "bad-mark"}" data-l="Сумма долей" title="${shOk ? "" : "Не 100% — каждая доля считается от суммы (40 из 130 = 31%)"}">${pct(shSum)}%${shOk ? "" : ` <button class="link" id="shareNorm" title="Пропорционально изменить доли строк «по доле», чтобы вместе было 100%">→ 100%</button>`}</td><td colspan="${prods.length + 3}"></td></tr>
    <tr><td class="lbl">Распределено</td><td class="${tot && allTot === tot ? "ok-mark" : "bad-mark"}" title="Распределено штук от закупленного" data-l="Доли">${pct(tot ? allTot / tot * 100 : 0)}%</td>${prods.map((p) => `<td data-l="${esc(prodLabel(p))}">${fmt(col[p.sku] || 0)}</td>`).join("")}<td data-l="Всего">${fmt(allTot)}</td><td data-l="Коробок">${fmt(Object.values(PLAN?.boxes || {}).reduce((a, b) => a + b, 0))}</td><td></td></tr>
    <tr><td class="lbl">Закуплено</td><td></td>${prods.map((p) => `<td data-l="${esc(prodLabel(p))}"><input type="number" min="0" value="${p.qty || 0}" data-buy="${esc(p.sku)}"></td>`).join("")}<td class="sub" data-l="Всего">${fmt(tot)}</td><td></td><td></td></tr>
    <tr><td class="lbl">Проверка</td><td></td>${prods.map((p) => { const d = (col[p.sku] || 0) - (p.qty || 0); return `<td class="${d ? "bad-mark" : "ok-mark"}" data-l="${esc(prodLabel(p))}">${d ? (d > 0 ? "+" : "") + fmt(d) : "✓"}</td>`; }).join("")}<td class="${allTot - tot ? "bad-mark" : "ok-mark"}" data-l="Всего">${allTot - tot ? (allTot - tot > 0 ? "+" : "") + fmt(allTot - tot) : "✓"}</td><td></td><td></td></tr>
  </tfoot>`;
  $("#dist").innerHTML = h;
  const diffs = prods.some((p) => (col[p.sku] || 0) !== (p.qty || 0));
  $("#restBtn").classList.toggle("hidden", !diffs);
  const manualRows = D.rows.filter((r) => r.fixed).length;
  $("#editedNote").classList.toggle("hidden", !manualRows);
  const bySrc = {};
  for (const r of D.rows) if (r.fixed) { const l = FIXED_SRC[r.src] ? FIXED_SRC[r.src][0] : "вручную"; bySrc[l] = (bySrc[l] || 0) + 1; }
  $("#editedNote").textContent = Object.entries(bySrc).map(([l, n]) => `${l}: ${n} кластер.`).join(" · ");
  let warn = "";
  if (offCells) warn += `<div class="banner warn" style="margin-top:10px">Доля кластера уже не одинакова по всем SKU — такие ячейки подсвечены (наведите, чтобы увидеть долю по SKU).</div>`;
  $("#distWarn").innerHTML = warn;
  renderSummary();
}

// изменения в таблице
$("#dist").addEventListener("change", async (e) => {
  const t = e.target;
  if (t.dataset.share !== undefined) {                       // доля → строка считается от доли
    const r = D.rows.find((x) => rowKey(x) === t.dataset.share);
    r.share = parseFloat(String(t.value).replace(",", ".")) || 0; r.fixed = null; delete r.src;
  } else if (t.dataset.c !== undefined) {                    // количество → строка «вручную», доля из факта
    const r = D.rows.find((x) => rowKey(x) === t.dataset.c);
    let lay = null;
    try { lay = parseLayout(t.value); } catch (err) { toast(err.message, true); t.value = t.dataset.lay || ""; return; }
    if (!r.fixed) r.share_before = r.share;                    // для «↺» — вернуть исходную долю
    r.fixed = { ...((PLAN?.matrix || {})[t.dataset.c] || {}) }; r.fixed[t.dataset.s] = lay ? layoutTotal(lay) : num(t.value); delete r.src;
    r.layout = r.layout || {};
    if (lay) r.layout[t.dataset.s] = lay; else delete r.layout[t.dataset.s];
    // доля строки (r.share) не меняется: от неё считаются остальные строки, и правка одной ячейки
    // не должна сдвигать количества в других кластерах. В строке показывается фактическая доля.
  } else if (t.dataset.buy !== undefined) {                  // закупка
    const p = D.products.find((x) => x.sku === t.dataset.buy); ownQty(p, num(t.value)); if (!buyBoxes(p)) delete p.boxes;
    renderProducts(); autoDist();
  } else return;
  saveDraft(); replan();
});
// ячейка со своими коробками: при вводе показываем раскладку, после — снова число
$("#dist").addEventListener("focusin", (e) => { const t = e.target; if (t.dataset.lay) { t.dataset.num = t.value; t.value = t.dataset.lay; t.select(); } });
$("#dist").addEventListener("focusout", (e) => { const t = e.target; if (t.dataset.lay && t.value === t.dataset.lay) t.value = t.dataset.num; });
$("#dist").addEventListener("click", async (e) => {
  const t = e.target;
  const bx = e.target.closest("[data-bx]");
  if (bx) {                                                    // окно «Коробки» кластера
    const r = D.rows.find((x) => rowKey(x) === bx.dataset.bx); if (!r) return;
    const row = (PLAN?.matrix || {})[bx.dataset.bx] || {};
    const items = prodsOf().filter((p) => row[p.sku] > 0 || cellLayout(r, p.sku, row[p.sku] || 0)).map((p) => {
      const q = row[p.sku] || 0, lay = cellLayout(r, p.sku, q);
      const box = +p.box_size || 0, auto = !box ? [[1, q]] : [[Math.floor(q / box), box], [1, q % box]].filter(([n, x]) => n && x);
      return { sku: p.sku, name: prodLabel(p), qty: q, lines: lay || auto };
    });
    if (!items.length) return toast("В этом кластере нет товаров");
    const res = await boxEditor(`Коробки: ${esc(rowName(r))}`, items, "Сколько коробок и по сколько штук. Количество в кластере станет равным сумме коробок.");
    if (!res) return;
    if (!r.fixed) r.share_before = r.share;
    r.fixed = { ...row }; r.layout = r.layout || {}; delete r.src;
    for (const [sku, l] of Object.entries(res)) { r.fixed[sku] = layoutTotal(l); if (l.length) r.layout[sku] = l; else delete r.layout[sku]; }
    saveDraft(); replan(); return;
  }
  if (t.dataset.del !== undefined) {
    D.rows = D.rows.filter((r) => rowKey(r) !== t.dataset.del);
    saveDraft(); replan();
  } else if (t.dataset.up !== undefined || t.dataset.dn !== undefined) {
    const up = t.dataset.up !== undefined, k = up ? t.dataset.up : t.dataset.dn;
    const i = D.rows.findIndex((r) => rowKey(r) === k);
    await moveRow(k, up ? i - 1 : i + 1);
    const b = $(`#dist button[data-${up ? "up" : "dn"}="${CSS.escape(k)}"]`); if (b && !b.disabled) b.focus();
  } else if (t.dataset.reset !== undefined) {
    const r = D.rows.find((x) => rowKey(x) === t.dataset.reset);
    r.fixed = null; delete r.src; if (r.share_before !== undefined) { r.share = r.share_before; delete r.share_before; }
    saveDraft(); replan();
  }
});
// перетаскивание строк за ⠿
let dragKey = null;
$("#dist").addEventListener("dragstart", (e) => {
  const tr = e.target.closest && e.target.closest("tr[data-k]");
  if (!tr || !e.target.classList.contains("grip")) return;
  dragKey = tr.dataset.k; tr.classList.add("dragging");
  e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", dragKey);
  e.dataTransfer.setDragImage(tr, 20, 16);
});
const dropMarks = () => $$("#dist tr.drop-before, #dist tr.drop-after").forEach((x) => x.classList.remove("drop-before", "drop-after"));
$("#dist").addEventListener("dragover", (e) => {
  if (!dragKey) return;
  const tr = e.target.closest("tbody tr[data-k]"); if (!tr) return;
  e.preventDefault(); dropMarks();
  const r = tr.getBoundingClientRect();
  tr.classList.add(e.clientY < r.top + r.height / 2 ? "drop-before" : "drop-after");
});
$("#dist").addEventListener("drop", async (e) => {
  if (!dragKey) return;
  const tr = e.target.closest("tbody tr[data-k]"); if (!tr) return;
  e.preventDefault();
  const after = tr.classList.contains("drop-after");
  const key = dragKey; dragKey = null; dropMarks();
  const from = D.rows.findIndex((r) => rowKey(r) === key);
  let to = D.rows.findIndex((r) => rowKey(r) === tr.dataset.k) + (after ? 1 : 0);
  if (from < to) to--;
  await moveRow(key, to);
});
$("#dist").addEventListener("dragend", () => { dragKey = null; dropMarks(); $$("#dist tr.dragging").forEach((x) => x.classList.remove("dragging")); });
$("#orderReset").onclick = async () => {
  try { await saveProfile({ cluster_order: [] }); } catch (e) { return toast(e.message, true); }
  sortRows(); saveDraft(); renderDistControls(); renderDist(); toast("Порядок кластеров — по умолчанию");
};

$("#dist").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.target.tagName !== "INPUT") return;
  e.preventDefault();
  const ins = $$("#dist tbody input"); const i = ins.indexOf(e.target); const step = $$("#dist tbody tr")[0].querySelectorAll("input").length;
  const next = ins[i + step] || ins[0]; next.focus(); next.select();
});
$("#addClusterBtn").onclick = async () => {
  const id = $("#addCluster").value; if (!id) return toast("Выберите кластер в списке");
  const c = (APP.clusters || []).find((x) => String(x.id) === id);
  D.rows.push({ cluster_id: id, cluster_name: c ? c.name : id, share: 0, fixed: null });
  saveDraft(); renderDistControls(); replan();
  toast(`«${c ? c.name : id}» добавлен — укажите долю`);
};
$("#restBtn").onclick = () => {
  const target = [...D.rows].sort((a, b) => (+b.share || 0) - (+a.share || 0))[0];
  if (!target) return;
  const k = rowKey(target); const M = PLAN?.matrix || {};
  const col = {}; for (const r of D.rows) for (const [s, v] of Object.entries(M[rowKey(r)] || {})) col[s] = (col[s] || 0) + v;
  if (!target.fixed) target.share_before = target.share;
  target.fixed = { ...(M[k] || {}) }; delete target.src;
  for (const p of prodsOf()) target.fixed[p.sku] = Math.max(0, (target.fixed[p.sku] || 0) + (p.qty || 0) - (col[p.sku] || 0));
  saveDraft(); replan(); toast(`Остаток добавлен в «${rowName(target)}»`);
};
// «→ 100%»: доли строк «по доле» пропорционально, чтобы вместе со строками «вручную» было ровно 100%
$("#dist").addEventListener("click", (e) => {
  if (!e.target.closest("#shareNorm")) return;
  const M = PLAN?.matrix || {}, tot = purchaseTotal() || 1;
  const fixedSum = D.rows.filter((r) => r.fixed).reduce((a, r) => a + totalOf(M[rowKey(r)] || {}) / tot * 100, 0);
  const free = D.rows.filter((r) => !r.fixed), sum = free.reduce((a, r) => a + (+r.share || 0), 0);
  if (!free.length || sum <= 0) return;
  const target = Math.max(0, 100 - fixedSum);
  const sh = round100(free.map((r) => (+r.share || 0) / sum * target), free.map(() => true), Math.round(target * 10) / 10);
  free.forEach((r, i) => { r.share = sh[i]; });
  saveDraft(); replan();
});
// «Пересчитать всё по долям»: ручные и посчитанные («По спросу», «Новая партия», файл) количества — убрать, каждая строка
// снова от доли (у правленной вручную — доля до правки); доли — ровно 100% (пропорционально), иначе кнопка «ничего не делает»
$("#recalc").onclick = async () => {
  const M = PLAN?.matrix || {}, tot = D.rows.reduce((a, r) => a + totalOf(M[rowKey(r)] || {}), 0);
  for (const r of D.rows) {
    if (r.fixed) r.share = r.share_before !== undefined ? r.share_before : tot ? totalOf(M[rowKey(r)] || {}) / tot * 100 : +r.share || 0;
    r.fixed = null; delete r.layout; delete r.src; delete r.share_before;
  }
  const sum = D.rows.reduce((a, r) => a + (+r.share || 0), 0);
  if (sum > 0 && Math.abs(sum - 100) >= 0.05) { const sh = round100(D.rows.map((r) => (+r.share || 0) / sum * 100)); D.rows.forEach((r, i) => { r.share = sh[i]; }); }
  saveDraft(); replan(); toast("Все кластеры посчитаны по долям" + (sum > 0 && Math.abs(sum - 100) >= 0.05 ? ` — доли приведены к 100% (было ${pct(sum)}%)` : ""));
};
$("#tplSel").onchange = async (e) => {
  const t = APP.profile.templates.find((x) => x.name === e.target.value);
  if (!t) return;
  D.template = t.name; D.rows = rowsFromTemplate(t); bindRows();
  await saveProfile({ template: t.name });
  saveDraft(); replan();
};
async function saveTemplate(name) {
  const tpls = APP.profile.templates.filter((t) => t.name !== name);
  const cities = D.rows.filter((r) => r.cluster_id).map((r) => ({ name: rowName(r), cluster_id: r.cluster_id, cluster_name: rowName(r), share: +r.share || 0, match: r.match || rowName(r) }));
  const idx = APP.profile.templates.findIndex((t) => t.name === name);
  if (idx >= 0) tpls.splice(idx, 0, { name, cities }); else tpls.push({ name, cities });
  await saveProfile({ templates: tpls, template: name, method: D.method, remainder_city: D.remCity });
  D.template = name; saveDraft(); renderDistControls(); toast(`Шаблон «${name}» сохранён`);
}
$("#tplSave").onclick = () => saveTemplate(D.template || "Основной");
$("#tplSaveAs").onclick = async () => {
  const ok = await confirmBox(`<h3>Новый шаблон кластеров</h3><input id="promptIn" placeholder="Название, например «Без Москвы»">`, "Сохранить");
  const name = ok ? (promptBox._v || "").trim() : "";
  promptBox._v = "";
  if (name) saveTemplate(name);
};

/* ---- расчёт ---- */
const replan = debounce(async () => {
  bindRows();
  const body = {
    products: prodsOf().map((p) => ({ ...p, short: prodLabel(p) })), mode: D.mode, method: D.method, remainder_city: D.remCity,
    rows: D.rows.map((r) => ({ key: rowKey(r), share: r.share, name: rowName(r), fixed: r.fixed, layout: r.fixed ? r.layout : null })),
  };
  try {
    PLAN = await api("/api/plan", body);
    renderDist(); renderGroups();
  } catch (e) { toast(e.message, true); }
}, 150);

function renderGroups() {
  const g = PLAN?.groups || [];
  const total = g.reduce((a, x) => a + x.total, 0);
  $("#boxTotal").textContent = total ? `${fmt(total)} коробок · ${g.length} вариантов состава — столько же файлов этикеток` : "Одинаковые коробки — один файл этикеток";
  $("#groupList").innerHTML = g.length ? g.map((x) => `<div class="gbox ${x.total > 2 ? "big" : ""}">
      <div class="gh"><span class="gname">${esc(x.name)}</span><span class="gqty">× ${fmt(x.qty)} шт</span><span class="gcount">${x.total} кор</span></div>
      <div class="gcities">${x.cities.map((c) => esc(c.name) + (c.count > 1 ? ` ×${c.count}` : "")).join(", ")}</div></div>`).join("")
    : `<div class="empty-state">Здесь появятся группы одинаковых коробок.</div>`;
}

/* ---- отгрузка ---- */
function renderShipping() {
  const favs = [...(APP.profile.dropoffs || [])];
  if (D.dropoff && !favs.some((f) => f.warehouse_id === D.dropoff.warehouse_id)) favs.push(D.dropoff);
  $("#dropoffChips").innerHTML = favs.length ? favs.map((f, i) => `<button class="dchip ${D.dropoff && D.dropoff.warehouse_id === f.warehouse_id ? "sel" : ""}" data-i="${i}"><b>${esc(f.name)}</b><span>${esc(f.address || "")}</span></button>`).join("")
    : `<span class="warn-text">Точка не выбрана — найдите её ниже или добавьте в настройках</span>`;
  $$("#dropoffChips .dchip").forEach((el) => (el.onclick = () => { D.dropoff = favs[+el.dataset.i]; saveDraft(); renderShipping(); }));
  $$("input[name=tsmode]").forEach((r) => (r.checked = r.value === D.tsmode));
  $$("input[name=multi]").forEach((r) => (r.checked = r.value === (D.multi ? "1" : "0")));
  if (!D.ts.d1 || D.ts.d1 < ymd(new Date())) D.ts.d1 = addDays((APP.profile.timeslot || {}).days_from ?? 2);
  $("#tsD1").value = D.ts.d1; $("#tsT1").value = D.ts.t1 || "10:00";
  $("#tsAuto").classList.toggle("hidden", D.tsmode !== "auto");
  $("#tsManualHint").classList.toggle("hidden", D.tsmode !== "manual");
  $("#tsNoneHint").classList.toggle("hidden", D.tsmode !== "none");
  const ps = APP.profile.pass || {};
  $("#passOn").checked = D.passOn;
  $("#passInfo").textContent = ps.driver_name ? `${ps.driver_name}, ${ps.driver_phone || ""}, ${ps.vehicle_model || ""} ${ps.vehicle_number || ""}` : "Данные водителя не заполнены — укажите их в настройках.";
  $("#passOn").disabled = !ps.driver_name;
}
$$("input[name=tsmode]").forEach((r) => (r.onchange = () => { D.tsmode = r.value; saveDraft(); renderShipping(); renderSummary(); }));
$$("input[name=multi]").forEach((r) => (r.onchange = () => { D.multi = r.value === "1"; saveDraft(); renderShipping(); renderSummary(); }));
[["#tsD1", "d1"], ["#tsT1", "t1"]].forEach(([s, k]) => ($(s).onchange = (e) => { D.ts[k] = e.target.value; saveDraft(); }));
$("#passOn").onchange = (e) => { D.passOn = e.target.checked; saveDraft(); };
$("#dropoffChange").onclick = () => { $("#dropoffSearch").classList.toggle("hidden"); $("#dropoffQ").focus(); };
async function searchDropoff(q, resEl, onPick) {
  resEl.innerHTML = "";
  try {
    const r = await pgWait(resEl, "Ищу точки отгрузки", api("/api/dropoff", { q }), q);
    resEl.innerHTML = r.items.length ? r.items.map((x, i) => `<div class="it" data-i="${i}">${esc(x.name)}<div class="muted">${esc(x.address || "")} · ${esc((x.warehouse_type || "").replace("WAREHOUSE_TYPE_", ""))}</div></div>`).join("") : `<div class="muted">Ничего не найдено. Пункт выдачи (ПВЗ) Озон находит только по полному названию, как в кабинете, например «МОСКВА_10704». По адресу ПВЗ не ищутся.</div>`;
    $$(".it", resEl).forEach((el) => (el.onclick = () => onPick(r.items[+el.dataset.i])));
  } catch (e) { resEl.innerHTML = `<div class="err-text">${esc(e.message)}</div>`; }
}
$("#dropoffFind").onclick = () => searchDropoff($("#dropoffQ").value, $("#dropoffRes"), (x) => { D.dropoff = x; saveDraft(); $("#dropoffSearch").classList.add("hidden"); $("#dropoffRes").innerHTML = ""; renderShipping(); });
$("#dropoffQ").onkeydown = (e) => { if (e.key === "Enter") $("#dropoffFind").click(); };

function renderSummary() {
  const n = D.rows.filter((r) => totalOf((PLAN?.matrix || {})[rowKey(r)]) > 0).length;
  const boxes = Object.values(PLAN?.boxes || {}).reduce((a, b) => a + b, 0);
  const units = D.products.reduce((a, p) => a + (p.qty || 0), 0);
  const min = D.multi ? 2 : Math.ceil(n * 0.55) * 2;
  $("#summary").innerHTML = n ? `<div class="k"><b>${D.multi ? 1 : n}</b><span>${D.multi ? `заявка на ${n} кластеров` : "заявок"}</span></div><div class="k"><b>${fmt(boxes)}</b><span>коробок</span></div><div class="k"><b>${fmt(units)}</b><span>штук</span></div><div class="k"><b>~${min}–${min + 5} мин</b><span>займёт создание</span></div>`
    : `<span class="muted">Добавьте товары, чтобы увидеть итог</span>`;
}

$("#createBtn").onclick = async () => {
  const prods = D.products.filter((p) => p.sku);
  const errs = [];
  if (!prods.length) errs.push("нет товаров");
  const tmp = prods.filter((p) => isTmp(p.sku));     // новые карточки: создадут «Характеристики», поставка — после модерации
  if (prods.some((p) => !isTmp(p.sku) && !/^\d+$/.test(p.sku))) errs.push("SKU должен состоять из цифр");
  if (prods.some((p) => p.lookupErr)) errs.push("есть товары, не найденные в магазине");
  const M = PLAN?.matrix || {};
  const used = D.rows.filter((r) => totalOf(M[rowKey(r)]) > 0);
  if (used.some((r) => !r.cluster_id)) errs.push("есть кластеры, не найденные в Озоне");
  if (!D.dropoff) errs.push("не выбрана точка отгрузки");
  if (D.tsmode === "auto" && !D.ts.d1) errs.push("не указан желаемый день поставки");

  if (errs.length) return toast("Нельзя создать: " + errs.join("; "), true);

  const sumCol = {}; for (const r of used) for (const [s, v] of Object.entries(M[rowKey(r)] || {})) sumCol[s] = (sumCol[s] || 0) + v;
  const diff = prods.filter((p) => (sumCol[p.sku] || 0) !== (p.qty || 0));
  const boxes = Object.values(PLAN?.boxes || {}).reduce((a, b) => a + b, 0);
  if (D.multi && used.length > 20) return toast("Одной заявкой Озон принимает не больше 20 кластеров", true);
  const ok = await confirmBox(`${tmp.length ? `<h3>Создать карточки и поставку?</h3>
    <div class="banner">Сначала «Характеристики Ozon» создадут ${tmp.length} карточек: копии последней партии, артикул прошлой партии + «0», свободные объёмы, новая модель, штрихкоды Озона. Когда Озон их проверит, временные SKU заменятся настоящими и поставка создастся сама — во вкладке «Партии» видно, на каком шаге. Если Озон отклонит карточку, программа остановится и спросит вас.</div>` : ""}
    <h3>${D.multi ? `Создать одну заявку на ${used.length} кластеров?` : `Создать ${used.length} заявок?`}</h3>
    <p>${fmt(boxes)} коробок через «${esc(D.dropoff.name)}».<br>
    Таймслот: ${D.tsmode === "auto" ? `желаемо ${esc(dmy(D.ts.d1))} в ${esc(D.ts.t1 || "10:00")} — каждому кластеру ближайший свободный` : D.tsmode === "none" ? "без таймслота — выберете потом в кабинете Озона" : "выберете из доступных после создания черновиков"}.<br>
    ${D.passOn ? "Пропуск будет оформлен." : "Без пропуска."}</p>
    ${diff.length ? `<p class="warn-text">Распределено не столько, сколько закуплено: ${diff.map((p) => esc(prodLabel(p))).join(", ")}.</p>` : ""}
    ${APP.profile.demo ? '<p class="muted">Демо-режим: в настоящий Озон ничего не отправится.</p>' : ""}`, "Создать");
  if (!ok) return;
  $("#createBtn").disabled = true;
  try {
    const body = {
      products: prods.map((p) => ({ sku: p.sku, qty: p.qty, name: p.name, short: prodLabel(p), box_size: p.box_size || null, ...(isTmp(p.sku) && p.price ? { price: p.price } : {}) })),
      cities: used.map((r) => ({ cluster_id: String(r.cluster_id), name: rowName(r), cluster_name: rowName(r) })),
      matrix: Object.fromEntries(used.map((r) => [String(r.cluster_id), M[rowKey(r)]])),
      layouts: Object.fromEntries(used.filter((r) => r.fixed && r.layout).map((r) => [String(r.cluster_id),
        Object.fromEntries(Object.entries(r.layout).filter(([sku, l]) => layoutTotal(l) === (M[rowKey(r)] || {})[sku]))])),
      mode: D.tsmode, slot_pref: { date: D.ts.d1, time: D.ts.t1 || "10:00" },
      dropoff: D.dropoff, pass: Object.assign({}, APP.profile.pass || {}, { enabled: D.passOn }), multi: !!D.multi,
      source: JSON.parse(JSON.stringify(D)),
    };
    if (tmp.length) {                                   // карточки → модерация → поставка (в фоне на сервере)
      body.title = D.draft_title || body.title || "";
      await api("/api/newcards/start", { body, kind: D.nb_kind || "card" });
      if (D.draft_id) { api("/api/draft/delete", { id: D.draft_id }).catch(() => {}); delete D.draft_id; delete D.draft_title; lsSet(draftKey(), D); renderDraftNote(); }
      toast("«Характеристики» создают карточки — поставка создастся сама после модерации");
      showTab("batches");
      return;
    }
    const r = await api("/api/batch/create", body);
    if (D.draft_id) {                                  // партия создана — черновик больше не нужен
      api("/api/draft/delete", { id: D.draft_id }).catch(() => {});
      delete D.draft_id; delete D.draft_title; lsSet(draftKey(), D); renderDraftNote();
    }
    openBatch = r.id; showTab("batches");
  } catch (e) { toast(e.message, true); }
  finally { $("#createBtn").disabled = false; }
};

/* ================= ПАРТИИ ================= */
const PHASE = { new: ["ожидает", ""], drafts: ["создаются черновики", "run"], await_slot: ["выберите таймслот", "warn"], supplies: ["создаются заявки", "run"], cargo: ["грузоместа и этикетки", "run"], done: ["готово", "ok"], partial: ["есть ошибки", "err"], error: ["ошибка", "err"], stopped: ["остановлено", "warn"], cancelling: ["отменяются заявки…", "run"], cancelled: ["отменена", ""] };
const SST = { new: ["ожидает", ""], draft: ["черновик…", "run"], draft_ok: ["черновик готов", ""], supply: ["заявка…", "run"], cargo: ["грузоместа…", "run"], labels: ["этикетки…", "run"], pass: ["пропуск…", "run"], done: ["готово", "ok"], error: ["ошибка", "err"], cancelled: ["отменена", ""], cancelling: ["отменяется…", "run"], merged: ["объединена", ""] };
const tag = (m, k) => { const [t, c] = m[k] || [k, ""]; return `<span class="chip ${c}">${esc(t)}</span>`; };

async function loadBatches() {
  $("#batchView").classList.add("hidden"); $("#batchList").classList.remove("hidden");
  try {
    const [r, nc] = await Promise.all([api("/api/batches"), api("/api/newcards/list").catch(() => ({ items: [] }))]);
    // партии с новыми карточками — такие же строки, как обычные; пока поставки нет — строка записи «Новые карточки»
    const rows = [...r.batches.map((b) => ({ id: b.id, html: batchRow(b) })), ...ncRows(nc.items).map((x) => ({ id: x.id, html: ncRow(x) }))]
      .sort((a, b) => (a.id < b.id ? 1 : a.id > b.id ? -1 : 0));
    $("#batchList").innerHTML = `<div class="page-h"><h1>Партии поставок</h1></div>` + (rows.length ? `<div class="blist">` + rows.map((x) => x.html).join("") + "</div>"
      : `<div class="card"><div class="empty-state">Пока нет созданных партий. Создайте первую во вкладке «Новая поставка».</div></div>`);
    $$("#batchList [data-ncrow]").forEach((a) => (a.onclick = (e) => { if (!e.target.closest(".nc-more")) a.classList.toggle("open"); }));
    $$("#batchList [data-id]").forEach((a) => (a.onclick = (e) => { e.preventDefault(); e.stopPropagation(); showBatch(a.dataset.id); }));
  } catch (e) { $("#batchList").innerHTML = `<div class="banner err">${esc(e.message)}</div>`; }
}
// «Создать карточки и поставку» (4.2.0): карточки в «Характеристиках» → модерация Озона → поставка
const NC_CHIP = { creating: "run", moderation: "run", supply: "run", declined: "err", done: "ok", error: "err", cancelled: "" };
const NC_IT = { moderation: ["run", "на модерации"], ok: ["ok", "прошла"], declined: ["err", "отклонена"] };
let ncTimer = null;
// строка партии в списке; название — «категория + дата» (или вписанное вручную, 5.4.0)
const batchRow = (b) => `<div class="bitem" data-id="${esc(b.id)}">
  <div><div class="t">${esc(b.name || b.title || b.created)}</div><div class="m">${b.demo ? "демо · " : ""}создана ${esc(b.created)}</div></div>
  <div>${b.phase === "cancelling" || b.phase === "cancelled" ? tag(PHASE, b.phase) : b.running ? '<span class="chip run">выполняется</span>' : tag(PHASE, b.phase)}</div>
  <div><div class="t">${b.done}/${b.cities}</div><div class="m">поставок готово</div></div>
  <div><div class="t">${fmt(b.boxes)}</div><div class="m">коробок</div></div>
  <div><div class="t">${shortSlots(b.slot)}</div><div class="m">таймслот</div></div>
  <div>${b.labels ? `<div class="t ${b.labels_done === b.labels ? "good" : ""}">${b.labels_done === b.labels ? "✓ " : ""}${b.labels_done}/${b.labels}</div><div class="m">этикетки наклеены</div>` : ""}</div>
  <div class="arrow">›</div></div>`;
// записи «Создать карточки и поставку», у которых поставки ещё нет (создана — в списке её партия, как у всех)
function ncRows(items) {
  clearTimeout(ncTimer);
  const live = items.filter((x) => ["creating", "moderation", "supply", "declined"].includes(x.state));
  const recent = items.filter((x) => !live.includes(x) && !x.batch_id && x.state !== "done").slice(0, 3);
  if (live.some((x) => x.state !== "declined")) ncTimer = setTimeout(() => { if (!openBatch && !$("#batchList").classList.contains("hidden")) loadBatches(); }, 30000);
  return [...live, ...recent];
}
const ncRow = (x) => `<div class="bitem nc${["declined", "error"].includes(x.state) ? " open" : ""}" data-nc="${esc(x.id)}" data-ncrow="1">
  <div><div class="t">${esc(x.name || x.title || x.created)}</div><div class="m">${x.demo ? "демо · " : ""}создана ${esc(x.created)}</div></div>
  <div><span class="chip ${NC_CHIP[x.state] || ""}">${esc(x.state_text)}</span></div>
  <div><div class="t">0/${x.cities ?? "—"}</div><div class="m">поставок готово</div></div>
  <div><div class="t">${x.boxes == null ? "—" : fmt(x.boxes)}</div><div class="m">коробок</div></div>
  <div><div class="t">—</div><div class="m">таймслот</div></div>
  <div></div>
  <div class="arrow">›</div>
  <div class="nc-more">
    <div class="muted small">Новые карточки${x.group ? ` · группа «${esc(x.group)}»` : ""}${x.checks ? ` · проверок в Озоне: ${x.checks}` : ""}</div>
    ${x.error ? `<div class="banner ${x.state === "declined" ? "warn" : "err"}">${esc(x.error)}</div>` : ""}
    ${Object.keys(x.items || {}).length ? `<table class="grid" style="margin-top:8px"><tbody>${Object.entries(x.items).map(([v, it]) => `<tr><td data-l="Объём"><b>${esc(v)}</b></td><td data-l="Артикул">${esc(it.offer_id)}</td><td data-l="SKU">${esc(it.sku || "—")}</td><td data-l="Статус"><span class="chip ${(NC_IT[it.status] || [""])[0]}">${(NC_IT[it.status] || ["", it.status])[1]}</span>${it.error ? `<div class="err-text">${esc(it.error)}</div>` : ""}</td></tr>`).join("")}</tbody></table>` : ""}
    <div class="actions" style="margin-top:8px">${x.state === "moderation" ? '<button class="btn soft sm" data-nca="check">Проверить сейчас</button>' : ""}${x.state === "declined" ? '<button class="btn primary sm" data-nca="skip">Создать поставку без отклонённых</button>' : ""}${x.state === "error" && !Object.keys(x.items || {}).length ? '<button class="btn primary sm" data-nca="retry">Повторить</button>' : ""}${["creating", "moderation", "declined", "error"].includes(x.state) ? '<button class="btn ghost sm" data-nca="cancel">Отменить</button>' : ""}</div>
    ${x.log && x.log.length ? `<details class="small muted"><summary>Ход</summary>${x.log.map(esc).join("<br>")}</details>` : ""}</div></div>`;
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-nca]");
  if (!b) return;
  e.stopPropagation();
  const id = b.closest("[data-nc]").dataset.nc, act = b.dataset.nca;
  if (act === "cancel" && !(await confirmBox("<h3>Отменить?</h3><p>Поставка не создастся. Карточки в Озоне останутся — убрать их можно в «Характеристиках Ozon»: журнал → «Откатить».</p>", "Отменить"))) return;
  b.disabled = true;
  try { await api("/api/newcards/action", { id, act }); } catch (err) { toast(err.message, true); }
  loadBatches();
});
function closeBatch() { openBatch = null; clearTimeout(pollTimer); selSlot = null; }

async function showBatch(id) {
  openBatch = id;
  $("#batchList").classList.add("hidden"); $("#batchView").classList.remove("hidden");
  clearTimeout(pollTimer);
  let b;
  try { b = (await api("/api/batch", { id })).batch; } catch (e) {
    if (openBatch !== id) return;                 // уже ушли с этой партии (например, сменили магазин)
    if (/не найдена|нет такой партии/i.test(e.message)) { closeBatch(); loadBatches(); return; }
    toast(e.message, true); return;
  }
  if (openBatch !== id) return;
  renderBatch(b);
  if (b.cancel_result && !b.cancel_result.shown && b.phase !== "cancelling") await showCancelResult(b);
  if (b.running || b.filling || ["drafts", "supplies", "cargo", "cancelling"].includes(b.phase)) pollTimer = setTimeout(() => showBatch(id), 1500);
  else if (b.phase === "await_slot") pollTimer = setTimeout(() => showBatch(id), 15000);
}

function renderBatch(b) {
  const ships = b.shipments;
  const busy = b.running || !!b.filling || b.phase === "cancelling";
  const noSlot = ships.filter((s) => s.order_id && !s.cancelled && !s.slot && s.status !== "merged");
  const active = ships.filter((s) => !s.cancelled);
  const units = (s) => s.boxes.reduce((a, x) => a + x.qty, 0);
  const done = active.filter((s) => s.status === "done").length;
  // шкала — по шагам каждой поставки (черновик → заявка → грузоместа → этикетки → пропуск), а не только по готовым
  const STEP_W = { new: 0, draft: .1, draft_ok: .2, supply: .3, cargo: .5, labels: .75, pass: .9, done: 1, merged: 1 };
  const pct = active.length ? Math.round(active.reduce((a, s) => a + (STEP_W[s.status] ?? 0), 0) / active.length * 100) : 0;
  const pref = b.slot_pref || {};
  const slotText = b.chosen_slot_human || (b.mode === "auto" ? `желаемо ${dmy(pref.date || pref.date_from)} ${pref.time || pref.time_from || ""}` : b.mode === "none" ? "без таймслота" : "выбор из списка");
  let h = `<a class="back" id="backList">← Все партии</a>
    <div class="card"><div class="bhead"><h2>${esc(b.name || b.title || `Партия от ${b.created}`)} <span class="muted small bdate">создана ${esc(b.created)}</span></h2><button class="icon-sm-plain" id="bRename" title="Переименовать партию" aria-label="Переименовать партию"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg></button>${busy && b.phase !== "cancelling" ? '<span class="chip run">выполняется</span>' : tag(PHASE, b.phase)}${b.demo ? '<span class="chip plain">демо</span>' : ""}
    <div class="actions">
      ${b.running && b.phase !== "cancelling" ? '<button class="btn" id="bStop">Остановить</button>' : ""}
      ${!busy && noSlot.length && b.phase !== "cancelled" ? `<button class="btn primary" id="bFillSlots" title="Поставить таймслот всем заявкам этой партии, у которых его нет — так же, как при создании: по желаемому дню и времени или один слот из списка">Заполнить таймслоты (${new Set(noSlot.map((s) => String(s.order_id))).size})</button>` : ""}
      ${!busy && ["error", "partial", "stopped", "new"].includes(b.phase) ? '<button class="btn primary" id="bResume">Продолжить</button>' : ""}
      ${!busy && b.phase !== "cancelled" && ships.some((s) => s.order_id && !s.cancelled) ? '<button class="btn soft" id="bSync">Сверить с Озоном</button>' : ""}
      ${!["cancelling", "cancelled"].includes(b.phase) ? '<button class="btn soft" id="bNewSup" title="Добавить в партию поставку: создать новую или взять уже созданную в Озоне по номеру">+ Новая поставка</button>' : ""}
      ${!busy && (b.phase === "cancelled" || b.phase === "error") ? '<button class="btn primary" id="bAgain">Создать заново</button>' : ""}
      <button class="btn soft" id="bFolder">Открыть папку</button>
      ${b.phase !== "cancelling" && ships.some((s) => s.order_id && !s.cancelled) ? `<button class="btn danger" id="bCancel">${busy ? "Остановить и отменить заявки" : "Отменить заявки"}</button>` : ""}
      ${!busy && !ships.some((s) => s.order_id && !s.cancelled) ? '<button class="btn ghost" id="bDelete">Удалить из истории</button>' : ""}
    </div></div>
    <div class="meta">
      <div class="k"><span>Заявки</span><b>${b.multi ? `одна на все кластеры${b.order?.order_id ? " · № " + esc(ships.find((s) => s.order_number)?.order_number || b.order.order_id) : ""}` : "отдельно на каждый кластер"}</b></div>
      <div class="k"><span>Точка отгрузки</span><b>${esc(b.dropoff?.name || "—")}</b></div>
      <div class="k"><span>Таймслот</span><b>${b.chosen_slot_human ? shortSlots(slotText) : esc(slotText)}</b></div>
      <div class="k"><span>Пропуск</span><b>${b.pass?.enabled ? "оформляется" : "нет"}</b></div>
      <div class="k"><span>${b.phase === "cancelled" ? "Отменено" : "Готово"}</span><b>${b.phase === "cancelled" ? `${ships.length} из ${ships.length}` : `${done} из ${active.length}`}</b></div>
    </div>
    ${pgHtml({ flat: true, title: b.phase === "cancelled" ? "Отменено" : pct === 100 ? "Все поставки готовы" : b.running ? "Создаю поставки" : "Ход партии", text: b.phase === "cancelled" ? "" : `готово ${done} из ${active.length}`, pct: Math.max(pct, b.running ? 0.5 : 0), state: pct === 100 ? "ok" : "", note: "" })}
    ${b.phase !== "cancelling" && ships.some(canReplace) ? `<div class="banner warn" style="margin:14px 0 0"><b>Озон не принял поставку в: ${ships.filter(canReplace).map((s) => esc(s.name)).join(", ")}.</b> Нажмите «Повторить все», чтобы ещё раз попробовать во всех этих кластерах, ↻ в строке — только в одном, или «Заменить кластер» — можно выбрать любой кластер, в том числе уже выбранный в этой партии.<div class="actions" style="margin-top:8px"><button class="btn primary sm" id="bRetryAll" title="Ещё раз создать заявки во всех кластерах, которые Озон не принял">Повторить все (${ships.filter(canReplace).length})</button></div></div>` : ""}
    ${b.phase !== "cancelling" && ships.some(waiting) ? `<div class="banner" style="margin:14px 0 0"><b>Ждут создания: ${ships.filter(waiting).map((s) => esc(s.name)).join(", ")}.</b> ${b.running ? "Заявки будут созданы по очереди — Озон не даёт создавать их все сразу. Делать ничего не нужно." : "Нажмите «Продолжить», чтобы создать заявки."}</div>` : ""}
    ${b.filling ? `${pgHtml({ title: "Ставлю таймслоты в Озоне", text: `${b.filling.done} из ${b.filling.total} заявок`, pct: 100 * b.filling.done / Math.max(b.filling.total, 1) || null, note: "Можно не ждать: итог появится в строках поставок и в журнале." })}` : ""}
    ${b.phase === "cancelling" ? (() => { const all = ships.filter((s) => s.order_id && (s.status === "cancelled" || s.status === "cancelling")); const ok = all.filter((s) => s.status === "cancelled").length; return pgHtml({ title: "Отменяю заявки в Озоне", text: all.length ? `отменено ${ok} из ${all.length}` : "", pct: all.length ? 100 * ok / all.length || null : null, note: "Это займёт до пары минут. Можно не ждать: итог появится здесь." }); })() : ""}
    ${b.phase === "cancelled" ? `<div class="banner" style="margin:14px 0 0">Все заявки этой партии отменены${b.cancel_result?.at ? " " + esc(b.cancel_result.at) : ""}. Чтобы отправить те же товары снова, нажмите «Создать заново».</div>` : ""}
    ${b.error && b.phase !== "cancelled" ? `<div class="banner err" style="margin:14px 0 0">${esc(b.error)}</div>` : ""}
    ${ships.some((s) => s.mismatch && !s.cancelled) ? `<div class="banner err" style="margin:14px 0 0"><b>Есть поставки, которые едут не в тот кластер</b> — они отмечены красным. Отмените их кнопкой «Отменить» в строке и создайте эти города заново новой партией.</div>` : ""}</div>`;

  if (b.phase === "await_slot" && !b.running) h += slotPicker(b);

  // «По данным Озона» — только если у какой-то поставки кластер Озона назван иначе
  const ozCl = (s) => s.actual_cluster || s.ozon_cluster_name || s.cluster_name || "—";
  const showOz = ships.some((s) => s.mismatch || (ozCl(s) !== "—" && ozCl(s) !== s.name));
  h += `<div class="card"><div class="card-h"><div><h2>Поставки</h2></div></div><div class="scroll"><table class="grid ships ${showOz ? "" : "no-oz"}"><thead><tr><th>Кластер</th><th class="oz">По данным Озона</th><th>Статус</th><th>Заявка</th><th class="r">Коробок</th><th class="r">Шт</th><th>Таймслот</th><th>Примечания</th><th></th></tr></thead><tbody>` +
    ships.map((s) => { const cl = s.actual_cluster || s.ozon_cluster_name || s.cluster_name || "—"; return `<tr class="${s.mismatch && !s.cancelled ? "mismatch" : ""} ${s.cancelled ? "dim" : ""}"><td class="full ttl"><b>${esc(s.name)}</b>${s.imported ? ' <span class="chip plain" title="Поставка создана не этой партией — добавлена по номеру">добавлена</span>' : ""}${s.added ? ' <span class="chip plain" title="Поставка создана из партии кнопкой «+ Новая поставка»">новая</span>' : ""}</td><td class="small oz" data-l="По данным Озона">${esc(cl)}${s.mismatch ? ' <span class="err-text">не тот кластер!</span>' : ""}</td><td data-l="Статус">${waiting(s) ? `<span class="chip warn" title="Заявка в этот кластер будет создана — ждёт своей очереди">ждёт очереди</span>` : tag(SST, s.status)}</td><td class="nowrap" data-l="Заявка">${esc(s.order_number || s.order_id || "—")}</td><td class="r" data-l="Коробок">${s.boxes.length}</td><td class="r" data-l="Шт">${fmt(units(s))}</td><td class="small nowrap" data-l="Таймслот">${s.slot ? esc(humanSlot(s.slot)) : s.no_slot && s.order_id ? `<span class="warn-text" title="${s.slot_watch_off ? "Заявка закрыта — таймслот больше не проверяется" : "Раз в 10 минут программа смотрит в Озоне, не выбран ли таймслот в кабинете, и подтягивает его. Поставить сразу — кнопка «Заполнить таймслоты»"}">без таймслота</span>` : "—"}</td>
      <td class="full">${typeof s.verified === "number" ? `<div class="good small">✓ состав подтверждён Озоном</div>` : ""}${s.error ? `<div class="err-text">${esc(s.error)}</div>` : ""}${s.slot_fill_error && !s.slot && !s.cancelled ? `<div class="warn-text">Таймслот не поставлен: ${esc(s.slot_fill_error)}</div>` : ""}${(s.warn || []).filter((w) => !w.startsWith("Заявка создана без таймслота")).map((w) => `<div class="warn-text">${esc(w.replace(" (отдельной заявкой)", ""))}</div>`).join("")}</td>
      <td class="r full"><div class="acts">${dotsMenu([!s.cancelled && s.status !== "merged" && b.phase !== "cancelling" ? `<button class="mi" data-relay="${esc(skey(s))}" title="Изменить состав поставки: количество, коробки, добавить или убрать товар">Изменить состав…</button>` : "", canRedirect(b, s) ? `<button class="mi" data-repl="${esc(skey(s))}" title="Отправить эти товары в другой кластер — создание в этом остановится">Заменить кластер…</button>` : "", !busy && (!b.multi || s.imported) && s.order_id && !s.cancelled ? `<button class="mi danger" data-cancel="${esc(skey(s))}">Отменить заявку…</button>` : ""])}${canReplace(s) && b.phase !== "cancelling" ? `<span class="row-acts"><button class="btn soft sm icon-sm" data-retry="${esc(skey(s))}" title="Повторить попытку в этот же кластер" aria-label="Повторить попытку"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg></button>${s.limit ? `<button class="btn primary sm" data-limit="${esc(skey(s))}" title="Создать поставку на столько, сколько пускает Озон">На сколько пускают</button>` : ""}<button class="btn soft sm" data-repl="${esc(skey(s))}">Заменить кластер</button></span>` : canRedirect(b, s) && s.status === "draft_ok" && s.error ? `<span class="row-acts"><button class="btn soft sm" data-repl="${esc(skey(s))}" title="Не ждать таймслотов здесь — отправить товары в другой кластер">Заменить кластер</button></span>` : ""}</div></td></tr>`; }).join("") + `</tbody></table></div>${b.synced_at ? `<div class="muted small" style="margin-top:8px">Сверено с Озоном ${esc(b.synced_at)}</div>` : ""}</div>`;

  h += barcodesCard(b);
  const groups = b.groups || [];
  const files = b.files;
  h += `<div class="card"><h2>Этикетки</h2>
    <p class="sub">Перепечатка отдельных грузомест. Для массовой печати используйте «По товарам».</p>
    <div id="reprint">${busy ? "Дождитесь окончания работы" : files ? "" : "Этикетки ещё не готовы"}</div>
    <details id="labelMore"><summary>Ещё</summary><div class="actions">
    ${files?.packing ? `<a class="btn soft" target="_blank" href="${fileUrl(b, files.packing)}">Лист сборки</a>` : ""}
    ${files && !busy ? '<button class="btn ghost" id="bCheckLabels">Проверить этикетки</button><button class="btn ghost" id="bRelabel">Перезапросить у Ozon</button>' : ""}
    ${files ? '<button class="btn ghost" id="bLabelsFolder">Папка</button>' : ""}</div>`;
  const chk = b.labels_check;
  if (chk && files) h += `<div class="banner ${chk.ok ? "" : "err"}" style="margin:0 0 12px">${chk.ok ? "✓ " : ""}<b>Проверка этикеток:</b> ${esc(chk.summary)}${chk.at ? ` <span class="muted small">(${esc(chk.at)})</span>` : ""}
      ${!chk.ok && (chk.problems || []).length ? `<ul style="margin:8px 0 0">${chk.problems.slice(0, 12).map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : ""}
      </div>`;
  const lDone = b.labels_done || {};
  const nDone = files ? groups.filter((g) => lDone[g.id]).length : 0;
  // что осталось сделать руками: наклеить этикетки (с полоской) и пропуск
  if (files && groups.length) h += `<div class="done-sum ${nDone === groups.length ? "all" : ""}"><span>${nDone === groups.length ? "✓ Все этикетки наклеены" : `Наклеено <b>${nDone} из ${groups.length}</b> составов · осталось ${groups.length - nDone}`}</span><i class="done-bar"><i style="width:${(100 * nDone / groups.length).toFixed(0)}%"></i></i>${b.pass?.enabled ? `<span class="muted">пропуск оформляется</span>` : ""}</div>`;
  h += `<div class="files-grid">` + groups.map((g, i) => {
    const f = (files?.groups || []).find((x) => x.id === g.id);
    const dn = lDone[g.id];
    const mark = files ? `<label class="done-tg" title="Отметьте, когда этикетки этого состава напечатаны и наклеены"><input type="checkbox" data-done="${esc(g.id)}" ${dn ? "checked" : ""}> ${dn ? `Готово · ${esc(dn.at)}` : "Готово"}</label>` : "";
    const inner = `<div class="pdf">PDF</div><div><div class="fn">${esc(g.name)} × ${fmt(g.qty)} шт</div><div class="fm">${g.total} кор · ${g.cities.map((c) => esc(c.name) + (c.count > 1 ? ` ×${c.count}` : "")).join(", ")}${f?.missing ? `<br><span class="warn-text">не готово для ${f.missing} пост.</span>` : ""}</div></div><div class="num">${String(i + 1).padStart(2, "0")}</div>`;
    const card = `<div class="fcard">${inner}</div>`;
    return `<div class="fwrap ${dn ? "done" : ""}">${card}${mark}</div>`;
  }).join("") + `</div></details></div>`;

  h += `<details id="batchLog" class="card" ${b.phase === "error" || b.phase === "partial" || b.running ? "open" : ""}><summary>Журнал</summary><div class="log" id="logBox">${(b.log || []).map((l) => `<div class="${l.lvl}"><span class="t">${esc(l.t)}</span> ${l.city ? "<b>" + esc(l.city) + "</b> · " : ""}${esc(l.msg)}</div>`).join("") || '<span class="muted">пусто</span>'}</div><div class="muted small" style="margin-top:8px">Подробный журнал запросов к Ozon — файл api.log в папке партии.</div></details>`;
  const more = $("#labelMore")?.open;
  const keepOpen = $("#batchLog")?.open;
  $("#batchView").innerHTML = h;
  if (keepOpen !== undefined) $("#batchLog").open = keepOpen;
  $("#labelMore").open = !!more;
  if (files && !busy) bindReprint(b, $("#reprint"));
  const lb = $("#logBox"); lb.scrollTop = lb.scrollHeight;

  $("#backList").onclick = () => { closeBatch(); loadBatches(); };
  $("#bStop") && ($("#bStop").onclick = async () => { await api("/api/batch/stop", { id: b.id }); toast("Останавливаю после текущего запроса…"); });
  $("#bResume") && ($("#bResume").onclick = async () => { await api("/api/batch/resume", { id: b.id }); showBatch(b.id); });
  $("#bFolder").onclick = () => api("/api/open", { id: b.id }).catch((e) => toast(e.message, true));
  $("#bFillSlots") && ($("#bFillSlots").onclick = () => askFillSlots(b));
  $("#bSync") && ($("#bSync").onclick = async () => {
    $("#bSync").disabled = true; $("#bSync").textContent = "Сверяется…";
    try { const r = await api("/api/batch/sync", { id: b.id }); toast(r.text, !!(r.mismatch || r.cancelled || r.changed || r.cargo_failed)); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  });
  $$("[data-repl]").forEach((el) => (el.onclick = () => askReplace(b, ships.find((x) => skey(x) === el.dataset.repl))));
  $$("[data-relay]").forEach((el) => (el.onclick = async () => {
    const s = ships.find((x) => skey(x) === el.dataset.relay); if (!s) return;
    const by = {};
    for (const x of s.boxes) { const m = (by[x.sku] = by[x.sku] || {}); m[x.qty] = (m[x.qty] || 0) + 1; }
    const items = Object.entries(by).map(([sku, m]) => {
      const p = b.products.find((y) => y.sku === sku) || {};
      return { sku, name: p.short || p.name || sku, qty: +s.items[sku] || 0,
               lines: Object.entries(m).sort((a, z) => z[0] - a[0]).map(([q, n]) => [n, +q]) };
    });
    const res = await boxEditor(`Изменить поставку: ${esc(s.name)}`, items, s.order_id
      ? "Заявка уже создана: грузоместа этой поставки будут созданы в Озоне заново — <b>все её этикетки нужно перепечатать</b>. Если изменится количество или товары, программа изменит и состав заявки в Озоне (можно не позже чем за 2 дня до отгрузки курьером или за час до таймслота; новый товар склад может не принять). Если Озон не даст — ничего не поменяется, будет ошибка с причиной."
      : "Заявка ещё не создана — состав и коробки просто заменятся.", { add: true, products: addableProducts(b) });
    if (!res) return;
    try {
      const r = await api("/api/batch/relayout", { id: b.id, key: skey(s), layout: res });
      toast(r.queued ? "Коробки изменятся в текущем запуске" : "Меняю коробки…");
    } catch (e) { toast(e.message, true); }
    showBatch(b.id);
  }));
  const canCreate = !["new", "drafts", "await_slot"].includes(b.phase);
  $("#bNewSup") && ($("#bNewSup").onclick = async () => {
    const pick = await choiceBox(`<h3>Новая поставка в партию</h3>
      <div class="choice">
        <button class="btn soft" data-choice="create" ${canCreate ? "" : "disabled"}><b>Создать новую</b><span>${canCreate ? "выбрать кластер, товары и коробки — программа создаст заявку в Озоне, грузоместа и этикетки" : "станет доступно, когда партия создаст заявки (после выбора таймслота)"}</span></button>
        <button class="btn soft" data-choice="number"><b>Добавить по номеру</b><span>поставка уже создана в Озоне — её грузоместа, этикетки и штрихкоды войдут в партию</span></button>
      </div>`);
    if (pick === "create") return askNewSupply(b);
    if (pick === "number") return addByNumber();
  });
  const addByNumber = async () => {
    promptBox._v = "";
    const ok = await confirmBox(`<h3>Добавить поставку по номеру</h3>
      <input id="promptIn" placeholder="Например: 2000075570670" autocomplete="off">
      <p class="muted small">Номер заявки из кабинета Озона или с этикетки грузоместа (пробелы не важны), можно ID заявки или номер поставки.
      Несколько — через запятую. Программа возьмёт из Озона состав и грузоместа (если их нет — создаст сама),
      скачает этикетки, и поставка войдёт в «Этикетки», «По товарам» и лист сборки.</p>`, "Добавить");
    const numbers = (promptBox._v || "").trim(); promptBox._v = "";
    if (!ok || !numbers) return;
    try {
      const r = await apiJob("/api/batch/add_supply", { id: b.id, numbers }, "Ищу поставки у Озона");
      toast(`Добавлено: ${r.added.join(", ")}` + (r.errors.length ? `. Не добавлено: ${r.errors.join("; ")}` : ""), !!r.errors.length);
    } catch (e) { toast(e.message, true); }
    showBatch(b.id);
  };
  $("#bRename").onclick = async () => {
    promptBox._v = b.title || "";
    const ok = await confirmBox(`<h3>Название партии</h3><input id="promptIn" maxlength="120" placeholder="${esc(b.auto_name || "")}" value="${esc(b.title || "")}"><p class="muted small">Пустое название — снова «${esc(b.auto_name || "")}» (категория товаров и дата создания).</p>`, "Сохранить");
    const title = (promptBox._v || "").trim(); promptBox._v = "";
    if (!ok) return;
    try { await api("/api/batch/rename", { id: b.id, title }); } catch (e) { toast(e.message, true); }
    showBatch(b.id);
  };
  if ($("#bRetryAll")) $("#bRetryAll").onclick = async () => {
    $("#bRetryAll").disabled = true;
    try { const r = await api("/api/batch/retry_all", { id: b.id }); toast(`Повторяю кластеров: ${r.count} — заявки создадутся по очереди`); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  };
  $$("[data-retry]").forEach((el) => (el.onclick = async () => {
    el.disabled = true; el.classList.add("spin");
    try { await api("/api/batch/retry", { id: b.id, key: el.dataset.retry }); toast("Пробую ещё раз…"); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  }));
  const ask = ships.find((s) => canReplace(s) && !PROMPTED.has(`${b.id}|${skey(s)}|${s.error}`));
  if (ask && b.phase !== "cancelling" && $("#modal").classList.contains("hidden")) {
    PROMPTED.add(`${b.id}|${skey(ask)}|${ask.error}`);
    setTimeout(() => (ask.limit ? askLimit(b, ask) : askReplace(b, ask)), 300);
  }
  $$("[data-limit]").forEach((el) => (el.onclick = () => askLimit(b, ships.find((x) => skey(x) === el.dataset.limit))));
  $$("[data-cancel]").forEach((el) => (el.onclick = async () => {
    const s = ships.find((x) => skey(x) === el.dataset.cancel);
    if (!(await confirmBox(`<h3>Отменить заявку «${esc(s.name)}» в Озоне?</h3><p>Заявка ${esc(s.order_number || s.order_id)} будет отменена. Это действие нельзя отменить.</p>`, "Отменить заявку"))) return;
    try { await api("/api/batch/cancel", { id: b.id, cluster_ids: [skey(s)] }); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  }));
  $$("[data-bcup]").forEach((el) => (el.onclick = () => { const f = $("#bcFile"); f.dataset.sku = el.dataset.bcup; f.click(); }));
  $("#bcFile") && ($("#bcFile").onchange = async (e) => {
    const f = e.target.files[0], sku = e.target.dataset.sku; e.target.value = "";
    if (!f) return;
    await uploadLabel(sku, f);
    showBatch(b.id);
  });
  // этикетку товара можно перетащить на его строку (или на карточку — товар узнаётся по SKU / артикулу в имени файла)
  const bcCard = $(".bc-list") && $(".bc-list").closest(".card");
  if (bcCard) {
    const rowOf = (e) => e.target.closest && e.target.closest(".bc-row[data-sku]");
    const clear = () => $$(".bc-drop").forEach((x) => x.classList.toggle("bc-drop", false));
    bcCard.addEventListener("dragover", (e) => {
      if (![...(e.dataTransfer.types || [])].includes("Files")) return;
      e.preventDefault(); clear(); (rowOf(e) || bcCard).classList.add("bc-drop");
    });
    bcCard.addEventListener("dragleave", (e) => { if (!bcCard.contains(e.relatedTarget)) clear(); });
    bcCard.addEventListener("drop", async (e) => {
      e.preventDefault(); clear();
      const files = [...e.dataTransfer.files].filter((f) => /\.pdf$/i.test(f.name) || f.type === "application/pdf");
      if (!files.length) return toast("Нужен PDF с этикеткой товара", true);
      const row = rowOf(e), list = b.barcodes || [];
      const skuOf = (f) => { const n = f.name.toLowerCase(); const x = list.find((y) => n.includes(String(y.sku))) || list.find((y) => y.offer_id && n.includes(String(y.offer_id).toLowerCase())); return x ? String(x.sku) : null; };
      const pairs = row && files.length === 1 ? [[row.dataset.sku, files[0]]] : files.map((f) => [skuOf(f), f]);
      const lost = pairs.filter(([sku]) => !sku).map(([, f]) => f.name);
      let n = 0;
      for (const [sku, f] of pairs) if (sku && (await uploadLabel(sku, f, true))) n++;
      if (lost.length) toast(`Не понял, к какому товару: ${lost.join(", ")} — перетащите файл на строку товара`, true);
      else if (n) toast(n === 1 ? "Этикетка загружена" : `Загружено этикеток: ${n}`);
      showBatch(b.id);
    });
  }
  $$("[data-done]").forEach((el) => (el.onchange = async () => {
    try { await api("/api/batch/label_done", { id: b.id, group: el.dataset.done, done: el.checked }); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  }));
  $("#bLabelsFolder") && ($("#bLabelsFolder").onclick = () => api("/api/open", { id: b.id, sub: "Этикетки" }).catch((e) => toast(e.message, true)));
  $("#bCancel") && ($("#bCancel").onclick = async () => {
    const n = new Set(ships.filter((s) => s.order_id && !s.cancelled).map((s) => s.order_id)).size;
    if (!(await confirmBox(`<h3>Отменить ${n === 1 ? "заявку" : `${n} заявок`} этой партии в Озоне?</h3><p>${busy ? "Создание поставок будет остановлено. " : ""}Это действие нельзя отменить.</p>`, "Отменить заявки"))) return;
    $("#bCancel").disabled = true; $("#bCancel").textContent = busy ? "Останавливаю…" : "Отменяю…";
    try { await api("/api/batch/cancel", { id: b.id }); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  });
  $("#bAgain") && ($("#bAgain").onclick = () => recreate(b));
  $("#bCheckLabels") && ($("#bCheckLabels").onclick = async () => {
    $("#bCheckLabels").disabled = true; $("#bCheckLabels").textContent = "Проверяю…";
    try { const r = await apiJob("/api/batch/check_labels", { id: b.id }, "Проверяю этикетки"); toast(r.check.ok ? "Этикетки в порядке" : "Найдены проблемы с этикетками", !r.check.ok); }
    catch (e) { toast(e.message, true); }
    showBatch(b.id);
  });
  $("#bRelabel") && ($("#bRelabel").onclick = async () => {
    const keys = (b.labels_check || {}).bad_ships || [];
    const ok = await confirmBox(`<h3>Перезапросить этикетки?</h3><p>${keys.length ? `Для поставок с проблемой (${keys.length})` : "Для всех поставок партии"} этикетки будут получены заново — по одной на каждое грузоместо. Файлы этикеток обновятся, распечатанные раньше лучше не использовать.</p>`, "Перезапросить");
    if (!ok) return;
    try { await api("/api/batch/relabel", { id: b.id, keys }); } catch (e) { toast(e.message, true); }
    showBatch(b.id);
  });
  $("#bDelete") && ($("#bDelete").onclick = async () => {
    if (!(await confirmBox(`<h3>Удалить партию из истории?</h3><p>Партия и её файлы этикеток будут удалены с компьютера. В Озоне ничего не изменится.</p>`, "Удалить"))) return;
    try { await api("/api/batch/delete", { id: b.id }); toast("Партия удалена"); closeBatch(); loadBatches(); }
    catch (e) { toast(e.message, true); }
  });
  $$(".slot").forEach((el) => (el.onclick = () => { selSlot = JSON.parse(el.dataset.slot); $$(".slot").forEach((x) => x.classList.toggle("sel", x === el)); $("#slotGo").disabled = false; $("#slotSel").innerHTML = `Выбран: <b>${esc(el.dataset.human)}</b>`; }));
  if (selSlot) { const el = $$(".slot").find((x) => x.dataset.slot === JSON.stringify(selSlot)); if (el) el.click(); }
  $("#slotGo") && ($("#slotGo").onclick = async () => {
    if (!selSlot) return;
    await api("/api/batch/slot", { id: b.id, slot: selSlot }); selSlot = null; showBatch(b.id);
  });
  $("#slotRefresh") && ($("#slotRefresh").onclick = async () => { await api("/api/batch/resume", { id: b.id, reset_slot: true }); showBatch(b.id); });
}
const skey = (s) => s.key || String(s.cluster_id);
const waiting = (s) => s.queued && !s.cancelled && !s.order_id && (s.status === "new" || s.status === "error");
const canReplace = (s) => !s.cancelled && !s.order_id && (s.status === "error" || s.excluded) && !waiting(s);
// заменить кластер прямо во время создания (4.6.0): заявки ещё нет и она не отправляется в Озон
const canRedirect = (b, s) => !b.multi && !s.cancelled && !s.order_id && !s.submitting && ["new", "draft", "draft_ok"].includes(s.status) && !waiting(s) && b.phase !== "cancelling";
const PROMPTED = new Set();
// товары, которые можно добавить в поставку: сначала товары партии, затем сохранённые в магазине
function addableProducts(b) {
  const out = [], seen = new Set();
  for (const p of b.products || []) { seen.add(p.sku); out.push({ sku: p.sku, name: p.short || p.name || p.sku, box: p.box_size || 0 }); }
  for (const [sku, p] of Object.entries(APP.profile.products || {})) {
    if (seen.has(sku) || !/^\d+$/.test(sku)) continue;
    out.push({ sku, name: p.short || p.name || sku, box: p.box_size || 0 });
  }
  return out;
}
/* «Заполнить таймслоты»: всем заявкам партии без таймслота — так же, как при создании партии */
async function askFillSlots(b) {
  const btn = $("#bFillSlots");
  if (btn) { btn.disabled = true; btn.textContent = "Спрашиваю слоты у Озона…"; }
  let r;
  try { r = await api("/api/batch/slots_options", { id: b.id }); }
  catch (e) { toast(e.message, true); return showBatch(b.id); }
  const P = APP.profile.timeslot || {};
  const today = ymd(new Date());
  const pref = r.pref || {};
  let d1 = pref.date || pref.date_from || "";
  if (!d1 || d1 < today) d1 = addDays(P.days_from ?? 2);
  const t1 = pref.time || pref.time_from || P.time_from || "10:00";
  const total = r.total, opts = r.options || [];
  const byDay = {};
  for (const o of opts) (byDay[o.slot[0].slice(0, 10)] = byDay[o.slot[0].slice(0, 10)] || []).push(o);
  const bad = r.orders.filter((o) => !o.count);
  const many = total > 1;
  const html = `<h3>Заполнить таймслоты</h3>
    <p class="muted small">Заявок без таймслота: ${r.orders.length}${bad.length ? `, из них без свободных слотов: ${bad.length}` : ""}. Заявки, где таймслот уже стоит, не меняются.</p>
    ${total ? `<div class="row" style="gap:16px;margin:8px 0;flex-wrap:wrap"><label class="small" style="display:flex;gap:6px;align-items:center"><input type="radio" name="fsMode" value="auto" checked style="width:auto;margin:0"> Автоматически — желаемый день и время</label>
      <label class="small" style="display:flex;gap:6px;align-items:center"><input type="radio" name="fsMode" value="pick" style="width:auto;margin:0"> Выбрать из списка</label></div>
    <div id="fsAuto"><div class="row" style="gap:8px;align-items:center;flex-wrap:wrap"><label class="small">Желаемый день</label><input type="date" id="fsD1" value="${esc(d1)}" min="${esc(today)}" style="max-width:170px"><label class="small">время</label><input type="time" id="fsT1" value="${esc(t1)}" style="max-width:110px"></div>
      <p class="muted small">Каждой заявке — ближайший свободный слот к этому дню и времени (как «Авто» при создании партии).</p></div>
    <div id="fsPick" class="hidden"><p class="muted small">${many ? `Цифра — скольким заявкам из ${total} подходит слот. Бледные подходят не всем: остальным возьмётся ближайший к выбранному.` : "Свободные слоты заявки."}</p>
      <div class="slots" style="max-height:320px;overflow:auto">${Object.entries(byDay).map(([d, list]) => `<div class="slotday"><div class="d">${esc(humanSlot(list[0].slot).slice(0, 5))} <span>${esc(humanSlot(list[0].slot).slice(6, 8))}</span></div>${list.map((o) => `<button type="button" class="slot fs-slot ${o.count < total ? "part" : ""}" data-slot='${esc(JSON.stringify(o.slot))}' data-human="${esc(o.human)}"><span>${esc(o.human.slice(9))}</span><span class="n">${many ? o.count + "/" + total : ""}</span></button>`).join("")}</div>`).join("")}</div>
      <div class="muted small" id="fsSel" style="margin-top:6px">Таймслот не выбран</div></div>` : '<p class="warn-text">Свободных таймслотов нет ни у одной заявки — попробуйте позже.</p>'}
    ${bad.length ? `<div class="small" style="margin-top:8px">${bad.map((o) => `<div class="warn-text">${esc(o.names)} (№ ${esc(o.number)}): ${esc(o.why || "свободных таймслотов нет")}</div>`).join("")}</div>` : ""}`;
  let sel = null;
  const wait = confirmBox(html, total ? "Поставить таймслоты" : "Закрыть", !total);
  $$("[name=fsMode]").forEach((el) => (el.onchange = () => { const p = $("[name=fsMode]:checked").value === "pick"; $("#fsAuto").classList.toggle("hidden", p); $("#fsPick").classList.toggle("hidden", !p); }));
  $$(".fs-slot").forEach((el) => (el.onclick = () => { sel = JSON.parse(el.dataset.slot); $$(".fs-slot").forEach((x) => x.classList.toggle("sel", x === el)); $("#fsSel").innerHTML = `Выбран: <b>${esc(el.dataset.human)}</b>`; }));
  const ok = await wait;
  if (!ok || !total) return showBatch(b.id);
  const mode = $("[name=fsMode]:checked").value;
  if (mode === "pick" && !sel) { toast("Таймслот не выбран — ничего не изменено", true); return showBatch(b.id); }
  const body = mode === "pick" ? { id: b.id, mode, slot: sel } : { id: b.id, mode, pref: { date: $("#fsD1").value, time: $("#fsT1").value || "10:00" } };
  if (mode === "auto" && !body.pref.date) { toast("Не указан желаемый день — ничего не изменено", true); return showBatch(b.id); }
  try { await api("/api/batch/slots_fill", body); toast("Ставлю таймслоты в Озоне…"); }
  catch (e) { toast(e.message, true); }
  showBatch(b.id);
}

/* «+ Новая поставка»: кластер, товары по коробкам, таймслот как у партии или без таймслота */
async function askNewSupply(b) {
  if (!(APP.clusters || []).length) await loadClusters();
  const inBatch = new Set(b.shipments.filter((x) => !x.cancelled).map((x) => String(x.cluster_id)));
  const all = APP.clusters || [];
  const opt = (c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`;
  const noSlotBatch = b.mode === "none";
  const top = `<div class="row" style="gap:8px;align-items:center;flex-wrap:wrap"><label class="small">Кластер</label>
    <select id="nsCl" style="min-width:240px"><option value="">— выберите —</option>
      <optgroup label="Нет в партии">${all.filter((c) => !inBatch.has(String(c.id))).map(opt).join("")}</optgroup>
      <optgroup label="Уже есть в партии — будет ещё одна заявка">${all.filter((c) => inBatch.has(String(c.id))).map(opt).join("")}</optgroup>
    </select></div>
    ${noSlotBatch ? '<p class="muted small">Партия «Без таймслота» — заявка тоже без таймслота.</p>' : `<label class="small" style="display:flex;gap:6px;align-items:center;margin-top:8px"><input type="checkbox" id="nsNoSlot" style="width:auto;margin:0"> Без таймслота (слот выбрать потом в кабинете Озона)</label>
    <p class="muted small">Иначе таймслот — ${b.chosen_slot ? `как у партии (${esc(humanSlot(b.chosen_slot))}) или ближайший к нему свободный` : "по правилам партии"}.</p>`}`;
  const res = await boxEditor("Новая поставка в партию", [], "Добавьте товары и коробки. Программа создаст заявку в Озоне, грузоместа и этикетки — поставка войдёт в «Этикетки», «По товарам» и лист сборки.",
    { add: true, products: addableProducts(b), top });
  if (!res) return;
  const cid = $("#nsCl") && $("#nsCl").value;
  if (!cid) return toast("Не выбран кластер — поставка не создана", true);
  if (!Object.values(res).some((l) => l.length)) return toast("Нет ни одной коробки — поставка не создана", true);
  const c = all.find((x) => String(x.id) === cid) || {};
  const noslot = noSlotBatch || !!($("#nsNoSlot") && $("#nsNoSlot").checked);
  try {
    const r = await api("/api/batch/new_supply", { id: b.id, cluster_id: cid, cluster_name: c.name, name: c.name, layout: res, noslot });
    toast(r.queued ? `«${c.name}»: войдёт в текущий запуск` : `Создаю поставку в «${c.name}»…`);
  } catch (e) { toast(e.message, true); }
  showBatch(b.id);
}
async function askReplace(b, s) {
  if (!s) return;
  if (!(APP.clusters || []).length) await loadClusters();
  const others = b.shipments.filter((x) => !x.cancelled && x !== s);
  const inBatch = new Set(others.map((x) => String(x.cluster_id)));
  const all = (APP.clusters || []).filter((c) => String(c.id) !== String(s.cluster_id));
  // рекомендованный кластер — по спросу (3.12.0): кому этих товаров больше всего не хватает; выбор остаётся любой
  let rec = null, recNote = "";
  try {
    const r = await apiJob("/api/batch/recommend", { id: b.id, key: skey(s), clusters: (APP.clusters || []).map((c) => ({ id: c.id, name: c.name })) });
    rec = (r.options || [])[0] || null;
    recNote = rec ? `★ Рекомендую «${esc(rec.name)}»: по спросу ему не хватает ≈ ${fmt(rec.need)} шт этих товаров${rec.in_batch ? " (уже есть в партии)" : ""}` : esc(r.note || "");
  } catch (e) { recNote = `Рекомендации нет: ${esc(e.message)}`; }
  const recId = rec ? String(rec.id) : "";
  const opt = (c) => `<option value="${esc(c.id)}"${String(c.id) === recId ? " selected" : ""}>${String(c.id) === recId ? "★ " : ""}${esc(c.name)}${String(c.id) === recId ? " — рекомендуется" : ""}</option>`;
  const failed = s.status === "error" || s.excluded;
  const ok = await confirmBox(`<h3>${failed ? `Озон не принимает поставку в «${esc(s.name)}»` : `Заменить кластер «${esc(s.name)}»`}</h3>
    ${failed ? `<p class="err-text">${esc(s.error || "Озон отказал")}</p>` : `<p class="muted">${s.status === "new" ? "Заявка сюда ещё не создавалась" : esc(s.error || "Заявка сюда сейчас создаётся")} — создание в «${esc(s.name)}» остановится, черновик Озона просто не пригодится.</p>`}
    <p>Куда отправить эти товары (${s.boxes.length} кор., ${fmt(s.boxes.reduce((a, x) => a + x.qty, 0))} шт)?</p>
    ${recNote ? `<p class="muted small">${recNote}</p>` : ""}
    <select id="replSel" style="width:100%">
      <optgroup label="Уже в этой партии — добавить к ней или отдельной заявкой">${all.filter((c) => inBatch.has(String(c.id))).map(opt).join("")}</optgroup>
      <optgroup label="Другие кластеры">${all.filter((c) => !inBatch.has(String(c.id))).map(opt).join("")}</optgroup>
    </select>
    <p class="muted small">${b.running ? "Поставки ещё создаются — замена войдёт в этот же запуск." : "Программа сразу создаст поставку в выбранный кластер."}</p>`, "Заменить");
  const sel = $("#replSel");
  if (!ok || !sel || !sel.value) return;
  const c = all.find((x) => String(x.id) === sel.value);
  const dsts = others.filter((x) => String(x.cluster_id) === String(c.id));
  if (dsts.length) {                                  // кластер уже в партии — добавить к нему?
    const d = dsts.find((x) => x.order_id) || dsts[0];
    const units = (x) => x.boxes.reduce((a, y) => a + y.qty, 0);
    const pick = await choiceBox(`<h3>«${esc(c.name)}» уже есть в партии</h3>
      <p>Добавить товары «${esc(s.name)}» (${s.boxes.length} кор., ${fmt(units(s))} шт) в поставку «${esc(d.name)}» (${d.boxes.length} кор., ${fmt(units(d))} шт)${d.order_id ? ` — заявка ${esc(d.order_number || d.order_id)} уже создана, программа изменит её состав в Озоне` : ""}?</p>
      <div class="choice">
        <button class="btn soft" data-choice="keep"><b>Грузоместа как есть</b><span>коробки «${esc(s.name)}» добавляются к «${esc(d.name)}» без изменений — допечатать только их этикетки</span></button>
        <button class="btn soft" data-choice="sum"><b>Сложить одинаковые товары</b><span>одинаковый товар из двух кластеров — в одно новое грузоместо (32 ГБ: 10 + 5 = 15 шт в одной коробке); этикетки «${esc(d.name)}» печатаются заново</span></button>
        <button class="btn ghost" data-choice="separate"><b>Отдельной заявкой</b><span>в «${esc(c.name)}» уйдёт ещё одна заявка, как раньше</span></button>
      </div>
      ${d.order_id ? `<p class="muted small">Если Озон не даст изменить состав заявки, программа отменит заявку «${esc(d.name)}» и создаст новую с общим составом — будет новый номер, таймслот и все этикетки «${esc(d.name)}» заново. Об этом будет предупреждение.</p>` : ""}`);
    if (!pick) return;
    if (pick !== "separate") {
      try {
        const r = await api("/api/batch/merge", { id: b.id, key: skey(s), to: skey(d), mode: pick });
        toast(`«${s.name}» → в «${d.name}»` + (r.queued ? ": войдёт в текущий запуск" : ""));
      } catch (e) { toast(e.message, true); }
      return showBatch(b.id);
    }
  }
  try {
    const r = await api("/api/batch/replace", { id: b.id, key: skey(s), cluster_id: c.id, cluster_name: c.name });
    toast(r.queued ? `«${s.name}» → «${c.name}»: замена войдёт в текущий запуск` : `«${s.name}» → «${c.name}»: создаю поставку`);
  } catch (e) { toast(e.message, true); }
  showBatch(b.id);
}
// Озон пускает в кластер не всё: создать на сколько пускает (штрихкоды по новому составу или по плану) или другой кластер
async function askLimit(b, s) {
  if (!s || !s.limit) return;
  const name = (sku) => { const p = (b.products || []).find((x) => String(x.sku) === String(sku)); return p ? p.short || p.name || sku : sku; };
  const rows = Object.entries(s.items).filter(([, q]) => +q > 0).map(([sku, q]) => { const a = Math.min(+q, +(s.limit[sku] || 0)); return `<tr><td>${esc(name(sku))}</td><td class="r">${fmt(+q)}</td><td class="r ${a < +q ? "warn-text" : ""}"><b>${fmt(a)}</b></td></tr>`; }).join("");
  const plan = Object.values(s.items).reduce((a, q) => a + +q, 0);
  const got = Object.entries(s.items).reduce((a, [sku, q]) => a + Math.min(+q, +(s.limit[sku] || 0)), 0);
  const pick = await choiceBox(`<h3>Озон пускает в «${esc(s.name)}» не всё</h3>
    ${s.limit_reason ? `<p class="muted small">${esc(s.limit_reason)}</p>` : ""}
    <table class="grid"><thead><tr><th>Товар</th><th class="r">План</th><th class="r">Пускает</th></tr></thead><tbody>${rows}</tbody></table>
    <p>Создать поставку на <b>${fmt(got)} шт</b> из ${fmt(plan)}? Заявка и грузоместа — по тому, что пускает Озон.</p>
    <div class="choice">
      <button class="btn soft" data-choice="new"><b>Да, этикетки по новому составу</b><span>штрихкоды товаров — на ${fmt(got)} шт, как в заявке</span></button>
      <button class="btn soft" data-choice="plan"><b>Да, штрихкоды как планировали</b><span>штрихкоды товаров — на все ${fmt(plan)} шт; грузоместа всё равно по заявке (${fmt(got)} шт)</span></button>
      <button class="btn ghost" data-choice="other"><b>Нет, в другой кластер</b><span>выбрать, куда отправить все ${fmt(plan)} шт</span></button>
    </div>`);
  if (!pick) return;
  if (pick === "other") return askReplace(b, s);
  try {
    const r = await api("/api/batch/limit", { id: b.id, key: skey(s), labels: pick });
    toast(`«${s.name}»: создаю поставку на ${fmt(got)} шт` + (r.queued ? " — войдёт в текущий запуск" : ""));
  } catch (e) { toast(e.message, true); }
  showBatch(b.id);
}
// окно с несколькими вариантами: кнопки с data-choice, возвращает выбранный или null
function choiceBox(html) {
  return new Promise((res) => {
    const done = (v) => { $("#modal").classList.add("hidden"); $("#modalBody").removeEventListener("click", on); $("#modalNo").onclick = null; res(v); };
    const on = (e) => { const t = e.target.closest("[data-choice]"); if (t) done(t.dataset.choice); };
    $("#modalBody").innerHTML = html;
    $("#modalYes").classList.add("hidden"); $("#modalNo").classList.remove("hidden"); $("#modalNo").textContent = "Отмена";
    $("#modalBody").addEventListener("click", on);
    $("#modalNo").onclick = () => done(null);
    $("#modal").classList.remove("hidden");
  }).finally(() => $("#modalYes").classList.remove("hidden"));
}
async function showCancelResult(b) {
  const r = b.cancel_result;
  const ok = r.ok || [], bad = r.failed || [], skip = r.skipped || [];
  const title = !bad.length ? "Заявки на поставку отменены" : ok.length ? "Отменены не все заявки" : "Заявки не отменены";
  await confirmBox(`<h3>${title}</h3>
    ${ok.length ? `<p>Отменено заявок в Озоне: <b>${ok.length}</b> — ${ok.map(esc).join(", ")}.</p>` : ""}
    ${skip.length ? `<p class="muted">Ещё не были созданы и сняты с очереди: ${skip.length} — ${skip.map(esc).join(", ")}.</p>` : ""}
    ${bad.length ? `<p class="err-text">Не удалось отменить: ${bad.map((x) => `<br>• ${esc(x.name)} — ${esc(x.error)}`).join("")}</p><p class="muted small">Можно нажать «Отменить заявки» ещё раз или отменить их в личном кабинете Озона.</p>` : ""}`, "ОК", true);
  await api("/api/batch/ack", { id: b.id });
  if (b.phase === "cancelled") { closeBatch(); loadBatches(); }
}
function recreate(b) {
  const src = b.source;
  if (src && (src.rows || src.cities)) {
    D = migrateDraft(Object.assign(newDraft(), JSON.parse(JSON.stringify(src)), { cv: 2 }));
    delete D.draft_id; delete D.draft_title;
  } else {                                   // партии из старых версий — собираем из поставок
    D = newDraft();
    D.products = b.products.map((p) => ({ sku: p.sku, qty: 0, name: p.name, short: p.short, box_size: p.box_size, multiple: !!(APP.profile.products[p.sku] || {}).multiple }));
    D.rows = b.shipments.map((s) => ({ cluster_id: s.cluster_id, cluster_name: s.cluster_name || s.name, share: 0, fixed: {}, src: "batch" }));
    for (const s of b.shipments) {
      const r = D.rows.find((x) => x.cluster_id === s.cluster_id);
      for (const p of b.products) {
        const q = s.boxes.filter((x) => x.sku === p.sku).reduce((a, x) => a + x.qty, 0);
        r.fixed[p.sku] = q; D.products.find((x) => x.sku === p.sku).qty += q;
      }
    }
    const tot = D.products.reduce((a, p) => a + p.qty, 0) || 1;
    for (const r of D.rows) r.share = Math.round(totalOf(r.fixed) / tot * 1000) / 10;
    D.dropoff = b.dropoff || D.dropoff; D.multi = !!b.multi;
  }
  saveDraft(); closeBatch(); showTab("new"); renderNew();
  toast("Форма заполнена данными партии — проверьте и нажмите «Создать поставки»");
}
// загрузить PDF-этикетку товара (кнопка «Загрузить этикетку» или перетаскивание)
async function uploadLabel(sku, f, quiet) {
  try {
    const data = await new Promise((res, rej) => { const r = new FileReader(); r.onload = () => res(String(r.result).split(",")[1] || ""); r.onerror = rej; r.readAsDataURL(f); });
    const r = await api("/api/product_label/upload", { sku, data });
    if (!quiet) toast(`Этикетка загружена (${r.size[0]}×${r.size[1]} мм)`);
    return true;
  } catch (err) { toast(`${f.name}: ${err.message}`, true); return false; }
}
function barcodesCard(b) {
  const list = b.barcodes || [];
  if (!list.length) return "";
  const done = b.labels_done || {};
  const nDone = list.filter((x) => done["sku:" + x.sku]).length;
  return `<div class="card"><div class="card-h"><div><h2>По товарам</h2><p class="sub">Штрихкоды и этикетки грузомест одного товара. Страницы в обратном порядке и перевёрнуты: в начале файла — город с самым большим количеством. Этикетку товара (PDF) можно перетащить мышкой на его строку.</p></div><div class="actions"><span class="muted small nowrap">${nDone === list.length ? '<span class="good">✓ Все наклеены</span>' : `Готово: ${nDone} из ${list.length}`}</span></div></div>
    <div class="bc-list">${list.map((x) => {
      const dn = done["sku:" + x.sku];
      return `<div class="bc-row ${dn ? "done" : ""}" data-sku="${esc(x.sku)}">
        <div class="bc-n"><b>${esc(x.name)}</b> <span class="muted small">SKU ${esc(x.sku)}${x.offer_id ? " · " + esc(x.offer_id) : ""}</span></div>
        <div class="muted small bc-m">${fmt(x.units)} шт · ${x.cities} ${x.cities % 10 === 1 && x.cities % 100 !== 11 ? "город" : [2, 3, 4].includes(x.cities % 10) && ![12, 13, 14].includes(x.cities % 100) ? "города" : "городов"}${(x.failed || []).length ? `<div class="warn-text" title="Пока заявки в Озоне нет, город в штрихкоды и грузоместа не входит. Как только заявка создастся (или кластер заменят), файлы сами станут полными">пока без: ${x.failed.map(esc).join(", ")} — заявка не создана</div>` : ""}${dn && dn.sig !== undefined && dn.sig !== x.sig ? `<div class="err-text" title="Отметка «Готово» стояла на прежнем составе">состав изменился после отметки — скачайте и допечатайте штрихкоды</div>` : ""}</div>
        <div class="bc-a">${x.has_label && !x.cities
          ? `<button class="btn soft sm" disabled title="Ни одна заявка с этим товаром не создана">Штрихкоды</button>`
          : x.has_label
          ? `<span class="bc-pair"><a class="btn soft sm" target="_blank" data-print href="${printUrl(`/barcodes/${encodeURIComponent(b.id)}/${encodeURIComponent(x.sku)}${shopQ()}`, `Штрихкоды — ${x.name}`)}">Штрихкоды</a><a class="link small" data-bcup="${esc(x.sku)}" title="Загрузить другую этикетку товара">заменить</a></span>`
          : `<button class="btn primary sm" data-bcup="${esc(x.sku)}" title="Скачайте этикетку товара в кабинете Озона и загрузите сюда — один раз для этого товара">Загрузить этикетку</button>`}
        ${x.cargo
          ? `<a class="btn soft sm" target="_blank" data-print href="${printUrl(`/cargo/${encodeURIComponent(b.id)}/${encodeURIComponent(x.sku)}${shopQ()}`, `Грузоместа — ${x.name}`)}" title="Этикетки грузомест этого товара из Озона, на каждой — сколько в ней штук">Грузоместа</a>${x.cargo_missing ? `<span class="warn-text small" title="Этикетки ещё не получены для ${x.cargo_missing} пост.">не все</span>` : ""}`
          : `<button class="btn soft sm" disabled title="Этикетки грузомест появятся, когда поставки будут созданы">Грузоместа</button>`}
        <label class="done-tg" title="Штрихкоды этого товара наклеены"><input type="checkbox" data-done="sku:${esc(x.sku)}" ${dn ? "checked" : ""}>${dn ? esc(dn.at) : ""}</label></div></div>`;
    }).join("")}</div><input type="file" id="bcFile" accept=".pdf,application/pdf" class="hidden"></div>`;
}
// PDF для печати открывается через print.html: окно печати сразу, вкладка закрывается после печати (4.7.0)
function printUrl(src, title) { return `/print.html?src=${encodeURIComponent(src)}&t=${encodeURIComponent(title || "")}`; }
// вкладку печати открывает программа (window.open) — тогда браузер разрешит ей закрыться самой
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-print]");
  if (!a || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;
  if (window.open(a.href, "_blank")) e.preventDefault();
});
function fileUrl(b, rel) { return `/files/${encodeURIComponent(b.id)}/${rel.split("/").map(encodeURIComponent).join("/")}${shopQ()}`; }
// Сводка таймслотов партии коротко: «18.12 пт — 13 · 19.12 сб — 1» (часы — во всплывающей подсказке).
// Один-два разных слота показываются как есть.
// Меню «⋯» действий строки (вместо двух кнопок друг над другом); пустые пункты не показываются
function dotsMenu(items) {
  items = items.filter(Boolean);
  if (!items.length) return "";
  return `<div class="dots"><button type="button" class="btn ghost sm icon-sm dots-btn" aria-label="Действия" title="Действия">⋯</button><div class="dots-menu hidden">${items.join("")}</div></div>`;
}
document.addEventListener("click", (e) => {
  const btn = e.target.closest(".dots-btn"), open = btn && btn.nextElementSibling;
  $$(".dots-menu").forEach((m) => { if (m !== open) m.classList.add("hidden"); });
  if (open) { e.stopPropagation(); open.classList.toggle("hidden"); }
  else if (e.target.closest(".dots-menu .mi")) e.target.closest(".dots-menu").classList.add("hidden");
});
function shortSlots(txt) {
  if (!txt) return "—";
  const parts = String(txt).split(" · ");
  const re = /^(\d\d\.\d\d \S{2}) \d\d:\d\d–\d\d:\d\d(?: — (\d+))?$/;
  if (parts.length <= 2 || !parts.every((x) => re.test(x) || x.startsWith("без таймслота"))) return esc(txt);
  const days = new Map(), rest = [];
  for (const x of parts) {
    const m = x.match(re);
    if (!m) { rest.push(x); continue; }
    days.set(m[1], (days.get(m[1]) || 0) + (+m[2] || 1));
  }
  const short = [...days].map(([d, n]) => `${d} — ${n}`).concat(rest).join(" · ");
  return `<span class="slot-short" title="${esc(parts.join("\n"))}">${esc(short)}</span>`;
}
// «Что сделать сегодня»: по срокам — «Сегодня» (срочное и последний день), «На неделе», «Позже»;
// сначала видно до 5 строк, остальное — по кнопке «ещё N»
const PL_TODO = { all: false };
function plTodoHtml(todo) {
  const today = new Date(), iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const t0 = iso(today), wk = iso(new Date(today.getFullYear(), today.getMonth(), today.getDate() + 7));
  const when = (t) => t.status === "red" || (t.order_by && t.order_by <= t0) ? "now" : t.order_by && t.order_by <= wk ? "week" : "later";
  const G = [["now", "Сегодня"], ["week", "На неделе"], ["later", "Позже"]];
  const li = (t) => `<li>${PL_ST[t.status]} <a class="link" data-plk="${esc(t.key)}" data-plp="${esc(t.profile_id)}">${esc(t.title)}</a>${PLN.shops.length > 1 ? ` <span class="muted small">${esc(t.shop)}</span>` : ""}: ${esc(t.text)}</li>`;
  let left = PL_TODO.all ? Infinity : 5;
  const parts = G.map(([k, name]) => {
    const xs = todo.filter((t) => when(t) === k);
    if (!xs.length) return "";
    const vis = xs.slice(0, Math.max(0, left));
    left -= vis.length;
    return vis.length ? `<div class="todo-g todo-${k}"><div class="todo-h">${name} <span class="muted">· ${xs.length}</span></div><ul>${vis.map(li).join("")}</ul></div>` : "";
  }).join("");
  const more = todo.length - Math.min(todo.length, 5);
  return `<div class="todo-box"><b>Что сделать сегодня</b>${parts}${more > 0 ? `<button class="link todo-more" id="plTodoMore">${PL_TODO.all ? "свернуть" : `ещё ${more}`}</button>` : ""}</div>`;
}
document.addEventListener("click", (e) => { if (e.target.id === "plTodoMore") { PL_TODO.all = !PL_TODO.all; $("#plTodo").innerHTML = plTodoHtml(PLN.todo || []); } });
function humanSlot(s) {
  const a = new Date(s[0].slice(0, 16)), z = new Date(s[1].slice(0, 16));
  const d = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"][a.getDay()];
  const p = (n) => String(n).padStart(2, "0");
  return `${p(a.getDate())}.${p(a.getMonth() + 1)} ${d} ${p(a.getHours())}:${p(a.getMinutes())}–${p(z.getHours())}:${p(z.getMinutes())}`;
}
function slotPicker(b) {
  const opts = b.slot_options || [];
  const total = b.slot_total || 0;
  const byDay = {};
  for (const o of opts) (byDay[o.slot[0].slice(0, 10)] = byDay[o.slot[0].slice(0, 10)] || []).push(o);
  const left = b.slot_deadline ? Math.max(0, Math.round((b.slot_deadline * 1000 - Date.now()) / 60000)) : null;
  return `<div class="card"><div class="card-h"><div><h2>${b.multi ? "Выберите таймслот заявки" : "Выберите таймслот — один для всех поставок"}</h2><p class="sub">${b.multi ? "Слоты общей заявки на все города" : `Бледные — доступны не всем (${total} поставок). Если выбрать такой, остальным возьмётся ближайший.`}</p></div><div class="actions muted small">${left !== null ? `Черновики Озона живут 30 минут: осталось ~${left} мин. Потом программа пересоздаст их сама.` : ""}</div></div>
    <div class="slots">${Object.entries(byDay).map(([d, list]) => `<div class="slotday"><div class="d">${esc(humanSlot(list[0].slot).slice(0, 5))} <span>${esc(humanSlot(list[0].slot).slice(6, 8))}</span></div>${list.map((o) => `<button class="slot ${o.count < total ? "part" : ""}" data-slot='${esc(JSON.stringify(o.slot))}' data-human="${esc(o.human)}"><span>${esc(o.human.slice(9))}</span><span class="n">${b.multi ? "" : o.count + "/" + total}</span></button>`).join("")}</div>`).join("") || '<div class="muted">Свободных таймслотов нет.</div>'}</div>
    <div class="row" style="margin-top:16px"><span class="muted" id="slotSel">Таймслот не выбран</span><span style="flex:1"></span><button class="btn ghost" id="slotRefresh">↻ Обновить слоты</button><button class="btn primary lg" id="slotGo" disabled>Создать поставки →</button></div></div>`;
}

/* ================= НАСТРОЙКИ ================= */
function renderSettings() {
  const P = APP.profile;
  $("#sName").value = P.name || ""; $("#sClient").value = P.client_id || "";
  $("#sKey").value = ""; $("#sKey").placeholder = P.api_key_set ? "сохранён — введите новый, чтобы заменить" : "";
  $("#sDemo").checked = !!P.demo;
  $("#keyHelp").open = !P.demo && !P.api_key_set;   // новый магазин — подсказка о ключе сразу открыта
  const favs = P.dropoffs || [];
  $("#sDropoffs").innerHTML = favs.length ? favs.map((f, i) => { const def = P.dropoff && P.dropoff.warehouse_id === f.warehouse_id; return `<div class="shop-row"><div><b>${esc(f.name)}</b><div class="muted small">${esc(f.address || "")}</div></div>${def ? '<span class="chip ok">основная</span>' : ""}<div class="acts">${def ? "" : `<a class="link" data-def="${i}">Сделать основной</a>`}<a class="link" style="color:var(--err)" data-rm="${i}">Убрать</a></div></div>`; }).join("")
    : `<div class="muted">Пока нет избранных точек.</div>`;
  $$("#sDropoffs [data-def]").forEach((a) => (a.onclick = () => favAction({ action: "default", item: favs[+a.dataset.def] })));
  $$("#sDropoffs [data-rm]").forEach((a) => (a.onclick = () => favAction({ action: "remove", item: favs[+a.dataset.rm] })));
  renderPending();
  $("#dataDir").textContent = APP.dataDir || "";
  const V = APP.ver || {};
  $("#aboutSub").textContent = `Версия ${V.version} от ${dmy(V.date)} · исходный код: github.com/${V.repo}`;
  $("#changeLog").innerHTML = (V.changes || []).map((c) => `<div class="ver"><b>${esc(c.version)}</b><span>${esc(dmy(c.date))}</span><ul>${c.items.map((i) => `<li>${esc(i)}</li>`).join("")}</ul></div>`).join("");
  const ps = P.pass || {};
  $("#pOn").checked = !!ps.enabled; $("#pName").value = ps.driver_name || ""; $("#pPhone").value = ps.driver_phone || "";
  $("#pModel").value = ps.vehicle_model || ""; $("#pNum").value = ps.vehicle_number || "";
  const ts = P.timeslot || {};
  $("#tMode").value = ts.mode || "auto"; $("#tDays1").value = ts.days_from ?? 2; $("#tT1").value = ts.time_from || "10:00";
  const prods = Object.entries(P.products || {});
  const CR = APP.profile.calc_rules || {};
  // 3.7.2: таблица в ширину карточки — SKU и артикул под названием, короткие заголовки (полное — в подсказке)
  $("#sProducts").innerHTML = prods.length ? `<thead><tr><th>Товар</th><th>Коротко</th><th class="r" title="Сколько штук в коробке">В коробке</th><th class="c" title="Кратно коробке: количество округляется до целых коробок">Кратно</th><th class="r" title="Кратность закупки: «По спросу» на N дней и «Новая партия» округляют количество закупки до кратного. Пусто — как в «Расчёт по спросу» (purchase_step)">Закупка кратно</th><th class="r" title="Возвраты в продажу: какая доля «возвращаются от покупателей» вернётся в продажу (0,88 = 88%) — идёт в запас к приезду поставки. Брать из оборотной ведомости: (вернулось − утилизировано) / вернулось. Пусто — как в «Расчёт по спросу» (returns_factor)">Возвраты</th><th class="c" title="В планировании: показывать товар в «Планировании» (блок «Товары» под линейками). Карты, флешки и повербанки партиями — в линейках, их отмечать не нужно">План</th><th></th></tr></thead><tbody>` +
    prods.map(([sku, p]) => `<tr data-sku="${esc(sku)}" data-find="${esc(`${sku} ${p.offer_id || ""} ${p.name || ""} ${p.short || ""}`.toLowerCase())}"><td class="sp-name full"><div class="pname" title="${esc(p.name || "")}">${esc(p.name || "—")}</div><div class="small muted">${esc(sku)}${p.offer_id ? ` · ${esc(p.offer_id)}` : ""}</div></td><td data-l="Коротко"><input class="sp-short" value="${esc(p.short || "")}"></td><td data-l="В коробке"><input class="sp-box" type="number" min="0" value="${p.box_size || ""}"></td><td class="c" data-l="Кратно"><input type="checkbox" class="sp-mult" ${p.multiple ? "checked" : ""}></td><td data-l="Кратность закупки"><input class="sp-step" type="number" min="1" value="${p.buy_step || ""}" placeholder="${CR.purchase_step || 1}"></td><td data-l="Возвраты в продажу"><input class="sp-ret" type="number" min="0" max="1" step="0.01" value="${p.returns_factor ?? ""}" placeholder="${CR.returns_factor ?? 0.45}"></td><td class="c" data-l="В планировании"><input type="checkbox" class="sp-plan" ${p.in_plan ? "checked" : ""}></td><td><button class="x" title="Удалить товар из списка">×</button></td></tr>`).join("") + "</tbody>"
    : `<tr class="empty"><td>Товары появятся здесь после первого ввода SKU.</td></tr>`;
  $("#spFind").classList.toggle("hidden", prods.length < 8);
  spFilter();
  renderLogs(); loadTg();
  renderDemandSettings();
  $("#sShops").innerHTML = APP.profiles.map((p) => `<div class="shop-row"><b>${esc(p.name)}</b>${p.demo ? ' <span class="chip plain">демо</span>' : ""}${p.id === P.id ? ' <span class="chip ok">текущий</span>' : ""}<div class="acts">${p.id !== P.id ? `<a class="link" data-sel="${p.id}">Выбрать</a><a class="link" style="color:var(--err)" data-del="${p.id}">Удалить</a>` : ""}</div></div>`).join("");
  $$("#sShops [data-sel]").forEach((a) => (a.onclick = async () => { await api("/api/profile/select", { id: a.dataset.sel }); APP.shop = a.dataset.sel; APP.clusters = null; await init(); showTab("settings"); }));
  $$("#sShops [data-del]").forEach((a) => (a.onclick = async () => {
    if (!(await confirmBox("<h3>Удалить магазин из программы?</h3><p>Настройки этого магазина будут удалены. Партии останутся в папке data.</p>", "Удалить"))) return;
    await api("/api/profile/delete", { id: a.dataset.del }); APP.shop = null; await init(); showTab("settings");
  }));
}
/* ---- расчёт по спросу: настройки ---- */
let DM = null;
async function renderDemandSettings() {
  try { DM = await api("/api/demand/status"); } catch (e) { $("#dmStatus").innerHTML = `<div class="err-text">${esc(e.message)}</div>`; return; }
  $("#dmStatus").innerHTML = DM.ok ? `<div class="banner" style="margin:0 0 12px">✓ База найдена: <b>${esc(DM.path)}</b>, магазин ${esc((DM.shops.find((x) => x.code === DM.shop) || {}).name || DM.shop)}</div>`
    : `<div class="banner warn" style="margin:0 0 12px">${esc(DM.error || "База не найдена")}</div>`;
  $("#dmPath").value = APP.profile.ozon_data_db || ""; $("#dmPath").placeholder = DM.path;
  $("#dmShop").innerHTML = `<option value="">— по Client-Id —</option>` + DM.shops.map((x) => `<option value="${esc(x.code)}" ${APP.profile.ozon_data_shop === x.code ? "selected" : ""}>${esc(x.name)} (${esc(x.code)})</option>`).join("");
  $("#dmRules").value = JSON.stringify(DM.rules, null, 2);
  $("#dmMinUnits").value = DM.rules.min_units_per_cluster ?? 0;
  $("#dmStep").value = DM.rules.purchase_step ?? 1;
  $("#dmRecDays").value = DM.rules.rec_days ?? 30;
  renderRecCats();
  renderPlanSettings();
  renderSkipClusters();
  $("#dmHelp").innerHTML = Object.entries(DM.help).map(([k, v]) => `<div><code>${esc(k)}</code> — ${esc(v)}</div>`).join("");
  $("#dmLog").innerHTML = DM.log.length ? `<h4 style="margin:14px 0 6px">Журнал правил</h4>` + DM.log.map((l) => `<div class="small" style="margin-bottom:6px"><b>${esc(l.at)}</b> · ${esc(l.keys.join(", "))}${l.why ? ` — ${esc(l.why)}` : ""}<div class="muted">${l.keys.map((k) => `${esc(k)}: ${esc(JSON.stringify(l.before[k]))} → ${esc(JSON.stringify(l.after[k]))}`).join("<br>")}</div></div>`).join("") : "";
}
async function saveDemand(body) {
  try { await api("/api/demand/settings", body); REC = {}; await loadState(); await renderDemandSettings(); toast("Сохранено"); }
  catch (e) { toast(e.message, true); }
}
$("#dmSaveSrc").onclick = () => saveDemand({ path: $("#dmPath").value.trim(), shop: $("#dmShop").value });
$("#dmSaveRules").onclick = () => {
  let rules;
  try { rules = JSON.parse($("#dmRules").value); } catch (e) { return toast("В правилах ошибка: " + e.message, true); }
  saveDemand({ rules, why: $("#dmWhy").value.trim() }).then(() => { $("#dmWhy").value = ""; });
};
// «Не возить в кластеры»: галочки по кластерам Озона (+ названия из правил, которых сейчас нет в списке Озона)
const normCl = (x) => String(x || "").toLowerCase().replace(/ё/g, "е").replace(/[^0-9a-zа-я]+/g, "");
const sameCl = (a, b) => { const x = normCl(a), y = normCl(b); return !!x && !!y && (x === y || x.includes(y) || y.includes(x)); };
async function renderSkipClusters() {
  const box = $("#dmSkip");
  if (!(APP.clusters || []).length) await loadClusters();
  const skip = DM.rules.skip_clusters || [];
  const names = (APP.clusters || []).map((c) => c.name);
  const extra = skip.filter((x) => !names.some((nm) => sameCl(nm, x)));
  const item = (name, on, note = "") => `<label class="${on ? "on" : ""}"><input type="checkbox" data-skipcl="${esc(name)}" ${on ? "checked" : ""}>${esc(name)}${note}</label>`;
  box.innerHTML = names.length || extra.length
    ? names.map((nm) => item(nm, skip.some((x) => sameCl(nm, x)))).join("") + extra.map((x) => item(x, true, ' <span class="muted small">(нет в списке Озона)</span>')).join("")
    : `<span class="muted small">Список кластеров появится после ввода ключа API.</span>`;
  box.querySelectorAll("input").forEach((i) => (i.onchange = () => i.parentElement.classList.toggle("on", i.checked)));
}
$("#dmSaveCl").onclick = () => {
  if (!DM) return;
  const min = parseInt($("#dmMinUnits").value, 10);
  if (!(min >= 0)) return toast("Количество — целое число не меньше 0", true);
  const step = parseInt($("#dmStep").value, 10);
  if (!(step >= 1)) return toast("Кратность — целое число не меньше 1", true);
  const skip = [...document.querySelectorAll("#dmSkip input:checked")].map((i) => i.dataset.skipcl);
  const rec = parseInt($("#dmRecDays").value, 10);
  if (!(rec >= 1 && rec <= 365)) return toast("Дней рекомендации — от 1 до 365", true);
  const byCat = {};
  for (const i of document.querySelectorAll("#dmRecCats input")) {
    const v = parseInt(i.value, 10);
    if (i.value.trim() && !(v >= 1 && v <= 365)) return toast(`«${i.dataset.cat}»: дней — от 1 до 365`, true);
    if (v >= 1) byCat[i.dataset.cat] = v;
  }
  saveDemand({ rules: { ...DM.rules, skip_clusters: skip, min_units_per_cluster: min, purchase_step: step, rec_days: rec, rec_days_by_cat: byCat }, why: "Настройки → Закупка и кластеры" });
};
// дни рекомендованного количества по категориям (тип товара Озона из «Статистики Ozon»)
async function renderRecCats() {
  const box = $("#dmRecCats"), by = DM.rules.rec_days_by_cat || {};
  let cats = [];
  try { cats = (await api("/api/demand/categories")).categories; } catch (e) { /* нет базы — только сохранённые */ }
  const names = [...cats.map((c) => c.name), ...Object.keys(by).filter((k) => !cats.some((c) => c.name === k))];
  box.innerHTML = names.length ? names.map((n) => { const c = cats.find((x) => x.name === n); return `<label class="fld">${esc(n)} <span class="muted small">${c ? `${c.skus} SKU` : "нет в базе"}</span><input type="number" min="1" max="365" step="1" data-cat="${esc(n)}" value="${by[n] ?? ""}" placeholder="${DM.rules.rec_days ?? 30}"></label>`; }).join("")
    : '<span class="muted small">Категории появятся, когда «Статистика Ozon» соберёт товары.</span>';
}
$("#dmReset").onclick = () => { if (DM) $("#dmRules").value = JSON.stringify(DM.defaults, null, 2); };

/* ---- расчёт по спросу: кнопка «По спросу» в новой поставке ---- */
let DMR = null;  // последний расчёт «По спросу» (окно открыто)
// «Закуплено», вписанное руками, — дано; посчитанное прошлым «По спросу» на N дней (D.dm_qty) — считается заново
const dmGiven = (p) => (p.qty > 0 && !p.auto && (D.dm_qty || {})[p.sku] !== p.qty ? p.qty : 0);
// «По спросу»: строка о цене для покупателя у товара
function dmPriceTxt(p) {
  const c = p.price;
  if (!c) return "";
  const rub = (v) => `${Math.round(v).toLocaleString("ru-RU")} ₽`;
  if (c.applied === false) return `цена покупателя сейчас ${rub(c.now)}; с ней только ${c.in_band} дн. — дни не взвешены`;
  if (!c.off) return `цена покупателя сейчас ${rub(c.now)}; все дни в коридоре ±${c.band_pct}%`;
  return `цена покупателя сейчас ${rub(c.now)}; дни с другой ценой — с весом ${String(c.weight).replace(".", ",")} (${c.off} дн.)`;
}
// st — что задано в окне: дни закупки и «Закуплено» по товарам (пусто — купить на st.days дней)
async function fetchDemand(prods, skip, st = null) {
  return apiJob("/api/demand/plan", {
    skip, undated: (st && st.way) || D.dm_way || null,
    clusters: (APP.clusters || []).map((c) => ({ id: c.id, name: c.name })),
    products: prods.map((p) => {
      const s = APP.profile.products[p.sku] || {};
      const q = st && st.qty && p.sku in st.qty ? st.qty[p.sku] : st ? dmGiven(p) : p.qty;
      return { sku: p.sku, qty: q || 0, days: st ? st.days : null, buy_step: s.buy_step || null, name: shortLabel(p),
        full_name: p.name || s.name || "", returns_factor: s.returns_factor ?? null,
        boxes: q === p.qty ? buyBoxes(p) : null, box_size: p.box_size || s.box_size || null, multiple: !!(p.multiple ?? s.multiple) };
    }),
  });
}
// «По спросу»: «Закуплено» вписано — распределить его; пусто — посчитать, сколько купить на N дней (кратно закупке)
$("#calcDemand").onclick = async () => {
  const prods = prodsOf().filter((p) => !isTmp(p.sku));
  if (!prods.length) return toast(prodsOf().some((p) => isTmp(p.sku)) ? "«По спросу» считает по продажам карточки — у новых карточек их нет, нажмите «Новая партия»" : "Сначала укажите товары (шаг 1)", true);
  if (!(APP.clusters || []).length) await loadClusters();
  const btn = $("#calcDemand"); btn.disabled = true; btn.textContent = "Считаю…";
  const st = { days: D.dm_days || 30, qty: null, way: D.dm_way || null };
  const ctx = { prods, st, refetch: (skip) => fetchDemand(prods, skip, st) };
  try { DMR = nbCtx(await ctx.refetch(D.dm_skip || []), ctx); }
  catch (e) { toast(e.message, true); return; }
  finally { btn.disabled = false; btn.textContent = "По спросу"; }
  const ok = await confirmBox(demandHtml(DMR), "Применить");
  if (ok) while (NB_PEND) await NB_PEND;
  const r = DMR; DMR = null;
  if (!ok || !r) return;
  D.dm_qty = D.dm_qty || {};
  for (const x of r.products) {                        // посчитанное на N дней / вписанное в окне — в «Закуплено»
    const p = D.products.find((y) => String(y.sku) === String(x.sku));
    if (!p || x.qty === p.qty) continue;
    ownQty(p, x.qty); if (!buyBoxes(p)) delete p.boxes;
    if (x.calc) D.dm_qty[p.sku] = x.qty; else delete D.dm_qty[p.sku];
  }
  renderProducts(); applyDemand(r);
};
/* ---- режим «Новая партия»: образцы подбираются сами (группы SKU «Статистики Ozon»), можно поправить вручную ---- */
const NB_KINDS = { card: "Карты памяти", flash: "Флешки" };
// st: что задано в окне результата — дни, общее количество, количества по объёмам
async function fetchNew(prods, st, skip) {
  const price = D.nb_prices || {}, man = D.nb_manual;
  const refs = man ? [...new Set([...man.sh, ...man.sz])] : [];
  return apiJob("/api/demand/newplan", {
    refs, skip, total: st.qty ? null : st.total || null, days: st.days || null, kind: D.nb_kind || null,
    share_refs: man ? man.sh : null, size_refs: man ? man.sz : null,
    clusters: (APP.clusters || []).map((c) => ({ id: c.id, name: c.name })),
    products: prods.map((p) => { const s = APP.profile.products[p.sku] || {}; return { sku: p.sku, qty: st.qty ? (st.qty[p.sku] || 0) : st.total ? 0 : nbGiven(p), name: shortLabel(p), full_name: p.name || s.name || "", price: price[p.sku] || null, boxes: buyBoxes(p), buy_step: s.buy_step || null, box_size: p.box_size || s.box_size || null, multiple: !!(p.multiple ?? s.multiple) }; }),
  });
}
// «Закуплено», вписанное руками, — дано; посчитанное прошлым расчётом (D.nb_qty) — считается заново
const nbGiven = (p) => (p.qty > 0 && !p.auto && (D.nb_qty || {})[p.sku] !== p.qty ? p.qty : 0);
const nbCtx = (r, from) => { r.prods = from.prods; r.refetch = from.refetch; r.st = from.st; r.prev = from.prev; return r; };
// черновик без карточек: вид товара, название, объёмы (по умолчанию — объёмы свежих партий того же вида)
async function nbNewDraft() {
  let G;
  try { G = await api("/api/demand/groups"); } catch (e) { G = { groups: [] }; }   // без групп — всё равно можно взять свежие карточки
  const R = APP.profile.calc_rules || {};
  const since = addDays(-(R.auto_ref_days || 60));
  const vk = (v) => { const m = String(v).match(/^([\d.]+) (ГБ|ТБ)$/); return m ? parseFloat(m[1]) * (m[2] === "ТБ" ? 1024 : 1) : 1e18; };
  const varsOf = (k) => [...new Set(G.groups.filter((g) => g.kind === k && g.last >= since).flatMap((g) => g.variants))].sort((a, b) => vk(a) - vk(b));
  const kinds = Object.keys(NB_KINDS).filter((k) => G.groups.some((g) => g.kind === k));
  let kind = D.nb_kind || kinds[0] || "card";
  const volBox = (k) => { const vs = varsOf(k); return vs.length ? vs.map((v) => `<label class="chk" style="margin-right:12px"><input type="checkbox" class="nd-v" value="${esc(v)}" checked> ${esc(v)}</label>`).join("") : '<span class="muted small">у свежих партий этого вида объёмов нет — впишите ниже</span>'; };
  const okP = confirmBox(`<h3>Новая партия</h3>
    <label class="fld">Вид товара<select id="ndKind">${Object.entries(NB_KINDS).map(([k, n]) => `<option value="${k}" ${k === kind ? "selected" : ""}>${n}</option>`).join("")}</select></label>
    <label class="fld" style="margin-top:8px">Название черновика<input id="ndTitle" value="${esc(D.draft_title || "")}" placeholder="например, 13микро"></label>
    <div id="ndLatest" style="margin-top:8px"><span class="muted small">Ищу последние созданные карточки…</span></div>
    <div id="ndDraft" style="margin-top:8px">
    <p class="muted small">Сколько закупить, можно решить до создания карточек. Программа сама подберёт прошлые партии того же вида товара, посчитает доли объёмов и размер. SKU привяжете потом — кнопка «Привязать SKU» в шаге 1.</p>
    <div style="margin-top:8px"><b class="small">Объёмы</b> <span class="muted small">(по свежим партиям этого вида — уберите лишние)</span><div id="ndVols" style="margin-top:4px">${volBox(kind)}</div></div>
    <label class="fld" style="margin-top:8px">Добавить объёмы <span class="muted small">(через запятую, например «4 ТБ»)</span><input id="ndMore" placeholder=""></label></div>`, "Посчитать");
  ndLatest(kind);
  const ok = await okP;
  if (!ok) return false;
  kind = ($("#ndKind") || {}).value || kind;
  const use = ND_LATEST && ND_LATEST.kind === kind && ND_LATEST.cards.length && ($("#ndUse") || {}).checked;
  if (use) {                                           // поставка с последними созданными карточками этого вида
    D.nb_kind = kind;
    D.products = ND_LATEST.cards.map((x) => ({ sku: x.sku, name: x.name, short: x.variant, qty: 0 }));
    renderProducts();
    await lookup(D.products);
    const t = (($("#ndTitle") || {}).value || "").trim() || `Новая партия: ${NB_KINDS[kind].toLowerCase()} от ${dmy(ND_LATEST.day)}`;
    try { if (D.draft_id) { D.draft_title = t; saveDraft(); } else await saveDraftAs(t); } catch (e) { /* не критично */ }
    return true;
  }
  const more = (($("#ndMore") || {}).value || "").split(/[,;]/).map((x) => x.trim().replace(/^(\d+(?:[.,]\d+)?)\s*(гб|тб|gb|tb)$/i, (m, n, u) => `${n.replace(",", ".")} ${/т|t/i.test(u) ? "ТБ" : "ГБ"}`)).filter(Boolean);
  const vols = [...new Set([...[...document.querySelectorAll("#modalBody .nd-v:checked")].map((x) => x.value), ...more])].sort((a, b) => vk(a) - vk(b));
  if (!vols.length) { toast("Отметьте хотя бы один объём", true); return false; }
  const title = (($("#ndTitle") || {}).value || "").trim() || `Новая партия ${new Date().toLocaleDateString("ru-RU")}`;
  D.nb_kind = kind;
  D.products = vols.map((v) => ({ sku: "~" + v, short: v, qty: 0, name: "" }));
  renderProducts();
  try { if (D.draft_id) { D.draft_title = title; saveDraft(); } else await saveDraftAs(title); } catch (e) { /* не критично */ }
  return true;
}
// последние созданные карточки выбранного вида — предложить партию с ними
let ND_LATEST = null;
async function ndLatest(kind) {
  ND_LATEST = null;
  const box = $("#ndLatest"); if (!box) return;
  box.innerHTML = '<span class="muted small">Ищу последние созданные карточки…</span>';
  let r = null;
  try { r = await apiJob("/api/products/latest_kind", { kind }, "Последние карточки в Озоне"); } catch (e) { r = null; }
  if (($("#ndKind") || {}).value !== kind || !$("#ndLatest")) return;      // вид уже поменяли / окно закрыто
  ND_LATEST = r && r.cards.length ? Object.assign(r, { kind }) : null;
  const draft = $("#ndDraft");
  if (!ND_LATEST) { box.innerHTML = '<span class="muted small">Новых карточек этого вида не нашлось — черновик без карточек:</span>'; draft.classList.remove("hidden"); return; }
  box.innerHTML = `<label class="chk" style="display:flex;align-items:center;gap:6px"><input type="radio" style="width:auto;margin:0" name="ndMode" id="ndUse" checked> <b>Партия с последними карточками</b> <span class="muted small">(созданы ${esc(dmy(r.day))})</span></label>
    <div class="small" style="margin:4px 0 6px 22px">${r.cards.map((x) => `<div title="${esc(x.name)}"><b>${esc(x.variant)}</b> — ${esc(x.sku)} <span class="muted">${esc(cutName(x.name, 60))}</span></div>`).join("")}</div>
    <label class="chk" style="display:flex;align-items:center;gap:6px"><input type="radio" style="width:auto;margin:0" name="ndMode" id="ndNo"> Черновик без карточек (объёмы вручную)</label>`;
  draft.classList.add("hidden");
}
document.addEventListener("change", (e) => {
  if (e.target.name === "ndMode") $("#ndDraft").classList.toggle("hidden", $("#ndUse").checked);
});
document.addEventListener("change", (e) => {                 // вид товара в черновике — объёмы того же вида
  if (e.target.id !== "ndKind") return;
  ndLatest(e.target.value);
  api("/api/demand/groups").then((G) => {
    const R = APP.profile.calc_rules || {}, since = addDays(-(R.auto_ref_days || 60));
    const vk = (v) => { const m = String(v).match(/^([\d.]+) (ГБ|ТБ)$/); return m ? parseFloat(m[1]) * (m[2] === "ТБ" ? 1024 : 1) : 1e18; };
    const vs = [...new Set(G.groups.filter((g) => g.kind === e.target.value && g.last >= since).flatMap((g) => g.variants))].sort((a, b) => vk(a) - vk(b));
    $("#ndVols").innerHTML = vs.map((v) => `<label class="chk" style="margin-right:12px"><input type="checkbox" class="nd-v" value="${esc(v)}" checked> ${esc(v)}</label>`).join("") || '<span class="muted small">у свежих партий этого вида объёмов нет — впишите ниже</span>';
  }).catch(() => {});
});
const NB_PICK_ERR = /Подходящих прошлых партий|По выбранным партиям|Отметьте «(доли|размер)»/;
async function nbRun(recalc) {
  // строки без SKU, но с «Коротко» (32 ГБ, 64 ГБ…) — товары новой партии без карточки
  for (const p of D.products) if (!p.sku && (p.short || "").trim()) p.sku = "~" + p.short.trim();
  if (!prodsOf().length && !(await nbNewDraft())) return;
  const prods = prodsOf();
  if (!(APP.clusters || []).length) await loadClusters();
  // пересчёт черновика: показать разницу с тем, что в нём сейчас (по объёмам и кластерам)
  const prev = recalc || D.nb_qty ? { qty: Object.fromEntries(prods.map((p) => [p.sku, p.qty || 0])),
    cl: Object.fromEntries(D.rows.map((x) => [String(x.cluster_id), totalOf(x.fixed || {})])) } : null;
  const st = { days: D.nb_days || null, total: D.nb_total || null, qty: null };
  const btn = recalc ? $("#nbRecalc") : $("#calcNew"); const label = btn.textContent;
  btn.disabled = true; btn.textContent = "Считаю…";
  const ctx = { prods, st, prev, refetch: (skip) => fetchNew(prods, st, skip) };
  for (;;) {
    try { DMR = nbCtx(await ctx.refetch(D.dm_skip || []), ctx); break; }
    catch (e) {
      // образцы не подобрались или выбранные не подходят — дать выбрать самому и посчитать снова
      if (!NB_PICK_ERR.test(e.message) || !(await nbPickDialog(e.message))) { btn.disabled = false; btn.textContent = label; if (!NB_PICK_ERR.test(e.message)) toast(e.message, true); return; }
    }
  }
  btn.disabled = false; btn.textContent = label;
  if (DMR.auto) D.nb_report = DMR.auto.report;
  saveDraft();
  const yes = await confirmBox(demandHtml(DMR), "Применить");
  // «Применить» сразу после правки дней / цены: дождаться пересчёта и применить свежий результат
  if (yes) while (NB_PEND) { toast("Досчитываю…"); await NB_PEND; }
  const r = DMR; DMR = null;
  if (!yes || !r) return;
  const given = new Set(D.products.filter((p) => nbGiven(p)).map((p) => String(p.sku)));   // до сброса nb_qty
  D.nb_qty = {};
  for (const x of r.products) {                       // посчитанное количество — в «Закуплено»
    const p = D.products.find((y) => String(y.sku) === String(x.sku));
    if (p && (st.total || st.qty || !given.has(String(p.sku)))) { ownQty(p, x.qty); if (!buyBoxes(p)) delete p.boxes; D.nb_qty[p.sku] = x.qty; }
  }
  D.nb_hint = r.refs.length ? r.refs[0].name || "" : D.nb_hint || "";
  D.nb_days_used = r.rules.target_days;
  renderProducts(); applyDemand(r, "newbatch");
  if (!D.draft_id) {                                  // посчитанную партию сразу в черновики на сервере
    try { await saveDraftAs(`Новая партия: ${D.nb_hint || "товар"} · ${new Date().toLocaleDateString("ru-RU")}`); toast("Новая партия посчитана и сохранена в «Черновики»"); } catch (e) { /* не критично */ }
  }
}
$("#calcNew").onclick = () => nbRun(false);
$("#nbRecalc").onclick = () => nbRun(true);
// «Новая партия»: правка дней, «Всего», количества или цены объёма, образцов — пересчёт, окно остаётся открытым
document.addEventListener("change", async (e) => {
  const t = e.target;
  const cls = ["nb-qty", "nb-total", "nb-price", "nb-days", "nb-sh", "nb-sz", "dm-days", "dm-qty", "dm-way"];
  if (!DMR || !DMR.st || !t.closest("#modalBody") || !cls.some((c) => t.classList.contains(c))) return;
  const st = DMR.st;
  const all = (c) => [...document.querySelectorAll(`#modalBody .${c}`)];
  if (t.classList.contains("dm-days")) { st.days = Math.max(1, parseInt(t.value, 10) || 30); D.dm_days = st.days; saveDraft(); }
  else if (t.classList.contains("dm-way")) { st.way = t.value; D.dm_way = t.value; saveDraft(); }
  else if (t.classList.contains("dm-qty")) st.qty = Object.fromEntries(all("dm-qty").map((i) => [i.dataset.sku, parseInt(i.value, 10) || 0]));
  else if (t.classList.contains("nb-price")) {
    D.nb_prices = Object.fromEntries(all("nb-price").map((i) => [i.dataset.sku, parseFloat(i.value) || 0]).filter(([, v]) => v > 0));
  } else if (t.classList.contains("nb-days")) { st.days = parseInt(t.value, 10) || null; D.nb_days = st.days; }
  else if (t.classList.contains("nb-sh") || t.classList.contains("nb-sz")) {
    const ck = (c) => all(c).filter((x) => x.checked).map((x) => x.value);
    D.nb_manual = { sh: ck("nb-sh"), sz: ck("nb-sz") };
    if (!D.nb_manual.sh.length || !D.nb_manual.sz.length) { toast("Нужен хотя бы один образец для долей и один для размера", true); t.checked = true; D.nb_manual = { sh: ck("nb-sh"), sz: ck("nb-sz") }; return; }
  } else if (t.classList.contains("nb-total")) { st.total = parseInt(t.value, 10) || 0; st.qty = null; D.nb_total = st.total || null; }
  else { st.qty = Object.fromEntries(all("nb-qty").map((i) => [i.dataset.sku, parseInt(i.value, 10) || 0])); }
  await nbRefresh();
});
// Пересчёт в открытом окне. Поля и «Применить» не блокируются: можно дописывать дни, нажать «Применить» —
// nbRun дождётся последнего пересчёта (NB_PEND). Устаревший ответ (пока считали, поле поменяли ещё раз) не показывается.
let NB_SEQ = 0, NB_PEND = null;
function nbRefresh(skip) {
  if (!DMR) return Promise.resolve();
  const my = ++NB_SEQ, base = DMR;
  const p = (async () => {
    try {
      const r = nbCtx(await base.refetch(skip || base.skip || []), base);
      if (!DMR || my !== NB_SEQ) return;
      DMR = r; if (r.auto) D.nb_report = r.auto.report; if (skip) D.dm_skip = r.skip; saveDraft();
      if ($("#modal").classList.contains("hidden")) return;
      // перерисовать, не сбив поле, в котором сейчас пишут
      const a = document.activeElement, inBody = a && a.closest && a.closest("#modalBody") && a.matches("input");
      const sel = inBody ? `.${[...a.classList].find((c) => c.startsWith("nb-")) || "x"}${a.dataset.sku ? `[data-sku="${CSS.escape(a.dataset.sku)}"]` : ""}` : null;
      const val = inBody ? a.value : null;
      $("#modalBody").innerHTML = demandHtml(r);
      const b = sel && $("#modalBody " + sel);
      if (b) { if (b.type !== "checkbox") b.value = val; b.focus(); }
    } catch (err) { if (my === NB_SEQ) toast(err.message, true); }
  })();
  NB_PEND = p;
  p.finally(() => { if (NB_PEND === p) NB_PEND = null; });
  return p;
}
// Enter в поле окна — пересчитать сразу (а не «Применить» по старым цифрам)
document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target.closest && e.target.closest("#modalBody") && e.target.matches("input.nb-days,input.nb-total,input.nb-qty,input.nb-price,input.dm-days,input.dm-qty")) {
    e.preventDefault(); e.target.dispatchEvent(new Event("change", { bubbles: true }));
  }
});
document.addEventListener("click", async (e) => {            // «Подобрать образцы автоматически»
  if (!e.target.closest("#nbAuto") || !DMR) return;
  delete D.nb_manual; await nbRefresh();
});
/* ---- «Выбрать образцы»: все прошлые партии магазина (группы SKU «Статистики Ozon»), доли и размер — галочками ---- */
let NB_GROUPS = null;                                        // {shop, groups} — на время открытой страницы
async function nbGroups() {
  if (!NB_GROUPS || NB_GROUPS.pid !== (APP.profile || {}).id) {
    const G = await api("/api/demand/groups");
    NB_GROUPS = { pid: (APP.profile || {}).id, groups: G.groups || [] };
  }
  return NB_GROUPS.groups;
}
// sh / sz — уже выбранные ключи; kind — вид новой партии; report — почему автоподбор пропустил группу
function nbPickHtml(groups, sh, sz, kind, report, inline) {
  const why = Object.fromEntries((report || []).map((x) => [x.key, x.why || ""]));
  const same = (g) => !kind || !g.kind || g.kind === kind;
  const rows = [...groups].sort((a, b) => (sh.has(b.key) || sz.has(b.key)) - (sh.has(a.key) || sz.has(a.key)) || String(b.first).localeCompare(String(a.first)));
  return `<h3>Образцы для новой партии</h3>
    <p class="small">Отметьте прошлые партии, по которым считать: <b>доли</b> — как делятся продажи между объёмами, <b>размер</b> — сколько продаётся за дни партии. Нужен хотя бы один образец в долях и один в размере.</p>
    <div class="row" style="gap:12px;align-items:center;flex-wrap:wrap">
      <input type="search" id="nbPickQ" placeholder="Поиск: название или группа" style="flex:1;min-width:200px">
      ${kind ? `<label class="chk" style="display:flex;align-items:center;gap:6px;white-space:nowrap"><input type="checkbox" id="nbPickKind" checked style="width:auto;margin:0"> только ${esc((NB_KINDS[kind] || kind).toLowerCase())}</label>` : ""}
      <span class="small muted" id="nbPickN"></span>
    </div>
    <div class="scroll" style="max-height:55vh;margin-top:8px"><table class="grid small" id="nbPickT"><thead><tr><th>Доли</th><th>Размер</th><th>Партия</th><th>Объёмы</th><th>Продажи</th><th class="r">Продано, шт</th></tr></thead><tbody>
    ${rows.map((g) => `<tr data-q="${esc((g.key + " " + g.name + " " + (g.all_names || []).join(" ")).toLowerCase())}" data-same="${same(g) ? 1 : 0}"${same(g) || sh.has(g.key) || sz.has(g.key) ? "" : ' class="hidden"'}>
      <td data-l="Доли"><input type="checkbox" class="nbp-sh" value="${esc(g.key)}" ${sh.has(g.key) ? "checked" : ""}></td>
      <td data-l="Размер"><input type="checkbox" class="nbp-sz" value="${esc(g.key)}" ${sz.has(g.key) ? "checked" : ""}></td>
      <td class="full ttl"><b>${esc(g.name || g.key)}</b> <span class="muted">${esc(g.key)}</span>${why[g.key] ? `<div class="muted">автоподбор: ${esc(why[g.key])}</div>` : ""}</td>
      <td data-l="Объёмы">${esc((g.variants || []).join(", ") || "—")}</td>
      <td data-l="Продажи">${g.first ? `${esc(dmy(g.first))} – ${esc(dmy(g.last))}` : "—"}</td>
      <td class="r" data-l="Продано, шт">${fmt(g.units)}</td></tr>`).join("") || '<tr><td colspan="6" class="muted">В «Статистике Ozon» нет групп SKU этого магазина</td></tr>'}
    </tbody></table></div>
    ${inline ? `<div class="row r" style="margin-top:10px;gap:8px"><button class="btn ghost" id="nbPickBack">Назад</button><button class="btn primary" id="nbPickOk">Посчитать по выбранным</button></div>` : ""}`;
}
function nbPickFilter() {
  const q = ($("#nbPickQ") || {}).value ? $("#nbPickQ").value.trim().toLowerCase() : "";
  const k = $("#nbPickKind") ? $("#nbPickKind").checked : false;
  let n = 0;
  for (const tr of document.querySelectorAll("#nbPickT tbody tr[data-q]")) {
    const on = tr.querySelector("input:checked");
    const show = !!on || ((!q || tr.dataset.q.includes(q)) && (!k || tr.dataset.same === "1"));
    tr.classList.toggle("hidden", !show); if (show) n++;
  }
  if ($("#nbPickN")) $("#nbPickN").textContent = `показано ${n}`;
}
document.addEventListener("input", (e) => { if (e.target.id === "nbPickQ") nbPickFilter(); });
document.addEventListener("change", (e) => { if (e.target.id === "nbPickKind") nbPickFilter(); });
const nbPickRead = () => {
  const ck = (c) => [...document.querySelectorAll(`#modalBody .${c}`)].filter((x) => x.checked).map((x) => x.value);
  return { sh: ck("nbp-sh"), sz: ck("nbp-sz") };
};
const nbPickOk = (m) => {
  if (m.sh.length && m.sz.length) return true;
  toast("Отметьте хотя бы один образец в «Доли» и один в «Размер»", true); return false;
};
// из окна результата: список вместо результата, «Посчитать по выбранным» — пересчёт, «Назад» — как было
document.addEventListener("click", async (e) => {
  const t = e.target.closest("#nbPick,#nbPickOk,#nbPickBack");
  if (!t || !DMR) return;
  const foot = [$("#modalYes"), $("#modalNo")];
  if (t.id === "nbPick") {
    let groups;
    try { groups = await nbGroups(); } catch (err) { return toast(err.message, true); }
    const r = DMR;
    $("#modalBody").innerHTML = nbPickHtml(groups, new Set(r.share_refs || []), new Set(r.size_refs || []), r.kind || D.nb_kind,
      (r.auto || {}).report || D.nb_report, true);
    foot.forEach((b) => b.classList.add("hidden")); nbPickFilter();
    return;
  }
  if (t.id === "nbPickOk") { const m = nbPickRead(); if (!nbPickOk(m)) return; D.nb_manual = m; saveDraft(); }
  foot.forEach((b) => b.classList.remove("hidden"));
  $("#modalBody").innerHTML = demandHtml(DMR);
  if (t.id === "nbPickOk") await nbRefresh();
});
// автоподбор ничего не нашёл (или выбранные не подошли) — выбрать образцы самому; true — выбрали
async function nbPickDialog(msg) {
  let groups;
  try { groups = await nbGroups(); } catch (err) { toast(err.message, true); return false; }
  const m0 = D.nb_manual || { sh: [], sz: [] };
  for (;;) {
    const pr = confirmBox(`<div class="banner warn" style="margin:0 0 10px">${esc(msg)}</div>` +
      nbPickHtml(groups, new Set(m0.sh), new Set(m0.sz), D.nb_kind, D.nb_report, false), "Посчитать");
    nbPickFilter();
    if (!(await pr)) return false;
    const m = nbPickRead();
    if (nbPickOk(m)) { D.nb_manual = m; saveDraft(); return true; }
    m0.sh = m.sh; m0.sz = m.sz;
  }
}
// убрать кластер из расчёта / вернуть — пересчёт, окно остаётся открытым
document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-dmskip],[data-dmback]");
  if (!t || !DMR) return;
  const id = t.dataset.dmskip || t.dataset.dmback;
  const skip = new Set(DMR.skip || []);
  if (t.dataset.dmskip) skip.add(id); else skip.delete(id);
  t.disabled = true;
  await nbRefresh([...skip]);
});
// «2026-11-25 14:00» → «25.11 14:00» (начало / конец суток — без времени)
const nbTs = (t) => { t = String(t || ""); const hm = t.slice(11, 16); return `${t.slice(8, 10)}.${t.slice(5, 7)}${hm && hm !== "00:00" && hm !== "23:59" ? " " + hm : ""}`; };
// «По спросу»: остаток товара — на какую дату или «неизвестен» (снимка нет — раскладка как при 0)
function dmStockTxt(p) {
  if (p.stock_known === false) return `<div class="warn-text small" title="${p.stock_state === "stale" ? `В последнем снимке остатков магазина товара нет (последний снимок товара — ${dmy(p.sku_last || "")}): может быть 0 везде, а может быть не собрано` : "В «Статистике Ozon» нет ни одного снимка остатков этого товара"}. Раскладка посчитана так, будто на Озоне 0 (учтены только свои заявки с датой). Вписанное «Закуплено» раскладывается как обычно">остаток неизвестен — посчитано как 0</div>`;
  return p.stock_date ? `<div class="muted small">остаток на ${esc(dmy(p.stock_date))}</div>` : "";
}
function dmStockCell(P, id, v) {
  const xs = P.map((p) => (p.rows[id] || {}).stock).filter(Boolean);
  if (xs.length && xs.every((x) => x === "unknown")) return '<span class="warn-text" title="Остаток неизвестен: снимка остатков товара нет — в расчёте 0">?</span>';
  const q = fmt(v) + (xs.some((x) => x === "unknown") ? ' <span class="warn-text" title="У части товаров остаток неизвестен — в расчёте 0">+?</span>' : "");
  return xs.length && xs.every((x) => x === "absent") ? `<span title="В снимке остатков товара этого кластера нет — 0">${q}</span>` : q;
}
// «В пути»: сколько по своим заявкам с датой (когда придёт) и сколько без даты (по допущению)
function dmWayTxt(P, id, mode) {
  const dated = P.reduce((a, p) => a + ((p.rows[id] || {}).dated || 0), 0), und = P.reduce((a, p) => a + ((p.rows[id] || {}).undated || 0), 0);
  if (!dated && !und) return "";
  const ins = P.flatMap((p) => (p.rows[id] || {}).inflows || []);
  const when = ins.map((x) => `${fmt(x.qty)} к ${dmy(x.date).slice(0, 5)}${x.number ? ` (${x.number})` : ""}`).join(", ");
  return `<div class="muted small"${when ? ` title="Свои заявки: ${esc(when)}"` : ""}>${dated ? `по заявкам ${fmt(dated)}${ins.length === 1 ? ` к ${esc(dmy(ins[0].date).slice(0, 5))}` : ""}` : ""}${dated && und ? "; " : ""}${und ? `без даты ${fmt(und)} — ${mode === "never" ? "не придёт" : "сразу"}` : ""}</div>`;
}
// на чём основана раскладка товара: остаток, «в пути» без даты, доля возвратов
function dmBasis(p, mode) {
  const xs = [];
  if (p.stock_known === false) xs.push('<span class="warn-text">остаток неизвестен — как 0</span>');
  if (p.dated_total) xs.push(`свои заявки ${fmt(p.dated_total)} шт — по дате прихода`);
  if (p.undated_total) xs.push(`«в пути» без даты ${fmt(p.undated_total)} шт — ${mode === "never" ? "<b>не придёт</b> за срок" : "<b>доступно сразу</b>"}`);
  if (Object.values(p.rows).some((x) => x.ret)) xs.push(`возвраты в продажу ${Math.round((p.returns_factor || 0) * 100)}% (${esc(p.returns_src || "")})`);
  return xs.length ? `. Допущения: ${xs.join("; ")}` : "";
}
function demandHtml(r) {
  const P = r.products;
  const nbDiff = (d) => (d ? ` <span class="${d > 0 ? "ok-text" : "warn-text"} small">${d > 0 ? "+" : "−"}${fmt(Math.abs(d))}</span>` : "");
  const src = (p) => (r.prods || []).find((x) => String(x.sku) === String(p.sku)) || p;
  const lbl = (p) => shortLabel(src(p));
  const full = (p) => { const x = src(p); return x.name || (APP.profile.products[p.sku] || {}).name || p.sku; };
  const ids = [...new Set(P.flatMap((p) => Object.keys(p.rows)))];
  const name = (id) => (P.find((p) => p.rows[id]) || {}).rows[id].name;
  const sum = (id, f) => P.reduce((a, p) => a + ((p.rows[id] || {})[f] || 0), 0);
  const blocked = r.blocked || {};
  const skipped = new Set([...(r.skip || []), ...Object.keys(blocked)]);
  ids.sort((a, b) => sum(b, "demand") - sum(a, "demand"));
  const f1 = (v) => (Math.round(v * 10) / 10).toLocaleString("ru-RU");
  // минимум дней запаса среди кластеров, куда везём: после приезда и «без учёта срока доставки»
  const minDays = (p) => {
    const rs = Object.entries(p.rows).filter(([id, x]) => !skipped.has(id) && x.send > 0 && x.demand > 0).map(([, x]) => x);
    if (!rs.length) return "";
    const a = rs.reduce((m, x) => (x.days_after < m.days_after ? x : m)), b = rs.reduce((m, x) => ((x.days_total ?? 1e9) < (m.days_total ?? 1e9) ? x : m));
    return `; минимум по кластерам — ${f1(a.days_after)} дн. после приезда (${esc(a.name)})${b.days_total != null ? `, ${f1(b.days_total)} дн. без учёта срока доставки (${esc(b.name)})` : ""}`;
  };
  const daysAfter = (id) => { const d = sum(id, "demand"); if (!d) return "—"; const v = P.reduce((a, p) => a + ((p.rows[id] || {}).days_after || 0) * ((p.rows[id] || {}).demand || 0), 0) / d; return f1(v); };
  const rows = ids.filter((id) => !skipped.has(id) && (sum(id, "demand") > 0 || sum(id, "now") + sum(id, "way") + sum(id, "send") > 0)).map((id) => `<tr>
    <td class="full ttl"><b>${esc(name(id))}</b></td><td class="r" data-l="Спрос, шт/день">${f1(sum(id, "demand"))}</td>${r.mode === "new" ? "" : `<td class="r muted" data-l="Озон по складам, шт/день">${f1(sum(id, "ozon"))}</td>
    <td class="r" data-l="Запас">${dmStockCell(P, id, sum(id, "now"))}</td><td class="r" data-l="В пути">${fmt(sum(id, "way"))}${dmWayTxt(P, id, r.undated)}${sum(id, "ret") ? `<div class="muted small" title="Возвращаются от покупателей: в запас идёт ${P.length > 1 && P.some((p) => p.returns_factor !== r.rules.returns_factor) ? "по товарам " + P.map((p) => Math.round((p.returns_factor ?? r.rules.returns_factor) * 100) + "%").join(" / ") : Math.round(((P[0] || {}).returns_factor ?? r.rules.returns_factor ?? 0.45) * 100) + "%"}">+${fmt(sum(id, "ret"))} возвр.</div>` : ""}</td>`}
    ${P.map((p) => `<td class="r" data-l="${esc(lbl(p))}"${(p.layouts || {})[id] ? ` title="Коробки: ${esc(layoutText(p.layouts[id]))}"` : ""}><b>${fmt((p.rows[id] || {}).send || 0)}</b>${(p.layouts || {})[id] ? `<div class="muted small">${esc(layoutText(p.layouts[id]))}</div>` : ""}</td>`).join("")}${r.mode === "new" && r.prev ? `<td class="r" data-l="В черновике">${fmt(r.prev.cl[id] || 0)}${nbDiff(sum(id, "send") - (r.prev.cl[id] || 0))}</td>` : ""}<td class="r" data-l="Дней хватит">${daysAfter(id)}</td>
    <td class="r" data-l=""><button class="link" data-dmskip="${esc(id)}" title="Не везти в этот кластер — пересчитать без него">✕ убрать</button></td></tr>`).join("");
  const nm = (id) => { const c = (APP.clusters || []).find((x) => String(x.id) === id); return ids.includes(id) ? name(id) : c ? c.name : id; };
  const back = [...skipped].filter((id) => !blocked[id]).map((id) => `<span style="white-space:nowrap">${esc(nm(id))}${ids.includes(id) && sum(id, "demand") ? ` <span class="muted">(${f1(sum(id, "demand"))} шт/день)</span>` : ""} <button class="link" data-dmback="${esc(id)}">вернуть</button></span>`).join(", ");
  const blockedTxt = Object.entries(blocked).map(([id, why]) => `<span style="white-space:nowrap">${esc(nm(id))} <span class="muted">(${esc(why)})</span></span>`).join(", ");
  const backAll = [back, blockedTxt].filter(Boolean).join(", ");
  const R = r.rules;
  const isNew = r.mode === "new";
  const est = Object.entries(r.uplift_estimate || {}).sort((a, b) => a[0].localeCompare(b[0], "ru"));
  const f2 = (v) => (Math.round(v * 100) / 100).toLocaleString("ru-RU");
  const effOf = (n) => { const xs = P.map((p) => (p.uplift || {})[n]).filter((x) => x != null); if (!xs.length) return ""; const a = Math.min(...xs), b = Math.max(...xs); return `, применено ×${f2(a)}${b > a ? `–${f2(b)}` : ""}`; };
  const estTxt = est.length ? `<p class="small"><b>Надбавка кластеров</b> (недобранный спрос там, где своего товара не было; в расчёт идёт значение из настроек — local_uplift, и только на долю дней окна без своего товара в кластере): ${est.map(([n, e]) => `${esc(n)} — ${e.estimate == null ? "оценки нет (мало истории: нужно ≥ 2 недель с товаром и без и ≥ 50 шт заказов)" : `оценка ${f2(e.estimate)} по ${e.weeks_local} нед. с товаром и ${e.weeks_remote} нед. без него <span class="muted">(доля кластера ${f1(e.share_local)}% против ${f1(e.share_remote)}%)</span>`}, в настройках ${f2(e.applied)}${effOf(n)}`).join("; ")}</p>` : "";
  const pc = (v) => `${f1(v)}%`;
  const rep = isNew ? ((r.auto || {}).report || D.nb_report || []) : [];
  const man = isNew && !r.auto;
  const shSet = new Set(r.share_refs || []), szSet = new Set(r.size_refs || []);
  const repRows = [...rep, ...(r.refs || []).filter((x) => !rep.some((y) => y.key === x.key)).map((x) => ({ key: x.key, name: x.name, start: x.start, why: "" }))];
  const refsTxt = (ks) => ks.map(esc).join(", ") || "—";
  const newHead = isNew ? `<h3 class="dm-wide">Новая партия${D.draft_title ? ` <span class="muted small">«${esc(D.draft_title)}»</span>` : ""}</h3>
    <div class="row" style="gap:16px;align-items:flex-end;flex-wrap:wrap">
      <label class="fld" style="max-width:220px">На сколько дней партия<input type="number" class="nb-days" min="1" max="120" value="${R.target_days}" ${r.st ? "" : "disabled"} title="Впишите число и нажмите Enter или «Применить» — пересчитается сразу" style="font-weight:600"></label>
      <div class="small" style="padding-bottom:6px">${r.size_rules && r.size_rules.target_days.src === "введено" ? "только для этого расчёта, настройка магазина не меняется" : `по умолчанию — из настроек магазина (target_days)`}</div>
    </div>
    <p class="small" style="margin-top:8px">Образцы ${man ? "<b>выбраны вручную</b>" : "подобраны автоматически"}: доли — ${refsTxt([...shSet])}; размер — ${refsTxt([...szSet])}. ${r.st ? `<button class="btn soft" id="nbPick" style="padding:2px 10px" title="Список всех прошлых партий магазина: отметить, по каким считать доли объёмов и размер">Выбрать образцы</button> ` : ""}${man ? `<button class="link" id="nbAuto">подобрать автоматически</button>` : ""}${r.kind ? ` <span class="muted">Вид товара: ${esc(NB_KINDS[r.kind] || r.kind)}.</span>` : ""}</p>
    <p class="small">По образцам${r.size_refs ? ` (${r.size_refs.map(esc).join(", ")})` : ""} за ${R.target_days} дн. от старта продаётся ≈ <b>${fmt(r.sold_target)} шт</b> — сумма средних продаж по дням: ${(r.curve || []).slice(0, R.target_days).map((v, k) => { const f = r.refs.some((x) => (x.filled || [])[k]); return `<span title="день ${k}${f ? " — досчитан (образец распродан или день пропущен)" : ""}" style="white-space:nowrap${f ? ";font-style:italic" : ""}">д${k} ${fmt(Math.round(v))}${f ? "*" : ""}</span>`; }).join(", ")}${(r.curve || []).slice(0, R.target_days).some((_, k) => r.refs.some((x) => (x.filled || [])[k])) ? ` <span class="muted">(* — досчитано)</span>` : ""}. ${r.size_refs && r.refs.some((x) => (x.filled || []).some(Boolean)) ? ` <span class="muted">Досчитанные дни образца весят × ${R.filled_curve_weight ?? 0.3} от реальных.</span>` : ""} Чтобы к ${R.target_days}-му дню продалось ${Math.round(R.sell_through * 100)}%, нужно ≈ <b>${fmt(r.size)} шт</b>. Итого в партии <b>${fmt(r.total)} шт</b>: 80% продастся примерно к ${r.days80}-му дню, 90% — к ${r.days90}-му. <span class="muted">Пик ≈ ${f1(r.peak)} шт/день, разгон ${r.ramp.map((v) => Math.round(v * 100) + "%").join(" / ")} — для справки.</span></p>
    ${r.size_rules ? `<p class="small muted">Правила размера: дней: ${r.size_rules.target_days.value} (${esc(r.size_rules.target_days.src)}), sell_through = ${r.size_rules.sell_through.value} (${esc(r.size_rules.sell_through.src)}), досчёт после распродажи образца × ${r.size_rules.soldout_decay.value} в день (${esc(r.size_rules.soldout_decay.src)}). Изменить — Настройки → «Расчёт по спросу».</p>` : ""}
    <div class="scroll"><table class="grid"><thead><tr><th>Товар</th><th class="r" title="Цена продавца на старте новой партии (необязательно). Заполнена — образцы сравниваются с ней: у кого разницы цен между соседними объёмами как здесь, у того больше вес в долях">Цена на старте, ₽</th><th class="r">Доля</th><th class="r">По расчёту</th>${r.prev ? '<th class="r" title="Сколько сейчас в черновике">В черновике</th>' : ""}<th class="r">В партии</th></tr></thead><tbody>
    ${P.map((p) => `<tr><td class="full ttl"><b title="${esc(full(p))}">${esc(lbl(p))}</b></td><td class="r" data-l="Цена на старте, ₽">${r.st ? `<input type="number" class="nb-price" data-sku="${esc(p.sku)}" min="0" step="1" placeholder="${(r.prices_new || {})[p.variant] ? fmt(r.prices_new[p.variant]) : "—"}" value="${(D.nb_prices || {})[p.sku] || ""}" style="width:96px;text-align:right">` : (r.prices_new || {})[p.variant] ? fmt(r.prices_new[p.variant]) : "—"}</td><td class="r" data-l="Доля">${pc(p.share)}</td><td class="r" data-l="По расчёту">${fmt(p.recommended)}</td>${r.prev ? `<td class="r" data-l="В черновике">${fmt(r.prev.qty[p.sku] || 0)}${nbDiff(p.qty - (r.prev.qty[p.sku] || 0))}</td>` : ""}<td class="r" data-l="В партии">${r.st ? `<input type="number" class="nb-qty" data-sku="${esc(p.sku)}" min="0" step="${p.step || 1}" value="${p.qty}" style="width:96px;text-align:right">` : `<b>${fmt(p.qty)}</b>`}${p.given ? ' <span class="muted small">указано</span>' : ""}</td></tr>`).join("")}
    </tbody><tfoot><tr><td class="lbl"><b>Всего закупить</b></td><td></td><td class="r">100%</td><td class="r">${fmt(P.reduce((a, p) => a + (p.recommended || 0), 0))}</td>${r.prev ? `<td class="r" data-l="В черновике">${fmt(Object.values(r.prev.qty).reduce((a, x) => a + x, 0))}</td>` : ""}<td class="r" data-l="Всего">${r.st ? `<input type="number" class="nb-total" min="0" step="${r.purchase_step || 1}" value="${P.reduce((a, p) => a + p.qty, 0)}" style="width:96px;text-align:right;font-weight:600">` : `<b>${fmt(P.reduce((a, p) => a + p.qty, 0))}</b>`}</td></tr></tfoot></table></div>
    ${r.st ? `<p class="muted small">Впишите «Всего» — оно разложится по долям объёмов (кратно ${r.purchase_step || 1} шт). Поправьте количество объёма — «Всего» станет суммой. «Цена на старте» — если карточек ещё нет: образцы с такими же разницами цен между объёмами получат больший вес в долях. Пересчёт сразу.</p>` : ""}
    <details class="nb-refs" style="margin-top:12px"><summary><b>Образцы</b> <span class="muted small">— какие взяты для долей и размера, какие пропущены и почему; галочками можно поправить</span></summary>
    <p class="muted small">Подбор: группы SKU того же вида товара, 4+ общих объёма, старт не раньше ${R.auto_ref_days ?? 60} дн. назад. Доли — окно от 3 дн. и 300 заказов (до ${R.auto_ref_max ?? 4} самых свежих); размер — от ${R.auto_size_min_days ?? 6} дней реальных продаж (до 3 самых свежих), партия с пиком меньше ${R.auto_size_peak_pct ?? 60}% наибольшего — только в доли. Старт — первый день, когда цена продавца стала ниже первой на ${R.promo_drop_pct}% (или дата из launch_dates).</p>
    <div class="scroll" style="max-height:40vh"><table class="grid small"><thead><tr><th>Доли</th><th>Размер</th><th>Партия</th><th>Старт</th><th class="r">Дней продаж</th><th class="r">Пик</th><th>Почему пропущена</th></tr></thead><tbody>
    ${repRows.map((x) => `<tr><td data-l="Доли"><input type="checkbox" class="nb-sh" value="${esc(x.key)}" ${shSet.has(x.key) ? "checked" : ""} ${r.st ? "" : "disabled"}></td><td data-l="Размер"><input type="checkbox" class="nb-sz" value="${esc(x.key)}" ${szSet.has(x.key) ? "checked" : ""} ${r.st ? "" : "disabled"}></td><td class="full ttl"><b>${esc(x.key)}</b> <span class="muted">${esc(x.name || "")}</span></td><td data-l="Старт">${x.start ? esc(dmy(x.start)) : "—"}</td><td class="r" data-l="Дней продаж">${x.days ?? "—"}</td><td class="r" data-l="Пик">${x.peak != null ? fmt(Math.round(x.peak)) : "—"}</td><td data-l="Почему">${esc(x.why || "")}</td></tr>`).join("")}
    </tbody></table></div>
    <div class="scroll"><table class="grid"><thead><tr><th>Партия</th><th>Старт</th><th class="r">Пик, шт/день</th><th>Разгон д1/д2/д3</th><th class="r">Продано за ${R.max_days} дн.</th><th>Доли объёмов</th><th class="r" title="Вес образца в долях (свежесть × надёжность окна и цен) и в размере (свежесть). «—» — образец не взят">Вес: доли / размер</th></tr></thead><tbody>
    ${r.refs.map((x) => `<tr><td class="full ttl"><b>${esc(x.key)}</b></td><td data-l="Старт">${esc(dmy(x.start))} <span class="muted small">${esc(x.start_how)}</span></td><td class="r" data-l="Пик, шт/день">${f1(x.peak)}</td><td data-l="Разгон">${x.ramp.map((v) => (v == null ? "—" : Math.round(v * 100) + "%")).join(" / ")}</td><td class="r" data-l="Продано">${fmt(x.sold)}${x.next_batch ? `<div class="warn-text small" title="Следующая партия того же товара стартовала в дни образца — дальше спрос делится, дни после её старта не берутся">следующая партия ${esc(x.next_batch.key)} с д${x.next_batch.day} (${esc(dmy(x.next_batch.start))})</div>` : ""}${x.soldout != null && !(x.next_batch && x.next_batch.day === x.soldout) ? `<div class="warn-text small" title="${esc(x.soldout_why || "")}. Дальше продажи падали из-за конца товара, а не спроса — дни досчитаны: уровень × спад в день">распродан на д${x.soldout}, дальше досчитано</div>` : x.soldout != null ? `<div class="muted small">дальше досчитано</div>` : ""}${x.gaps ? `<div class="muted small" title="Дни без товара, исключённые календарём или после распродажи — досчитаны">${x.gaps} дн. досчитано</div>` : ""}</td><td class="small" data-l="Доли">${Object.entries(x.shares).map(([v, s]) => `<div><span style="white-space:nowrap">${esc(v)} <b>${pc(s)}</b></span>${nbMark(x, v)}</div>`).join("")}<div class="muted">по ${x.share_days} дн.${x.cut != null ? ` (до д${x.cut}${x.cut_why ? ": " + esc(x.cut_why) : ""})` : ""}</div>${x.window ? `<div class="muted" title="Сверка с ручным подсчётом по выгрузке заказов: доли — по этим штукам (отменённые — тоже спрос)${x.window.em ? "; у отсечённых объёмов дни после отсечения не берутся — доли с поправкой на это, не просто штуки / все штуки" : ""}. По объёмам: ${esc(Object.entries(x.window.units).map(([v, n]) => v + " — " + n).join(", "))}">окно ${nbTs(x.window.from)}–${nbTs(x.window.to)}: ${fmt(x.window.orders)} шт, из них отмен ${fmt(x.window.cancelled)}${x.window.partial.length ? `; ${x.window.partial.map((p) => `${nbTs(p.date + " 00:00")} с ${esc((p.from || "").slice(11))} не берётся (${esc(p.why)})`).join("; ")}` : ""}${x.window.em ? "; доли с поправкой на отсечённые объёмы" : ""}</div>` : ""}${x.share_k < 1 ? `<div class="warn-text">доли ненадёжны (${esc(x.share_why)}) — вес в долях ${Math.round(x.share_k * 100)}%</div>` : ""}</td><td class="r" data-l="Вес: доли / размер">${x.weight == null ? "—" : x.weight + "%"} / ${x.size_weight == null ? "—" : x.size_weight + "%"}</td></tr>`).join("")}
    ${r.refs.length > 1 ? `<tr><td class="full ttl"><b>Среднее по образцам</b> <span class="muted small">с весом</span></td><td></td><td></td><td></td><td></td><td class="small" data-l="Доли">${Object.entries(r.shares_avg || {}).map(([v, s]) => `<div style="white-space:nowrap">${esc(v)} <b>${pc(s)}</b></div>`).join("")}</td><td></td></tr>` : ""}
    </tbody></table></div>
    ${r.refs.map(nbDaily).join("")}
    </details>
    <h3 style="margin-top:14px">По кластерам</h3>` : "";
  return isNew ? `${newHead}
    <div class="scroll"><table class="grid"><thead><tr><th>Кластер</th><th class="r" title="Ожидаемый спрос на пике">Спрос, шт/день</th>${P.map((p) => `<th class="r" title="${esc(full(p))}">${esc(lbl(p))}</th>`).join("")}${r.prev ? '<th class="r" title="Всего в кластер сейчас в черновике">В черновике</th>' : ""}<th class="r">Дней хватит</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>
    ${backAll ? `<p class="small"><b>Не везём:</b> ${backAll}</p>` : ""}
    ${r.warnings.length ? `<div class="banner warn" style="margin:10px 0 0"><b>Проверьте:</b><ul style="margin:6px 0 0">${r.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
    <p class="muted small">«✕ убрать» — не везти в кластер. «Применить» — впишет ${r.st && (r.st.total || r.st.qty) ? "количества «В партии»" : "посчитанное количество"} в «Закуплено»${r.st && (r.st.total || r.st.qty) ? "" : " (где было пусто)"} и заполнит таблицу распределения.</p>`
  : `<h3 class="dm-wide">Распределение по спросу</h3>
    ${r.st ? `<div class="row" style="gap:16px;align-items:flex-end;flex-wrap:wrap">
      <label class="fld" style="max-width:220px">На сколько дней закупить<input type="number" class="dm-days" min="1" max="365" value="${r.st.days}" title="Для товаров с пустым «Закуплено»: столько, чтобы после прихода поставки в каждом кластере хватило на столько дней (с учётом того, что уже на Озоне и в пути). Enter — пересчитать" style="font-weight:600"></label>
      <div class="small muted" style="padding-bottom:6px">«Закуплено» вписано — распределяется оно; пусто — программа посчитает, сколько купить на эти дни (кратно закупке товара: Настройки → Товары)</div>
      ${P.some((p) => p.undated_total > 0) ? `<label class="fld" style="max-width:300px" title="Свои заявки с таймслотом считаются по дате прихода. Без даты — перемещения Озона между складами и заявки без таймслота: когда они станут доступны покупателям, не известно. Выбор — только для этого расчёта; по умолчанию — Настройки → «Расчёт по спросу» → undated_transit">«В пути» без даты прихода<select class="dm-way" style="font-weight:600"><option value="now" ${r.undated === "now" ? "selected" : ""}>доступно сразу</option><option value="never" ${r.undated === "never" ? "selected" : ""}>не придёт за срок</option></select></label>` : ""}
    </div>
    <div class="scroll"><table class="grid"><thead><tr><th>Товар</th><th class="r">Закуплено, шт</th><th class="r">Купить, шт</th><th class="r">Хватит, дн.</th></tr></thead><tbody>${P.map((p) => { const g = r.st.qty && p.sku in r.st.qty ? r.st.qty[p.sku] : (r.prods.find((x) => String(x.sku) === String(p.sku)) ? dmGiven(r.prods.find((x) => String(x.sku) === String(p.sku))) : 0); return `<tr><td class="full ttl" title="${esc(full(p))}"><b>${esc(lbl(p))}</b>${dmStockTxt(p)}${dmPriceTxt(p) ? `<div class="muted small">${esc(dmPriceTxt(p))}</div>` : ""}</td><td class="r" data-l="Закуплено, шт"><input type="number" class="dm-qty" data-sku="${esc(p.sku)}" min="0" value="${g || ""}" placeholder="на ${r.st.days} дн." style="width:110px"></td><td class="r" data-l="Купить, шт"><b>${fmt(p.qty)}</b>${p.stock_known === false ? '<div class="warn-text small">остаток неизвестен</div>' : ""}${p.calc ? `<div class="muted small">нужно ${fmt(p.calc.need)}, кратно ${fmt(p.calc.step)}</div>` : '<div class="muted small">вписано</div>'}${p.alt ? `<div class="small" title="Сколько купить при другом допущении о «в пути» без даты (${fmt(p.undated_total)} шт)">если «в пути» без даты ${p.alt.mode === "never" ? "не придёт" : "доступно сразу"} — <b>${fmt(p.alt.qty)}</b></div>` : ""}</td><td class="r" data-l="Хватит, дн.">${f1(p.level_days)}</td></tr>`; }).join("")}</tbody></table></div>` : ""}
    <p class="muted small">Заказы FBO ${esc(dmy(r.window[0]))} – ${esc(dmy(r.window[1]))} (свежие весомее, полураспад ${R.half_life_days} дн.), остатки на ${esc(dmy(r.stock_date || P[0].stock_date || "") || "—")}${P.some((p) => p.stock_known === false) ? ` (<span class="warn-text">у ${P.filter((p) => p.stock_known === false).map((p) => esc(lbl(p))).join(", ")} остаток неизвестен</span>)` : ""}; поставка доедет за ${R.lead_time_days} дн.${r.supply_orders ? " Свои заявки с таймслотом — по дате прихода." : ""} Магазин «Статистики Ozon»: ${esc(r.shop)}.${r.st ? "" : P.filter(dmPriceTxt).map((p) => `<br>${esc(lbl(p))}: ${esc(dmPriceTxt(p))}`).join("")}</p>
    <div class="scroll"><table class="grid"><thead><tr><th>Кластер</th><th class="r" title="По кластеру покупателя (куда заказывали), переведённому в кластер отгрузки">Спрос, шт/день</th><th class="r" title="Среднесуточные продажи по данным Озона за 28 дней — по складу отгрузки, а не по кластеру покупателя, поэтому напрямую со «Спросом» не сравнима">Озон по складам, шт/день</th><th class="r">Запас</th><th class="r" title="В поставках, в заявках, в перемещении; ниже — возвращаются от покупателей">В пути</th>${P.map((p) => `<th class="r" title="${esc(full(p))}">${esc(lbl(p))}</th>`).join("")}<th class="r">Дней хватит</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>
    ${backAll ? `<p class="small"><b>Не везём:</b> ${backAll}</p>` : ""}
    <p class="small">${P.map((p) => `<b title="${esc(full(p))}">${esc(lbl(p))}</b>: ${fmt(Object.values(p.send).reduce((a, v) => a + v, 0))} шт${Object.keys(p.layouts || {}).length ? " целыми коробками закупки" : ""}, уровень ≈ ${f1(p.level_days)} дн. запаса${minDays(p)}${dmBasis(p, r.undated)}${Object.keys(p.cancel_pct).length ? `; отмены: ${Object.entries(p.cancel_pct).sort((a, b) => b[1] - a[1]).slice(0, 4).map(([k, v]) => `${esc(k)} ${f1(v)}%`).join(", ")}` : ""}`).join("<br>")}</p>
    ${estTxt}
    ${r.warnings.length ? `<div class="banner warn" style="margin:10px 0 0"><b>Проверьте:</b><ul style="margin:6px 0 0">${r.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
    <p class="muted small">«✕ убрать» — не везти в кластер, его штуки распределятся по остальным. «Применить» — заполнит таблицу распределения этими количествами; их можно поправить вручную.</p>`;
}
function applyDemand(r, src = "demand", quiet = false) {
  const calc = new Set(r.products.map((p) => String(p.sku)));
  const send = {};
  const lays = {};
  for (const p of r.products) for (const [cid, q] of Object.entries(p.send)) (send[cid] = send[cid] || {})[p.sku] = q;
  for (const p of r.products) for (const [cid, l] of Object.entries(p.layouts || {})) (lays[cid] = lays[cid] || {})[p.sku] = l;
  for (const cid of Object.keys(send)) if (!D.rows.some((x) => String(x.cluster_id) === cid)) {
    const c = (APP.clusters || []).find((x) => String(x.id) === cid);
    D.rows.push({ cluster_id: cid, cluster_name: c ? c.name : cid, share: 0, match: c ? c.name : cid, fixed: null });
  }
  for (const row of D.rows) {
    const cells = {};
    for (const p of prodsOf()) cells[p.sku] = calc.has(String(p.sku)) ? ((send[String(row.cluster_id)] || {})[p.sku] || 0) : 0;
    row.fixed = cells; row.src = src; delete row.layout;
    const l = lays[String(row.cluster_id)]; if (l) row.layout = { ...l };
  }
  D.rows = D.rows.filter((x) => totalOf(x.fixed) > 0);
  const tot = D.rows.reduce((a, x) => a + totalOf(x.fixed), 0) || 1;
  const sh = round100(D.rows.map((x) => totalOf(x.fixed) / tot * 100));
  D.rows.forEach((x, i) => { x.share = sh[i]; delete x.share_before; });
  bindRows(); saveDraft(); renderNew();
  if (!quiet) toast(src === "newbatch" ? "Новая партия посчитана — проверьте количество и таблицу" : "Распределение заполнено по спросу — проверьте таблицу");
}
/* ---- Telegram-бот (tgbot.py): один на все магазины, работает только на сервере ---- */
let TG_WAIT = null;
async function loadTg() {
  $("#tgCard").classList.toggle("hidden", !APP.server);
  if (!APP.server) return;
  try { renderTg(await api("/api/telegram/get")); } catch (e) { $("#tgState").textContent = e.message; }
}
function renderTg(t, form = true) {
  if (form) {
    $("#tgToken").value = ""; $("#tgToken").placeholder = t.token_set ? "сохранён — введите новый, чтобы заменить" : "";
    $("#tgTime").value = t.time; $("#tgAds").checked = t.ads; $("#tgSum").checked = t.summary;
    $("#tgProxy").value = t.proxy; $("#tgApi").value = t.api_url;
    $("#tgNet").open = !!(t.proxy || t.api_url || t.status.error); $("#tgHelp").open = !t.token_set;
  }
  const bot = t.bot ? `<a href="https://t.me/${esc(t.bot)}" target="_blank" rel="noopener">@${esc(t.bot)}</a>` : "Бот";
  $("#tgState").innerHTML = (t.linked ? `<span class="chip ok">работает</span> ${bot} пишет: ${esc(t.chat_name || "вам")}`
    : t.bot ? `${bot} готов, осталось привязать ваш Telegram` : t.token_set ? "Токен сохранён" : "Не подключён")
    + (t.token_set && t.status.error ? `<div class="err-text">${esc(t.status.error)}</div>` : "");
  $("#tgLink").classList.toggle("hidden", !t.bot || t.linked);
  $("#tgTest").classList.toggle("hidden", !t.linked); $("#tgUnlink").classList.toggle("hidden", !t.linked);
  clearInterval(TG_WAIT);
  if (t.link && !t.linked) {
    $("#tgMsg").innerHTML = `<p>Откройте на телефоне или компьютере с Telegram: <a href="${esc(t.link)}" target="_blank" rel="noopener">${esc(t.link)}</a> и нажмите «Запустить». Ссылка действует 30 минут.</p>`;
    TG_WAIT = setInterval(async () => {
      if ($("#tab-settings").classList.contains("hidden")) return clearInterval(TG_WAIT);
      try { const n = await api("/api/telegram/get"); if (n.linked || !n.link) { $("#tgMsg").textContent = ""; renderTg(n, false); } } catch (e) { /* спросим ещё раз */ }
    }, 4000);
  }
}
async function tgDo(btn, path, body, ok, form = false) {
  const b = $(btn); b.disabled = true; $("#tgMsg").textContent = "Подождите…";
  try { const t = await api(path, body); $("#tgMsg").innerHTML = ok ? `<span class="muted">${esc(ok)}</span>` : ""; renderTg(t, form); }
  catch (e) { $("#tgMsg").innerHTML = `<span class="err-text">${esc(e.message)}</span>`; }
  finally { b.disabled = false; }
}
$("#tgSave").onclick = () => tgDo("#tgSave", "/api/telegram/save", { token: $("#tgToken").value.trim(), time: $("#tgTime").value, ads: $("#tgAds").checked, summary: $("#tgSum").checked, proxy: $("#tgProxy").value.trim(), api_url: $("#tgApi").value.trim() }, "Сохранено", true);
$("#tgCheck").onclick = () => tgDo("#tgCheck", "/api/telegram/check", { proxy: $("#tgProxy").value.trim(), api_url: $("#tgApi").value.trim() }, "Сервер видит Telegram");
$("#tgLink").onclick = () => tgDo("#tgLink", "/api/telegram/link", {}, "");
$("#tgTest").onclick = () => tgDo("#tgTest", "/api/telegram/test", {}, "Отправлено");
$("#tgUnlink").onclick = () => tgDo("#tgUnlink", "/api/telegram/unlink", {}, "Отвязан");
async function renderLogs() {
  const box = $("#sLogs");
  box.innerHTML = "";
  try {
    const list = ((await pgWait(box, "Загружаю журналы", api("/api/batches"))).batches || []).filter((b) => b.api_log).slice(0, 30);
    box.innerHTML = list.length ? list.map((b) => `<div class="shop-row"><div><b>${esc(b.name || b.title || `Партия от ${b.created}`)}</b><div class="muted small">${esc(b.created)}${b.demo ? " · демо" : ""}</div></div><div class="acts"><a class="link" href="/files/${encodeURIComponent(b.id)}/api.log${shopQ()}" download>Скачать api.log</a></div></div>`).join("")
      : `<div class="muted">Журналов пока нет — они появляются после создания партии.</div>`;
  } catch (e) { box.innerHTML = `<div class="err-text">${esc(e.message)}</div>`; }
}
$("#sSave").onclick = async () => {
  try {
    const part = { name: $("#sName").value.trim() || "Магазин", client_id: $("#sClient").value.trim(), demo: $("#sDemo").checked };
    if ($("#sKey").value.trim()) part.api_key = $("#sKey").value.trim();
    await saveProfile(part); await loadState(); renderSettings();
    $("#sMsg").textContent = "Сохранено"; APP.clusters = null; loadClusters().then(() => { if (D) { bindRows(); renderDistControls(); replan(); } }); resolveDropoffs();
  } catch (e) { toast(e.message, true); }
};
$("#sCheck").onclick = async () => {
  $("#sMsg").textContent = "Проверяю…";
  try {
    const r = await api("/api/check");
    $("#sMsg").innerHTML = `<span class="good" style="color:var(--ok)">Подключение работает.</span> Роли: ${esc(r.roles.join(", ") || "—")}` + (r.expires ? `. Ключ действует до ${esc(r.expires)}` : "") + (r.missing.length ? `<br><span class="warn-text">Ключу не хватает методов: ${esc(r.missing.join(", "))} — сделайте новый ключ с ролями из подсказки ниже (или Admin)</span>` : "");
  } catch (e) { $("#sMsg").innerHTML = `<span class="err-text">${esc(e.message)}</span>`; }
};
$("#sDropFind").onclick = () => searchDropoff($("#sDropQ").value, $("#sDropRes"), async (x) => {
  await favAction({ action: "add", item: x, make_default: !APP.profile.dropoff }); $("#sDropRes").innerHTML = ""; $("#sDropQ").value = "";
  toast(`«${x.name}» добавлена в избранные точки`);
});
async function favAction(body) {
  try {
    const r = await api("/api/dropoff/fav", body); APP.profile = r.profile;
    if (D && !D.dropoff && APP.profile.dropoff) { D.dropoff = APP.profile.dropoff; saveDraft(); }
    renderSettings(); if (D) renderShipping();
  } catch (e) { toast(e.message, true); }
}
let PENDING = [];
function renderPending() {
  $("#sPending").innerHTML = PENDING.map((p, i) => `<div class="pend"><div class="ph">Не удалось однозначно найти «${esc(p.seed)}»${p.error ? ` — ${esc(p.error)}` : p.candidates.length ? " — выберите нужную:" : " — ничего не найдено, поищите вручную ниже"}<a class="link" data-skip="${i}">Не искать</a></div>
    ${p.candidates.length ? `<div class="list">${p.candidates.map((c, j) => `<div class="it" data-p="${i}" data-c="${j}">${esc(c.name)}<div class="muted">${esc(c.address || "")} · ${esc((c.warehouse_type || "").replace("WAREHOUSE_TYPE_", ""))}</div></div>`).join("")}</div>` : ""}</div>`).join("");
  $$("#sPending [data-c]").forEach((el) => (el.onclick = async () => { const p = PENDING[+el.dataset.p]; PENDING.splice(+el.dataset.p, 1); await favAction({ action: "add", item: p.candidates[+el.dataset.c], seed: p.seed }); }));
  $$("#sPending [data-skip]").forEach((el) => (el.onclick = async () => { const p = PENDING[+el.dataset.skip]; PENDING.splice(+el.dataset.skip, 1); await favAction({ action: "none", seed: p.seed }); }));
}
async function resolveDropoffs() {
  const P = APP.profile;
  if (!(P.dropoff_seeds || []).length && (P.dropoffs || []).length) return;
  if (!P.demo && !(P.client_id && P.api_key_set)) return;
  try {
    const r = await api("/api/dropoff/resolve"); APP.profile = r.profile; PENDING = r.pending;
    if (D && !D.dropoff && APP.profile.dropoff) { D.dropoff = APP.profile.dropoff; saveDraft(); }
    if (D) renderShipping();
    if (!$("#tab-settings").classList.contains("hidden")) renderSettings();
  } catch (e) { /* не критично */ }
}
$("#sDropQ").onkeydown = (e) => { if (e.key === "Enter") $("#sDropFind").click(); };
$("#pSave").onclick = async () => {
  await saveProfile({ pass: { enabled: $("#pOn").checked, driver_name: $("#pName").value.trim(), driver_phone: $("#pPhone").value.trim(), vehicle_model: $("#pModel").value.trim(), vehicle_number: $("#pNum").value.trim().toUpperCase() } });
  $("#pMsg").textContent = "Сохранено"; if (D) { D.passOn = APP.profile.pass.enabled; saveDraft(); renderShipping(); }
};
$("#tSave").onclick = async () => {
  await saveProfile({ timeslot: { mode: $("#tMode").value, days_from: num($("#tDays1").value), time_from: $("#tT1").value } });
  $("#tMsg").textContent = "Сохранено";
};
function spFilter() {
  const q = $("#spFind").value.trim().toLowerCase();
  $$("#sProducts tbody tr[data-sku]").forEach((tr) => tr.classList.toggle("hidden", !!q && !tr.dataset.find.includes(q)));
}
$("#spFind").addEventListener("input", spFilter);
$("#sProducts").addEventListener("change", async (e) => {
  const tr = e.target.closest("tr"); if (!tr) return;
  const prods = APP.profile.products; const p = prods[tr.dataset.sku];
  if (e.target.classList.contains("sp-short")) p.short = e.target.value.trim();
  if (e.target.classList.contains("sp-box")) p.box_size = num(e.target.value) || null;
  if (e.target.classList.contains("sp-mult")) p.multiple = e.target.checked;
  if (e.target.classList.contains("sp-step")) { const v = num(e.target.value); if (v > 0) p.buy_step = v; else delete p.buy_step; }
  if (e.target.classList.contains("sp-ret")) { const v = parseFloat(String(e.target.value).replace(",", ".")); if (v >= 0 && v <= 1) p.returns_factor = v; else { delete p.returns_factor; e.target.value = ""; } }
  const planChanged = e.target.classList.contains("sp-plan");
  if (planChanged) { if (e.target.checked) p.in_plan = true; else delete p.in_plan; }
  await saveProfile({ products: prods });
  if (planChanged) { PLN = null; api("/api/plan/run", {}).catch(() => {}); toast(e.target.checked ? "Товар в планировании — пересчитываю" : "Товар убран из планирования"); }
  if (D) for (const d of D.products) if (d.sku === tr.dataset.sku) { d.short = p.short; d.box_size = p.box_size; d.multiple = p.multiple; }
});
$("#sProducts").addEventListener("click", async (e) => {
  if (!e.target.classList.contains("x")) return;
  const prods = APP.profile.products; delete prods[e.target.closest("tr").dataset.sku];
  await saveProfile({ products: prods }); renderSettings();
});
async function checkUpdate(force, quiet) {
  try {
    const ask = api("/api/update", { force: !!force });
    const r = quiet ? await ask : await pgWait("#updRes", "Проверяю обновления", ask);
    const box = r.ok ? (r.newer ? (APP.server
      ? `<div class="upd new"><b>Доступна версия ${esc(r.latest)}</b><span class="muted">обновляется на сервере</span><a class="link" href="${esc(r.page)}" target="_blank" rel="noopener">Что нового</a></div>`
        + (r.busy ? `<div class="upd warn-text">Сейчас создаются поставки — обновляйте после того, как партия закончится</div>` : "")
      : `<div class="upd new"><b>Доступна версия ${esc(r.latest)}</b><a class="btn primary sm" href="${esc(r.url)}" target="_blank" rel="noopener">Скачать</a><a class="link" href="${esc(r.page)}" target="_blank" rel="noopener">Что нового</a></div>`)
      : `<div class="upd">У вас последняя версия (${esc(APP.ver.version)})</div>`)
      : `<div class="upd">Не удалось проверить обновления: ${esc(r.error)}</div>`;
    if (!quiet || r.newer) $("#updRes").innerHTML = box;
    const f = $("#verUpd");
    if (r.ok && r.newer) {
      f.textContent = (APP.server ? `доступна ${r.latest}` : `доступна ${r.latest} — скачать`) + (r.busy ? " · не обновляйте, пока создаются поставки" : "");
      f.classList.toggle("warn-text", !!r.busy); f.href = APP.server ? r.page : r.url;
    } else { f.textContent = ""; f.removeAttribute("href"); }
  } catch (e) { if (!quiet) $("#updRes").innerHTML = `<div class="upd">${esc(e.message)}</div>`; }
}
$("#updCheck").onclick = () => checkUpdate(true);
$("#dExport").onclick = async () => {
  const a = document.createElement("a");
  a.href = "/export" + shopQ(); document.body.appendChild(a); a.click(); a.remove();
  toast("Файл с настройками сохранён в «Загрузки»");
};
$("#dImport").onclick = () => $("#dFile").click();
$("#dFile").onchange = async (e) => {
  const f = e.target.files[0]; e.target.value = "";
  if (!f) return;
  try {
    const data = JSON.parse(await f.text());
    if (!(await confirmBox(`<h3>Загрузить настройки из файла?</h3><p>Магазинов в файле: ${(data.profiles || []).length}. Магазины с теми же названиями-ID будут заменены, остальные сохранятся.</p>`, "Загрузить"))) return;
    const r = await api("/api/import", { data });
    toast(`Загружено магазинов: ${r.imported}`); APP.clusters = null; await init(); showTab("settings");
  } catch (err) { toast(err instanceof SyntaxError ? "Это не файл настроек" : err.message, true); }
};
$("#dOpen").onclick = () => api("/api/open", { id: "__data__" }).catch((e) => toast(e.message, true));
$("#dFind").onclick = async () => {
  $("#dFound").innerHTML = pgHtml({ flat: true, title: "Ищу на компьютере", text: "обычно до 20 секунд", pct: null });
  try {
    const r = await apiJob("/api/legacy/find", {}, "Ищу старые настройки на компьютере");
    $("#dFound").innerHTML = r.found.length ? r.found.map((x, i) => `<div class="it" data-i="${i}">${esc(x.path)}<div class="muted">изменено ${esc(x.date)} · нажмите, чтобы перенести</div></div>`).join("")
      : '<div class="muted">Старых настроек с API-ключом не найдено.</div>';
    $$("#dFound .it").forEach((el) => (el.onclick = async () => {
      const x = r.found[+el.dataset.i];
      if (!(await confirmBox(`<h3>Перенести настройки?</h3><p>Из папки ${esc(x.path)} будут скопированы магазины, ключи, товары и партии.</p>`, "Перенести"))) return;
      try { await api("/api/legacy/import", { path: x.path }); APP.shop = null; toast("Настройки перенесены"); APP.clusters = null; await init(); showTab("settings"); }
      catch (e) { toast(e.message, true); }
    }));
  } catch (e) { $("#dFound").innerHTML = `<div class="err-text">${esc(e.message)}</div>`; }
};
$("#shopNew").onclick = async () => {
  const ok = await confirmBox(`<h3>Новый магазин</h3><input id="promptIn" placeholder="Название магазина">`, "Создать");
  const name = ok ? (promptBox._v || "").trim() : ""; promptBox._v = "";
  if (!name) return;
  APP.shop = (await api("/api/profile/new", { name })).profile.id; APP.clusters = null; await init(); showTab("settings");
};
$("#shopDemo").onclick = async () => {
  APP.shop = (await api("/api/profile/new", { name: "Демо-магазин", demo: true })).profile.id; APP.clusters = null; await init(); showTab("new");
};

$("#quitBtn").onclick = async () => {
  if (!(await confirmBox("<h3>Закрыть программу?</h3><p>Созданные партии и настройки сохранятся. Чтобы открыть снова, запустите «Поставки Ozon».</p>", "Закрыть"))) return;
  try { await api("/api/quit"); document.body.innerHTML = '<div style="display:grid;place-items:center;height:100vh;color:#7b8092;font:15px system-ui">Программа закрыта. Эту вкладку можно закрыть.</div>'; }
  catch (e) { toast(e.message, true); }
};

/* ================= старт ================= */
async function init() {
  await loadState();
  const fresh = !lsGet(draftKey());
  D = lsGet(draftKey()) || newDraft();
  if (D.ts && ("d2" in D.ts || "t2" in D.ts)) {        // старая форма с диапазоном
    D.ts = { d1: D.ts.d1, t1: D.ts.t1 || "10:00" }; D.tsmode = "auto"; saveDraft();
  }
  if (D.cv !== 2) {
    for (const c of D.cities || []) { c.match = c.match || c.cluster_name || c.name; c.cluster_id = null; c.cluster_name = null; }
    D.matrix = null; D.edited = {}; D.remCity = "largest"; D.cv = 2;
  }
  migrateDraft(D); saveDraft();
  if (APP.profile.demo && !D.products.length && fresh) {
    D.products = [["1000000032", 300, "32 ГБ"], ["1000000064", 600, "64 ГБ"], ["1000000128", 1000, "128 ГБ"], ["1000000256", 600, "256 ГБ"], ["1000000512", 300, "512 ГБ"], ["1000001024", 300, "1 ТБ"]]
      .map(([sku, qty, short]) => ({ sku, qty, short }));
  }
  renderNew();
  await resolveDropoffs();
  await loadClusters();
  bindRows(); renderDistControls(); replan();
  if (APP.profile.demo && D.products.some((p) => !p.name)) lookup(D.products.filter((p) => !p.name));
  const tab = lsGet("tab") || "new";
  showTab(tab === "batches" && !openBatch ? "batches" : tab);
}
init().then(() => checkUpdate(false, true)).catch((e) => toast(e.message, true));
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});

// клик мимо окна (по затемнению) или Esc закрывает окно, как кнопка «Отмена»/«Закрыть»
(() => {
  const m = $("#modal");
  const closeModal = () => {
    if (m.classList.contains("hidden")) return;
    const no = $("#modalNo"), yes = $("#modalYes");
    (!no.classList.contains("hidden") ? no : yes).click();
  };
  let downOnBack = false; // выделение текста мышью из окна наружу — не закрываем
  m.addEventListener("mousedown", (e) => { downOnBack = e.target === m; });
  m.addEventListener("click", (e) => { if (e.target === m && downOnBack) closeModal(); downOnBack = false; });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
})();

/* ---- подсказка SKU в шаге 1: самые продаваемые за 30 дней (без карт памяти и флешек) ---- */
const SKU_FIND = { q: "", items: [], timer: null, seq: 0 };
// кэш — по магазину: сменили магазин сверху — подсказки только его товаров
const SKU_TOP = { items: null, at: 0, busy: null, pid: null };
async function skuTop() {
  const pid = APP.profile && APP.profile.id;
  if (SKU_TOP.pid !== pid) { SKU_TOP.items = null; SKU_TOP.busy = null; SKU_TOP.pid = pid; SKU_FIND.q = ""; SKU_FIND.items = []; }
  if (SKU_TOP.items && Date.now() - SKU_TOP.at < 10 * 60000) return SKU_TOP.items;
  if (!SKU_TOP.busy) {
    const busy = api("/api/demand/top", {}).then((r) => {
      if (SKU_TOP.pid !== pid) return [];                       // пока ждали — магазин сменили
      SKU_TOP.items = r.items || []; SKU_TOP.at = Date.now(); return SKU_TOP.items;
    }).catch(() => []).finally(() => { if (SKU_TOP.busy === busy) SKU_TOP.busy = null; });
    SKU_TOP.busy = busy;
  }
  return SKU_TOP.busy;
}
let skuPop = null;
function skuPopHide() { if (skuPop) { skuPop.remove(); skuPop = null; } }
// поиск по артикулу продавца (и названию) — товары магазина, «Статистика Ozon» и Озон; ответы по последнему вводу
function skuFind(inp) {
  const q = inp.value.trim();
  clearTimeout(SKU_FIND.timer);
  if (q.length < 2 || q === SKU_FIND.q) return;
  SKU_FIND.timer = setTimeout(async () => {
    const n = ++SKU_FIND.seq, pid = APP.profile && APP.profile.id;
    const r = await api("/api/products/search", { q }).catch(() => ({ items: [] }));
    if (n !== SKU_FIND.seq || pid !== (APP.profile && APP.profile.id)) return;
    SKU_FIND.q = q; SKU_FIND.items = r.items || [];
    if (document.activeElement === inp && inp.value.trim() === q) skuPopShow(inp, true);
  }, 300);
}
const skuItem = (x, i, right) => `<div class="sku-it" data-i="${i}" data-sku="${esc(x.sku)}"><b>${esc(x.sku)}</b> <span class="nm">${x.offer_id ? `<span class="muted">${esc(x.offer_id)}</span> · ` : ""}${esc(x.name || "")}</span><span class="muted small">${right}</span></div>`;
async function skuPopShow(inp, found) {
  if (!found) skuFind(inp);
  const all = await skuTop();
  if (document.activeElement !== inp) return;
  const used = new Set(D.products.map((p) => String(p.sku)));
  const q = inp.value.trim().toLowerCase();
  const fs = q.length >= 2 && SKU_FIND.q.toLowerCase() === q ? SKU_FIND.items.filter((x) => !used.has(x.sku)) : [];
  const fset = new Set(fs.map((x) => x.sku));
  const xs = all.filter((x) => !used.has(x.sku) && !fset.has(x.sku) && (!q || x.sku.startsWith(q) || (x.name || "").toLowerCase().includes(q) || (x.offer_id || "").toLowerCase().includes(q))).slice(0, 15);
  if (!xs.length && !fs.length) return skuPopHide();
  if (!skuPop) { skuPop = document.createElement("div"); skuPop.className = "sku-pop"; document.body.appendChild(skuPop); }
  skuPop.inp = inp; skuPop.sel = -1;
  skuPop.innerHTML = (fs.length ? `<div class="sku-pop-h muted small">Найдено по артикулу и названию</div>` + fs.map((x, i) => skuItem(x, i, "")).join("") : "")
    + (xs.length ? `<div class="sku-pop-h muted small">Чаще всего продавались за 30 дней (без карт памяти и флешек)</div>` + xs.map((x, i) => skuItem(x, fs.length + i, `${fmt(x.units)} шт`)).join("") : "");
  const r = inp.getBoundingClientRect();
  skuPop.style.left = `${r.left + window.scrollX}px`; skuPop.style.top = `${r.bottom + window.scrollY + 4}px`;
}
function skuPick(sku) {
  const inp = skuPop && skuPop.inp; skuPopHide();
  if (!inp) return;
  // если в поле что-то печатали, уход фокуса сам даёт «change»; иначе — свой (два «change» — двойная перерисовка)
  let fired = false;
  const mark = () => { fired = true; };
  inp.addEventListener("change", mark, { once: true });
  inp.value = sku;
  if (document.activeElement === inp) inp.blur();
  inp.removeEventListener("change", mark);
  if (!fired) inp.dispatchEvent(new Event("change", { bubbles: true }));
}
$("#prodTable").addEventListener("focusin", (e) => { if (e.target.classList.contains("p-sku")) skuPopShow(e.target); });
$("#prodTable").addEventListener("input", (e) => { if (e.target.classList.contains("p-sku")) skuPopShow(e.target); });
$("#prodTable").addEventListener("focusout", (e) => { if (e.target.classList.contains("p-sku")) setTimeout(() => { if (skuPop && document.activeElement !== skuPop.inp) skuPopHide(); }, 150); });
$("#prodTable").addEventListener("keydown", (e) => {
  if (!skuPop || e.target !== skuPop.inp) return;
  const its = $$(".sku-it", skuPop);
  if (e.key === "Escape") return skuPopHide();
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    skuPop.sel = (skuPop.sel + (e.key === "ArrowDown" ? 1 : -1) + its.length) % its.length;
    its.forEach((x, i) => x.classList.toggle("on", i === skuPop.sel));
    its[skuPop.sel].scrollIntoView({ block: "nearest" });
  } else if (e.key === "Enter" && skuPop.sel >= 0) { e.preventDefault(); skuPick(its[skuPop.sel].dataset.sku); }
});
document.addEventListener("mousedown", (e) => {
  const it = e.target.closest && e.target.closest(".sku-it");
  if (it) { e.preventDefault(); skuPick(it.dataset.sku); }
  else if (skuPop && !e.target.closest(".sku-pop") && e.target !== skuPop.inp) skuPopHide();
});
window.addEventListener("resize", skuPopHide);

/* ---------------- Цены ---------------- */
// совет по ценам партии: расчёт — pricing.py; в Озон ничего не отправляется
let PRC = null, PR_BUSY = false, PR_SEQ = 0;
const prT = (t) => (t ? `${dmy(t.slice(0, 10)).slice(0, 5)} ${t.slice(11, 16)}` : "—");
const prKey = () => "prKey:" + (APP.shop || "");
// сначала сбор, потом расчёт: пока данные собираются, прошлые цены не показываем. Выбрали другую партию или магазин
// посреди сбора — прежняя загрузка больше не нужна (PR_SEQ), остатки новой партии «Статистика» соберёт следом
async function loadPrices(key, changed) {
  const seq = ++PR_SEQ, shop = APP.shop, mine = () => seq === PR_SEQ && APP.shop === shop;
  key = key || lsGet(prKey()) || null;
  PR_BUSY = true;
  $("#prFresh").disabled = true;
  if (PRC && PRC.profile_id !== shop) { PRC = null; $("#prSel").innerHTML = ""; $("#prSel").classList.add("hidden"); }
  prClear();
  $("#prInfo").innerHTML = '<p class="muted" id="prWait">Собираю свежие заказы, остатки и цены. Расчёт появится сразу после сбора.</p>';
  try {
    const r = await apiJob("/api/prices/overview", { key, fresh: 1, changed: changed ? 1 : 0 }, "Свежие данные и расчёт цен");
    if (mine()) { PRC = r; renderPrices(); prReport(seq); }
  } catch (e) {
    if (mine()) { PRC = null; $("#prInfo").innerHTML = `<div class="banner warn">${esc(e.message)}</div>`; }
  } finally {
    if (seq === PR_SEQ) {
      PR_BUSY = false; $("#prFresh").disabled = false;
      if (APP.shop !== shop && !$("#tab-prices").classList.contains("hidden")) loadPrices();
    }
  }
}
// отчёт Озона «Оплачено покупателем» готовится дольше остального: ждём его отдельно и пересчитываем
async function prReport(seq) {
  const shop = APP.shop, mine = () => seq === PR_SEQ && APP.shop === shop && PRC;
  if (!PRC.report || !PRC.report.running) return;
  try {
    for (let n = 0; n < 75 && mine(); n++) {
      await new Promise((r) => setTimeout(r, 4000));
      if (!mine()) return;
      const { report } = await api("/api/prices/report", {});
      if (report && report.running) continue;
      // человек вписывает число или идёт сохранение — не перерисовываем под рукой
      while (mine() && (PR_BUSY || document.activeElement?.closest("#tab-prices input"))) await new Promise((r) => setTimeout(r, 1000));
      if (!mine()) return;
      const r = await api("/api/prices/overview", { key: PRC.key });
      if (mine() && !PR_BUSY) { PRC = { ...r, fresh_error: PRC.fresh_error, report }; renderPrices(); }
      return;
    }
    if (mine()) { PRC.report = { ...PRC.report, running: false, error: "Озон готовит его слишком долго" }; renderPrices(); }
  } catch (e) { /* нет связи — остаётся расчёт без отчёта */ }
}
function prClear() { $("#prHead").innerHTML = $("#prTable").innerHTML = $("#prMore").innerHTML = ""; $("#prCard").classList.add("hidden"); $("#prMore").classList.add("hidden"); }
async function prSet(set) {
  if (PR_BUSY) { toast("Подождите: идёт расчёт", true); renderPrices(); return false; }
  PR_BUSY = true;
  const shop = APP.shop, seq = PR_SEQ, mine = () => APP.shop === shop && seq === PR_SEQ;
  try { const r = await api("/api/prices/set", { key: PRC.key, set, end_now: PRC.plan.calc_end || PRC.plan.end }); if (mine()) { PRC = { ...PRC, ...r }; renderPrices(); } return true; }
  catch (e) { toast(e.message, true); if (mine()) renderPrices(); return false; }
  finally { if (seq === PR_SEQ) PR_BUSY = false; }
}
$("#prFresh").onclick = () => loadPrices();
$("#prSel").onchange = (e) => { lsSet(prKey(), e.target.value); loadPrices(e.target.value); };
function renderPrices() {
  const o = PRC, p = o.plan;
  $("#prSel").innerHTML = o.batches.map((b) => `<option value="${esc(b.key)}" ${b.key === o.key ? "selected" : ""}>${esc(b.name || b.key)} · ${fmt(b.stock)} шт</option>`).join("");
  $("#prSel").classList.toggle("hidden", !o.batches.length);
  const w = [];
  if (o.fresh_error) w.push(`<div class="banner warn">Свежие данные не получены: ${esc(o.fresh_error)}. Расчёт — по тому, что уже есть в базе.</div>`);
  const rp = o.report;
  if (rp && rp.running) w.push('<p class="muted small">Ozon готовит отчёт, сколько платит покупатель. Когда он придёт, расчёт обновится сам.</p>');
  else if (rp && rp.error) w.push(`<div class="banner warn">Сколько платит покупатель — ${rp.at ? "по отчёту от " + prT(rp.at) : "неизвестно"}: новый отчёт не получен (${esc(rp.error)}).</div>`);
  if (!p) { prClear(); $("#prInfo").innerHTML = w.join("") + '<p class="muted">Нет партий с остатком. Партии — это группы карт памяти, флешек и повербанков из «Статистики Ozon». Группа с пометкой «нет» в Настройки → Планирование → «Линейки» не показывается.</p>'; return; }
  if (p.error) { $("#prHead").innerHTML = $("#prTable").innerHTML = $("#prMore").innerHTML = ""; $("#prCard").classList.add("hidden"); $("#prMore").classList.add("hidden"); $("#prInfo").innerHTML = w.join("") + `<div class="banner warn">${esc(p.error)}</div>`; return; }
  if (p.warnings.length) w.push(`<div class="banner warn pr-warn">${p.warnings.map((x) => `<div>${esc(x)}</div>`).join("")}</div>`);
  const m = p.missed, t = p.total, last = t.finish;
  if (m) w.push(`<div class="banner warn pr-missed"><div><b>Партия не успевает к ${prT(m.end)}.</b> ${m.reach ? `Ближайшая достижимая дата — ${prT(m.reach)}: новые цены в таблице посчитаны к ней, самые низкие не ставим.` : "Даже по самым низким ценам за один шаг не успеть."} К ${prT(m.end)} останется около ${fmt(m.left)} шт. Расчёт — с пределами этого шага, после следующих может получиться раньше.</div>${m.reach ? '<button class="btn sm" id="prReach">Поставить эту дату</button>' : ""}</div>`);
  const hd = p.hold;
  if (hd) w.push(`<div class="banner pr-missed"><div><b>Цены меняли ${esc(hd.at)} — новые пока не предлагаем.</b> Ждём ${hd.need_h} дневных часа и ${hd.need_n} заказов, чтобы увидеть продажи по этим ценам. Прошло: ${hd.h} ч, заказов: ${fmt(hd.n)}.</div><button class="btn sm" id="prNow">Посчитать сейчас</button></div>`);
  if (p.end_ask) w.unshift(`<div class="banner warn pr-missed"><div><b>${p.end_ask === "past" ? `Дата окончания партии прошла: ${prT(p.end)}.` : `До даты окончания партии меньше суток: ${prT(p.end)}.`} Поставьте новую.</b> ${p.end_ask === "past" ? `Пока цены посчитаны к ближайшей достижимой дате — ${prT(p.calc_end)}.` : `Это предположение программы, пока считаем к нему${m && m.reach ? ", а если не успеть — к ближайшей достижимой дате" : ""}.`}</div>${p.end_ask === "past" ? '<button class="btn sm" id="prKeep">Поставить эту дату</button>' : ""}</div>`);
  if (p.unsettled && !hd) w.push(`<p class="muted small"><b>Реакция ещё не устоялась:</b> цены менялись ${prT(p.unsettled)}, основная реакция покупателей приходит за 6–24 часа.</p>`);
  $("#prInfo").innerHTML = w.join("");
  const bk = p.back, calc = p.calc_end || p.end;
  $("#prHead").innerHTML = `<div class="pr-set">
      <label class="fld">Партия закончится<span class="row tight"><input type="datetime-local" id="prEnd" value="${esc(calc.replace(" ", "T"))}">
        ${[[-24, "−1 день"], [-12, "−12 ч"], [12, "+12 ч"], [24, "+1 день"]].map(([h, l]) => `<button class="btn ghost sm" data-prh="${h}">${l}</button>`).join("")}</span></label>
      <label class="fld">Можно оставить, шт<input type="number" min="0" id="prLeft" class="w90" value="${esc(p.leftover)}"></label>
      <label class="fld">Остаётся от цены после удержаний Ozon, %<input type="number" min="1" max="100" step="0.1" id="prG" class="w90" placeholder="${p.g_auto ? plN(p.g_auto, 1) : "не задано"}" value="${esc(p.g ?? "")}"></label>
      <label class="fld">Прибыль с штуки не меньше, ₽<input type="number" min="0" id="prMin" class="w90" placeholder="0" value="${esc(p.min_profit ?? "")}"></label>
      ${bk ? `<div class="fld" title="Отмены, невыкупы и возвраты. Пусто — посчитанное число">Возвращается в продажу, шт в сутки<span class="row tight"><input type="number" min="0" id="prBack" class="w90" placeholder="${bk.days ? bk.total : "нет данных"}" value="${esc(bk.own ?? "")}">
        <label class="switch"><input type="checkbox" id="prUseBack" ${bk.use ? "checked" : ""}><span class="sw"></span>в расчёте</label></span></div>` : ""}
    </div>
    <p class="muted small">${p.end_default ? "Дата окончания — предположение, поставьте свою. " : ""}${p.leftover_default ? "Сколько можно оставить — пока общее число из правил. " : ""}Партия с ${dmy(p.start)}, день ${p.day}. Заказы по ${prT(p.orders_at)}, остатки на ${prT(p.stock_at)}${p.sold_after ? ` минус ${fmt(p.sold_after)} шт заказов после` : ""}.${p.valid || p.way ? ` Не в расчёте: ${[p.valid ? `${fmt(p.valid)} шт готовится к продаже` : "", p.way ? `${fmt(p.way)} шт в пути` : ""].filter(Boolean).join(", ")}.` : ""}${p.buyer ? ` Покупатель платит ${p.buyer}% цены${p.buyer_at ? ` (с ${prT(p.buyer_at)})` : ""}.` : ""}${p.last_change ? ` Цены менялись ${prT(p.last_change)}.` : ""}${p.g ? "" : p.g_auto ? ` После удержаний Ozon остаётся ${plN(p.g_auto, 1)}% цены — ${esc(p.g_src)}, без рекламы.` : ""}${p.no_cost?.length ? ` Нет себестоимости: ${esc(p.no_cost.join(", "))} — впишите её в «Статистике Ozon».` : ""}</p>
    ${bk && bk.days ? `<p class="muted small"><b>Возвращается в продажу ~${fmt(bk.total)} шт в сутки</b> (за ${plN(bk.days, 1)} сут): продано ${fmt(bk.sold)}, остаток уменьшился на ${fmt(bk.drop)}${bk.moved ? `, из «готовится к продаже» и между складами ${bk.moved > 0 ? "пришло" : "ушло"} ${fmt(Math.abs(bk.moved))} — это возвратами не считаем` : ""}.${bk.capped ? " Число ограничено половиной продаж: приток необычно большой." : ""}${bk.use ? "" : ` Пока не в расчёте.${t.keep_at_back ? ` С возвратами ${fmt(t.keep)} шт останется ${prT(t.keep_at_back)}, а не ${prT(t.keep_at)}.` : ""}`}</p>` : ""}
    <div class="pl-kpi pr-kpi">${[[fmt(t.stock), "осталось, шт"], [fmt(t.rate), "продаётся в сутки"], [fmt(t.need), "нужно в сутки"], [fmt(t.forecast), "будет по новым ценам"], [t.keep_at ? prT(t.keep_at) : "дольше 60 дн.", `останется ${fmt(t.keep)} шт${t.keep_late_h ? ` · позже срока на ${t.keep_late_h} ч` : ""}`], [last ? prT(last) : "дольше 60 дн.", "закончится последний объём"]].map(([v, l]) => `<div class="pl-k"><b>${v}</b><span>${l}</span></div>`).join("")}</div>`;
  $("#prCard").classList.remove("hidden");
  const mode = (i) => ({ offset: `${i.offset_h > 0 ? "+" : "−"}${plN(Math.abs(i.offset_h))} ч к партии`, own: "своя дата", fixed: "цена закреплена" })[i.mode] || "";
  $("#prTable").innerHTML = `<p class="pr-date">Цены посчитаны к <b>${prT(m && m.reach ? m.reach : calc)}</b>${m && m.reach || p.end_ask === "past" ? " — ближайшая достижимая дата" : p.end_default ? " — это предположение программы, поставьте свою дату" : ""}</p><div class="scroll"><table class="grid pr-grid"><thead><tr><th>Объём</th><th class="r">Остаток</th><th class="r" title="Штук в сутки сейчас → сколько нужно, чтобы успеть">Темп → нужно</th><th class="r">Цена сейчас</th><th class="r">Новая цена</th><th class="r" title="Штук в сутки по новой цене">Будет в сутки</th><th>Закончится</th><th>Почему</th><th></th></tr></thead><tbody>${p.items.map((i) => `<tr class="${i.late ? "pr-late" : ""}">
      <td class="full ttl"><b>${esc(i.variant)}</b>${mode(i) ? ` <span class="chip plain">${esc(mode(i))}</span>` : ""}${i.wide ? ' <span class="chip plain">большой шаг</span>' : ""}${i.noday ? ' <span class="chip plain">без суточного предела</span>' : ""}<div class="muted small">${esc(i.offer_id || i.id)}</div></td>
      <td class="r" data-l="Остаток">${fmt(i.stock)}</td>
      <td class="r" data-l="Темп → нужно">${plN(i.rate, 0)} → <b>${plN(i.need, 0)}</b></td>
      <td class="r" data-l="Цена сейчас">${fmt(i.price)} ₽</td>
      <td class="r pr-new" data-l="Новая цена"><b>${fmt(i.new)} ₽</b> <span class="pr-pct ${i.pct > 0 ? "up" : i.pct < 0 ? "down" : ""}">${i.pct ? `${i.pct > 0 ? "+" : "−"}${plN(Math.abs(i.pct), 0)}%` : "без изменений"}</span></td>
      <td class="r" data-l="Будет в сутки">${plN(i.forecast, 0)}</td>
      <td data-l="Закончится">${i.finish ? prT(i.finish) : "дольше 60 дн."}<div class="muted small">срок ${prT(i.end)}</div>${i.behind ? `<div class="small ${i.late ? "warn-text" : "muted"}">позже на ${i.late_h ? `${i.late_h} ч` : "60+ дн."}</div>` : ""}</td>
      <td class="full small" data-l="Почему">${esc(i.why)}${i.was ? `<div class="muted">При ${fmt(i.was.price)} ₽ уже стоял (до ${esc(i.was.at)}): ${plN(i.was.rate, 0)} в сутки, ${fmt(i.was.n)} заказов. Прогноз ${plN(i.forecast, 0)} — с учётом этого, модель давала ${plN(i.model, 0)}</div>` : ""}${i.late ? `<div class="warn-text">К сроку не успевает${i.finish ? `: при этой цене закончится около ${prT(i.finish)}` : ""}. ${i.finish ? `<button class="btn ghost sm" data-prmove="${esc(i.id)}">Перенести срок</button>` : ""}${i.lim === "step" && !i.wide ? `<button class="btn ghost sm" data-prwide="${esc(i.id)}">Разрешить шаг до −25%</button>` : ""}${i.lim === "day" ? `<button class="btn ghost sm" data-prnoday="${esc(i.id)}">Снять суточный предел</button>` : ""}</div>` : ""}</td>
      <td class="r"><button class="btn ghost sm icon-sm" data-predit="${esc(i.id)}" title="Настроить объём" aria-label="Настроить ${esc(i.variant)}">⚙</button></td></tr>`).join("")}</tbody></table></div>
    <div class="row"><button class="btn primary sm" id="prApply" ${p.old ? 'disabled title="Данные старше часа — сначала обновите"' : p.items.some((i) => i.new !== i.price) ? "" : `disabled title="${p.hold ? "Цены недавно меняли, ждём результата" : "Менять нечего"}"`}>Применить цены…</button><button class="btn soft sm" id="prCopy" ${p.stale ? 'disabled title="Остатки старше часа — расчёт предварительный"' : ""}>Скопировать новые цены</button><span class="muted small">Перед отправкой в Ozon покажем список «было → станет». Цены ставит программа «Характеристики Ozon», там же их можно откатить.</span></div>`;
  const vs = p.variants, prof = vs.length && vs.every((v) => v.profit != null);
  $("#prMore").classList.remove("hidden");
  const o3 = p.options || [];
  const optRow = (label, fn) => `<tr><td class="full">${label}</td>${o3.map((v) => `<td class="r" data-l="${esc(v.title)}">${fn(v)}</td>`).join("")}</tr>`;
  $("#prMore").innerHTML = `${o3.length ? `<div class="card-h"><div><h2>Варианты рядом</h2><p class="sub">Выручка — к моменту, когда останется ${fmt(t.keep)} шт. «Стоит ускорение» — насколько она меньше, чем без изменения цен</p></div></div>
    <div class="scroll"><table class="grid pr-opt"><thead><tr><th></th>${o3.map((v) => `<th class="r">${esc(v.title)}</th>`).join("")}</tr></thead><tbody>
    ${p.items.map((i) => optRow(`<b>${esc(i.variant)}</b>`, (v) => `${fmt(v.prices[i.id])} ₽`)).join("")}
    ${optRow("Останется " + fmt(t.keep) + " шт", (v) => v.at ? prT(v.at) : "дольше 60 дн.")}
    ${optRow("Выручка к этому моменту", (v) => `${fmt(v.revenue)} ₽`)}
    ${optRow(`Остаток на ${prT(p.end)}`, (v) => `${fmt(v.left_at_end)} шт`)}
    ${optRow("Стоит ускорение", (v) => v.cost == null ? "—" : v.cost >= 0 ? `${fmt(v.cost)} ₽ ради ${v.faster_h} ч` : `нет: выручка больше на ${fmt(-v.cost)} ₽`)}
    </tbody></table></div>` : ""}
    <div class="card-h"><div><h2>Если сдвинуть дату</h2><p class="sub">Сколько принесёт остаток партии при каждой дате${prof ? "" : `. ${p.no_cost?.length ? "Чтобы увидеть прибыль, впишите себестоимость в «Статистике Ozon»" : "Прибыль появится, когда будет известно, сколько остаётся от цены"}`}</p></div></div>
    <table class="grid"><thead><tr><th>Дата окончания</th><th class="r">Выручка</th>${prof ? '<th class="r">Прибыль</th>' : ""}<th class="r">Не успеет продаться</th></tr></thead><tbody>${vs.map((v) => `<tr><td class="full" data-l="Дата">${v.days ? (v.days < 0 ? "На день раньше" : "На день позже") : "<b>Как сейчас</b>"} <span class="muted">${prT(v.end)}</span></td><td class="r" data-l="Выручка">${fmt(v.revenue)} ₽</td>${prof ? `<td class="r" data-l="Прибыль">${fmt(v.profit)} ₽</td>` : ""}<td class="r" data-l="Не успеет">${fmt(v.left)} шт</td></tr>`).join("")}</tbody></table>
    ${p.check.length ? `<details class="changes"><summary>Насколько точен прогноз: ожидали и вышло на самом деле</summary><p class="muted small">Каждая строка — время между изменениями цен или скидки Ozon. Прогноз посчитан по данным до этого времени.</p>
      <table class="grid small"><thead><tr><th>Когда</th><th class="r">Прогноз, шт</th><th class="r">Заказали</th><th class="r">Разница</th><th>Потом изменились</th></tr></thead><tbody>${p.check.slice().reverse().map((c) => `<tr><td class="full" data-l="Когда">${prT(c.from)} – ${prT(c.to)}</td><td class="r" data-l="Прогноз">${fmt(c.exp)}</td><td class="r" data-l="Заказали">${fmt(c.fact)}</td><td class="r" data-l="Разница">${c.fact >= c.exp ? "+" : "−"}${Math.abs(Math.round((c.fact / c.exp - 1) * 100))}%</td><td data-l="Потом">${esc(c.then || "—")}</td></tr>`).join("")}</tbody></table></details>` : ""}`;
  $("#prEnd").onchange = (e) => prSet({ end: e.target.value });
  $("#prLeft").onchange = (e) => prSet({ leftover: e.target.value });
  $("#prG").onchange = (e) => prSet({ g: e.target.value });
  $("#prMin").onchange = (e) => prSet({ min_profit: e.target.value });
  if ($("#prKeep")) $("#prKeep").onclick = () => prSet({ end: calc.replace(" ", "T") });
  if ($("#prBack")) $("#prBack").onchange = (e) => prSet({ back: e.target.value, ...(e.target.value !== "" ? { use_back: true } : {}) });
  if ($("#prUseBack")) $("#prUseBack").onchange = (e) => prSet({ use_back: e.target.checked });
  $$("[data-prh]").forEach((b) => (b.onclick = (e) => { e.preventDefault(); prSet({ end: prShift(calc, +b.dataset.prh) }); }));
  $$("[data-prmove]").forEach((b) => (b.onclick = () => { const i = p.items.find((x) => x.id === b.dataset.prmove); prSet({ items: { [i.id]: { mode: "own", end: i.finish } } }); }));
  $$("[data-prwide]").forEach((b) => (b.onclick = () => prSet({ items: { [b.dataset.prwide]: { wide: true } } })));
  $$("[data-prnoday]").forEach((b) => (b.onclick = () => prSet({ items: { [b.dataset.prnoday]: { noday: true } } })));
  if ($("#prNow")) $("#prNow").onclick = () => prSet({ nowait: true });
  if ($("#prReach")) $("#prReach").onclick = () => prSet({ end: m.reach.replace(" ", "T") });
  $$("[data-predit]").forEach((b) => (b.onclick = () => prEdit(p.items.find((x) => x.id === b.dataset.predit))));
  $("#prApply").onclick = prApply;
  $("#prCopy").onclick = async () => {
    const txt = p.items.map((i) => `${i.offer_id || i.id}\t${i.new}`).join("\n");
    try { await navigator.clipboard.writeText(txt); toast("Скопировано: артикул и новая цена"); } catch (e) { confirmBox(`<h3>Новые цены</h3><textarea rows="8" style="width:100%">${esc(txt)}</textarea>`, "Закрыть", true); }
  };
}
// «Применить»: сначала список «было → станет» с галочками, потом отправка через «Характеристики» и итог по каждому
async function prApply() {
  if (PR_BUSY) return toast("Подождите: идёт расчёт", true);
  const shop = APP.shop, seq = PR_SEQ, key = PRC.key, demo = PRC.demo, list = PRC.plan.items.filter((i) => i.new !== i.price);
  const box = confirmBox(`<h3>Изменить цены в Ozon?</h3>
    <table class="grid small pr-ap"><thead><tr><th>Объём</th><th class="r">Было</th><th class="r">Станет</th></tr></thead><tbody>${list.map((i) => `<tr>
      <td class="full"><label class="pr-apl"><input type="checkbox" data-prap="${esc(i.id)}" checked><span><b>${esc(i.variant)}</b> <span class="muted small">${esc(i.offer_id || i.id)}</span></span></label></td><td class="r" data-l="Было">${fmt(i.price)} ₽</td>
      <td class="r" data-l="Станет"><b>${fmt(i.new)} ₽</b> <span class="pr-pct ${i.pct > 0 ? "up" : "down"}">${i.pct > 0 ? "+" : "−"}${plN(Math.abs(i.pct), 0)}%</span></td></tr>`).join("")}</tbody></table>
    ${PRC.plan.warnings.length ? `<div class="banner warn">${PRC.plan.warnings.map((x) => `<div>${esc(x)}</div>`).join("")}</div>` : ""}
    <p class="muted small">${demo ? "Демо-магазин: в Ozon ничего не отправляется." : "Меняются только отмеченные. Если цена в Ozon уже другая, этот товар не изменится."}</p>`, "Изменить цены");
  if (!await box) return;
  const items = $$("[data-prap]").filter((x) => x.checked).map((x) => list.find((i) => i.id === x.dataset.prap)).map((i) => ({ id: i.id, from: i.price, to: i.new }));
  if (!items.length) return toast("Ничего не отмечено", true);
  if (APP.shop !== shop || PR_SEQ !== seq || PR_BUSY) return toast("Страница обновилась — проверьте цены и нажмите ещё раз", true);
  PR_BUSY = true; $("#prApply").disabled = $("#prFresh").disabled = true;
  const name = (sku) => list.find((i) => i.id === sku)?.variant || sku;
  const ST_T = { ok: "изменена", failed: "не изменена", skipped: "пропущена", pending: "ещё не видна" };
  let html;
  try {
    const r = await apiJob("/api/prices/apply", { key, items }, "Меняю цены в Озоне");
    html = `<h3>${r.demo ? "Демо: в Ozon ничего не отправлено" : `Цена изменена у ${r.ok} из ${r.total}`}</h3><table class="grid small"><thead><tr><th>Объём</th><th class="r">Цена</th><th>Итог</th></tr></thead><tbody>${r.items.map((x) => `<tr>
      <td class="full"><b>${esc(name(x.sku))}</b></td><td class="r" data-l="Цена">${fmt(x.from)} → ${fmt(x.to)} ₽</td><td data-l="Итог"><span class="${x.status === "ok" && !x.error ? "" : "warn-text"}">${ST_T[x.status] || esc(x.status)}${x.error ? ": " + esc(x.error) : ""}</span></td></tr>`).join("")}</tbody></table>`;
  } catch (e) { html = `<h3>Цены не применены до конца</h3><p>${esc(e.message)}</p>`; }
  if (seq === PR_SEQ) { PR_BUSY = false; $("#prFresh").disabled = false; if (APP.shop === shop) loadPrices(key, true); }
  confirmBox(html, "Понятно", true);
}
function prShift(t, h) {
  const d = new Date(t.replace(" ", "T") + ":00Z"); d.setUTCHours(d.getUTCHours() + h);     // время — московское, без пояса браузера
  return d.toISOString().slice(0, 16);
}
async function prEdit(i) {
  const s = i.set || {};
  const v = (x) => esc(x ?? "");
  const box = confirmBox(`<h3>${esc(i.variant)}</h3><div class="form2 pr-edit">
    <label class="fld">Дата окончания<select id="peMode">${[["batch", "Как у партии"], ["offset", "Сдвиг от партии"], ["own", "Своя дата"], ["fixed", "Цену не менять"]].map(([k, l]) => `<option value="${k}" ${i.mode === k ? "selected" : ""}>${l}</option>`).join("")}</select></label>
    <label class="fld" data-pe="offset">Сдвиг, часов (24 — на день позже)<input id="peOff" type="number" step="1" value="${v(s.offset_h ?? 24)}"></label>
    <label class="fld" data-pe="own">Своя дата<input id="peEnd" type="datetime-local" value="${v((s.end || i.end).replace(" ", "T"))}"></label>
    <label class="fld">Можно оставить, шт<input id="peLeft" type="number" min="0" placeholder="доля от партии" value="${v(s.leftover)}"></label>
    <label class="fld">Цена не ниже, ₽<input id="peMin" type="number" min="0" value="${v(s.pmin)}"></label>
    <label class="fld">Цена не выше, ₽<input id="peMax" type="number" min="0" placeholder="${i.limit ? "предел акции " + fmt(i.limit.max) : ""}" value="${v(s.pmax)}"></label>
    <label class="fld">Себестоимость, ₽<input id="peCost" type="number" min="0" placeholder="${i.cost && !s.cost ? `${fmt(i.cost)} — ${esc(i.cost_src)}` : ""}" value="${v(s.cost)}"></label>
    <label class="switch self-end"><input type="checkbox" id="peWide" ${i.wide ? "checked" : ""}><span class="sw"></span>Разрешить шаг до −25% / +20%</label>
    <label class="switch self-end"><input type="checkbox" id="peNoDay" ${i.noday ? "checked" : ""}><span class="sw"></span>Без суточного предела цены</label></div>`, "Сохранить");
  const sync = () => $$("[data-pe]").forEach((x) => x.classList.toggle("hidden", x.dataset.pe !== $("#peMode").value));
  $("#peMode").onchange = sync; sync();
  if (!await box) return;
  const m = $("#peMode").value, set = { mode: m, leftover: $("#peLeft").value, pmin: $("#peMin").value, pmax: $("#peMax").value, cost: $("#peCost").value, wide: $("#peWide").checked, noday: $("#peNoDay").checked };
  if (m === "offset") set.offset_h = $("#peOff").value;
  if (m === "own") set.end = $("#peEnd").value;
  prSet({ items: { [i.id]: set } });
}

/* ---------------- Планирование ---------------- */
let PLN = null;                                   // последний расчёт «Планирования»
const PL_ST = { red: "🔴", yellow: "🟡", green: "🟢" };
const plD = (d) => (d ? dmy(d).slice(0, 5) : "—");
const plN = (v, k = 1) => (v == null ? "—" : String(Math.round(v * 10 ** k) / 10 ** k).replace(".", ","));
const plDiff = (a, b) => Math.round((new Date(b) - new Date(a)) / 864e5);
let PL_POLL = null;
// расчёт идёт в фоне (сам 2 раза в день или «Пересчитать»): сохранённый результат + полоса прогресса
async function loadPlan(force) {
  clearTimeout(PL_POLL);
  let r;
  try {
    if (force) await api("/api/plan/run", {});
    r = await api("/api/plan/overview", {});
  } catch (e) { $("#plInfo").innerHTML = `<div class="banner err">${esc(e.message)}</div>`; return; }
  PLN = r.plan ? { ...r.plan, job: r.job } : null;
  plProgress(r.job, !!r.plan);
  if (PLN) renderPlan();
  else { ["#plBatches", "#plProducts", "#plKpi", "#plTodo", "#plLines", "#plTop", "#plTable", "#plInfo", "#plHid"].forEach((x) => ($(x).innerHTML = "")); ["#plLinesCard", "#plTopCard", "#plHidCard"].forEach((x) => $(x).classList.add("hidden")); }
  if (r.job.running) plWatch(r.job.started);
}
function plWatch(started) {
  PL_POLL = setTimeout(async () => {
    if (!$("#tab-plan") || $("#tab-plan").classList.contains("hidden")) return;   // ушли с вкладки — вернутся и запустят
    let r;
    try { r = await api("/api/plan/status", {}); } catch (e) { return plWatch(started); }
    if (r.job.running) { plProgress(r.job, !!PLN); return plWatch(started); }
    if (r.job.error) toast(r.job.error, true);
    loadPlan(false);
  }, 1000);
}
function plProgress(job, have) {
  const when = PLN && PLN.computed_at ? `Посчитано ${dmy(PLN.computed_at.slice(0, 10)).slice(0, 5)} в ${PLN.computed_at.slice(11, 16)}${PLN.same ? " (данные с прошлого расчёта не менялись — взят он)" : ""}` : "Ещё не считалось";
  const auto = `сам считает в ${(job.times || []).join(" и ")} по Москве`;
  $("#plRefresh").disabled = !!job.running;
  $("#plStatus").innerHTML = job.running
    ? pgHtml({ title: "Считаю планирование", text: `по «Статистике Ozon»${job.what ? " — " + job.what : ""}`, pct: job.done || null, elapsed: job.elapsed }) + (have ? `<div class="muted small">Пока показан прошлый расчёт. ${when}.</div>` : "")
    : `<span class="muted small">${when}; ${auto}.</span>`;
}
$("#plRefresh").onclick = () => loadPlan(true);
function plItems() {
  const out = [];
  for (const s of PLN.shops) for (const it of s.items) out.push([it, s]);
  out.sort((a, b) => (a[0].order_by || "9999").localeCompare(b[0].order_by || "9999") || ({ red: 0, yellow: 1, green: 2 }[a[0].status] - { red: 0, yellow: 1, green: 2 }[b[0].status]));
  return out;
}
function plInbTxt(x) {
  if (x.src === "ozon") return `заявка ${esc(x.number || "")} · ${esc(x.what || "")}: приезд ${x.date ? plD(x.date) : "дата неизвестна"}, ${fmt(x.qty)} шт`;
  if (x.src === "app") return `заявка этой программы${x.what ? ` · ${esc(x.what)}` : ""}: сдача ${plD(x.date)}, ${fmt(x.qty)} шт`;
  return `в пути / в заявках${x.what ? ` · ${esc(x.what)}` : ""}: ${fmt(x.qty)} шт, дата неизвестна`;
}
function plNextTxt(it, short = true) {
  const a = [];
  if (it.next) a.push(`<div><b>${it.kind === "batch" ? "след. партия" : "след. поставка"}</b> ${plD(it.next.date)}${it.next.qty ? `, ${fmt(it.next.qty)} шт` : ""}${it.next.note ? ` <span class="muted">${esc(it.next.note)}</span>` : ""}${it.next.src === "created" ? ' <span class="chip plain" title="Карточки следующей партии уже созданы — дата приезда по заявке Озона">создана</span>' : ""}${it.next.in_ozon ? ` <span class="chip ok" title="Заявка ${esc(it.next.in_ozon.number)}: ${fmt(it.next.in_ozon.qty)} шт, приезд ${plD(it.next.in_ozon.date)} — второй раз не считается">появилась в Озоне</span>` : ""}</div>`);
  const inb = it.inbound || [];
  const show = short ? inb.slice(0, 3) : inb;
  for (const x of show) a.push(`<div class="small ${x.src === "snapshot" ? "muted" : ""}">${plInbTxt(x)}</div>`);
  if (short && inb.length > 3) a.push(`<div class="small muted">… ещё ${inb.length - 3}</div>`);
  return a.join("") || '<span class="muted">—</span>';
}
const PL_SLOW = 180;
function plOb(it) { return it.order_now ? "сейчас" : it.slow ? "—" : plD(it.order_by); }
function plLeft(it) {
  if (it.slow) return `<b>больше ${PL_SLOW} дн.</b>`;
  const all = it.days_all != null && Math.abs(it.days_all - it.days_left) >= 0.5 ? `<div class="muted small" title="Весь остаток / весь спрос — для справки: лишнее в одних кластерах не закрывает другие">весь остаток — ${plN(it.days_all)} дн.</div>` : "";
  const f = it.fact ? `<div class="warn-text small" title="Цена недавно менялась, а продаётся заметно иначе, чем по расчёту">по факту 3 дн. — до ${plD(it.fact.runout)}</div>` : "";
  return `<b>${it.days_left == null ? "—" : plN(it.days_left) + " дн."}</b><div class="muted small">до ${plD(it.runout)}</div>${all}${f}`;
}
const plVis = (it) => !it.tail_of;
const PL_DAYS = 42, PL_LINE_DAYS = 21;
const plCap = (t) => (!t ? "" : t.length <= 3 ? t.toUpperCase() : t[0].toUpperCase() + t.slice(1));
const PL_NAMES = { pb: "Повербанки", micro: "SD-карты", usb: "Флешки" };

// У каждой позиции своя шкала. history — складские остатки, а не заказы.
function plSalesBars(it) {
  const days = ((it.kind === "batch" ? it.actual : it.sales_days) || []).slice(-14);
  if (!days.length) return '<small>Нет истории по дням</small>';
  const peak = Math.max(1, ...days);
  const bars = days.map((v, i) => {
    const date = new Date(PLN.today);
    date.setUTCDate(date.getUTCDate() - days.length + i);
    const label = plD(date.toISOString().slice(0, 10)) + " · " + fmt(v) + " шт";
    return `<span title="${esc(label)}"><i style="height:${v / peak * 100}%"></i></span>`;
  });
  return `<div class="pace-bars" role="img" aria-label="Заказы за ${days.length} дн. по дням: ${days.join(", ")}">${bars.join("")}</div>`;
}

function plBatchSignal(it, delta, rules) {
  const threshold = rules?.plan_next_batch_pct ?? 75;
  const empty = it.stock.now <= 0;
  const ending = !it.slow && it.days_left != null && it.days_left <= 3;
  const supply = empty ? "Нет на складе" : ending ? "Партия заканчивается"
    : it.sold_pct >= threshold ? "Достигнут порог " + threshold + "%" : "";
  const limited = empty || ending || it.volumes?.some(v => v.sinks || v.now === 0);
  const trend = it.age < 3 ? "Мало данных" : it.sales.d3 === 0 ? "Нет продаж за 3 дня"
    : delta <= -20 ? "Темп снизился" : it.slow ? "Низкий темп" : "";
  const info = [supply, trend, limited && "Остаток может ограничивать продажи"].filter(Boolean);
  return `<div class="pace-signal"><span>Продано ${plN(it.sold_pct)}% партии</span>
    ${info.length ? `<strong>${info.join(" · ")}</strong>` : ""}</div>`;
}
function plPace(it, shop) {
  const { d3, d7, calc } = it.sales;
  const batch = it.kind === "batch";
  const young = batch && it.age < 7;
  const delta = !young && !(it.sales_days?.length < 7) && d7 > 0 && d3 != null ? Math.round((d3 / d7 - 1) * 100) : null;
  const change = young ? "Меньше недели" : delta == null ? "—" : (delta > 0 ? "+" : "") + delta + "%";
  const name = batch ? PL_NAMES[it.line] || it.line_title : it.title;
  const sub = [batch ? it.title + " · день " + it.day : it.offer_id, PLN.shops.length > 1 && shop.profile].filter(Boolean).join(" · ");
  const note = it.gap ? "Разрыв " + it.gap + " дн." : it.next ? "Приезд " + plD(it.next.date)
    : it.order_now || (it.order_by && it.order_by <= PLN.today && !it.slow) ? "Отправить сейчас"
    : it.order_by && !it.slow ? "Отправить до " + plOb(it) : "Срок не задан";
  const left = it.slow ? "> " + PL_SLOW + " дн." : it.days_left == null ? "—" : plN(it.days_left) + " дн.";
  const metric = (label, value) => `<span class="pace-stat"><small>${label}</small><strong>${value}</strong></span>`;
  return `<div class="pace-item" data-plk="${esc(it.key)}" data-plp="${esc(shop.profile_id)}">
    <div class="pace-name"><button type="button">${esc(name)}</button>${plHideBtn(it, shop)}
      <small>${esc(sub)}</small></div>
    <div class="pace-main"><span><b>${plN(d3)}</b> шт/д · ${batch && it.age < 3 ? "со старта" : "3 дня"}</span>
      <span class="pace-diff" title="Средний темп за 3 дня относительно среднего за 7 дней">${change}</span>
      ${plSalesBars(it)}</div>
    <div class="pace-values">${metric(young ? "Со старта" : "7 дней", plN(d7))}${metric("Прогноз", plN(calc))}${metric("В плане, шт", fmt(it.stock.now) + (it.stock.way ? `<small>+${fmt(it.stock.way)} в пути</small>` : ""))}${metric("Хватит", left)}</div>
    ${batch ? plBatchSignal(it, delta, shop.rules) : ""}
    <div class="pace-note pace-${it.status}" title="${esc(it.why)}">${esc(note)}</div>
  </div>`;
}
function plPaceList(rows, batch) {
  return `<div class="pace ${batch ? "pace-lines" : "pace-products"}">${rows.map(([it, s]) => plPace(it, s)).join("")}</div>`;
}
function plSortProducts(cards, sort) {
  const rank = { red: 0, yellow: 1, green: 2 };
  return cards.slice().sort(([a], [b]) =>
    (sort === "pace" ? (b.sales.d3 ?? -1) - (a.sales.d3 ?? -1) : 0)
    || (rank[a.status] ?? 3) - (rank[b.status] ?? 3)
    || (a.days_left ?? 1e9) - (b.days_left ?? 1e9) || a.title.localeCompare(b.title));
}
$("#plSort").onchange = () => {
  if (!PLN) return;
  const cards = plItems().filter(([it]) => plVis(it) && it.kind !== "batch");
  plDrawProducts(plSortProducts(cards, $("#plSort").value));
};
function plDrawProducts(tr) {
  $("#plProducts").innerHTML = plPaceList(tr, false);
  $("#plTop").innerHTML = `<div class="pl-tl">${plAxisRow()}${tr.map(([it, s]) => plTopRow(it, s)).join("")}</div>${plLegend(false)}`;
}
function renderPlan() {
  if (!PLN) return;
  const shops = PLN.shops;
  const noSup = shops.filter((s) => !s.error && s.supply_orders === false);
  $("#plInfo").innerHTML = (noSup.length ? `<div class="banner" style="margin:0 0 8px">Обновите «Статистику Ozon» до 1.9 — будут даты прибытия поставок и срок доставки по кластерам (сейчас «в пути» — без даты, срок — ${esc((noSup[0].rules || {}).lead_time_days ?? 7)} дн. из настроек)${shops.length > 1 ? `: ${noSup.map((s) => esc(s.profile)).join(", ")}` : ""}.</div>` : "") + shops.map((s) => s.error ? `<div class="banner warn" style="margin:0 0 8px">${esc(s.profile)}: ${esc(s.error)}</div>`
    : `<div>${esc(s.profile)} («Статистика Ozon»: ${esc(s.shop)}): остатки на ${esc(dmy(s.stock_date) || "—")}${(s.warnings || []).map((w) => ` · <span class="warn-text">${esc(w)}</span>`).join("")}</div>`).join("");
  const all = plItems(), rows = all.filter(([it]) => plVis(it));
  const lines = rows.filter(([it]) => it.kind === "batch"), cards = rows.filter(([it]) => it.kind !== "batch");
  // плитки
  const n = (st) => rows.filter(([it]) => it.status === st).length;
  const way = rows.reduce((a, [it]) => a + (it.inbound || []).filter((x) => x.date && x.date >= PLN.today).length + (it.next && it.next.date >= PLN.today ? 1 : 0), 0);
  const warnD = (shops[0] && shops[0].rules || {}).plan_warn_days ?? 7;
  $("#plKpi").innerHTML = rows.length ? [
    ["red", n("red"), "срочно", "уже поздно, разрыв или товара нет"],
    ["yellow", n("yellow"), "скоро решать", `отправить в ближайшие ${warnD} дн.`],
    ["green", n("green"), "в порядке", "запаса хватает"],
    ["way", way, "едет поставок", "заявки с датой приезда и записанные вручную"],
  ].map(([c, v, t, h]) => `<div class="pl-k pl-k-${c}" title="${esc(h)}"><b>${v}</b><span>${c === "way" ? "🚚" : PL_ST[c]} ${t}</span></div>`).join("") : "";
  const todo = PLN.todo || [];
  $("#plTodo").innerHTML = todo.length ? plTodoHtml(todo)
    : (rows.length ? `<div class="banner" style="margin:12px 0 0">🟢 Срочного ничего: у всех товаров «Отправить до» дальше чем через ${esc(warnD)} дн.</div>` : "");
  // линейки
  const lns = shops.flatMap((s) => (s.lines || []).map((l) => [l, s]));
  $("#plLinesCard").classList.toggle("hidden", !lns.length);
  $("#plBatches").innerHTML = plPaceList(lines, true);
  if (!lines.length || lns.some(([l]) => !l.current)) $("#plLinesBox").open = true;
  PL_N = PL_LINE_DAYS;
  $("#plLines").innerHTML = lns.length ? `<div class="pl-lines">${lns.map(([l, s]) => { const it = l.current && s.items.find((x) => x.key === l.current); const line = { ...l, title: PL_NAMES[l.key] || l.title }; return it ? plLineCard(it, s, line) : plLineEmpty(line, s); }).join("")}</div>${plLegend(true)}` : "";
  PL_N = PL_DAYS;
  // топ товаров
  const R = (shops.find((s) => !s.error) || {}).rules || {};
  $("#plTopH").textContent = "Товары";
  const TP = (shops.find((s) => !s.error) || {}).top || {};
  const tn = R.plan_top_count ?? TP.n ?? 10, td = R.plan_top_days ?? TP.days ?? 30;
  $("#plTopSub").textContent = `Отмеченные «В планировании» (Настройки → Товары)${tn ? ` и ${tn} самых продаваемых за ${td} дн. вне линеек — без карт памяти, флешек и повербанков` : ""}. Везде в планировании — только товары, принятые на склад Озона за ${R.plan_supply_months ?? 2} мес.${shops[0] && shops[0].supply_cut ? ` (с ${dmy(shops[0].supply_cut)})` : ""}. Полоса — сколько товара останется по дням (прогноз).`;
  plRenderHidden(shops);
  const tr = plSortProducts(cards, $("#plSort").value);
  const anyShop = shops.some((s) => !s.error);
  $("#plTopCard").classList.toggle("hidden", !tr.length && !anyShop);
  const why = !tn ? "в Настройках → Планирование стоит 0 самых продаваемых и ничего не отмечено «В планировании»"
    : !TP.sold ? `за ${td} дн. нет продаж товаров вне линеек`
    : [TP.kinds ? `${TP.kinds} — карты, флешки или повербанки` : "", TP.hidden ? `${TP.hidden} — в «Скрыто из планирования»` : ""].filter(Boolean).join(", ") || "у них нет ни продаж, ни остатка";
  $("#plSort").disabled = !tr.length;
  $("#plStockBox").hidden = !tr.length;
  if (tr.length) plDrawProducts(tr);
  else {
    $("#plTop").innerHTML = "";
    $("#plProducts").innerHTML = `<p class="muted">Нет товаров вне линеек: ${esc(why)}.</p>`;
  }
  // таблица (все видимые; скрытые — по кнопке выше)
  const trows = rows;
  $("#plTable").innerHTML = trows.length ? `<div class="scroll"><table class="grid pl-grid"><thead><tr><th></th><th>Товар</th><th class="r">Остаток, шт</th><th class="r" title="Факт за 3 и 7 дней и расчётный (как в «По спросу» / по кривой партии)">Продаётся, шт/д</th><th class="r">Хватит</th><th>Первым кончится</th><th>Партия</th><th>Что едет</th><th>Отправить до</th></tr></thead><tbody>${trows.map(([it, s]) => {
    const b = it.kind === "batch";
    return `<tr class="pl-row pl-${it.status}" data-plk="${esc(it.key)}" data-plp="${esc(s.profile_id)}" title="${esc(it.why || "")}">
      <td data-l="Статус">${PL_ST[it.status]}</td>
      <td class="full ttl"><b>${esc(b && it.line_title ? it.line_title + " · " + it.title : it.title)}</b> <span class="chip plain">${b ? `партия · д${it.day}` : "товар"}</span>${PLN.shops.length > 1 ? ` <span class="muted small">${esc(s.profile)}</span>` : ""}<div class="muted small">${esc(it.name !== it.title ? it.name : "")}</div>${plMeta(it)} ${plHideBtn(it, s)}</td>
      <td class="r" data-l="Остаток, шт"><b>${fmt(it.stock.now)}</b><div class="muted small">${it.stock.way ? `+${fmt(it.stock.way)} в пути` : ""}${it.stock.ret ? ` +${fmt(it.stock.ret)} возвр.` : ""}</div></td>
      <td class="r" data-l="Продаётся, шт/д"><b>${plN(it.sales.calc, 0)}</b><div class="muted small">3 дн. ${plN(it.sales.d3, 0)} · 7 дн. ${plN(it.sales.d7, 0)}</div></td>
      <td class="r" data-l="Хватит">${plLeft(it)}</td>
      <td data-l="Первым кончится">${it.first ? `${esc(it.first.what)} <span class="muted small">${plD(it.first.date)}</span>` : "—"}</td>
      <td data-l="Партия">${b ? `продано ${plN(it.sold_pct, 0)}%<div class="muted small">${[70, 80, 90].map((p) => `${p}% ${it.pct_dates[p] ? plD(it.pct_dates[p]) : "✓"}`).join(" · ")}</div>` : '<span class="muted">—</span>'}</td>
      <td data-l="Что едет">${plNextTxt(it)}${it.gap ? `<div class="err-text small"><b>разрыв ${it.gap} дн.</b>${it.lost ? ` ≈ ${fmt(it.lost.units)} шт${it.lost.rub ? ` / ${fmt(it.lost.rub)} ₽` : ""}` : ""}</div>` : ""}</td>
      <td data-l="Отправить до"><b>${plOb(it)}</b>${it.arrive && !it.slow ? ` <span class="muted small">→ приедет ${plD(it.arrive)}</span>` : ""}${it.pct_note ? ` <span class="muted small">${esc(it.pct_note)}</span>` : ""} <span class="muted small" title="Срок поставки: от «принято на точке отгрузки» до появления в продаже (медиана за 60 дн., ≥ 3 поставки; у партии — когда в продаже plan_lead_arrive_pct (80) % штук; карты и флешки — среднее по всем магазинам). Без этих данных — от создания заявки до приёмки, иначе lead_time_days">${it.lead ? `срок ${plN(it.lead.days)} дн. (${esc(it.lead.src)})` : ""}</span><div class="small ${it.status === "red" ? "err-text" : it.status === "yellow" ? "warn-text" : "muted"}">${esc(it.why || "")}</div>${it.suggest && it.suggest.qty ? `<div class="muted small" title="${b ? "Размер следующей партии по образцам («Новая партия»)" : "Чтобы после прихода в каждом кластере хватило на столько дней («По спросу»)"}">≈ ${fmt(it.suggest.qty)} шт на ${it.suggest.days} дн.</div>` : ""}</td></tr>`;
  }).join("")}</tbody></table></div><p class="muted small">Нажмите на строку — график, кластеры / объёмы, ручной ввод следующей поставки.</p>`
    : (shops.some((s) => s.error) ? "" : '<p class="muted">Нет товаров с остатком или продажами за 14 дней.</p>');
}
// день → % ширины шкалы (0 — сегодня, PL_DAYS — конец)
let PL_N = PL_DAYS;                               // дней на шкале: у линеек короче (партия ~2 недели)
const plX = (d) => Math.max(0, Math.min(100, plDiff(PLN.today, d) / PL_N * 100));
const plIn = (d) => d && plDiff(PLN.today, d) >= 0 && plDiff(PLN.today, d) <= PL_N;
// шкала остатка: площадь прогноза, разрыв, после прихода; отметки ◆ отправить, ▲ приезд, ★ % партии
function plTrack(it, s) {
  const st = it.status, col = { red: "var(--err)", yellow: "var(--warn)", green: "var(--ok)" }[st];
  const fc = it.forecast || [], top = Math.max(1, it.stock.total, ...fc.map((p) => p[1]));
  let area = "";
  if (it.slow) area = `<rect x="0" y="8" width="100" height="22" fill="${col}" opacity=".18"/>`;
  else if (fc.length) {
    const pts = fc.filter((p) => plDiff(PLN.today, p[0]) <= PL_N).map((p) => [plX(p[0]), 30 - p[1] / top * 26]);
    if (pts.length) area = `<polygon points="0,30 ${pts.map((p) => p.join(",")).join(" ")} ${pts[pts.length - 1][0]},30" fill="${col}" opacity=".22"/><polyline points="${pts.map((p) => p.join(",")).join(" ")}" fill="none" stroke="${col}" stroke-width="1.5" vector-effect="non-scaling-stroke"/>`;
  }
  const ro = it.runout_all || it.runout, nx = it.next && it.next.date;
  let bands = "";
  if (it.gap && it.runout && nx) bands += `<rect x="${plX(it.runout)}" y="0" width="${Math.max(0.6, plX(nx) - plX(it.runout))}" height="30" fill="url(#plHatch)"/>`;
  else if (!it.slow && it.runout && !nx && plIn(it.runout)) bands += `<rect x="${plX(it.runout)}" y="22" width="${100 - plX(it.runout)}" height="8" fill="var(--err)" opacity=".12"/>`;
  if (nx && !it.gap && plDiff(PLN.today, nx) <= PL_N) bands += `<rect x="${plX(nx)}" y="4" width="${100 - plX(nx)}" height="26" fill="var(--ok)" opacity=".12"/>`;
  const mk = [];
  const add = (d, cls, sym, tip) => { if (plIn(d)) mk.push(`<span class="pl-mk ${cls}" style="left:${plX(d)}%" title="${esc(tip)}">${sym}</span>`); };
  if (!it.slow && it.order_by) add(it.order_by, "ob " + st, "◆", `${it.order_now ? "Отправить сейчас" : "Отправить до " + dmy(it.order_by)}`);
  if (!it.slow && it.arrive && !nx) add(it.arrive, "arr", "▲", `Если отправить вовремя — приедет ≈ ${dmy(it.arrive)}`);
  if (nx) add(nx, "nx", "▲", `${it.kind === "batch" ? "Следующая партия" : "Поставка"} ${dmy(nx)}${it.next.qty ? ", " + fmt(it.next.qty) + " шт" : ""}${it.next.note ? " — " + it.next.note : ""}`);
  for (const x of it.inbound || []) if (x.date && x.date !== nx) add(x.date, "in", "▲", `${x.src === "app" ? "Заявка этой программы" : "Заявка " + (x.number || "")}: ${dmy(x.date)}, ${fmt(x.qty)} шт`);
  if (it.kind === "batch") { const pc = (s.rules || {}).plan_next_batch_pct || 75; add(it.pct_dates[pc], "pc", "★", `${pc}% партии продано ≈ ${dmy(it.pct_dates[pc])}`); }
  if (!it.slow && it.runout && plIn(it.runout)) mk.push(`<span class="pl-mk end" style="left:${plX(it.runout)}%" title="Кончится ${esc(dmy(it.runout))}"></span>`);
  return `<div class="pl-track" title="${esc(it.why || "")}"><svg viewBox="0 0 100 30" preserveAspectRatio="none"><defs><pattern id="plHatch" width="2" height="4" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="1" height="4" fill="var(--err)" opacity=".45"/></pattern></defs>${plWeekends()}${bands}${area}</svg>${mk.join("")}</div>`;
}
function plWeekends() {
  let r = "";
  for (let i = 0; i <= PL_N; i++) { const d = new Date(PLN.today); d.setDate(d.getDate() + i); if (d.getDay() % 6 === 0) r += `<rect x="${i / PL_N * 100}" y="0" width="${100 / PL_N}" height="30" fill="#000" opacity=".025"/>`; }
  return r;
}
function plAxis() {
  const t = [];
  const step = PL_N > 28 ? 7 : 3;
  for (let i = 0; i <= PL_N; i++) {
    const d = new Date(PLN.today); d.setDate(d.getDate() + i);
    if (i === 0 || (i >= PL_N * 0.17 && i <= PL_N * 0.95 && (step === 7 ? d.getDay() === 1 : i % step === 0))) t.push(`<span style="left:${i / PL_N * 100}%">${i === 0 ? "сегодня" : dmy(ymd(d)).slice(0, 5)}</span>`);
  }
  return `<div class="pl-axis">${t.join("")}</div>`;
}
const plAxisRow = () => `<div class="pl-trow pl-trow-h"><div></div>${plAxis()}<div></div></div>`;
function plLegend(batch) {
  return `<p class="muted small pl-legend"><span class="pl-sw"></span> остаток по дням (прогноз) · <b class="pl-l-ob">◆</b> отправить до · <b class="pl-l-arr">△</b> приедет, если отправить вовремя · <b class="pl-l-nx">▲</b> приезд ${batch ? "следующей партии" : "поставки"} / заявки${batch ? " · <b class=\"pl-l-pc\">★</b> пора запускать следующую партию" : ""} · <span class="pl-sw gap"></span> разрыв — товара нет. Шкала — ${batch ? `${PL_LINE_DAYS / 7} недели` : `${PL_DAYS / 7} недель`} от сегодня, нажмите — подробности.</p>`;
}
function plLineEmpty(l, s) {
  const cn = l.created_next;
  return `<div class="pl-line pl-empty"><div class="pl-line-h"><span class="pl-name">${esc(l.title)}</span><span class="chip plain">${esc(l.what)}</span></div>
    <div class="pl-say">Сейчас в продаже партии нет${cn ? ` — следующая <b>${esc(cn.group)}</b> создана${cn.now + cn.way ? `: ${fmt(cn.now)} шт на складах, ${fmt(cn.way)} в пути` : ", товара ещё нет"}${cn.date ? `, приезд <b>${plD(cn.date)}</b>` : ""}` : ""}.</div>
    ${l.last_gone ? `<div class="muted small">Последняя партия <b>${esc(l.last_gone.group)}</b>${l.last_gone.last ? ` (продажи ${plD(l.last_gone.first)} – ${plD(l.last_gone.last)}${l.last_gone.units ? `, продано ${fmt(l.last_gone.units)} шт` : ""})` : ""} не в планировании: ${esc(l.last_gone.why)}.</div>` : ""}
    ${plTails(l.tails, s)}<div class="muted small">Групп в линейке: ${l.groups} — Настройки → Планирование → «Линейки».</div></div>`;
}
function plTails(tails, s) {
  if (!(tails || []).length) return "";
  const tot = tails.reduce((a, x) => a + x.total, 0);
  return `<details class="pl-tails small"><summary>Остатки старых партий: <b>${fmt(tot)} шт</b> <span class="muted">(${tails.length})</span></summary><div class="muted">${tails.map((x) => `<a class="link" data-plk="${esc(x.key)}" data-plp="${esc(s.profile_id)}">${esc(x.group)}</a> — ${fmt(x.total)} шт${x.way ? ` (в пути ${fmt(x.way)})` : ""}`).join(" · ")}</div></details>`;
}
// «19.12 16:38» из «2026-12-19 16:38»
function plHm(t) { return t ? `${dmy(t.slice(0, 10)).slice(0, 5)} ${t.slice(11, 16)}` : ""; }
// по какое время данные и как посчитан прогноз партии (5.1.0)
function plDataLine(it) {
  const a = it.data_at || {};
  const parts = [];
  if (a.orders) parts.push(`заказы до ${plHm(a.orders)}`);
  if (a.stock) parts.push(`остатки на ${plHm(a.stock)}`);
  if (it.forecast_how) parts.push(`прогноз ${esc(it.forecast_how)}`);
  return parts.length ? `<div class="muted small pl-data" title="Когда «Статистика Ozon» загрузила заказы и снимок остатков. «Продано» — по заказам до этого времени.">${parts.join(" · ")}</div>` : "";
}
function plLineCard(it, s, l) {
  const late = it.order_by && it.order_by < PLN.today && !it.order_now;
  const L = (l && l.title) || it.line_title || it.title, pc = (s.rules || {}).plan_next_batch_pct || 75, cn = it.created_next;
  const inD = (d) => { const k = plDiff(PLN.today, d); return k === 0 ? "сегодня" : k > 0 ? `через ${k} дн.` : `${-k} дн. назад`; };
  const say = [];
  say.push(it.stock.total <= 0 ? `<b>${esc(it.title)}</b> — товара нет.` : it.slow ? `Сейчас продаётся <b>${esc(it.title)}</b> — продаётся медленно, хватит больше чем на ${PL_SLOW} дн.`
    : !it.runout ? `Сейчас продаётся <b>${esc(it.title)}</b> (д${it.day}) — по прогнозу за 4 месяца не кончится (продажи затухают раньше).`
    : `Сейчас продаётся <b>${esc(it.title)}</b> (д${it.day}) — кончится <b>${plD(it.runout)}</b> <span class="muted">(${inD(it.runout)})</span>.`);
  if (it.next && it.next.src === "created") say.push(`Следующая — <b>${esc(it.next.note)}</b> уже создана: ${fmt(it.next.qty)} шт, приедет <b>${plD(it.next.date)}</b>${it.gap ? "" : " — успевает"}.`);
  else if (it.next) say.push(`Следующая партия${it.next.note ? ` <b>${esc(it.next.note)}</b>` : ""} записана: <b>${plD(it.next.date)}</b>${it.next.qty ? `, ${fmt(it.next.qty)} шт` : ""}${it.gap ? "" : " — успевает"}.`);
  else if (it.order_by && !it.slow) say.push(`Следующую партию ${esc(L)} отправить ${it.order_now ? "<b>сейчас</b>" : late ? `<b>сейчас</b> <span class="muted">(надо было до ${plD(it.order_by)})</span>` : `до <b>${plD(it.order_by)}</b>`} → приедет ≈ <b>${plD(it.arrive)}</b>${it.runout && it.arrive <= it.runout ? ", до конца текущей" : it.runout ? ` — <span class="err-text">после конца текущей (${plD(it.runout)})</span>` : ""}.`);
  if (cn && !(it.next && it.next.src === "created")) say.push(`<span class="muted">Карточки ${esc(cn.group)} уже созданы${cn.now + cn.way ? `: ${fmt(cn.now)} шт на складах, ${fmt(cn.way)} в пути` : ", товара ещё нет"}${cn.date ? `, приезд ${plD(cn.date)}` : ""}.</span>`);
  if (it.gap) say.push(`<span class="err-text"><b>Разрыв ${it.gap} дн.</b> без товара${it.lost ? ` — потеря ≈ ${fmt(it.lost.units)} шт${it.lost.rub ? ` / ${fmt(it.lost.rub)} ₽` : ""}` : ""}.</span>`);
  const plLead = (x) => x.lead ? `<span title="Срок доставки: ${esc(x.lead.src)}${x.lead.shops ? " — " + Object.entries(x.lead.shops).map(([k, v]) => `${esc(k)} ${plN(v)} дн.`).join(", ") : ""}. Считается от «принято на точке отгрузки» до дня, когда в продаже ${x.lead.pct || 80}% штук">срок ${plN(x.lead.days, 0)} дн.</span>` : "";
  const step = (lbl, d, cls, sub) => `<div class="pl-step ${cls || ""}"><span>${lbl}</span><b>${d}</b><i>${sub || ""}</i></div>`;
  const nxDate = it.next ? it.next.date : it.arrive;
  const steps = `<div class="pl-steps">${step("Кончится", it.slow ? "—" : plD(it.runout), it.gap ? "bad" : "", [it.end_how && !it.slow ? esc(it.end_how) : "", it.runout_at && !it.slow ? `≈ ${it.runout_at.slice(11, 13)} ч` : "", it.first && it.first.date !== it.runout ? `первым ${esc(it.first.what)} ${plD(it.first.date)}` : ""].filter(Boolean).join(" · "))}
    ${step(it.next ? "Отправлена" : late ? "Отправить" : "Отправить до", it.next ? "✓" : late ? "сейчас" : plOb(it), it.next ? "ok" : it.status, it.next ? "" : late ? `надо было до ${plD(it.order_by)} · ${plLead(it)}` : it.pct_note ? esc(it.pct_note) : plLead(it))}
    ${step("Приедет", it.slow ? "—" : plD(nxDate), it.gap ? "bad" : it.next ? "ok" : "", it.suggest && it.suggest.qty && !it.next ? `≈ ${fmt(it.suggest.qty)} шт` : it.next && it.next.qty ? `${fmt(it.next.qty)} шт` : "")}</div>`;
  const sp = Math.max(0, Math.min(100, it.sold_pct || 0));
  const prog = `<div class="pl-prog" title="Продано ${plN(it.sold_pct, 0)}% партии; при ${pc}% — запускать следующую"><i style="width:${sp}%"></i><em style="left:${pc}%"></em></div>
    <div class="pl-prog-l small"><span title="${it.size_src === "accepted" ? `Партия — ${fmt(it.size)} шт принято по заявкам; продано = принято − осталось (остаток с «в пути» и возвратами)` : "Продано — заказы без отмен; партия = продано + осталось (актов приёмки нет)"}">продано <b>${plN(it.sold_pct, 0)}%</b> · ${fmt(it.sold)} шт${it.size_src === "accepted" ? ` <span class="muted">из ${fmt(it.size)} принятых</span>` : ""}</span><span class="muted">${pc}% — ${it.pct_dates[pc] ? plD(it.pct_dates[pc]) : "пройдено"}</span><span class="muted">осталось ${fmt(it.stock.total)} шт</span></div>`;
  const vmax = Math.max(1, ...it.volumes.map((v) => v.days ?? 0));
  // объёмы, что кончаются в один день, — одной строкой; отдельно — тот, что кончится первым, и непохожие
  const isBad = (v) => it.first && v.variant === it.first.what && it.volumes.length > 1;
  const volRows = [];
  for (const v of it.volumes) {
    const same = !isBad(v) && !v.sinks && volRows.find((r) => !r.single && r.runout === v.runout);
    if (same) same.list.push(v);
    else volRows.push({ runout: v.runout, list: [v], single: isBad(v) || v.sinks });
  }
  const vols = it.volumes.length > 1 ? `<div class="pl-vols">${volRows.map((r) => {
    const v = r.list[0], days = Math.min(...r.list.map((x) => x.days ?? 1e9));
    const w = days >= 1e9 ? 100 : Math.max(3, days / vmax * 100), bad = isBad(v);
    const name = r.list.length === 1 ? v.variant : r.list.length === it.volumes.length ? `все ${r.list.length}` : `${r.list.length} ${r.list.length % 10 >= 2 && r.list.length % 10 <= 4 && (r.list.length % 100 < 12 || r.list.length % 100 > 14) ? "объёма" : "объёмов"}`;
    const tip = r.list.map((x) => `${x.variant}${x.offer_id ? " (" + x.offer_id + ")" : ""}: ${fmt(x.have)} шт, ${plN(x.rate, 0)} шт/д, кончится ${x.runout ? dmy(x.runout) : "—"}${x.sinks ? " — проседает в поиске" : ""}`).join("\n");
    return `<div class="pl-vol" title="${esc(tip)}"><span>${esc(name)}</span><div><i class="${bad ? "bad" : v.sinks ? "low" : ""}" style="width:${w}%"></i></div><b>${v.runout ? plD(v.runout) : "—"}</b></div>`;
  }).join("")}</div>` : "";
  const tails = plTails(it.tails, s);
  return `<div class="pl-line pl-${it.status}" data-plk="${esc(it.key)}" data-plp="${esc(s.profile_id)}">
    <div class="pl-line-h"><span class="pl-name">${PL_ST[it.status]} ${esc(L)}</span><span class="chip plain">сейчас ${esc(it.title)} · д${it.day}</span>${PLN.shops.length > 1 ? `<span class="muted small">${esc(s.profile)}</span>` : ""}${plHideBtn(it, s)}</div>
    ${plMeta(it)}
    <div class="pl-say">${say.join("<br>")}</div>${plDataLine(it)}${steps}${prog}${plAxis()}${plTrack(it, s)}${vols}${(it.lag || []).length ? `<div class="small warn-text">${it.lag.map(esc).join("<br>")}</div>` : ""}${tails}</div>`;
}
// артикул продавца и последняя подтверждённая приёмка на склад Озона — в каждой строке плана
function plMeta(it) {
  return `<div class="pl-meta muted small">${it.offer_id ? `арт. <b>${esc(it.offer_id)}</b>` : "арт. —"} · поставка ${it.last_supply ? `<b>${plD(it.last_supply)}</b>` : "—"}</div>`;
}
const plHideBtn = (it, s) => dotsMenu([`<button type="button" class="mi pl-hide" data-plh="${esc(it.key)}" data-plp="${esc(s.profile_id)}" data-plt="${esc(it.title)}" title="Убрать из планирования: не будет в линейках, товарах, «Что сделать» и счётчиках, пока не вернёте. История товара и образцы для «Новой партии» не меняются">Убрать из планирования</button>`]);
function plRenderHidden(shops) {
  const hs = shops.flatMap((s) => (s.hidden || []).map((h) => [h, s]));
  $("#plHidCard").classList.toggle("hidden", !hs.length);
  const man = hs.filter(([h]) => h.manual).length;
  $("#plHidSum").textContent = hs.length ? `— ${hs.length}${man ? `, из них вручную ${man}` : ""}` : "";
  $("#plHid").innerHTML = hs.length ? `<p class="muted small">Здесь товары и партии, которых нет в планировании: убранные вручную (вернуть — кнопкой) и те, что не принимались на склад Озона за ${esc((shops[0].rules || {}).plan_supply_months ?? 2)} мес. — они вернутся сами после новой поставки.</p><div class="scroll"><table class="grid pl-grid small"><thead><tr><th>Товар</th><th>Артикул</th><th>Последняя поставка</th><th>Почему скрыт</th><th></th></tr></thead><tbody>${hs.map(([h, s]) => `<tr>
    <td class="full"><b>${esc(h.title)}</b> <span class="chip plain">${h.kind === "batch" ? "партия" : "товар"}</span>${PLN.shops.length > 1 ? ` <span class="muted small">${esc(s.profile)}</span>` : ""}${h.name && h.name !== h.title ? `<div class="muted small">${esc(h.name)}</div>` : ""}</td>
    <td data-l="Артикул">${esc(h.offer_id || "—")}</td>
    <td data-l="Последняя поставка">${h.last_supply ? plD(h.last_supply) : "—"}</td>
    <td data-l="Почему скрыт">${esc(h.reason)}${h.src ? ` <span class="muted">(${esc(h.src)})</span>` : ""}</td>
    <td data-l="">${h.manual ? `<button type="button" class="pl-unhide" data-plh="${esc(h.key)}" data-plp="${esc(s.profile_id)}">↩ Вернуть</button>` : '<span class="muted small">вернётся после поставки</span>'}</td></tr>`).join("")}</tbody></table></div>` : "";
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("#tab-plan .pl-hide, #tab-plan .pl-unhide");
  if (!b || !PLN) return;
  e.preventDefault();
  const hide = b.classList.contains("pl-hide"), key = b.dataset.plh, pid = b.dataset.plp;
  b.disabled = true;
  try { await api("/api/plan/hide", { profile_id: pid, key, hide, title: b.dataset.plt || "" }); }
  catch (er) { b.disabled = false; return toast(er.message, true); }
  const s = PLN.shops.find((x) => x.profile_id === pid);
  if (s && hide) {                                 // сразу убрать с экрана, не дожидаясь пересчёта
    const it = s.items.find((x) => x.key === key);
    s.items = s.items.filter((x) => x.key !== key);
    for (const l of s.lines || []) if (l.current === key) l.current = null;
    PLN.todo = (PLN.todo || []).filter((t) => !(t.key === key && t.profile_id === pid));
    s.hidden = [{ key, kind: key.startsWith("g:") ? "batch" : "card", title: (it && it.title) || b.dataset.plt || key.slice(2), name: it ? it.name : "", offer_id: it ? it.offer_id : "", last_supply: it ? it.last_supply : null, reason: "убрано вручную", manual: true, src: "" }, ...(s.hidden || []).filter((h) => h.key !== key)];
  }
  if (s && !hide) s.hidden = (s.hidden || []).filter((h) => h.key !== key);
  renderPlan();
  toast(hide ? "Убрано из планирования — вернуть можно в «Скрыто из планирования»" : "Возвращено — пересчитываю");
  clearTimeout(PL_POLL);
  plWatch();                                       // пересчёт уже запущен — дождаться и показать
});
function plTopRow(it, s) {
  const left = it.slow ? `> ${PL_SLOW} дн.` : it.days_left == null ? "нет продаж" : `${plN(it.days_left, 0)} дн.`;
  return `<div class="pl-trow" data-plk="${esc(it.key)}" data-plp="${esc(s.profile_id)}">
    <div class="pl-tl-l"><b>${esc(it.title)}</b><span class="muted small">${plN(it.sales.calc, 0)} шт/д · остаток ${fmt(it.stock.total)} шт${PLN.shops.length > 1 ? " · " + esc(s.profile) : ""}</span>${plMeta(it)}<div>${plHideBtn(it, s)}</div></div>
    ${plTrack(it, s)}
    <div class="pl-tl-r"><span class="${it.status === "red" ? "err-text" : it.status === "yellow" ? "warn-text" : ""}">${PL_ST[it.status]} хватит ${left}</span><span class="muted small">${it.slow ? "" : it.next ? `поставка ${plD(it.next.date)}` : `◆ отправить ${it.order_now ? "сейчас" : `до ${plOb(it)}`}${it.arrive ? ` → приедет ${plD(it.arrive)}` : ""}`}</span></div></div>`;
}
document.addEventListener("click", (e) => {
  const el = e.target.closest("[data-plk]");
  if (!el || !PLN || !el.closest("#tab-plan") || e.target.closest("summary, .pl-hide, .pl-unhide, .dots")) return;
  const sp = PLN.shops.find((s) => s.profile_id === el.dataset.plp);
  const it = sp && sp.items.find((x) => x.key === el.dataset.plk);
  if (it) planCard(it, sp);
});
// SVG-график: series [{pts: [[x, y]], color, dash, bars}], vlines [{x, label, color}]
function plChart(series, vlines = [], { w = 640, h = 190, xfmt = (x) => x } = {}) {
  const xs = series.flatMap((s) => s.pts.map((p) => p[0])).concat(vlines.map((v) => v.x));
  if (!xs.length) return "";
  const x0 = Math.min(...xs), x1 = Math.max(...xs, x0 + 1);
  const ymax = Math.max(1, ...series.flatMap((s) => s.pts.map((p) => p[1])));
  const L = 44, R = 10, T = 14, B = 22;
  const X = (x) => L + (x - x0) / (x1 - x0) * (w - L - R), Y = (y) => h - B - y / ymax * (h - T - B);
  const grid = [0, 0.5, 1].map((k) => `<line x1="${L}" x2="${w - R}" y1="${Y(ymax * k)}" y2="${Y(ymax * k)}" stroke="#eceef3"/><text x="${L - 4}" y="${Y(ymax * k) + 4}" text-anchor="end" font-size="10" fill="#8a8fa3">${fmt(Math.round(ymax * k))}</text>`).join("");
  const step = Math.max(1, Math.ceil((x1 - x0) / 8));
  const ticks = [];
  for (let x = x0; x <= x1; x += step) ticks.push(`<text x="${X(x)}" y="${h - 6}" text-anchor="middle" font-size="10" fill="#8a8fa3">${esc(xfmt(x))}</text>`);
  const bw = Math.max(2, (w - L - R) / (x1 - x0 + 1) * 0.6);
  const ser = series.map((s) => s.bars ? s.pts.map((p) => `<rect x="${X(p[0]) - bw / 2}" y="${Y(p[1])}" width="${bw}" height="${h - B - Y(p[1])}" fill="${s.color}" opacity=".55"/>`).join("")
    : `<polyline fill="none" stroke="${s.color}" stroke-width="2" ${s.dash ? 'stroke-dasharray="5 4"' : ""} points="${s.pts.map((p) => `${X(p[0])},${Y(p[1])}`).join(" ")}"/>`).join("");
  const vl = vlines.map((v) => `<line x1="${X(v.x)}" x2="${X(v.x)}" y1="${T}" y2="${h - B}" stroke="${v.color}" stroke-dasharray="3 3"/><text x="${X(v.x) + 3}" y="${T + 8}" font-size="10" fill="${v.color}">${esc(v.label)}</text>`).join("");
  return `<svg viewBox="0 0 ${w} ${h}" class="pl-chart" preserveAspectRatio="none">${grid}${ticks.join("")}${ser}${vl}</svg>`;
}
function planCard(it, sp) {
  const b = it.kind === "batch", t0 = PLN.today;
  const dx = (d) => plDiff(t0, d), xd = (x) => { const d = new Date(t0); d.setDate(d.getDate() + x); return dmy(ymd(d)).slice(0, 5); };
  const vl = [{ x: 0, label: "сегодня", color: "#5b5bd6" }];
  if (it.order_by) vl.push({ x: dx(it.order_by), label: "отправить до", color: it.status === "green" ? "#138a52" : "#d43b30" });
  if (it.next) vl.push({ x: dx(it.next.date), label: b ? "партия" : "поставка", color: "#b26a00" });
  const chart = plChart([{ pts: (it.history || []).map(([d, v]) => [dx(d), v]), color: "#138a52" }, { pts: (it.forecast || []).map(([d, v]) => [dx(d), v]), color: "#5b5bd6", dash: true }], vl, { xfmt: xd });
  const curve = b && it.curve.length ? plChart([{ pts: it.actual.map((v, i) => [i, v]), color: "#138a52", bars: true }, { pts: it.curve.map((v, i) => [i, v]).filter((p) => p[1] != null), color: "#5b5bd6", dash: true }],
    [{ x: it.age ?? it.day, label: "сегодня", color: "#5b5bd6" }], { h: 160, xfmt: (x) => "д" + (it.age != null ? x + 1 : x) }) : "";
  const cl = !b ? `<h3>По кластерам</h3><div class="scroll"><table class="grid small"><thead><tr><th>Кластер</th><th class="r">Спрос, шт/д</th><th class="r">Есть, шт</th><th class="r">Хватит</th><th class="r">Срок поставки</th><th class="r">Отправить до</th><th>Что там</th></tr></thead><tbody>${it.clusters.filter((x) => x.demand > 0 || x.have > 0).map((x) => `<tr><td class="full">${esc(x.name)} <span class="muted small">${plN(x.share, 0)}%</span></td><td class="r" data-l="Спрос, шт/д">${plN(x.demand)}</td><td class="r" data-l="Есть, шт">${fmt(x.now)}${x.way ? ` <span class="muted">+${fmt(x.way)}</span>` : ""}</td><td class="r" data-l="Хватит">${x.days == null ? "—" : plN(x.days) + " дн. · " + plD(x.runout)}</td><td class="r" data-l="Срок поставки">${plN(x.lead)} дн. <span class="muted small">${esc(x.lead_src)}</span></td><td class="r" data-l="Отправить до">${x.order_by && x.status !== "frozen" ? `<span class="${x.order_by < PLN.today ? "err-text" : ""}">${plD(x.order_by)}</span>` : "—"}</td><td data-l="Что там">${{ none: `<span class="err-text">своего товара нет${x.own_off >= 2 ? ` ${x.own_off} дн.` : ""}</span>`, frozen: '<span class="muted">❄ заморожено — можно не возить</span>', low: '<span class="warn-text">кончится раньше, чем доедет поставка</span>', ok: "" }[x.status]}</td></tr>`).join("")}</tbody></table></div>`
    : `<h3>${it.pb ? "По цветам" : "По объёмам"}</h3><p class="muted small">Доли — ${esc(it.share_src)}; кривая — образцы ${esc((it.refs || []).join(", ") || "—")}${it.k ? `, партия идёт ×${plN(it.k, 2)} к ним` : ""}. Старт ${plD(it.start)} (${esc(it.start_how || "")})${it.age != null ? " = д1" : ""}.</p>${plDataLine(it)}<div class="scroll"><table class="grid small"><thead><tr><th>${it.pb ? "Цвет" : "Объём"}</th><th class="r">Остаток, шт</th><th class="r">Доля</th><th class="r">Продаётся, шт/д</th><th class="r">Кончится</th><th class="r">&lt; ${esc(sp.rules.plan_low_units)} шт</th></tr></thead><tbody>${it.volumes.map((v) => `<tr><td class="full"><b>${esc(v.variant)}</b>${v.sinks ? ' <span class="warn-text small">проседает в поиске</span>' : ""}</td><td class="r" data-l="Остаток, шт">${fmt(v.now)}${v.way ? ` <span class="muted">+${fmt(v.way)}</span>` : ""}${v.ret ? ` <span class="muted">+${fmt(v.ret)} возвр.</span>` : ""}</td><td class="r" data-l="Доля">${plN(v.share, 0)}%</td><td class="r" data-l="Продаётся, шт/д">${plN(v.rate, 0)}${v.bulk ? ` <span class="muted small" title="Опт (от ${esc(sp.rules.plan_bulk_units ?? 3)} шт одного артикула в заказе): уменьшает остаток, в доли спроса не входит">в т.ч. опт ${plN(v.bulk, 0)}</span>` : ""}</td><td class="r" data-l="Кончится">${v.days == null ? "—" : `${plD(v.runout)} <span class="muted">(${plN(v.days)} дн.)</span>`}</td><td class="r" data-l="Меньше порога">${plD(v.low)}</td></tr>`).join("")}</tbody></table></div>`;
  const warns = [...(it.warnings || []), ...(it.demand_warnings || []).filter((w) => !/распродажи Озона|в продаже с/.test(w))];
  const m = it.next || {};
  confirmBox(`<h3 class="dm-wide">${PL_ST[it.status]} ${esc(it.title)} <span class="muted small">${esc(sp.profile)}${b ? ` · партия, д${it.day}, продано ${plN(it.sold_pct, 0)}%` : ""}</span></h3>
    <p class="small">${it.slow ? `Хватит больше чем на ${PL_SLOW} дн.` : it.days_left == null ? "Продаж нет" : `Хватит на <b>${plN(it.days_left)} дн.</b> — до <b>${plD(it.runout)}</b>`}${it.days_all != null && !it.slow && Math.abs(it.days_all - it.days_left) >= 0.5 ? ` (весь остаток — на ${plN(it.days_all)} дн., но лишнее в одних кластерах не закрывает другие)` : ""}${it.fact ? `; по факту 3 дн. (${plN(it.fact.rate)} шт/д после смены цены) — до <b>${plD(it.fact.runout)}</b>` : ""}; отправить до <b>${plOb(it)}</b>${it.pct_note ? ` (${esc(it.pct_note)})` : ""}${it.why ? ` — ${esc(it.why)}` : ""}.${it.lost ? ` Упущено за разрыв ≈ <b>${fmt(it.lost.units)} шт</b>${it.lost.rub ? ` / ${fmt(it.lost.rub)} ₽` : ""}.` : ""}</p>
    <div class="small muted">Остаток по дням (зелёный — факт по снимкам, «доступно»; пунктир — прогноз${b ? " по кривой образцов" : " по спросу"})</div>${chart}
    ${curve ? `<div class="small muted">Продажи партии по дням от старта: столбики — факт, пунктир — кривая образцов × ${plN(it.k, 2)}</div>${curve}` : ""}
    ${cl}
    ${warns.length ? `<div class="banner warn" style="margin:10px 0"><ul style="margin:0">${warns.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : ""}
    <h3>Что едет</h3><div class="small">${plNextTxt(it, false)}</div>
    ${(it.hints || []).length ? `<div class="small"><b>Подсказки</b><ul style="margin:4px 0">${it.hints.map((h) => `<li>${esc(h)}</li>`).join("")}</ul></div>` : ""}
    <h3>Следующая ${b ? "партия" : "поставка"} — вручную</h3>
    <p class="muted small">${b ? "Закупленная, но ещё не созданная в Озоне партия (или черновик «Новой партии»): дата прибытия / старта и сколько штук." : "Если её ещё нет в «Статистике Ozon» как заявки: дата прибытия и сколько штук. Когда такая заявка появится в Озоне (тот же товар и кластер, ±20% штук, ±3 дня), запись будет помечена «появилась в Озоне» и второй раз не посчитается."} Учитывается в прогнозе, таблице и календаре.</p>
    <div class="row" style="flex-wrap:wrap;align-items:flex-end"><label class="fld" style="max-width:170px">Дата<input type="date" id="plmDate" value="${esc(m.date || "")}"></label><label class="fld" style="max-width:120px">Штук<input type="number" id="plmQty" min="0" value="${m.qty || ""}"></label>${b ? "" : `<label class="fld" style="max-width:220px">Кластер<select id="plmCl"><option value="">— любой —</option>${it.clusters.map((x) => `<option value="${esc(x.id)}" ${String(m.cluster || "") === String(x.id) ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select></label>`}<label class="fld grow">Заметка<input id="plmNote" value="${esc(m.note || "")}" placeholder="${b ? "например, 7сд" : ""}"></label>
      <button class="btn soft" id="plmSave">Сохранить</button>${it.next ? '<button class="btn ghost" id="plmDel">Убрать</button>' : ""}</div>
    <div class="row" style="margin-top:12px"><button class="btn primary" id="plmMake">${b ? "Новая партия…" : "Создать поставку — «По спросу»"}</button></div>`, "Закрыть", true);
  const save = async (del) => {
    try { await api("/api/plan/manual", { profile_id: sp.profile_id, key: it.key, date: del ? "" : $("#plmDate").value, qty: $("#plmQty").value, note: $("#plmNote").value, cluster: $("#plmCl") ? $("#plmCl").value : "" }); }
    catch (e) { return toast(e.message, true); }
    $("#modal").classList.add("hidden"); toast(del ? "Убрано" : "Сохранено — пересчитываю"); await loadState(); loadPlan(true);
  };
  $("#plmSave").onclick = () => ($("#plmDate").value ? save(false) : toast("Укажите дату", true));
  if ($("#plmDel")) $("#plmDel").onclick = () => save(true);
  $("#plmMake").onclick = () => planMake(it, sp);
}
// «Создать поставку»: «По спросу» с этим товаром / черновик «Новой партии»
async function planMake(it, sp) {
  $("#modal").classList.add("hidden");
  if (sp.profile_id !== APP.profile.id) { await api("/api/profile/select", { id: sp.profile_id }); APP.shop = sp.profile_id; APP.clusters = null; PLN = null; await init(); }
  showTab("new");
  if (it.kind === "batch") { nbNewDraft(); return; }
  const sku = it.skus[0];
  if (!D.products.some((p) => String(p.sku) === String(sku))) {
    D.products.push({ sku, qty: 0, short: (APP.profile.products[sku] || {}).short || "" });
    saveDraft(); renderNew(); lookup(D.products.filter((p) => !p.name)); replan();
  }
  setTimeout(() => $("#calcDemand").click(), 400);
}
// Настройки → «Планирование»
// Настройки → Планирование → «Линейки»: шаблоны и линейка у каждой группы SKU
const PL_LN = { micro: "Микро", usb: "Юсб", pb: "ПБ" };
async function loadLineSet(r) {
  const box = $("#plLineSet");
  if (!box) return;
  if (!r) {
    box.innerHTML = pgHtml({ flat: true, title: "Загружаю группы SKU", text: "из «Статистики Ozon»", pct: null });
    try { r = await apiJob("/api/plan/lines", {}, "Группы SKU для линеек"); } catch (e) { box.innerHTML = `<p class="muted small">${esc(e.message)}</p>`; return; }
  }
  const rx = r.lines.map((l) => `<label class="fld">${esc(l.title)} <span class="muted small">(${esc(l.what)})</span><input class="pl-rx" data-k="${esc(l.key)}" value="${esc(r.rules[l.key] === r.defaults[l.key] ? "" : r.rules[l.key])}" placeholder="${esc(r.defaults[l.key])}"></label>`).join("");
  const opt = (g) => {
    const auto = g.src === "rule" ? g.line : (g.src === "manual" ? null : g.line);
    const cur = g.src === "manual" ? (g.line || "none") : "auto";
    const autoTxt = g.src === "manual" ? "по шаблону" : `по шаблону: ${auto ? PL_LN[auto] : "—"}`;
    return `<select class="pl-gl" data-k="${esc(g.key)}"><option value="auto" ${cur === "auto" ? "selected" : ""}>${autoTxt}</option>${Object.entries(PL_LN).map(([k, t]) => `<option value="${k}" ${cur === k ? "selected" : ""}>${t}</option>`).join("")}<option value="none" ${cur === "none" ? "selected" : ""}>— нет</option></select>`;
  };
  const rows = r.groups.map((g) => `<tr class="${g.line ? "" : "muted"}"><td class="full"><b>${esc(g.key)}</b>${g.name && g.name !== g.key ? ` <span class="muted small">${esc(g.name)}</span>` : ""}</td>
    <td data-l="Линейка"><b>${g.line ? PL_LN[g.line] : "—"}</b>${g.guess ? ` <button class="btn ghost sm pl-guess" data-k="${esc(g.key)}" data-l="${esc(g.guess)}" title="Все товары группы похожи на ${esc(PL_LN[g.guess])} — нажмите, чтобы включить">${esc(PL_LN[g.guess])}? угадано по товарам</button>` : ""}</td>
    <td data-l="Выбор">${opt(g)}</td>
    <td class="r" data-l="Продано, шт">${fmt(g.units)}</td><td class="r" data-l="Остаток, шт">${fmt(g.stock)}</td><td data-l="Продажи" class="small muted">${g.first ? `${plD(g.first)} – ${plD(g.last)}` : "—"}</td></tr>`).join("");
  box.innerHTML = `<div class="form2">${rx}</div><div class="row"><button class="btn soft" id="plRxSave">Сохранить шаблоны</button></div>
    <div class="scroll" style="max-height:420px;margin-top:10px"><table class="grid small"><thead><tr><th>Группа SKU</th><th>Линейка</th><th>Выбор</th><th class="r">Продано, шт</th><th class="r">Остаток, шт</th><th>Продажи</th></tr></thead><tbody>${rows || '<tr><td class="muted">Групп SKU нет</td></tr>'}</tbody></table></div>`;
  const save = async (body, msg) => {
    try { const r2 = await api("/api/plan/lines/save", body); PLN = null; toast(msg); loadLineSet(r2); } catch (e) { toast(e.message, true); }
  };
  $("#plRxSave").onclick = () => { const rules = {}; $$(".pl-rx").forEach((i) => (rules[i.dataset.k] = i.value.trim())); save({ rules }, "Шаблоны сохранены — пересчитываю планирование"); };
  $$(".pl-gl").forEach((sel) => (sel.onchange = () => save({ manual: { [sel.dataset.k]: sel.value === "auto" ? null : sel.value === "none" ? "" : sel.value } }, "Сохранено — пересчитываю планирование")));
  $$(".pl-guess").forEach((b) => (b.onclick = () => save({ manual: { [b.dataset.k]: b.dataset.l } }, `${b.dataset.k} → ${PL_LN[b.dataset.l]}`)));
}
$("#spPlanAdd").onclick = async () => {
  const sku = $("#spPlanSku").value.trim();
  if (!/^\d+$/.test(sku)) return toast("Введите SKU (число)", true);
  const prods = APP.profile.products || {};
  prods[sku] = { ...(prods[sku] || { sku }), in_plan: true };
  await saveProfile({ products: prods }); $("#spPlanSku").value = ""; PLN = null; api("/api/plan/run", {}).catch(() => {});
  renderSettings(); toast("Товар в планировании — пересчитываю");
};
function renderPlanSettings() {
  loadLineSet();
  const R = (DM && DM.rules) || {};
  $("#plB").value = R.plan_buffer_days ?? 2; $("#plW").value = R.plan_warn_days ?? 7; $("#plF").value = R.plan_frozen_days ?? 45;
  $("#plL").value = R.plan_low_units ?? 200; $("#plP").value = R.plan_next_batch_pct ?? 75;
  $("#plN").value = R.plan_top_count ?? 10; $("#plND").value = R.plan_top_days ?? 30; $("#plSM").value = R.plan_supply_months ?? 2;
  $("#plAP").value = R.plan_lead_arrive_pct ?? 80;
}
$("#plSave").onclick = () => {
  if (!DM) return;
  const v = (id) => parseInt($(id).value, 10);
  const r = { plan_buffer_days: v("#plB"), plan_warn_days: v("#plW"), plan_frozen_days: v("#plF"), plan_low_units: v("#plL"), plan_next_batch_pct: v("#plP"), plan_top_count: v("#plN"), plan_top_days: v("#plND"), plan_supply_months: v("#plSM"), plan_lead_arrive_pct: v("#plAP") };
  if (Object.values(r).some((x) => !(x >= 0)) || !(r.plan_next_batch_pct >= 1 && r.plan_next_batch_pct <= 100) || !(r.plan_lead_arrive_pct >= 1 && r.plan_lead_arrive_pct <= 100) || !(r.plan_top_days >= 1)) return toast("Нужны целые числа не меньше 0 (процент — от 1 до 100)", true);
  PLN = null;
  saveDemand({ rules: { ...DM.rules, ...r }, why: "Настройки → Планирование" }).then(() => api("/api/plan/run", {})).catch(() => {});
};

/* ── Удобства интерфейса (общие для программ Ozon) ──
   1) шапка длинной таблицы остаётся на экране при прокрутке страницы;
   2) длинное пояснение под заголовком карточки — первая фраза и «?» (по нажатию — весь текст). */
(function () {
  const topH = () => {
    let h = 0;
    for (const el of document.querySelectorAll(window.UIX_BARS || ".top, header.top, .topbar")) {
      const cs = getComputedStyle(el), r = el.getBoundingClientRect();
      // закреплённая полоса считается, только когда она и правда прижата к верху экрана
      if ((cs.position === "sticky" || cs.position === "fixed") && r.height && r.top <= (parseFloat(cs.top) || 0) + 1) h = Math.max(h, r.bottom);
    }
    return Math.max(0, h);
  };
  let queued = false;
  function stick() {
    queued = false;
    const off = topH();
    for (const t of document.querySelectorAll(window.UIX_TABLES || "table.grid")) {
      const head = t.tHead;
      if (!head || !t.offsetParent) continue;
      const box = t.parentElement;      // таблица в своей прокрутке по высоте — там шапка уже своя
      if (box && box.clientHeight + 2 < t.offsetHeight && getComputedStyle(box).overflowY !== "visible") continue;
      const r = t.getBoundingClientRect(), hh = head.getBoundingClientRect().height;
      const tall = r.height > hh * 6 && r.height > 320;
      const y = tall ? Math.min(Math.max(0, off - r.top), r.height - hh * 3) : 0;
      if (y > 0) {
        head.classList.add("stuck");
        head.style.transform = "translateY(" + y + "px)";
      } else if (head.classList.contains("stuck")) {
        head.classList.remove("stuck");
        head.style.transform = "";
      }
    }
  }
  const later = () => { if (!queued) { queued = true; requestAnimationFrame(stick); } };
  addEventListener("scroll", later, { passive: true });
  addEventListener("resize", later);
  document.addEventListener("click", () => setTimeout(later, 50), true);

  const LIMIT = 120;
  function firstSentence(s) {
    const m = s.match(/^(.{20,}?[.!?])\s+(?=[А-ЯЁA-Z«(])/);
    return m && m[1].length < s.length - 15 ? m[1] : null;
  }
  // Раскрытые подсказки помнятся по тексту: страница партии перерисовывается раз в 1,5–15 с (4.5.1).
  const opened = new Set();
  function fold(p) {
    if (p.dataset.fold || p.id || p.children.length) return;
    const full = p.textContent.trim();
    if (full.length <= LIMIT) return;
    const first = firstSentence(full);
    if (!first) return;
    p.dataset.fold = "1";
    p.textContent = "";
    const short = document.createElement("span");
    short.textContent = first;
    const rest = document.createElement("span");
    rest.className = "fold-rest";
    rest.textContent = " " + full.slice(first.length).trim();
    rest.hidden = true;
    const q = document.createElement("button");
    q.type = "button";
    q.className = "fold-q";
    q.textContent = "?";
    q.title = "Подробнее";
    const show = (open) => {
      rest.hidden = !open;
      q.textContent = open ? "×" : "?";
      q.title = open ? "Свернуть" : "Подробнее";
      q.setAttribute("aria-expanded", String(open));
    };
    show(opened.has(full));
    q.onclick = (e) => {
      e.preventDefault(); e.stopPropagation();
      const open = rest.hidden;
      if (open) opened.add(full); else opened.delete(full);
      show(open);
    };
    p.append(short, rest, " ", q);
  }
  function foldAll() { document.querySelectorAll(window.UIX_FOLD || "p.sub, .card-h p").forEach(fold); }
  // Сворачивать сразу, до отрисовки: с задержкой новый текст на миг показывался целиком — «?» мелькал (4.5.1).
  const foldNow = () => { foldAll(); later(); };
  function start() { foldAll(); new MutationObserver(foldNow).observe(document.body, { childList: true, subtree: true }); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
  window.uixFold = foldAll;
  window.uixStick = later;
})();

// Выбор относится к одному снимку партии в одном магазине.
let reprintState;
async function bindReprint(b, root) {
  const key = [APP.shop, b.id].join("/");
  let data;
  try { data = await pgWait(root, "Проверяю номера грузомест", api("/api/batch/reprint", { id: b.id })); }
  catch (e) { root.textContent = e.message; return; }
  if (!root.isConnected) return;
  const { rows, sources, revision } = data;
  const changed = reprintState?.key === key && reprintState.revision !== revision;
  if (reprintState?.key !== key || changed) reprintState = { key, revision, picked: new Set() };
  const { picked } = reprintState;
  const byId = new Map(rows.map(r => [r.id, r]));
  const blocked = rows.filter(r => !r.ready).length;
  function filter(field, title) {
    const values = new Map(rows.map(r => [r[field], field === "sku" ? r.name : r[field]]));
    return `<select aria-label="${title}" data-field="${field}"><option value="">${title}</option>${[...values].map(([k,v]) =>
      `<option value="${esc(k)}">${esc(v)}</option>`).join("")}</select>`;
  }
  root.innerHTML = `
    ${changed ? '<p class="warn-text">Этикетки изменились. Выбор сброшен.</p>' : ""}
    ${blocked ? `<p class="warn-text">Не подтверждено грузомест — ${blocked}. Проверьте этикетки в «Ещё».</p>` : ""}
    <div class="row"><input type="search" id="rpSearch" placeholder="Номер или последние 4–6 цифр, заявка, товар, город" aria-label="Поиск или сканирование грузоместа">
      ${filter("sku","Товар")}${filter("city","Кластер")}${filter("qty","Шт.")}</div>
    <p class="muted small">Сканируйте номер в поле поиска. Enter отмечает точное совпадение. Печать идёт в порядке выбора.</p>
    <div id="rpNear"></div>
    <div class="row"><span id="rpCount"></span><button class="btn primary" id="rpPrint">Печатать выбранные</button>
      <button class="btn ghost" id="rpClear">Снять выбор</button></div>
    <div class="scroll"><table class="grid"><thead><tr><th>Выбор</th><th>Товар</th><th>Кластер</th><th>Шт.</th>
      <th>Грузоместо</th><th>Действия</th></tr></thead><tbody></tbody></table></div>`;
  const search = $("#rpSearch"), filters = $$("select[data-field]", root);
  const near = $("#rpNear"), body = $("tbody", root);
  let visible, anchor, source;
  function openPdf(ids, preview = false) {
    const url = printUrl("/api/batch/reprint" + shopQ(), ids.length === 1 ? "Грузоместо " + ids[0] : "Грузоместа · " + ids.length);
    window.open(url + (preview ? "&preview=1" : "") + "#" + encodeURIComponent(JSON.stringify({ id:b.id, revision, ids })), "_blank");
  }
  function count() {
    $("#rpCount").textContent = `Грузомест ${visible.length} из ${rows.length} · Выбрано ${picked.size}`;
    $("#rpClear").disabled = $("#rpPrint").disabled = !picked.size;
  }
  function draw() {
    const q = search.value.trim().toLowerCase();
    const exact = byId.has(q);
    visible = source ? source.ids.map(id => byId.get(id)) : rows.filter(r =>
      filters.every(f => !f.value || String(r[f.dataset.field]) === f.value) &&
      (exact ? r.id === q : (/^\d{4,6}$/.test(q) && r.id.endsWith(q)) ||
        [r.name,r.full,r.offer,r.sku,r.city,r.order,r.orderId].some(v => String(v).toLowerCase().includes(q))));
    body.innerHTML = visible.map(r => `<tr data-cid="${r.id}" class="${anchor === r.id ? "rp-anchor" : ""}">
      <td data-l="Выбор"><input type="checkbox" aria-label="Выбрать ${r.id}" ${picked.has(r.id) ? "checked" : ""} ${r.ready ? "" : "disabled"}></td>
      <td data-l="Товар">${esc(r.name)}${b.labels_done?.[r.group] ? " ✓" : ""}</td>
      <td data-l="Кластер">${esc(r.city)}<div class="muted small">№ ${esc(r.order)}</div></td>
      <td data-l="Шт.">${r.qty}</td>
      <td data-l="Грузоместо">${r.ready ? `<button class="link" data-action="preview">${r.id}</button>` : r.id}
        ${anchor === r.id ? "<b> · Последняя целая</b>" : ""}</td>
      <td data-l="Действия">${r.ready ? `<button class="btn soft sm" data-action="print">Печать</button>
        ${!source && sources.some(s => s.ids.includes(r.id)) ? '<button class="link small" data-action="near">Показать соседние</button>' : ""}` : "Нет подтверждения"}</td></tr>`).join("") ||
      '<tr><td data-l="Поиск" colspan="6">Нет грузомест</td></tr>';
    count();
    if (source) $(".rp-anchor", body).scrollIntoView({block:"center"});
  }
  function reset() {
    anchor = source = null;
    near.innerHTML = "";
    draw();
  }
  function neighbors(id) {
    const choices = sources.filter(s => s.ids.includes(id));
    near.innerHTML = `<div class="row">Исходный файл <select aria-label="Исходный файл">
      ${choices.length > 1 ? '<option value="">Выберите файл…</option>' : ""}
      ${choices.map((s,i) => `<option value="${i}">${esc(s.name)}</option>`).join("")}</select>
      <button class="btn ghost sm">К поиску</button></div>
      <p class="muted small">Страницы исходного файла идут сверху вниз. Отметьте испорченные этикетки после последней целой.</p>`;
    $("button", near).onclick = reset;
    const select = $("select", near);
    select.onchange = () => {
      source = choices[select.value];
      anchor = source ? id : null;
      draw();
    };
    select.onchange();
    if (!source) { select.scrollIntoView({block:"center"}); select.focus(); }
  }
  body.onclick = e => {
    const id = e.target.closest("tr")?.dataset.cid;
    if (e.target.type === "checkbox") {
      if (e.target.checked) picked.add(id); else picked.delete(id);
      count();
    }
    if (e.target.dataset.action === "preview") openPdf([id], true);
    if (e.target.dataset.action === "print") openPdf([id]);
    if (e.target.dataset.action === "near") neighbors(id);
  };
  search.oninput = reset;
  search.onkeydown = e => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    if (visible.length === 1 && visible[0].ready && visible[0].id === search.value.trim()) {
      picked.add(visible[0].id);
      draw();
    }
    search.select();
  };
  filters.forEach(f => f.onchange = reset);
  $("#rpClear").onclick = () => { picked.clear(); draw(); };
  $("#rpPrint").onclick = () => openPdf([...picked]);
  draw();
}
