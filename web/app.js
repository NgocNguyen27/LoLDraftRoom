
"use strict";
const $ = (query) => document.querySelector(query);
const storageKey = "draft-room-state-v2";
const previousDraftKey = "draft-room-state-v1";
const gridReadyKey = "draft-room-grid-ready";
const ui = {
  result: null, champions: [], catalog: new Map(), grid: {games: 0, teams: []},
  role: "All", busy: false,
};

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, match => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[match]);
}

function titleCase(value) {
  return value[0].toUpperCase() + value.slice(1);
}

function normalize(value) {
  return value.toLowerCase().replace(/[^a-z0-9]/g, "");
}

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

function showNotice(message = "", status = "warning") {
  const notice = $("#notice");
  notice.textContent = message;
  notice.dataset.status = status;
  notice.hidden = !message;
}

function champName(id) {
  return ui.catalog.get(id)?.name || id || "No ban";
}

function portrait(id) {
  const row = ui.catalog.get(id);
  const label = champName(id);
  if (row?.image) return '<img src="' + escapeHtml(row.image) + '" alt="" loading="lazy" decoding="async" data-initial="' + escapeHtml(label.slice(0,2)) + '">';
  return '<span class="initial">' + escapeHtml(label.slice(0,2)) + "</span>";
}

function boardSides() {
  const {state, finished} = ui.result;
  const {side, first} = finished ? state.games.at(-1) : state.config;
  return {ours: side, theirs: side === "blue" ? "red" : "blue", first};
}

function teamName(side) {
  const {config} = ui.result.state;
  return side === boardSides().ours ? config.team : config.opponent;
}

const choiceLabels = {blue:"Blue side", red:"Red side", first:"First pick", second:"Second pick"};

function renderRightOfChoice(turn) {
  $("#rightOfChoice").hidden = !turn;
  if (!turn) return;
  const {team, opponent} = ui.result.state.config;
  const chooser = turn.team === "us" ? team : opponent;
  const previousChooser = turn.team === "us" ? opponent : team;
  const axes = turn.axis ? [turn.axis] : ["side", "order"];
  $("#choicePrompt").textContent = turn.previous
    ? previousChooser + " chose " + choiceLabels[turn.previous.value].toLowerCase() + ". "
      + chooser + " chooses " + (turn.axis === "side" ? "map side." : "pick order.")
    : chooser + " lost the previous game and chooses map side or pick order.";
  $("#choiceActions").innerHTML = axes.flatMap(axis => (axis === "side" ? ["blue", "red"] : ["first", "second"])
    .map(value => '<button type="button" class="button subtle" data-axis="' + axis
      + '" data-value="' + value + '"' + (ui.busy ? " disabled" : "") + '>' + choiceLabels[value] + "</button>")).join("");
}

function roleIcon(role, hint) {
  return '<img class="role-icon" src="/roles/' + escapeHtml(role.toLowerCase())
    + '.png" alt="" title="' + escapeHtml(hint) + '">';
}

function renderSlots(side, kind) {
  const {state, finished} = ui.result;
  const latest = finished ? state.games.at(-1).actions : state.actions;
  const order = finished ? latest : ui.result.order;
  return order.map((turn,index) => ({turn,index})).filter(item => item.turn.side === side && item.turn.kind === kind)
    .map(({index}, i) => {
      const move = latest[index];
      const current = latest.length === index && ui.result.next;
      const label = move ? champName(move.id) : (titleCase(kind) + " " + (i + 1));
      const face = move?.id ? portrait(move.id) : '<span aria-hidden="true">' + (move ? "–" : i + 1) + "</span>";
      const lane = kind === "pick" && ui.result.analysis.lanes?.[side]?.[move?.id];
      const laneText = lane?.role
        ? [lane.role + (lane.locked ? " · Locked" : ""), ...lane.flex.map(role => "Flex " + role)].join(" / ")
        : "Lane unresolved";
      const laneBadge = lane?.role
        ? '<strong>' + roleIcon(lane.role, lane.role + (lane.locked ? " · Locked" : ""))
          + (lane.locked ? '<span aria-hidden="true">🔒</span>' : "") + '</strong>'
          + (lane.flex.length ? '<small>' + lane.flex.map(role => roleIcon(role, "Flex " + role)).join("") + '</small>' : "")
        : "Lane ?";
      const caption = move?.id && kind === "pick" ? '<span class="pick-caption"><span class="name">'
        + escapeHtml(label) + '</span><span class="lane-tag" title="' + escapeHtml(lane?.detail || laneText)
        + '">' + laneBadge + '</span></span>' : "";
      return '<div class="slot' + (move?.id ? " filled" : "") + (current ? " current" : "")
        + '"' + (current ? ' aria-current="step"' : '')
        + ' title="' + escapeHtml(lane ? label + " · " + laneText + " · " + lane.detail : label)
        + '" aria-label="' + escapeHtml(lane ? label + " · " + laneText : label) + '">' + face + caption + "</div>";
    }).join("");
}

