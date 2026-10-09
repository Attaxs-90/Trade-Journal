/* Einstellungen: Schriftart, ein-/ausklappbare Karten, Journal-Vorlagen, Tag-Verwaltung. */

import { api, cls, escapeHtml, expandCollapsibleCard, fmtNum, fmtSigned, ICON_JOURNAL, initCollapsibleCards, safeColor, scrollAndHighlight, setAllCollapsibleCards, showAppError, state } from './core.js';
import { confirmDelete, deleteAccountFlow } from './dialogs.js';
import { renderEarningsTickerSettings } from './earnings-ticker.js';
import { getTags, invalidateTagsCache, renderTagFilter } from './filters.js';
import { JOURNAL_TOOLBAR, flushJournal, getJournalTemplates, initQuillFormats } from './journal.js';
import { mountView, setActiveNav } from './overview.js';
import { assignMedia, waitForTranscripts } from './media.js';
import { populateDay } from './share.js';

/* ---------- Schriftart ---------- */

const FONT_OPTIONS = [
  { key: "system", name: "Standard (System)", stack: "-apple-system, 'Segoe UI', Inter, Roboto, sans-serif" },
  { key: "mono", name: "Monospace (Terminal)", stack: "'Cascadia Mono', 'Cascadia Code', Consolas, 'Courier New', monospace" },
  { key: "serif", name: "Serif (Editorial)", stack: "Georgia, 'Times New Roman', Times, serif" },
  { key: "verdana", name: "Verdana (Klar & breit)", stack: "Verdana, Tahoma, Geneva, sans-serif" },
  { key: "trebuchet", name: "Trebuchet (Rund & modern)", stack: "'Trebuchet MS', 'Century Gothic', sans-serif" },
];

function applyFont(key) {
  document.documentElement.setAttribute("data-font", key);
}

function renderFontSettings() {
  const grid = document.getElementById("font-grid");
  const current = localStorage.getItem("fontOption") || "system";
  grid.innerHTML = "";
  for (const opt of FONT_OPTIONS) {
    const card = document.createElement("button");
    card.className = "font-card" + (opt.key === current ? " active" : "");
    card.style.fontFamily = opt.stack;
    card.innerHTML = `
      <div class="font-name">${opt.name}</div>
      <div class="font-preview-title">Aa Bb Trade Journal</div>
      <div class="font-preview-body">Der schnelle Fuchs springt über den Handelstag.</div>
      <div class="font-preview-nums">253,84 $ · 14,00 Pkt · -114,36 $</div>
    `;
    card.addEventListener("click", () => {
      localStorage.setItem("fontOption", opt.key);
      applyFont(opt.key);
      renderFontSettings();
    });
    grid.appendChild(card);
  }
}

const SETTINGS_COLLAPSE_KEY = "settingsCollapsed";

export async function openSettings() {
  state.view = "settings";
  state.currentDay = null;
  setActiveNav("settings");

  const content = await mountView("tpl-settings");
  initCollapsibleCards(content, SETTINGS_COLLAPSE_KEY);
  document.getElementById("settings-expand-all").addEventListener("click",
    () => setAllCollapsibleCards(content, SETTINGS_COLLAPSE_KEY, false));
  document.getElementById("settings-collapse-all").addEventListener("click",
    () => setAllCollapsibleCards(content, SETTINGS_COLLAPSE_KEY, true));
  renderFontSettings();
  renderEarningsTickerSettings();
  await renderBackupSettings();
  await renderSettingsAccountDelete();
  await renderTagsSettings();
  await renderJournalTemplatesSettings();
  renderOneNoteImportSettings();
  renderMediaSettings();
}

/* ---------- Aufzeichnungen & Dateien (Einstellungen) ---------- */

