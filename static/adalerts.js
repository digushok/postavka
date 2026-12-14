// Плашка «Резкий рост расхода на рекламу» — общая для программ Озона на сервере.
// Уведомления считает «Статистика Ozon» (ozon_data) и кладёт в свою папку alerts.json; эта программа отдаёт его
// как GET /api/ad_alerts. «Понятно» скрывает уведомление во всех программах: запрос уходит из браузера
// в «Статистику» (адрес ui_url — тот, по которому её открывали). Не получилось — скрываем хотя бы здесь.
(function () {
  const KEY = "adAlertsHidden";
  const hidden = () => { try { return JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { return []; } };
  const hide = (ids) => { try { localStorage.setItem(KEY, JSON.stringify(hidden().concat(ids).slice(-200))); } catch (e) { /* */ } };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  let last = { alerts: [], ui_url: null };

  const css = document.createElement("style");
  css.textContent = `#adAlerts .adal { padding: 10px 14px; border-radius: 10px; background: #fdeceb; color: #b3261e; margin: 0 0 14px;
    font-size: 14px; line-height: 1.4; border: 1px solid #f5c2be; }
  #adAlerts .adal-h { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 4px; }
  #adAlerts .adal-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; padding: 4px 0;
    border-top: 1px solid rgba(179,38,30,.12); }
  #adAlerts button { font: inherit; font-size: 13px; padding: 3px 10px; border-radius: 8px; border: 1px solid #e3a59f;
    background: #fff; color: #b3261e; cursor: pointer; white-space: nowrap; }
  #adAlerts button:hover { background: #fff6f5; }`;
  document.head.appendChild(css);

  function box() {
    let b = document.getElementById("adAlerts");
    if (!b) {
      b = document.createElement("div");
      b.id = "adAlerts";
      const main = document.querySelector("main") || document.body;
      main.insertBefore(b, main.firstChild);
    }
    return b;
  }

  function render() {
    const h = hidden();
    const list = (last.alerts || []).filter((a) => !h.includes(a.id));
    box().innerHTML = !list.length ? "" : `<div class="adal"><div class="adal-h"><b>Резкий рост расхода на рекламу</b>
      ${list.length > 1 ? `<button data-adall="1">Понятно, скрыть все</button>` : ""}</div>
      ${list.map((a) => `<div class="adal-row"><span>${esc(a.text)}</span><button data-adid="${esc(a.id)}">Понятно</button></div>`).join("")}</div>`;
  }

  async function load() {
    try {
      const r = await fetch("/api/ad_alerts", { cache: "no-store" });
      if (r.ok) { last = await r.json(); render(); }
    } catch (e) { /* «Статистика» не подключена — просто ничего не показываем */ }
  }

  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("#adAlerts [data-adid], #adAlerts [data-adall]");
    if (!b) return;
    const ids = b.dataset.adall ? (last.alerts || []).map((a) => a.id) : [b.dataset.adid];
    hide(ids);
    render();
    if (last.ui_url) {
      // text/plain — без предварительного запроса CORS; «Статистика» читает тело как JSON
      fetch(last.ui_url + "/api/alerts/dismiss", { method: "POST", headers: { "Content-Type": "text/plain" },
        body: JSON.stringify({ ids }) }).catch(() => {});
    }
  });

  load();
  setInterval(load, 120000);
})();