function renderBoard() {
  const {state, next, order, wins, finished, blocked, choiceTurn} = ui.result;
  const config = state.config;
  const game = state.games.length + (finished ? 0 : 1);
  const sides = boardSides();
  $("#matchup").textContent = config.team + " vs " + config.opponent + " · Best of " + config.format
    + (config.fearless ? " · Full Fearless" : " · Tournament Draft")
    + (config.patch ? " · Tournament patch " + config.patch : "");
  $("#turnPill").textContent = "GAME " + game;
  const turnTitle = choiceTurn ? "Right of Choice" : next ? teamName(next.side) + " to " + next.kind
    : finished ? "Series complete" : "Draft complete";
  if ($("#turnTitle").textContent !== turnTitle) $("#turnTitle").textContent = turnTitle;
  $("#undoButton").disabled = ui.busy || !state.actions.length;
  $("#clearButton").disabled = ui.busy || !state.actions.length;
  $("#skipButton").hidden = next?.kind !== "ban";
  $("#skipButton").disabled = ui.busy;
  $("#completeButton").hidden = Boolean(next || finished || choiceTurn);
  $("#completeButton").disabled = ui.busy;

  renderRightOfChoice(choiceTurn);
  $("#steps").hidden = Boolean(choiceTurn);
  $("#steps").innerHTML = ["First bans", "First picks", "Second bans", "Final picks"].map((label,index) => {
    const phase = index + 1;
    const bars = order.map((turn,index)=>({turn,index})).filter(item=>item.turn.phase === phase)
      .map(({turn,index}) => '<span class="step ' + turn.side
           + (index < state.actions.length || finished ? " passed" : "")
           + (index === state.actions.length && next ? " active" : "") + '" title="'
           + escapeHtml(teamName(turn.side) + " · " + turn.kind) + '"></span>').join("");
    return '<div class="phase"' + (next?.phase === phase ? ' aria-current="step"' : '')
      + '><div class="phase-label">' + label + '</div><div class="phase-bars">' + bars + "</div></div>";
  }).join("");

  for (const [selector, side, label, count] of [
    ["#ourTeam", sides.ours, "Our team", wins.us],
    ["#opponentTeam", sides.theirs, "Opponent", wins.them],
  ]) {
    const panel = $(selector);
    panel.dataset.side = choiceTurn ? "" : side;
    panel.classList.toggle("is-next", next?.side === side);
    const plans = !choiceTurn && ui.result.analysis.compPlans?.[side] || [];
    const lowSupport = choiceTurn ? [] : Object.entries(ui.result.analysis.lanes?.[side] || {})
      .filter(([, lane]) => lane.lowSupport)
      .map(([cid, lane]) => '<span title="' + escapeHtml(lane.lowSupport) + '">' + escapeHtml(lane.role + " · " + champName(cid)) + '</span>');
    const sideLabel = choiceTurn ? "Side pending" : titleCase(side) + " side" + (sides.first === side ? " · First pick" : "");
    panel.innerHTML = '<div class="team-label"><div><span class="side-label">' + sideLabel + '</span><h2>' + escapeHtml(teamName(side))
      + '</h2></div><span>' + label + ' · ' + count + (count === 1 ? ' win' : ' wins') + '</span></div>'
      + '<div class="picks" aria-label="Picks">' + renderSlots(side, "pick") + '</div>'
      + '<div class="ban-row"><span>BANS</span><div class="bans">' + renderSlots(side, "ban") + '</div></div>'
      + (plans.length ? '<p class="sample comp-plans">' + escapeHtml(plans.join(" · ")) + '</p>' : "")
      + (lowSupport.length ? '<p class="sample comp-plans">Low jungle attention · ' + lowSupport.join(", ") + '</p>' : "");
  }

  const fearless = Object.entries(blocked).filter(([,reason]) => reason.startsWith("Fearless"));
  $("#fearlessTray").hidden = !fearless.length;
  $("#fearlessTray").innerHTML = "<strong>Fearless locks · " + fearless.length + "</strong>" + fearless
    .map(([cid,reason]) => '<span title="' + escapeHtml(reason) + '">' + escapeHtml(champName(cid)) + "</span>").join("");
  $("#dataBadge").textContent = config.source === "grid" ? "GRID · " + ui.grid.games + " games" : "Synthetic demo data";
  $("#poolHint").textContent = next
    ? "Select a champion to " + next.kind + " for " + teamName(next.side) + "."
    : choiceTurn ? "Complete Right of Choice to start the draft." : "Champion selection is closed for this draft.";
}

