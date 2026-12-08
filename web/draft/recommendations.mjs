import {$, canApply, champName, escapeHtml, portrait, roleIcon, signedPoints, ui} from "./shared.mjs";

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

export function renderRecommendations() {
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

export function showRecommendation(index, opponent = false) {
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
