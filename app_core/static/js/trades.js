/* Trades-Tabelle und Einzel-Trade-Seite. */

import { api, cls, fmtDate, fmtNum, fmtSigned, fmtTime, fmtVolume, state, tile, withFilter } from './core.js';
import { confirmContinue } from './dialogs.js';
import { imageThumbEl, uploadImage } from './images.js';
import { activeJournal, mountJournalEditor, saveJournal } from './journal.js';
import { mountView, openTrades, setActiveNav } from './overview.js';
import { openDay, openShareModal } from './share.js';
import { renderTradeStrategyPanel } from './strategies.js';
import { renderTradeTagCell } from './tags.js';

/* ---------- Einzel-Trade-Seite ---------- */

let activeTradeNote = null;

async function saveActiveTradeNote() {
  await saveTradeNote(activeTradeNote);
}

async function saveTradeNote(n) {
  if (!n || !n.dirty) return;
  n.dirty = false;
  await api(`/api/trades/${n.tradeId}/notes`, {
    method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ notes: n.input.value }),
  });
}

/* Vor jedem Verlassen der Trade-Seite (Pfeile, Buttons, Zurueck-Links) geprueft -
   listet konkret auf, was noch nicht gespeichert ist, statt nur pauschal zu warnen.
   Bestaetigung speichert die Aenderungen (kein Datenverlust), lehnt der Nutzer ab
   bleibt er auf der Seite. */
async function confirmLeaveTradePage() {
  const reasons = [];
  if (activeJournal && activeJournal.dirty) reasons.push("Bewertung/Review-Text");
  if (activeTradeNote && activeTradeNote.dirty) reasons.push("Notiz zu diesem Trade");
  if (!reasons.length) return true;
  const ok = await confirmContinue(
    `Es gibt noch ungespeicherte Änderungen (${reasons.join(", ")}). Trotzdem weiter? Die Änderungen werden dabei gespeichert.`
  );
  if (ok) {
    if (activeJournal && activeJournal.dirty) await saveJournal();
    await saveActiveTradeNote();
  }
  return ok;
}

export async function openTrade(tradeId, opts = {}) {
  if (!opts.skipGuard && state.view === "trade" && !(await confirmLeaveTradePage())) return;
  state.view = "trade";
  state.currentDay = null;
  state.currentTradeId = tradeId;
  setActiveNav("");

  const content = await mountView("tpl-trade");
  await populateTrade(content, tradeId);
}