function renderPool() {
  const {blocked, next} = ui.result;
  const query = normalize($("#champSearch").value);
  const trait = $("#compositionFilter").value;
  const results = ui.champions.filter(row => (ui.role === "All" || row.roles.includes(ui.role))
    && (!trait || row.composition.includes(trait))
    && (!query || normalize(row.name).includes(query) || normalize(row.id).includes(query))
    && (!$("#availableOnly").checked || !blocked[row.id]));
  $("#champGrid").innerHTML = results.map(row => {
    const reason = blocked[row.id];
    const label = row.name + (reason ? " · " + reason : "");
    return '<button type="button" class="champ" data-champ="' + escapeHtml(row.id) + '" title="'
      + escapeHtml(label) + '" aria-label="' + escapeHtml(label) + '"'
      + (reason || !next || ui.busy ? " disabled" : "") + '><span class="portrait">' + portrait(row.id)
      + '</span><span class="caption">' + escapeHtml(row.name) + "</span></button>";
  }).join("") || '<p class="empty">No champions match these filters.</p>';
  $("#poolCount").textContent = results.length + " shown · " + ui.champions.length + " in catalog"
    + (ui.patch ? " · Data Dragon " + ui.patch : "");
}

function renderDraftScore() {
  const {analysis: {draftScore: score}, state, choiceTurn} = ui.result;
  const panel = $("#draftScore");
  panel.hidden = !score || Boolean(choiceTurn);
  if (panel.hidden) return;
  const {team, opponent} = state.config;
  panel.dataset.side = boardSides().ours;
  const phase = score.projected ? "Projected" : "Final draft";
  $("#draftScorePhase").textContent = phase + (score.outlook ? " · GRID model" : " · 100 points");
  $("#draftScoreLabels").innerHTML = '<div class="score-team"><span>' + escapeHtml(team) + '</span><strong>'
    + score.ours.toFixed(1) + '</strong></div><div class="score-team"><strong>'
    + score.opponent.toFixed(1) + '</strong><span>' + escapeHtml(opponent) + '</span></div>';
  $("#draftScoreBar").setAttribute("aria-label", team + " " + score.ours + ", " + opponent + " " + score.opponent);
  $("#draftScoreFill").style.width = score.ours + "%";
  const favored = score.ours === score.opponent ? "Even draft" : (score.ours > score.opponent ? team : opponent) + " favored";
  const stage = score.projected
    ? (score.fullProjection ? "Uses projected picks and bans for both teams." : "Projection stopped when the legal pool ran out.")
    : "Based on the completed draft.";
  $("#draftScoreNote").innerHTML = "<strong>" + escapeHtml(favored) + "</strong> · " + stage;
  $("#draftScoreDrivers").textContent = score.drivers.map(driver =>
    driver.label + " favors " + (driver.points > 0 ? team : opponent) + " by " + Math.abs(driver.points).toFixed(1)
  ).join(" · ");
  renderMatchOutlook(score, team, opponent);
}

function renderMatchOutlook(score, team, opponent) {
  const {outlook} = score;
  $("#matchOutlook").hidden = !outlook;
  if (!outlook) return;

  const showSplit = (selector, ours) => {
    const oursText = ours.toFixed(1) + "%";
    const theirsText = (100 - ours).toFixed(1) + "%";
    const row = $(selector);
    row.textContent = oursText + " / " + theirsText;
    row.setAttribute("aria-label", team + " " + oursText + ", " + opponent + " " + theirsText);
  };
  showSplit("#strengthOutlook", outlook.strength);
  $("#draftOutlookRow").hidden = !score.fullProjection;
  if (score.fullProjection) showSplit("#draftOutlook", outlook.adjusted);
  const rosterNote = outlook.rostersKnown ? "Latest recorded GRID lineups" : "Roster strength unavailable for this matchup";
  const evidence = outlook.draftValidated ? "" : " · Draft benefit uncertain in backtest";
  $("#matchOutlookNote").textContent = rosterNote + " · Through " + outlook.dataThrough + evidence;
}

function signedPoints(value, digits = 1) {
  return (value > 0 ? "+" : value < 0 ? "−" : "") + Math.abs(value).toFixed(digits);
}

