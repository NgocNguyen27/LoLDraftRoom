import {$, champName, escapeHtml, normalize, showNotice, ui} from "./shared.mjs";

function updateTeamFields(form, copySelection = false) {
  const usingGrid = form.elements.source.value === "grid" && ui.grid.teams.length > 0;
  for (const [name, suffix] of [["team", "Team"], ["opponent", "Opponent"]]) {
    const demo = form.elements[name];
    const grid = form.elements["grid" + suffix];
    if (copySelection) {
      if (usingGrid) grid.value = demo.value;
      else demo.value = grid.value || demo.value;
    }
    demo.disabled = usingGrid;
    grid.disabled = !usingGrid;
    $("#demo" + suffix + "Field").hidden = usingGrid;
    $("#grid" + suffix + "Field").hidden = !usingGrid;
  }
}

function updateDraftSettings(form) {
  const {actions, games} = ui.result.state;
  const active = actions.length > 0;
  const lcsChoices = games.length > 0 && form.elements.rules.value === "lcs";
  form.elements.side.disabled = active || lcsChoices;
  form.elements.first.disabled = active || lcsChoices;
  form.elements.rules.disabled = active;
  form.elements.patch.disabled = active || games.length > 0;
  $("#patchHelp").textContent = form.elements.patch.disabled
    ? "Start a new series to change the tournament patch."
    : "Choose the event’s patch to apply LCS champion restrictions. Add event-specific disables below.";
}

function openSettings() {
  if (!ui.result || ui.busy) return;
  const config = ui.result.state.config;
  const form = $("#settingsForm");
  for (const field of ["team","opponent","side","first","format","source","rules","patch"]) form.elements[field].value = config[field];
  for (const field of ["comfort","disabled"]) form.elements[field].value = config[field].map(champName).join(", ");
  form.elements.plannedPick.value = config.plannedPick ? champName(config.plannedPick) : "";
  form.elements.fearless.checked = config.fearless;
  const names = ["Cloud9 Kia", "FlyQuest", "Team Liquid Alienware", "LYON"];
  $("#teamOptions").innerHTML = names.map(name => '<option value="' + escapeHtml(name) + '"></option>').join("");
  const gridOptions = '<option value="">Choose a GRID team</option>' + ui.grid.teams
    .map(name => '<option value="' + escapeHtml(name) + '">' + escapeHtml(name) + '</option>').join("");
  for (const [field, name] of [["gridTeam", "team"], ["gridOpponent", "opponent"]]) {
    const select = form.elements[field];
    select.innerHTML = gridOptions;
    select.value = ui.grid.teams.find(team => team.toLowerCase() === config[name].toLowerCase()) || "";
  }
  updateTeamFields(form);
  updateDraftSettings(form);
  $("#settingsError").textContent = "";
  $("#settingsDialog").showModal();
}

function readChampionList(raw) {
  return raw.split(",").map(piece=>piece.trim()).filter(Boolean).map(piece=>{
    const row = ui.champions.find(champ=>normalize(champ.name) === normalize(piece) || normalize(champ.id) === normalize(piece));
    if (!row) throw new Error('Champion "' + piece + '" wasn’t found.');
    return row.id;
  });
}

export function bindSettings(operation) {
  $("#settingsButton").addEventListener("click", openSettings);
  $("#resetSeries").addEventListener("click", ()=>{
    if (!window.confirm("Clear this series and its Fearless history?")) return;
    operation({type:"new-series"}, () => {
      $("#settingsDialog").close();
      showNotice("New series started.", "info");
    }, $("#settingsError"));
  });
  $("#settingsForm").elements.source.addEventListener("change", event => updateTeamFields(event.target.form, true));
  $("#settingsForm").elements.rules.addEventListener("change", event => updateDraftSettings(event.target.form));
  $("#settingsForm").addEventListener("submit", event=>{
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    try {
      const config = Object.fromEntries(fields);
      for (const field of ["side", "first", "rules", "patch"]) {
        config[field] ??= form.elements[field].value;
      }
      if (fields.has("gridTeam")) {
        config.team = fields.get("gridTeam");
        config.opponent = fields.get("gridOpponent");
        delete config.gridTeam;
        delete config.gridOpponent;
      }
      if (config.team.trim().toLowerCase() === config.opponent.trim().toLowerCase()) {
        throw new Error("Choose two different teams.");
      }
      config.format = Number(config.format);
      config.fearless = form.elements.fearless.checked;
      config.comfort = readChampionList(config.comfort);
      config.disabled = readChampionList(config.disabled);
      const planned = readChampionList(config.plannedPick);
      if (planned.length > 1) throw new Error("Choose one planned pick to protect.");
      config.plannedPick = planned[0] || "";
      const draft = ui.result.state;
      const matchupChanged = ["team", "opponent"].some(name =>
        config[name].trim().toLowerCase() !== draft.config[name].toLowerCase());
      const resetMatchup = matchupChanged && Boolean(draft.actions.length || draft.games.length);
      if (resetMatchup && !window.confirm("Start a new series with these teams? This clears the current draft and series results.")) return;
      operation({type:"settings", config, resetMatchup}, () => $("#settingsDialog").close(), $("#settingsError"));
    } catch (error) { $("#settingsError").textContent = error.message; }
  });
}