async function renderMediaSettings() {
  const input = document.getElementById("media-dirs-input");
  const statusEl = document.getElementById("media-status");
  const setStatus = (text, tone = "") => { statusEl.textContent = text; statusEl.className = "journal-status " + tone; };
  const { dirs } = await api("/api/media/settings");
  input.value = dirs.join("\n");

  const renderUnassigned = async () => {
    const host = document.getElementById("media-unassigned");
    const [{ files }, all] = await Promise.all([api("/api/media?unassigned=true"), api("/api/media")]);
    const assigned = all.files.length - files.length;
    setStatus(all.files.length ? `${all.files.length} Dateien gefunden, ${assigned} zugeordnet.` : "", "saved");
    host.innerHTML = files.length ? `<div class="journal-tpl-list-title">Ohne Zuordnung (${files.length})</div>` + files.map(f => `
      <div class="media-unassigned-row" data-id="${f.id}">
        <span title="${escapeHtml(f.folder)}">${escapeHtml(f.folder ? f.folder + "\\" : "")}<strong>${escapeHtml(f.name)}</strong></span>
        <button type="button" class="btn btn-secondary btn-sm">Tag zuordnen …</button>
      </div>`).join("") : "";
    host.querySelectorAll(".media-unassigned-row").forEach(row => {
      row.querySelector("button").onclick = async () => {
        const f = files.find(x => x.id === row.dataset.id);
        if (await assignMedia(f, "move")) renderUnassigned();
      };
    });
  };

  const trBtn = document.getElementById("media-transcribe-missing");
  const trStatus = document.getElementById("media-transcribe-status");
  const showTr = (st) => {
    trStatus.textContent = st.running
      ? `Läuft: ${st.current || ""} · ${st.done} fertig, ${st.queued} in der Warteschlange`
      : (st.done || st.failed ? `Fertig: ${st.done} Transkripte erstellt${st.failed ? `, ${st.failed} fehlgeschlagen (${st.error})` : ""}` : "");
    trStatus.className = "journal-status " + (st.running ? "pending" : st.failed ? "error" : "saved");
  };
  trBtn.onclick = async () => {
    trBtn.disabled = true;
    try {
      const st = await api("/api/media/transcribe-missing", { method: "POST" });
      if (!st.queued && !st.running) { trStatus.textContent = "Alle Videos haben schon ein Transkript."; trStatus.className = "journal-status saved"; return; }
      showTr(await waitForTranscripts(showTr));
      document.dispatchEvent(new CustomEvent("pages:changed"));
    } catch (e) {
      trStatus.textContent = e.message;
      trStatus.className = "journal-status error";
    } finally {
      trBtn.disabled = false;
    }
  };
  api("/api/media/transcribe-status").then(st => {
    if (!st.available) { trBtn.disabled = true; trStatus.textContent = "Whisper ist nicht eingerichtet."; return; }
    if (st.running) { trBtn.disabled = true; waitForTranscripts(showTr).then(st2 => { showTr(st2); trBtn.disabled = false; }); }
  });

  document.getElementById("media-dirs-save").onclick = async () => {
    setStatus("Ordner werden eingelesen …", "pending");
    try {
      await api("/api/media/settings", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dirs: input.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean) }),
      });
      await renderUnassigned();
      document.dispatchEvent(new CustomEvent("pages:changed"));
    } catch (e) {
      setStatus(e.message, "error");
    }
  };
  if (dirs.length) renderUnassigned();
}

/* ---------- OneNote-Import (Einstellungen) ----------
   Erst auf Knopfdruck die OneNote-Struktur laden (startet OneNote im
   Hintergrund), dann Bereiche auswaehlen. Sensible Bereiche (Logins,
   Gewerbe, Privat) kommen vom Server bereits abgewaehlt. */