function canApply(action, id) {
  const next = ui.result?.next;
  return !ui.busy && action && next && action.side === next.side && action.kind === next.kind
    && action.phase === next.phase && (!id || !ui.result.blocked[id]);
}

function renderCardReasons(rows) {
  return rows.map(row => '<span class="rec-reason"><strong>' + escapeHtml(row.label) + '</strong> '
    + escapeHtml(row.text) + (row.context ? ' <span class="rec-context">(context)</span>' : '') + '</span>').join("");
}

function renderOptions(target, action, rows, opponent = false) {
  if (ui.result.choiceTurn) {
    $(target).innerHTML = '<p class="sample">Waiting for Right of Choice.</p>';
    return;
  }
  const label = action ? "Next " + action.kind : (opponent ? "Opponent draft complete" : "Our draft complete");
  const cards = rows.map((row, index) => {
    const swing = row.draftDelta == null ? null : row.draftDelta * (opponent ? -1 : 1);
    const swingClass = swing > 0 ? " gain" : swing < 0 ? " loss" : "";
    const impact = swing == null ? "Preview unavailable" : "<strong>Us " + signedPoints(swing)
      + "</strong><span>Opp " + signedPoints(-swing) + "</span>";
    const name = champName(row.id);
    const applyLabel = "Record " + (opponent ? "opponent " : "our ") + row.kind + " " + name;
    const lane = row.optionalFlex ? "Optional flex" : row.primaryLane ? roleIcon(row.primaryLane, row.primaryLane) : "";
    return '<div class="rec' + (row.optionalFlex ? " flex-rec" : index === 0 ? " primary-rec" : "") + '">'
      + '<button type="button" class="rec-select" data-apply-recommendation="' + index
      + '" aria-label="' + escapeHtml(applyLabel) + '"' + (canApply(action, row.id) ? "" : " disabled") + '>'
      + '<span class="rec-portrait">' + portrait(row.id) + '</span><span class="rec-name">' + escapeHtml(name)
      + (lane ? '<small class="rec-lane">' + lane + '</small>' : '') + '</span>'
      + '<span class="rec-impact' + swingClass + '">' + impact + '</span>'
      + '<span class="rec-summary">' + renderCardReasons(row.cardReasons) + '</span></button>'
      + '<button type="button" class="rec-why" data-recommendation="' + index
      + '" aria-label="Why ' + escapeHtml((opponent ? "opponent " : "") + row.kind + ' ' + name) + '?">Why?</button></div>';
  });
  const fallback = action ? '<p class="sample">No ranked options for this slot.</p>' : "";
  const hint = canApply(action) ? "Click to record" : "Draft Edge swing";
  const stage = rows[0]?.pickStage;
  const title = label + (stage ? " · " + stage : "");
  $(target).innerHTML = '<div class="rec-title">' + title
    + (cards.length ? '<span class="rec-basis">' + hint + '</span>' : '') + '</div>'
    + (cards.join("") || fallback);
}

function renderRecommendations() {
  const {analysis, next} = ui.result;
  const {nextUs, recommendations, nextOpponent, opponentRecommendations, sample} = analysis;
  renderOptions("#recommendations", nextUs, recommendations);
  renderOptions("#opponentRecommendations", nextOpponent, opponentRecommendations, true);
  const source = sample.source === "grid" ? "GRID" : "Synthetic demo";
  const scout = sample.opponentGames + " opponent games in " + source;
  const ready = nextUs && next && next.side !== nextUs.side ? "Assumes the opponent’s projected moves first." : "";
  $("#recommendationContext").textContent = nextUs ? [ready, scout].filter(Boolean).join(" · ") : "";
  const forecast = nextOpponent && next && next.side !== nextOpponent.side ? "Assumes our projected moves first." : "";
  $("#opponentContext").textContent = nextOpponent
    ? [forecast, "Ranked likely options using the same draft logic."].filter(Boolean).join(" ") : "";

  $("#compositionChecklist").innerHTML = analysis.composition.map(row => '<li class="'
    + (row.covered ? "covered" : "missing") + '"><span class="checkmark" aria-hidden="true">'
    + (row.covered ? "✓" : "○") + '</span><span>' + escapeHtml(row.label) + '</span><span class="check-status">'
    + (row.covered ? "Covered" : "Missing") + '</span></li>').join("");
  $("#openRoles").textContent = analysis.openRoles.length
    ? "Open roles · " + analysis.openRoles.join(", ") : "All five roles covered.";
}