export async function populateTrade(container, tradeId) {
  const [trade, images] = await Promise.all([
    api(`/api/trades/${tradeId}`),
    api(`/api/trades/${tradeId}/images`),
  ]);

  container.querySelector(".trade-title").textContent =
    `${fmtDate(trade.day)} · ${fmtTime(trade.entry_time)} · ${trade.direction} ${trade.instrument}`;

  container.querySelector(".trade-stats").innerHTML =
    tile("Richtung", trade.direction, trade.direction === "Long" ? "pos" : "neg")
    + tile("Größe", fmtVolume(trade))
    + tile("Entry", fmtNum(trade.entry_price))
    + tile("Exit", fmtNum(trade.exit_price))
    + tile("Punkte", fmtSigned(trade.points, 2), cls(trade.points))
    + tile("Netto", fmtSigned(trade.net_usd) + " $", cls(trade.net_usd))
    + tile("Entry-Zeit", fmtTime(trade.entry_time))
    + tile("Exit-Zeit", fmtTime(trade.exit_time))
    + tile("Exit-Typ", trade.exit_type || "–");

  renderFollowup(container.querySelector(".trade-followup-card"), trade);
  renderTradeTagCell(container.querySelector(".trade-tag-cell"), trade);
  await renderTradeStrategyPanel(container.querySelector(".trade-strategy-host"), trade);

  wireTradeRiskRow(container, trade);
  container.querySelector(".trade-share-btn").onclick = () => openShareModal(trade);

  const noteInput = container.querySelector(".trade-note-input");
  noteInput.value = trade.notes || "";
  // Lokale Referenz statt activeTradeNote in den Handlern - siehe gleiche
  // Begruendung in journal.js (verspaetet fertiges populateTrade beim Blaettern).
  const note = { tradeId: trade.id, input: noteInput, dirty: false };
  activeTradeNote = note;
  noteInput.oninput = () => { note.dirty = true; activeTradeNote = note; };
  noteInput.onblur = () => saveTradeNote(note);

  const imgStrip = container.querySelector(".trade-images");
  imgStrip.innerHTML = "";
  images.forEach(img => imgStrip.appendChild(imageThumbEl(img, "image-thumb", () => populateTrade(container, tradeId))));
  const imgInput = container.querySelector(".trade-image-input");
  imgInput.value = "";
  imgInput.onchange = async () => {
    const file = imgInput.files[0];
    if (!file) return;
    await uploadImage(trade.day, file, trade.id);
    await populateTrade(container, tradeId);
  };

  container.querySelector(".trade-back-to-list").onclick = async () => {
    if (!(await confirmLeaveTradePage())) return;
    openTrades(state.tradesPage || 1);
  };
  container.querySelector(".trade-back-to-day").onclick = async () => {
    if (!(await confirmLeaveTradePage())) return;
    openDay(trade.day);
  };

  const prevBtn = container.querySelector(".trade-prev");
  const nextBtn = container.querySelector(".trade-next");
  // Dieselbe Sortierung wie die Trades-Liste (overview.js), damit die Pfeile
  // der Reihenfolge folgen, aus der der Trade geoeffnet wurde.
  const sort = state.tradesSort || { key: "day", dir: "desc" };
  const sortQS = `sort=${sort.key}&dir=${sort.dir}`;
  const [prevRes, nextRes] = await Promise.all([
    api(withFilter(`/api/trades/${tradeId}/neighbor?to=prev&${sortQS}`)),
    api(withFilter(`/api/trades/${tradeId}/neighbor?to=next&${sortQS}`)),
  ]);
  prevBtn.disabled = !prevRes.id;
  nextBtn.disabled = !nextRes.id;
  prevBtn.onclick = async () => {
    if (prevRes.id && await confirmLeaveTradePage()) openTrade(prevRes.id, { skipGuard: true });
  };
  nextBtn.onclick = async () => {
    if (nextRes.id && await confirmLeaveTradePage()) openTrade(nextRes.id, { skipGuard: true });
  };

  await mountJournalEditor(container.querySelector(".trade-journal"), String(trade.id), {
    entryType: "trade", imageDay: trade.day,
  });
}

document.addEventListener("keydown", (e) => {
  if (state.view !== "trade") return;
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  const active = document.activeElement;
  if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.isContentEditable)) return;
  const btn = document.querySelector(e.key === "ArrowLeft" ? ".trade-prev" : ".trade-next");
  if (btn && !btn.disabled) btn.click();
});

