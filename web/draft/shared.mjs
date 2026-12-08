export const $ = (query) => document.querySelector(query);
export const storageKey = "draft-room-state-v2";
export const previousDraftKey = "draft-room-state-v1";
export const gridReadyKey = "draft-room-grid-ready";
export const ui = {
  result: null, champions: [], catalog: new Map(), grid: {games: 0, teams: []},
  role: "All", busy: false,
};

export function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, match => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[match]);
}

export function titleCase(value) {
  return value[0].toUpperCase() + value.slice(1);
}

export function normalize(value) {
  return value.toLowerCase().replace(/[^a-z0-9]/g, "");
}

export function showNotice(message = "", status = "warning") {
  const notice = $("#notice");
  notice.textContent = message;
  notice.dataset.status = status;
  notice.hidden = !message;
}

export function champName(id) {
  return ui.catalog.get(id)?.name || id || "No ban";
}

export function portrait(id) {
  const row = ui.catalog.get(id);
  const label = champName(id);
  if (row?.image) return '<img src="' + escapeHtml(row.image) + '" alt="" loading="lazy" decoding="async" data-initial="' + escapeHtml(label.slice(0,2)) + '">';
  return '<span class="initial">' + escapeHtml(label.slice(0,2)) + "</span>";
}

export function roleIcon(role, hint) {
  return '<img class="role-icon" src="/roles/' + escapeHtml(role.toLowerCase())
    + '.png" alt="" title="' + escapeHtml(hint) + '">';
}

export function signedPoints(value, digits = 1) {
  return (value > 0 ? "+" : value < 0 ? "−" : "") + Math.abs(value).toFixed(digits);
}

export function canApply(action, id) {
  const next = ui.result?.next;
  return !ui.busy && action && next && action.side === next.side && action.kind === next.kind
    && action.phase === next.phase && (!id || !ui.result.blocked[id]);
}