function renderOneNoteImportSettings() {
  const groupsEl = document.getElementById("onenote-groups");
  const importBtn = document.getElementById("onenote-import-btn");
  const statusEl = document.getElementById("onenote-status");
  const setStatus = (text, tone = "") => { statusEl.textContent = text; statusEl.className = "journal-status " + tone; };

  document.getElementById("onenote-load-btn").addEventListener("click", async () => {
    setStatus("OneNote wird gelesen …", "pending");
    try {
      const { groups } = await api("/api/onenote/structure");
      groupsEl.innerHTML = groups.map((g, i) => `
        <label class="onenote-group-row">
          <input type="checkbox" data-group-index="${i}"${g.selected ? " checked" : ""}>
          <span>${escapeHtml(g.name)}</span><span class="muted">${g.pages} Seiten</span>
        </label>`).join("");
      groupsEl.dataset.groups = JSON.stringify(groups.map(g => g.name));
      importBtn.hidden = false;
      setStatus("");
    } catch (e) {
      setStatus(e.message, "error");
    }
  });

  const poll = async () => {
    const st = await api("/api/onenote/status");
    if (st.running) {
      setStatus(`${st.phase} … ${st.total ? `${st.done} / ${st.total}` : ""}`, "pending");
      setTimeout(poll, 1000);
      return;
    }
    importBtn.disabled = false;
    if (st.error) { setStatus("Import fehlgeschlagen: " + st.error, "error"); return; }
    if (st.result) {
      const r = st.result;
      setStatus(`Fertig: ${r.days} Tage, ${r.weeks} Wochen, ${r.months} Monate, ${r.reviews} Reviews, ${r.notes} Notizen, ${r.images} Bilder übernommen`
        + (r.skipped_existing ? ` · ${r.skipped_existing} schon vorhanden` : "")
        + (r.skipped_empty ? ` · ${r.skipped_empty} leere Vorlagen übersprungen` : ""), "saved");
      document.dispatchEvent(new CustomEvent("pages:changed"));
    }
  };

  importBtn.addEventListener("click", async () => {
    const names = JSON.parse(groupsEl.dataset.groups || "[]");
    const selected = [...groupsEl.querySelectorAll("input[data-group-index]:checked")].map(cb => names[Number(cb.dataset.groupIndex)]);
    if (!selected.length) { setStatus("Wähle mindestens einen Bereich aus.", "error"); return; }
    importBtn.disabled = true;
    try {
      await api("/api/onenote/import", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ groups: selected }),
      });
    } catch (e) {
      importBtn.disabled = false;
      setStatus(e.message, "error");
      return;
    }
    poll();
  });
  // Laeuft schon ein Import (z. B. Seite neu geladen), Fortschritt weiter zeigen.
  api("/api/onenote/status").then(st => { if (st.running) { importBtn.hidden = false; importBtn.disabled = true; poll(); } });
}

/* Springt zu einer Einstellungen-Karte (Sidebar-Unternavigation, siehe nav.js,
   sowie "Vorlagen verwalten" im Journal-Editor) - klappt sie bei Bedarf auf
   und hebt sie kurz hervor, damit sie sofort auffindbar ist statt in der
   Seite gesucht werden zu muessen. */
export async function goToSettingsCard(key) {
  if (state.view !== "settings") await openSettings();
  expandCollapsibleCard(SETTINGS_COLLAPSE_KEY, key);
  const card = document.querySelector(`.settings-card[data-settings-card="${key}"]`);
  scrollAndHighlight(card);
}

/* Springt aus dem Journal-Editor direkt zur Vorlagenverwaltung in den
   Einstellungen (schliesst dafuer erst ein offenes Modal). */
async function goToJournalTemplateSettings() {
  await flushJournal();
  document.getElementById("modal-overlay").classList.remove("visible");
  await goToSettingsCard("journal-templates");
}

/* ---------- Journal-Vorlagen (Einstellungen) ---------- */

const TEMPLATE_DEFAULT_LABELS = { day: "Tag", week: "Woche", month: "Monat", review: "Review" };