/* Schlusskurs und hypothetisches Ergebnis ohne erneute Orderausfuehrung. */
export function renderFollowup(card, trade, compact = false) {
  card.hidden = !trade.followup_possible;
  if (card.hidden) return;
  const host = card.querySelector(".trade-followup");
  const f = trade.followup;
  if (!f) {
    host.innerHTML = `<div class="followup-note">Für die Zeit nach diesem Exit liegen noch keine lückenlosen Kursdaten vor. Sie werden mit dem NinjaTrader-AddOn „TradeJournalNachlauf“ beim nächsten Sync nachgetragen.</div>`;
    return;
  }
  const c = f.candle_seconds;
  const steps = f.steps;
  const interval = c >= 60 ? (c / 60) + " min" : c + " s";
  const price = s => trade.exit_price + (trade.direction === "Long" ? s.close : -s.close);
  const points = s => (price(s) - trade.entry_price) * (trade.direction === "Long" ? 1 : -1);
  const signed = n => `<span class="${cls(n)}">${n > 0 ? "+" : ""}${fmtSigned(n, 2)}</span>`;
  if (compact) {
    host.innerHTML = `<div class="followup-note">Nach dem Exit · ${interval} · Punkte ohne SL</div>
      <table class="day-followup">
        <thead><tr><th>Kerze</th><th>Schlusskurs</th><th>Δ Exit</th><th>Ab Entry</th></tr></thead>
        <tbody>${steps.map(s => `<tr><th scope="row">${s.n}</th><td>${fmtNum(price(s), 2)}</td>
          <td>${signed(s.close)}</td><td>${signed(points(s))}</td></tr>`).join("")}</tbody>
      </table>`;
    return;
  }
  const extra = (usd, r) => {
    const parts = [];
    if (usd !== null) parts.push(`${fmtSigned(usd)} $`);
    if (r !== null) parts.push(`${fmtSigned(r)} R`);
    return parts.length ? `<small class="followup-sub">${parts.join(" · ")}</small>` : "";
  };
  const row = (label, cell) => `<tr><th scope="row">${label}</th>${steps.map(s => `<td>${cell(s)}</td>`).join("")}</tr>`;
  host.innerHTML = `<div class="followup-note">${interval} · Punkte ohne SL · Differenz zum Exit, sofern nicht anders angegeben</div>
    <div class="table-scroll"><table class="table followup-table">
      <thead><tr><th></th>${steps.map(s => `<th>${s.n} ${s.n === 1 ? "Kerze" : "Kerzen"}</th>`).join("")}</tr></thead>
      <tbody>
        ${row("Schlusskurs", s => fmtNum(price(s), 2))}
        ${row("Punkte ab Entry", s => signed(points(s)))}
        ${row("Weiter gelaufen", s => fmtNum(s.fav) + extra(s.fav_usd, s.fav_r))}
        ${row("Vorher Gegenlauf", s => fmtNum(s.heat))}
        ${row("Differenz zum Exit bei Kerzenschluss", s => `<span class="${cls(s.close)}">${fmtSigned(s.close)}</span>` + extra(s.close_usd, s.close_r))}
      </tbody>
    </table></div>`;
}

/* Risiko-Eingabe (Basis der R-Multiple) auf der Trade-Detailseite - bei
   MT5-Sync automatisch aus dem Stop-Loss des Eroeffnungs-Orders befuellt
   (siehe _entry_risk_usd in mt5_adapter.py), sonst manuell nachtragbar. */
export function tradeRMultiple(trade) {
  if (!trade.risk_usd || trade.risk_usd <= 0) return null;
  return trade.net_usd / trade.risk_usd;
}

function wireTradeRiskRow(container, trade) {
  const input = container.querySelector(".trade-risk-input");
  const display = container.querySelector("#trade-risk-r-display");
  const hint = container.querySelector(".trade-risk-hint");
  input.value = trade.risk_usd != null ? trade.risk_usd : "";
  hint.textContent = trade.risk_auto ? "Aus dem Standard-SL des Kontos – Feld leeren setzt zurück."
    : trade.source === "mt5" && trade.risk_usd != null ? "Automatisch aus dem MT5-Stop-Loss ermittelt." : "";

  function refresh() {
    const r = tradeRMultiple(trade);
    display.textContent = r === null ? "–" : `${fmtSigned(r, 2)}R`;
    display.className = "trade-risk-r" + (r === null ? "" : ` ${cls(r)}`);
  }
  refresh();

  input.oninput = () => {
    const val = input.value === "" ? null : Number(input.value);
    trade.risk_usd = (val === null || Number.isNaN(val)) ? null : val;
    refresh();
  };
  input.onblur = async () => {
    Object.assign(trade, await saveTradeRisk(trade));
    input.value = trade.risk_usd ?? "";
    refresh();
    hint.textContent = trade.risk_auto ? "Aus dem Standard-SL des Kontos." : "";
  };
}

// Speichert risk_usd; leer = zurueck auf Standard-SL, daher den Server-Stand zurueckgeben
export function saveTradeRisk(trade) {
  return api(`/api/trades/${trade.id}/risk`, {
    method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ risk_usd: trade.risk_usd }),
  });
}
