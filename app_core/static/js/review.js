/* Tagesfazit: Pflichtnotiz ueber der Trade-Liste einer Tagesseite.

   Zwei gleichwertige Seiten (was lief gut / was lief schlecht), je mit
   Schnellauswahl-Chips und einem kurzen Text; auf der Fehlerseite zusaetzlich
   "Setup nicht genommen" samt Grund und Anzahl Win/BE/Loss. Ausgefuellt ist
   das Fazit, sobald irgendetwas davon gesetzt ist - dann klappt die Leiste
   zusammen, sonst bleibt sie rot (an Handelstagen).

   Chips loeschen archiviert sie nur (db.archive_review_chip): Tage, an denen
   sie gewaehlt waren, zeigen sie weiter als "gelöscht". Gespeichert wird
   automatisch (Text verzoegert, Klicks sofort), unabhaengig vom Editor. */

import { MISSED_REASONS, api, escapeHtml, showAppError } from './core.js';
import { confirmDelete } from './dialogs.js';

const SAVE_DELAY_MS = 800;
let active = null;   // das gerade angezeigte Fazit, fuer flushDayReview()

/* Ausstehende Aenderung sofort schreiben - vor jedem Seitenwechsel. */
export async function flushDayReview() {
  if (active && active.dirty) await save(active);
}

function isFilled(r) {
  return !!(r.goodText.trim() || r.badText.trim() || r.selected.size || r.missed);
}

function countOf(r, polarity) {
  return [...r.selected].filter(id => r.chips.get(id)?.polarity === polarity).length;
}

async function save(r) {
  clearTimeout(r.timer);
  r.dirty = false;
  const num = v => (v === "" || v === null || v === undefined ? null : Math.max(0, Math.round(Number(v)) || 0));
  try {
    await api(`/api/days/${r.day}/review`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        good_text: r.goodText, bad_text: r.badText, chip_ids: [...r.selected],
        missed_setup: r.missed, missed_reason: r.missed ? r.reason : null,
        missed_win: r.missed ? num(r.win) : null, missed_be: r.missed ? num(r.be) : null,
        missed_loss: r.missed ? num(r.loss) : null,
      }),
    });
    setStatus(r, "Gespeichert");
    if (r.onSaved) r.onSaved();
  } catch (e) {
    r.dirty = true;
    setStatus(r, "Nicht gespeichert: " + e.message, true);
  }
}

function markDirty(r, immediate = false) {
  r.dirty = true;
  paintBar(r);
  setStatus(r, "Änderungen…");
  clearTimeout(r.timer);
  if (immediate) save(r);
  else r.timer = setTimeout(() => save(r), SAVE_DELAY_MS);
}

function setStatus(r, text, error = false) {
  const el = r.host.querySelector(".review-status");
  if (el) { el.textContent = text; el.classList.toggle("error", error); }
}

function paintBar(r) {
  const box = r.host.querySelector(".day-review");
  const bar = r.host.querySelector(".review-bar");
  const filled = isFilled(r);
  box.classList.toggle("is-missing", !filled && r.required);
  box.classList.toggle("is-open", r.open);
  const chevron = `<span class="review-bar-toggle">${r.open ? "Einklappen" : "Aufklappen"} ${r.open ? "▴" : "▾"}</span>`;
  if (!filled) {
    bar.innerHTML = r.required
      ? `<span class="review-bar-title">⚠ Tagesfazit fehlt</span><span class="review-bar-hint">Gut, schlecht oder beides ausfüllen</span>${chevron}`
      : `<span class="review-bar-title">Tagesfazit</span><span class="review-bar-hint">optional</span>${chevron}`;
    return;
  }
  const good = countOf(r, "good");
  const bad = countOf(r, "bad") + (r.missed ? 1 : 0);
  const snippet = (r.badText.trim() || r.goodText.trim());
  bar.innerHTML = `<span class="review-bar-title">Tagesfazit</span>`
    + (good ? `<span class="review-bar-count pos">${good} gut</span>` : "")
    + (bad ? `<span class="review-bar-count neg">${bad} Fehler</span>` : "")
    + (snippet ? `<span class="review-bar-snippet">„${escapeHtml(snippet)}“</span>` : "")
    + chevron;
}