async function renderJournalTemplatesSettings() {
  initQuillFormats();
  const host = document.getElementById("journal-tpl-editor");
  host.innerHTML = `<div class="journal-quill"></div>`;
  const tplQuill = new Quill(host.querySelector(".journal-quill"), {
    theme: "snow",
    placeholder: "Struktur der Vorlage – Überschriften, Listen, Platzhalter…",
    modules: { toolbar: { container: JOURNAL_TOOLBAR } },
  });

  const form = document.getElementById("journal-tpl-form");
  const nameInput = document.getElementById("journal-tpl-name");
  const defaultSelect = document.getElementById("journal-tpl-default");
  const submitBtn = document.getElementById("journal-tpl-submit");
  const cancelBtn = document.getElementById("journal-tpl-cancel");
  let editingId = null;
  let editingPosition = 0;

  const resetForm = () => {
    editingId = null;
    editingPosition = 0;
    nameInput.value = "";
    defaultSelect.value = "";
    tplQuill.setContents([]);
    submitBtn.textContent = "Vorlage anlegen";
    cancelBtn.hidden = true;
  };

  const renderList = async () => {
    const templates = await getJournalTemplates(true);
    const list = document.getElementById("journal-tpl-list");
    list.innerHTML = "";
    if (!templates.length) {
      list.innerHTML = `<div class="empty-state">Noch keine Vorlagen angelegt.</div>`;
      return;
    }
    list.innerHTML = `<div class="journal-tpl-list-title">Bereits angelegte Vorlagen</div>`;
    for (const tpl of templates) {
      const row = document.createElement("div");
      row.className = "journal-tpl-row";
      row.innerHTML = `
        <div class="journal-tpl-row-name"><span class="journal-tpl-row-icon">${ICON_JOURNAL}</span>${escapeHtml(tpl.name)}${tpl.default_for ? `<span class="badge-tag">Standard: ${TEMPLATE_DEFAULT_LABELS[tpl.default_for] || tpl.default_for}</span>` : ""}</div>
        <div class="journal-tpl-row-actions">
          <button type="button" class="nb-icon-btn tpl-edit" aria-label="Vorlage bearbeiten" title="Bearbeiten">✎</button>
          <button type="button" class="nb-icon-btn nb-delete tpl-delete" aria-label="Vorlage löschen" title="Löschen">×</button>
        </div>`;
      row.querySelector(".tpl-edit").addEventListener("click", () => {
        editingId = tpl.id;
        editingPosition = tpl.position;
        nameInput.value = tpl.name;
        defaultSelect.value = tpl.default_for || "";
        tplQuill.setContents([]);
        tplQuill.clipboard.dangerouslyPasteHTML(tpl.content_html || "");
        submitBtn.textContent = "Änderungen speichern";
        cancelBtn.hidden = false;
        nameInput.focus();
      });
      row.querySelector(".tpl-delete").addEventListener("click", async () => {
        if (!await confirmDelete(`Vorlage „${tpl.name}“ wirklich löschen?`)) return;
        await api(`/api/journal-templates/${tpl.id}`, { method: "DELETE" });
        if (editingId === tpl.id) resetForm();
        await renderList();
      });
      list.appendChild(row);
    }
  };

  form.onsubmit = async (e) => {
    e.preventDefault();
    const name = nameInput.value.trim();
    if (!name) return;
    const payload = {
      name,
      content_html: tplQuill.getText().trim() ? tplQuill.root.innerHTML : "",
      position: editingPosition,
      default_for: defaultSelect.value || null,
    };
    try {
      if (editingId) {
        await api(`/api/journal-templates/${editingId}`, {
          method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
        });
      } else {
        await api("/api/journal-templates", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
        });
      }
      resetForm();
      await renderList();
    } catch (err) {
      showAppError(err.message);
    }
  };
  cancelBtn.onclick = resetForm;

  resetForm();
  await renderList();
}

/* ---------- Tags-Verwaltung (Einstellungen) ---------- */

/* Mit Namen statt nur Hex-Werten: die Farbfelder haben keinen sichtbaren Text,
   ein Screenreader las bisher zehnmal nur "Schaltflaeche" vor. Der Name ist die
   einzige Moeglichkeit, sie auseinanderzuhalten. */
const TAG_PRESET_COLORS = [
  { hex: "#6c95ff", name: "Hellblau" },
  { hex: "#3ddc84", name: "Grün" },
  { hex: "#ff6b6b", name: "Rot" },
  { hex: "#ffa94d", name: "Orange" },
  { hex: "#ffd43b", name: "Gelb" },
  { hex: "#c792ea", name: "Violett" },
  { hex: "#4dd4d0", name: "Türkis" },
  { hex: "#ff8fc7", name: "Rosa" },
  { hex: "#8b93a1", name: "Grau" },
  { hex: "#4f8cff", name: "Blau" },
];

let editingTagId = null;

