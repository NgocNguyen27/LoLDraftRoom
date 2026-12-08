import {$, canApply, gridReadyKey, previousDraftKey, showNotice, storageKey, ui} from "./draft/shared.mjs";
import {renderBoard, renderDraftScore, renderPool} from "./draft/board.mjs";
import {renderRecommendations, showRecommendation} from "./draft/recommendations.mjs";
import {bindSettings} from "./draft/settings.mjs";

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Request failed.");
  return data;
}

function saveState() {
  try { localStorage.setItem(storageKey, JSON.stringify(ui.result.state)); } catch { /* optional */ }
}

function render() {
  renderBoard();
  renderPool();
  renderDraftScore();
  renderRecommendations();
}

async function operation(op, onComplete, dialogError = null) {
  if (!ui.result || ui.busy) return;
  ui.busy = true;
  showNotice();
  if (dialogError) dialogError.textContent = "";
  render();
  try {
    const response = await api("/api/draft", {state: ui.result.state, operation: op});
    ui.result = response;
    saveState();
    if (response.notice) showNotice(response.notice);
    if (onComplete) onComplete(response);
  } catch (error) {
    if (dialogError) dialogError.textContent = error.message;
    else showNotice(error.message);
  } finally {
    ui.busy = false;
    render();
  }
}

function apply(id, action = ui.result?.next) {
  if (canApply(action, id)) operation({type:"apply", id, side:action.side, kind:action.kind});
}

document.addEventListener("error", event => {
  const img = event.target;
  if (!(img instanceof HTMLImageElement) || !img.dataset.initial) return;
  const label = document.createElement("span");
  label.className = "initial";
  label.textContent = img.dataset.initial;
  img.replaceWith(label);
}, true);

bindSettings(operation);
$("#choiceActions").addEventListener("click", event => {
  const button = event.target.closest("[data-axis]");
  const turn = ui.result?.choiceTurn;
  if (turn && button && !button.disabled) {
    operation({type:"choose", team:turn.team, axis:button.dataset.axis, value:button.dataset.value});
  }
});
document.querySelectorAll(".close-dialog").forEach(button => button.addEventListener("click", ()=>button.closest("dialog").close()));
for (const [selector, opponent] of [["#recommendations", false], ["#opponentRecommendations", true]]) {
  $(selector).addEventListener("click", event => {
    const why = event.target.closest("[data-recommendation]");
    if (why) {
      showRecommendation(Number(why.dataset.recommendation), opponent);
      return;
    }
    const choice = event.target.closest("[data-apply-recommendation]");
    if (!choice || choice.disabled) return;
    const {analysis} = ui.result;
    const rows = opponent ? analysis.opponentRecommendations : analysis.recommendations;
    const action = opponent ? analysis.nextOpponent : analysis.nextUs;
    const row = rows[Number(choice.dataset.applyRecommendation)];
    if (row && action && row.kind === action.kind) apply(row.id, action);
  });
}
$("#filters").addEventListener("click", event=>{
  const button = event.target.closest("[data-role]");
  if (!button || !ui.result) return;
  ui.role = button.dataset.role;
  for (const choice of $("#filters").children) choice.setAttribute("aria-pressed", String(choice === button));
  renderPool();
});
$("#champSearch").addEventListener("input", ()=>ui.result && renderPool());
$("#availableOnly").addEventListener("change", ()=>ui.result && renderPool());
$("#compositionFilter").addEventListener("change", ()=>ui.result && renderPool());
$("#skipButton").addEventListener("click", ()=>apply(null));
$("#champGrid").addEventListener("click", event=>{
  const button = event.target.closest("[data-champ]");
  if (button && !button.disabled) apply(button.dataset.champ);
});
$("#undoButton").addEventListener("click", () => operation({type:"undo"}));
$("#clearButton").addEventListener("click", ()=>{
  if (window.confirm("Clear this game's picks and bans?"))
    operation({type:"new-game"}, () => showNotice("Draft cleared.", "info"));
});
$("#completeButton").addEventListener("click", ()=>{
  const config = ui.result.state.config;
  $('[data-winner="us"]').textContent = config.team;
  $('[data-winner="them"]').textContent = config.opponent;
  $("#resultDialog").showModal();
});
$("#resultDialog").addEventListener("click", event=>{
  const button = event.target.closest("[data-winner]");
  if (!button) return;
  $("#resultDialog").close();
  operation({type:"finish",winner:button.dataset.winner}, () => showNotice("Game recorded.", "info"));
});

async function start() {
  try {
    const data = await api("/api/bootstrap");
    ui.result = data;
    ui.champions = data.champions;
    ui.catalog = new Map(data.champions.map(row=>[row.id,row]));
    ui.grid = data.grid;
    ui.patch = data.patch;
    const patchSelect = $("#settingsForm").elements.patch;
    patchSelect.add(new Option("Custom · manual disables", ""));
    for (const patch of data.tournamentPatches) patchSelect.add(new Option("LCS " + patch, patch));
    for (const {label} of data.analysis.composition) $("#compositionFilter").add(new Option(label, label));
    let cleared = false;
    try {
      const gridJustBecameAvailable = data.grid.games > 0 && !localStorage.getItem(gridReadyKey);
      const saved = localStorage.getItem(storageKey);
      const oldDraft = saved ? null : JSON.parse(localStorage.getItem(previousDraftKey) || "null");
      const previous = saved ? JSON.parse(saved) : oldDraft?.config
        ? {config: oldDraft.config, actions: [], games: []} : null;
      if (previous) {
        if (gridJustBecameAvailable && previous.config?.source === "demo") previous.config.source = "grid";
        ui.result = await api("/api/draft", {state:previous, operation:{type:"inspect"}});
        cleared = Boolean(oldDraft?.actions?.length || oldDraft?.games?.length);
      }
      localStorage.setItem(storageKey, JSON.stringify(ui.result.state));
      localStorage.removeItem(previousDraftKey);
      if (gridJustBecameAvailable) localStorage.setItem(gridReadyKey, "1");
    } catch { /* use the fresh server-provided state */ }
    render();
    if (cleared) showNotice("Picks and bans cleared. Your match settings were kept.", "info");
  } catch (error) { showNotice("Draft Room could not load. " + error.message); }
}

start();