function chipHtml(c, on) {
  const archived = !!c.archived;
  return `<span class="review-chip ${c.polarity}${on ? " on" : ""}${archived ? " archived" : ""}" data-id="${c.id}"
      role="button" tabindex="0" aria-pressed="${on}" title="${archived ? "Gelöschter Chip – nur noch an diesem Tag" : ""}">${escapeHtml(c.name)}${archived
        ? ""
        : `<span class="review-chip-del" role="button" tabindex="-1" title="Chip löschen" aria-label="Chip ${escapeHtml(c.name)} löschen">×</span>`}</span>`;
}

function paintChips(r, polarity) {
  const wrap = r.host.querySelector(`.review-chips[data-polarity="${polarity}"]`);
  // Aktive Chips plus archivierte, die an diesem Tag gewaehlt sind
  const list = [...r.chips.values()].filter(c => c.polarity === polarity && (!c.archived || r.selected.has(c.id)));
  wrap.innerHTML = list.map(c => chipHtml(c, r.selected.has(c.id))).join("")
    + `<span class="review-chip review-chip-add" role="button" tabindex="0">+ Eigener Chip</span>`;
}

function wireChips(r, polarity) {
  const wrap = r.host.querySelector(`.review-chips[data-polarity="${polarity}"]`);
  const addRow = r.host.querySelector(`.review-add[data-polarity="${polarity}"]`);
  const addInput = addRow.querySelector("input");

  const toggle = (chip) => {
    const id = Number(chip.dataset.id);
    if (r.selected.has(id)) r.selected.delete(id); else r.selected.add(id);
    paintChips(r, polarity);
    markDirty(r, true);
  };
  const remove = async (id) => {
    const c = r.chips.get(id);
    if (!await confirmDelete(`Chip „${c.name}“ löschen? Tage, an denen er gewählt ist, behalten ihn im Archiv.`, false)) return;
    await api(`/api/review-chips/${id}`, { method: "DELETE" });
    c.archived = 1;
    paintChips(r, polarity);
  };
  wrap.addEventListener("click", (e) => {
    const del = e.target.closest(".review-chip-del");
    if (del) { e.stopPropagation(); remove(Number(del.parentElement.dataset.id)).catch(showAppError); return; }
    const chip = e.target.closest(".review-chip");
    if (!chip) return;
    if (chip.classList.contains("review-chip-add")) {
      addRow.hidden = false;
      addInput.focus();
      return;
    }
    toggle(chip);
  });
  wrap.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const chip = e.target.closest(".review-chip");
    if (!chip) return;
    e.preventDefault();
    chip.click();
  });

  const add = async () => {
    const name = addInput.value.trim();
    if (!name) { addInput.focus(); return; }
    const res = await api("/api/review-chips", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, polarity }),
    });
    r.chips.set(res.chip.id, res.chip);
    r.selected.add(res.chip.id);
    addInput.value = "";
    addRow.hidden = true;
    paintChips(r, polarity);
    markDirty(r, true);
  };
  addRow.querySelector(".review-add-save").onclick = () => add().catch(showAppError);
  addRow.querySelector(".review-add-cancel").onclick = () => { addInput.value = ""; addRow.hidden = true; };
  addInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); add().catch(showAppError); }
    if (e.key === "Escape") { addInput.value = ""; addRow.hidden = true; }
  });
}

function colHtml(polarity, title, question, placeholder, extra = "") {
  return `<div class="review-col ${polarity}">
      <div class="review-col-title">${title}</div>
      <div class="review-chips" data-polarity="${polarity}"></div>
      <div class="review-add" data-polarity="${polarity}" hidden>
        <input type="text" maxlength="60" placeholder="Name des Chips" aria-label="Name des neuen Chips">
        <button type="button" class="btn btn-primary btn-sm review-add-save">Speichern</button>
        <button type="button" class="btn btn-secondary btn-sm review-add-cancel">Abbrechen</button>
      </div>
      <label class="review-question">${question}
        <textarea class="review-text" data-polarity="${polarity}" rows="2" placeholder="${placeholder}"></textarea>
      </label>
      ${extra}
    </div>`;
}

/* Baut das Fazit in host auf. opts.required: an Handelstagen Pflicht (rote
   Leiste, solange leer). opts.onSaved: nach jedem Speichern (Seitenliste). */