function renderTagSwatches(selectedColor) {
  const row = document.getElementById("tag-swatch-row");
  row.innerHTML = TAG_PRESET_COLORS.map(c => {
    // aria-pressed statt nur der CSS-Klasse "active": welche Farbe gewaehlt
    // ist, war bisher rein visuell erkennbar.
    const active = c.hex.toLowerCase() === (selectedColor || "").toLowerCase();
    return `<button type="button" class="tag-swatch${active ? " active" : ""}" style="background:${c.hex}"`
      + ` data-color="${c.hex}" aria-label="Farbe ${escapeHtml(c.name)}" aria-pressed="${active}"></button>`;
  }).join("");
  row.querySelectorAll(".tag-swatch").forEach(btn => {
    btn.addEventListener("click", () => {
      document.getElementById("tag-color-input").value = btn.dataset.color;
      row.querySelectorAll(".tag-swatch").forEach(b => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-pressed", String(b === btn));
      });
    });
  });
}

async function renderTagsSettings() {
  const form = document.getElementById("tag-form");
  const nameInput = document.getElementById("tag-name-input");
  const groupInput = document.getElementById("tag-group-input");
  const colorInput = document.getElementById("tag-color-input");
  const submitBtn = document.getElementById("tag-form-submit");
  const cancelBtn = document.getElementById("tag-form-cancel");

  function resetForm() {
    editingTagId = null;
    form.reset();
    colorInput.value = TAG_PRESET_COLORS[0];
    renderTagSwatches(colorInput.value);
    submitBtn.textContent = "Tag anlegen";
    cancelBtn.hidden = true;
  }

  cancelBtn.onclick = resetForm;

  form.onsubmit = async (e) => {
    e.preventDefault();
    const payload = { name: nameInput.value.trim(), color: colorInput.value, tag_group: groupInput.value.trim() };
    if (!payload.name) return;
    try {
      if (editingTagId) {
        await api(`/api/tags/${editingTagId}`, {
          method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
        });
      } else {
        await api("/api/tags", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
        });
      }
      invalidateTagsCache();
      resetForm();
      await renderTagsList();
      await renderTagFilter();
    } catch (err) {
      showAppError(err.message);
    }
  };

  resetForm();
  await renderTagsList();
}

async function renderTagsList() {
  const [tags, stats] = await Promise.all([getTags(true), api("/api/tag-stats")]);
  const statsById = new Map(stats.map(s => [s.id, s]));

  const groupOptions = document.getElementById("tag-group-options");
  const groups = [...new Set(tags.map(t => t.tag_group).filter(Boolean))];
  groupOptions.innerHTML = groups.map(g => `<option value="${escapeHtml(g)}">`).join("");

  const list = document.getElementById("tag-list");
  list.innerHTML = "";
  if (!tags.length) {
    list.innerHTML = `<div class="empty-state">Noch keine Tags angelegt.</div>`;
    return;
  }

  const byGroup = new Map();
  for (const t of tags) {
    const g = t.tag_group || "Ohne Gruppe";
    if (!byGroup.has(g)) byGroup.set(g, []);
    byGroup.get(g).push(t);
  }

  for (const [group, groupTags] of byGroup) {
    const block = document.createElement("div");
    block.className = "tag-group-block";
    block.innerHTML = `<div class="tag-group-title">${escapeHtml(group)}</div><div class="tag-group-rows"></div>`;
    const rowsEl = block.querySelector(".tag-group-rows");
    for (const t of groupTags) {
      const s = statsById.get(t.id) || { trade_count: 0, net_usd: 0, winrate: 0 };
      const row = document.createElement("div");
      row.className = "tag-row";
      row.innerHTML = `
        <div class="tag-row-top">
          <div class="tag-row-name"><span class="tag-color-dot" style="background:${safeColor(t.color)}"></span>${escapeHtml(t.name)}</div>
          <div class="tag-row-actions">
            <button type="button" class="nb-icon-btn tag-edit" aria-label="Tag bearbeiten" title="Bearbeiten">✎</button>
            <button type="button" class="nb-icon-btn nb-delete tag-delete" aria-label="Tag löschen" title="Löschen">×</button>
          </div>
        </div>
        <div class="tag-row-stats">${s.trade_count} Trade(s) · <span class="${cls(s.net_usd)}">${fmtSigned(s.net_usd)} $</span> · Winrate ${fmtNum(s.winrate, 1)}%</div>
      `;
      row.querySelector(".tag-edit").addEventListener("click", () => {
        editingTagId = t.id;
        document.getElementById("tag-name-input").value = t.name;
        document.getElementById("tag-group-input").value = t.tag_group || "";
        document.getElementById("tag-color-input").value = t.color;
        renderTagSwatches(t.color);
        document.getElementById("tag-form-submit").textContent = "Speichern";
        document.getElementById("tag-form-cancel").hidden = false;
        document.getElementById("tag-name-input").focus();
      });
      row.querySelector(".tag-delete").addEventListener("click", async () => {
        const msg = s.trade_count
          ? `Tag "${t.name}" wirklich löschen? Er ist ${s.trade_count} Trade(s) zugewiesen - die Zuordnung geht dabei verloren.`
          : `Tag "${t.name}" wirklich löschen?`;
        if (!await confirmDelete(msg, false)) return;
        await api(`/api/tags/${t.id}`, { method: "DELETE" });
        invalidateTagsCache();
        await renderTagsList();
        await renderTagFilter();
        if (state.view === "day" && state.currentDay) populateDay(document.getElementById("content"), state.currentDay);
      });
      rowsEl.appendChild(row);
    }
    list.appendChild(block);
  }
}