function showRecommendation(index, opponent = false) {
  const {recommendations, opponentRecommendations, sample} = ui.result.analysis;
  const options = opponent ? opponentRecommendations : recommendations;
  const row = options[index];
  if (!row) return;
  const title = row.kind[0].toUpperCase() + row.kind.slice(1) + " " + champName(row.id);
  $("#recommendationTitle").textContent = title;
  $("#recommendationSubtitle").textContent = (opponent ? ui.result.state.config.opponent + " view · " : "")
    + "Option " + (index + 1) + " of " + options.length
    + (sample.outcomeGames ? " · GRID archive · " + sample.outcomeGames + " games" : "")
    + (row.rankTuned ? " · Tuned " + row.kind + " rank" : "");
  const line = (label, points, detail = "", digits = 3) => '<li><div><strong>' + escapeHtml(label)
    + '</strong>' + (detail ? '<p>' + escapeHtml(detail) + '</p>' : '') + '</div><span>'
    + (points == null ? '—' : signedPoints(points, digits)) + '</span></li>';
  const explain = entry => {
    if (!entry.rawPoints || entry.weight == null || entry.weight === 1) return entry.detail;
    const weight = entry.weight === 0 ? "Shown for context, zero ranking weight."
      : "Raw " + signedPoints(entry.rawPoints, 3) + " × " + entry.weight + " ranking weight.";
    return entry.detail + " " + weight;
  };
  const list = (title, rows, empty, digits = 3) => '<section><h3>' + title + '</h3>'
    + (rows.length ? '<ul>' + rows.map(entry => line(entry.label, entry.points, explain(entry), digits)).join('') + '</ul>'
      : '<p class="sample">' + empty + '</p>') + '</section>';
  const totals = row.optionalFlex
    ? line("Optional flex", null, "Draft Edge previews the champion pick. The lane plan is advisory.")
    : line("Draft Edge contribution", row.draftRankPoints, row.draftDelta == null
    ? "Projection unavailable." : signedPoints(row.draftDelta) + " draft points × " + row.rankWeights.draft + " weight.")
    + line("Draft fit and recent priorities", row.fitRankPoints,
      "Shortlist " + row.score.toFixed(2) + " ÷ " + row.shortlistScale + " × " + row.rankWeights.shortlist + " weight.")
    + line("GRID scouting", row.scoutingPoints) + line("Fearless future pool", row.fearlessPoints)
    + (row.pickStage ? line(row.pickStage === "Early pick" ? "Early pick priority" : "Late counterpick",
      row.stagePoints, "Slot-specific adjustment.") : "")
    + (row.duoReasons.length ? line("Duo strength and timing", row.duoPoints,
      "Pick rates use team drafts with both roles inferred. Win rates are for games played with the pair.") : "")
    + (row.strategyReasons?.length ? line("Draft strategy", row.strategyPoints,
      "Heuristic adjustment based on the visible drafts and available scouting.") : "")
    + line("Recommendation points", row.rankScore);
  const draftDrivers = row.swingDrivers.map(item => ({...item, detail: "Change in this factor after projecting the rest of the draft."}));
  $("#recommendationEvidence").innerHTML = '<div class="rec-dialog-summary">' + renderCardReasons(row.cardReasons) + '</div>'
    + '<section><h3>' + (row.optionalFlex ? "How to use this flex" : "How this option ranked") + '</h3><ul>' + totals + '</ul></section>'
    + list("Draft Edge factors", draftDrivers, "No measurable factor change at the displayed precision.", 1)
    + list("GRID scouting evidence", row.scoutingReasons, "No GRID outcome evidence for this option.")
    + (row.duoReasons.length && !row.optionalFlex ? list("Lane duo evidence", row.duoReasons, "") : "")
    + (row.strategyReasons?.length ? list("Draft strategy evidence", row.strategyReasons, "") : "")
    + (row.pickStage && !row.optionalFlex ? list("Pick phase evidence", row.stageReasons, "No supported slot-specific evidence for this champion.") : "")
    + list("Fearless series effect", row.fearlessReasons, "No later Fearless adjustment for this position.")
    + '<p class="sample">Small historical samples carry little or zero weight. Ranking adjustments are separate from the win outlook.</p>'
    + list("Shortlist signals", row.shortlistReasons, "This option entered the shortlist on GRID scouting evidence.");
  $("#recommendationDialog").showModal();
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

document.addEventListener("error", event => {
  const img = event.target;
  if (!(img instanceof HTMLImageElement) || !img.dataset.initial) return;
  const label = document.createElement("span");
  label.className = "initial";
  label.textContent = img.dataset.initial;
  img.replaceWith(label);
}, true);

$("#settingsButton").addEventListener("click", openSettings);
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

