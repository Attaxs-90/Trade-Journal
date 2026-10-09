/* Aufzeichnungen & Dateien einer Tagebuch-Seite (Videos, Reports, Exporte aus
   den Nutzer-Ordnern, siehe app/media.py). Die Dateien werden nur gelesen:
   abspielen im Browser, im Standardprogramm oeffnen oder im Explorer zeigen. */

import { api, escapeHtml, showAppError } from './core.js';
import { promptDialog } from './dialogs.js';

const ICON_VIDEO = `<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="5" width="14" height="14" rx="2"/><path d="m16 10 6-3v10l-6-3z"/></svg>`;
export const ICON_VIDEO_SMALL = ICON_VIDEO;
const KIND_LABEL = { pdf: "PDF", image: "Bild", sheet: "Tabelle", html: "Report", slides: "Folien", doc: "Dokument", text: "Text", other: "Datei" };
// Diese Arten zeigt der Browser selbst an - alles andere oeffnet das Standardprogramm.
const BROWSER_KINDS = new Set(["pdf", "image", "html", "text"]);

function fmtSize(bytes) {
  if (bytes >= 1024 ** 3) return (bytes / 1024 ** 3).toFixed(1).replace(".", ",") + " GB";
  if (bytes >= 1024 ** 2) return Math.round(bytes / 1024 ** 2) + " MB";
  return Math.max(1, Math.round(bytes / 1024)) + " KB";
}

/* Datum-Praefix vom Videonamen abziehen - der Rest ist der Kommentar des
   Nutzers ("+5Pkt Super Entscheidungen getroffen!"). */
function displayName(f) {
  const stem = f.name.replace(/\.[^.]+$/, "");
  const time = stem.match(/^\d{4}-\d{2}-\d{2}\s(\d{2})-(\d{2})-\d{2}/);
  const rest = stem.replace(/^\d{4}-\d{2}-\d{2}(\s\d{2}-\d{2}-\d{2})?\s*/, "").replace(/^[-–]\s+/, "").trim();
  if (rest) return rest;
  return time ? `Aufzeichnung ${time[1]}:${time[2]} Uhr` : stem;
}