function backupStatusText(b) {
  const parts = [`Ziel: ${b.target}`];
  parts.push(b.last_at ? `Letzte Sicherung: ${new Date(b.last_at).toLocaleString("de-DE")}` : "Noch keine Sicherung.");
  if (b.last_error) parts.push(`Letzter Fehler: ${b.last_error}`);
  return parts.join(" · ");
}

async function renderBackupSettings() {
  const input = document.getElementById("backup-dir-input");
  const statusEl = document.getElementById("backup-status");
  const runBtn = document.getElementById("backup-run-btn");
  const show = (b) => {
    statusEl.textContent = backupStatusText(b);
    statusEl.classList.toggle("neg", !!b.last_error);
  };
  const b = await api("/api/backup");
  input.value = b.backup_dir;
  input.placeholder = `Zielordner (leer = ${b.default_dir})`;
  show(b);

  document.getElementById("backup-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      show(await api("/api/backup", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ backup_dir: input.value.trim() }),
      }));
    } catch (err) {
      statusEl.textContent = err.message;
      statusEl.classList.add("neg");
    }
  };
  runBtn.onclick = async () => {
    runBtn.disabled = true;
    statusEl.textContent = "Sichere …";
    try {
      const res = await api("/api/backup/run", { method: "POST" });
      show(res);
      statusEl.textContent += ` · ${res.images_copied} neue Bilder kopiert`;
    } catch (err) {
      statusEl.textContent = err.message;
      statusEl.classList.add("neg");
    } finally {
      runBtn.disabled = false;
    }
  };
}

async function renderSettingsAccountDelete() {
  const select = document.getElementById("settings-account-select");
  const btn = document.getElementById("settings-account-delete-btn");
  const accounts = await api("/api/accounts");

  if (!accounts.length) {
    select.innerHTML = "";
    select.disabled = true;
    btn.disabled = true;
    document.getElementById("settings-account-hint").textContent = "Keine Konten vorhanden.";
    return;
  }
  select.disabled = false;
  btn.disabled = false;
  document.getElementById("settings-account-hint").textContent = "";
  select.innerHTML = accounts.map(a => `<option value="${a.id}">${escapeHtml(a.name)}</option>`).join("");

  btn.onclick = async () => {
    const acc = accounts.find(a => String(a.id) === select.value);
    if (!acc) return;
    const deleted = await deleteAccountFlow(acc.id, acc.name);
    if (deleted) await renderSettingsAccountDelete();
  };
}
export function fmtDuration(sec) {
  sec = Math.round(sec);
  if (sec < 60) return `${sec} Sek`;
  const m = Math.floor(sec / 60), s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")} Min`;
}

/* CFDs (MT5) werden in Lots gehandelt, Futures (NinjaTrader-Import) in
   Kontrakten - die Herkunft (source) entscheidet automatisch, welche
   Einheit angezeigt wird. Aeltere Trades ohne gespeicherte Groesse (vor
   Einfuehrung dieses Felds) zeigen "-". */
