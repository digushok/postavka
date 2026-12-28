// Компактная мобильная версия (телефон и iPhone Duo): пояснения — под «?», вторичное — по нажатию.
// Ничего не удаляет: всё, что есть на компьютере, открывается одним нажатием. Один файл — в трёх программах Ozon.
(function () {
  // телефон, оба экрана iPhone Duo (382 и 669 — по ширине, 951 — сенсорный) — но не компьютер
  const MQ = matchMedia("(max-width: 700px), (any-pointer: coarse) and (max-width: 1000px)");
  const root = document.documentElement;
  const cfg = () => window.M_CFG || {};
  const open = new Set();                       // раскрытое переживает перерисовку
  const key = (s) => String(s).replace(/\s+/g, " ").trim().slice(0, 60);

  // пояснения: сам текст прячется, рядом с заголовком — «?»
  function hints() {
    document.querySelectorAll(cfg().hints || ".card-h p").forEach((p) => {
      if (p.dataset.m || p.textContent.trim().length < 45) return;
      p.dataset.m = "1";
      p.classList.add("m-hint");
      const k = () => "h:" + (p.id || key(p.textContent.replace(/[?×]/g, "")));
      const q = document.createElement("button");
      q.type = "button";
      const h = p.previousElementSibling;
      const inHead = h && /^H[1-4]$/.test(h.tagName);
      q.className = inHead ? "m-q" : "m-q m-q-line";
      const show = (on) => { p.classList.toggle("on", on); q.textContent = inHead ? (on ? "×" : "?") : (on ? "Скрыть пояснение" : "Пояснение"); q.setAttribute("aria-expanded", String(on)); };
      show(open.has(k()));
      q.onclick = (e) => { e.preventDefault(); e.stopPropagation(); const on = !p.classList.contains("on"); open[on ? "add" : "delete"](k()); show(on); };
      if (inHead) h.append(q); else p.before(q);
    });
  }
  // строки-карточки: tr[data-mk], кнопка .m-row-btn раскрывает остальные поля
  function rows() {
    document.querySelectorAll("tr[data-mk]").forEach((tr) => {
      const on = open.has("r:" + tr.dataset.mk);
      if (tr.classList.contains("m-open") !== on) tr.classList.toggle("m-open", on);
      const b = tr.querySelector(".m-row-btn");
      const t = on ? "Свернуть" : "Ещё";
      if (b && b.getAttribute("aria-expanded") !== String(on)) b.setAttribute("aria-expanded", String(on));
      if (b && b.textContent !== t) b.textContent = t;
    });
  }
  // блоки настроек: свёрнуты, открываются нажатием на заголовок
  function folds() {
    if (!cfg().folds) return;
    document.querySelectorAll(cfg().folds).forEach((c) => {
      if (c.dataset.mf === String(MQ.matches) || !c.querySelector(":scope > .card-h")) return;
      if (!c.dataset.mf && !c.previousElementSibling) c.classList.add("m-open");
      c.dataset.mf = String(MQ.matches);
      c.classList.add("m-fold");
      const h = c.querySelector(":scope > .card-h h2");
      if (!h) return;
      if (MQ.matches) {
        h.tabIndex = 0;
        h.setAttribute("role", "button");
        h.setAttribute("aria-expanded", String(c.classList.contains("m-open")));
      } else {
        for (const attr of ["tabindex", "role", "aria-expanded"]) h.removeAttribute(attr);
      }
    });
  }
  function apply() { root.classList.toggle("m", MQ.matches); hints(); rows(); folds(); }

  document.addEventListener("click", (e) => {
    const b = e.target.closest(".m-row-btn");
    if (b) {
      const k = "r:" + b.closest("tr").dataset.mk;
      open[open.has(k) ? "delete" : "add"](k);
      return rows();
    }
    const h = e.target.closest(".m-fold > .card-h");
    if (h && MQ.matches && !e.target.closest("button, input, select, a, label, .m-hint")) {
      const expanded = h.parentElement.classList.toggle("m-open");
      h.querySelector("h2")?.setAttribute("aria-expanded", String(expanded));
    }
  });
  document.addEventListener("keydown", (e) => {
    if (MQ.matches && ["Enter", " "].includes(e.key) && e.target.matches(".m-fold > .card-h h2")) {
      e.preventDefault();
      e.target.click();
    }
  });
  // <details class="m-more">: на компьютере всегда раскрыт
  function details() { document.querySelectorAll("details.m-more").forEach((d) => { const want = !MQ.matches || open.has("d:" + d.dataset.k); if (!d.dataset.md || !MQ.matches) d.open = want; d.dataset.md = "1"; }); }
  document.addEventListener("toggle", (e) => { const d = e.target; if (MQ.matches && d.matches?.("details.m-more")) open[d.open ? "add" : "delete"]("d:" + d.dataset.k); }, true);
  MQ.addEventListener("change", () => { document.querySelectorAll("details.m-more").forEach((d) => delete d.dataset.md); apply(); details(); });
  const all = () => { apply(); details(); };
  // Safari с клавиатурой сдвигает видимую область внутри окна страницы.
  const viewport = window.visualViewport;
  function fitDialog() {
    const modal = document.getElementById("modal");
    if (!modal || !viewport) return;
    if (!MQ.matches || viewport.scale !== 1) {
      modal.style.removeProperty("--view-height");
      modal.style.removeProperty("--view-top");
      return;
    }
    modal.style.setProperty("--view-height", viewport.height + "px");
    modal.style.setProperty("--view-top", viewport.offsetTop + "px");
  }
  viewport?.addEventListener("resize", fitDialog);
  viewport?.addEventListener("scroll", fitDialog);
  MQ.addEventListener("change", fitDialog);
  fitDialog();
  function start() { all(); new MutationObserver(all).observe(document.body, { childList: true, subtree: true }); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