export async function renderMediaSection(host, entryType, refKey) {
  if (!host) return;
  const { files } = await api(`/api/media?entry_type=${entryType}&ref_key=${encodeURIComponent(refKey)}`);
  if (!host.isConnected) return;
  host.hidden = !files.length;
  if (!files.length) { host.innerHTML = ""; return; }
  const videos = files.filter(f => f.kind === "video");
  const docs = files.filter(f => f.kind !== "video");
  host.innerHTML = `
    <div class="page-section-label">Aufzeichnungen &amp; Dateien</div>
    ${videos.map(f => `
      <div class="media-video" data-id="${f.id}">
        <div class="media-video-head">
          <span class="media-video-icon">${ICON_VIDEO}</span>
          <span class="media-video-name" title="${escapeHtml(f.name)}">${escapeHtml(displayName(f))}</span>
          <span class="media-meta">${fmtSize(f.size)}</span>
          <button type="button" class="btn btn-secondary btn-sm media-play">Abspielen</button>
          <button type="button" class="btn btn-secondary btn-sm media-open" title="Im Standard-Videoplayer öffnen">Videoplayer</button>
          <button type="button" class="nb-icon-btn media-more" title="Mehr" aria-label="Weitere Aktionen">⋯</button>
        </div>
        <div class="media-player" hidden></div>
      </div>`).join("")}
    ${docs.length ? `<div class="media-docs">${docs.map(f => `
      <span class="media-doc" data-id="${f.id}" data-kind="${f.kind}">
        <button type="button" class="media-doc-open" title="${escapeHtml(f.folder ? f.folder + "\\" + f.name : f.name)}">
          <span class="media-doc-kind">${KIND_LABEL[f.kind] || "Datei"}</span>${escapeHtml(f.name)}
        </button>
        <button type="button" class="nb-icon-btn media-more" title="Mehr" aria-label="Weitere Aktionen">⋯</button>
      </span>`).join("")}</div>` : ""}`;

  const byId = new Map(files.map(f => [f.id, f]));
  host.querySelectorAll(".media-play").forEach(btn => {
    btn.onclick = () => {
      const box = btn.closest(".media-video");
      const player = box.querySelector(".media-player");
      if (!player.hidden) { player.hidden = true; player.innerHTML = ""; btn.textContent = "Abspielen"; return; }
      player.hidden = false;
      btn.textContent = "Schließen";
      player.innerHTML = `<video controls preload="metadata" src="/api/media/${box.dataset.id}/file"></video>
        <div class="media-player-hint" hidden>Dein Browser kann dieses Videoformat nicht abspielen – öffne es mit „Videoplayer“.</div>`;
      const video = player.querySelector("video");
      video.addEventListener("error", () => { player.querySelector(".media-player-hint").hidden = false; });
      video.play().catch(() => {});
    };
  });
  host.querySelectorAll(".media-open").forEach(btn => {
    btn.onclick = () => api(`/api/media/${btn.closest(".media-video").dataset.id}/open`, { method: "POST" });
  });
  host.querySelectorAll(".media-doc-open").forEach(btn => {
    btn.onclick = () => {
      const el = btn.closest(".media-doc");
      if (BROWSER_KINDS.has(el.dataset.kind)) window.open(`/api/media/${el.dataset.id}/file`, "_blank", "noopener");
      else api(`/api/media/${el.dataset.id}/open`, { method: "POST" });
    };
  });
  host.querySelectorAll(".media-more").forEach(btn => {
    btn.onclick = () => openMediaMenu(btn, byId.get(btn.closest("[data-id]").dataset.id), () => renderMediaSection(host, entryType, refKey));
  });
}

/* Kleines Menue je Datei: im Explorer zeigen, anderem Tag zuordnen, loesen. */
function openMediaMenu(anchor, f, onChanged) {
  document.querySelectorAll(".media-menu").forEach(m => m.remove());
  const menu = document.createElement("div");
  menu.className = "media-menu";
  menu.innerHTML = `
    <button type="button" data-act="reveal">Im Ordner zeigen</button>
    <button type="button" data-act="move">Anderem Tag zuordnen …</button>
    ${f.manual ? `<button type="button" data-act="auto">Automatische Zuordnung</button>` : ""}
    <button type="button" data-act="none">Von dieser Seite lösen</button>`;
  anchor.closest("[data-id]").appendChild(menu);
  const close = () => { menu.remove(); document.removeEventListener("click", outside, true); };
  const outside = (e) => { if (!menu.contains(e.target)) close(); };
  setTimeout(() => document.addEventListener("click", outside, true));
  menu.querySelectorAll("[data-act]").forEach(b => {
    b.onclick = async () => {
      close();
      if (b.dataset.act === "reveal") { await api(`/api/media/${f.id}/open?reveal=true`, { method: "POST" }); return; }
      await assignMedia(f, b.dataset.act);
      onChanged();
    };
  });
}

/* act: "move" (Datum abfragen), "auto" (manuelle Zuordnung entfernen), "none" (keiner Seite). */
export async function assignMedia(f, act) {
  let body = { entry_type: null };
  if (act === "none") body = { entry_type: "none" };
  if (act === "move") {
    const value = await promptDialog("Welchem Tag zuordnen? (TT.MM.JJJJ)", "");
    if (!value) return false;
    const m = value.trim().match(/^(\d{1,2})\.(\d{1,2})\.(\d{4})$/);
    if (!m) { showAppError(`„${value}“ ist kein Datum im Format TT.MM.JJJJ.`); return false; }
    body = { entry_type: "day", ref_key: `${m[3]}-${m[2].padStart(2, "0")}-${m[1].padStart(2, "0")}` };
  }
  await api(`/api/media/${f.id}/link`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return true;
}