export async function mountDayReview(host, day, opts = {}) {
  if (!host) return;
  await flushDayReview();
  host.dataset.reviewDay = day;
  const [res, chipRes] = await Promise.all([api(`/api/days/${day}/review`), api("/api/review-chips")]);
  if (!host.isConnected || host.dataset.reviewDay !== day) return;  // schon weitergeblaettert
  const rv = res.review;
  const chips = new Map(chipRes.chips.map(c => [c.id, c]));
  for (const c of rv.chips) if (!chips.has(c.id)) chips.set(c.id, c);  // archivierte dieses Tages

  const r = {
    host, day, chips, required: !!opts.required, onSaved: opts.onSaved,
    goodText: rv.good_text || "", badText: rv.bad_text || "",
    selected: new Set(rv.chips.map(c => c.id)),
    missed: !!rv.missed_setup, reason: rv.missed_reason || "",
    win: rv.missed_win ?? "", be: rv.missed_be ?? "", loss: rv.missed_loss ?? "",
    dirty: false, timer: null, open: false,
  };
  r.open = r.required && !isFilled(r);   // optional + leer: eingeklappt, kein grosser Kasten
  active = r;

  const reasonOpts = Object.entries(MISSED_REASONS).map(([k, label]) => `<option value="${k}">${escapeHtml(label)}</option>`).join("");
  const missedHtml = `<div class="review-missed">
      <button type="button" class="journal-plan-btn review-missed-btn" title="Setup gesehen, aber nicht genommen">Setup nicht genommen</button>
      <span class="review-missed-detail">
        <select class="journal-missed-reason review-missed-reason" aria-label="Grund"><option value="">Grund (optional)</option>${reasonOpts}</select>
        <label>Anzahl Win <input type="number" min="0" step="1" class="review-num" data-k="win"></label>
        <label>BE <input type="number" min="0" step="1" class="review-num" data-k="be"></label>
        <label>Loss <input type="number" min="0" step="1" class="review-num" data-k="loss"></label>
      </span>
    </div>`;

  host.innerHTML = `<div class="day-review">
      <button type="button" class="review-bar" aria-label="Tagesfazit auf- oder zuklappen"></button>
      <div class="review-body">
        <div class="review-cols">
          ${colHtml("good", "Was lief gut?", "Was will ich beibehalten?", "Stopp nie verschoben")}
          ${colHtml("bad", "Was lief schlecht?", "Warum? Was mache ich morgen anders?", "Angst, Gewinne wieder abzugeben", missedHtml)}
        </div>
        <div class="review-foot">
          <span>Pflicht an Handelstagen: mindestens eine Seite ausfüllen. Eigene Chips stehen danach an jedem Tag zur Auswahl.</span>
          <span class="review-status"></span>
        </div>
      </div>
    </div>`;

  host.querySelector(".review-bar").onclick = () => { r.open = !r.open; paintBar(r); };

  for (const ta of host.querySelectorAll(".review-text")) {
    const key = ta.dataset.polarity === "good" ? "goodText" : "badText";
    ta.value = r[key];
    ta.addEventListener("input", () => { r[key] = ta.value; markDirty(r); });
    ta.addEventListener("blur", () => { if (r.dirty) save(r); });
  }

  const missedBtn = host.querySelector(".review-missed-btn");
  const detail = host.querySelector(".review-missed-detail");
  const reasonSel = host.querySelector(".review-missed-reason");
  const paintMissed = () => {
    missedBtn.classList.toggle("active", r.missed);
    detail.hidden = !r.missed;
  };
  reasonSel.value = r.reason;
  missedBtn.onclick = () => { r.missed = !r.missed; paintMissed(); markDirty(r, true); };
  reasonSel.onchange = () => { r.reason = reasonSel.value; markDirty(r, true); };
  for (const inp of host.querySelectorAll(".review-num")) {
    inp.value = r[inp.dataset.k];
    inp.addEventListener("input", () => { r[inp.dataset.k] = inp.value; markDirty(r); });
    inp.addEventListener("blur", () => { if (r.dirty) save(r); });
  }
  paintMissed();

  for (const p of ["good", "bad"]) { paintChips(r, p); wireChips(r, p); }
  paintBar(r);
}
