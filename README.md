# Draft Room

A local League of Legends tournament draft workspace for pre-match rehearsal. Configure the matchup, record picks and bans, and get suggestions based on draft legality, team history, and composition.

## Run in PyCharm

Open this folder and select a Python 3.11+ interpreter. In the PyCharm terminal:

```powershell
python -m pip install -r requirements.txt
python app.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). Keep the Python process running. Use `python app.py --port 8766` for a port conflict. Use the printed IP address for the application and its OAuth callback.

The app fetches Riot's Data Dragon catalog and uses Riot's CDN for champion icons. If Riot is unreachable, it uses its on-device cache or an offline roster with initials. The Data Dragon version is separate from the tournament patch. Use the event-disabled list to reflect that tournament's roster.

## Rehearse a draft

1. In **Match settings**, set both teams, your map side, first draft pick, and best-of format. You can add comfort picks and event-disabled champions.
2. Click a recommendation on the active team's panel or use the center champion pool to record a pick or ban. **Why?** opens the explanation. Filter the pool by role, composition trait, or availability. **Undo** reverses the last current-game action.
3. Your team is always on the left, with the **Draft assistant** and composition checklist below it. The opponent is on the right, with predictions from the same ranking logic. The center score follows the team order. When the other team acts first, the shortlist assumes its projected moves.
4. After all 20 slots, select **Record result**. Full Fearless carries forward picks made by both teams. Ordinary bans expire. Change map side and draft order between games. To clear series history, choose **Match settings → New series**.

The 6/6/4/4 pro snake sequence is anchored to first draft position, which can differ from map side under First Selection. The app simulates the chosen settings and enforces draft availability and series closure. Tournament officials manage First Selection rights, event-specific restrictions, delays and remakes. [Riot First Selection](https://lolesports.com/en-US/lolesports/news/season-start-2026-lol-esports) · [LCS rulebook §9.4](https://static.wikia.nocookie.net/lolesports_gamepedia_en/images/2/22/LCS_2026_Rulebook.pdf/revision/latest?cb=20260113065351#page=36)

## Draft edge and option swings

For two teams in the local GRID model, the board's 100-point draft edge shows the estimated advantage from picks and bans with team, roster and side strength set equal. It combines composition, known pairings, team familiarity and target bans with observed champion and patch performance and player–champion familiarity. The model learns each factor's weight from earlier GRID game outcomes. Demo and unsupported matchups use the original composition and scouting heuristic.

**Win outlook** shows a separate forecast for the actual matchup. Its first row uses team Elo, a rating based on the five players' past team results, and map side. The second adds the learned draft factors. The app assumes each team's latest complete lineup in the archive and uses the latest imported patch for patch-form features. The player rating measures results with prior lineups and has no individual performance data.

Before the board is full, the app projects both teams' remaining moves using its local draft heuristic. It weights the greedy completion at 60% and two near-best continuations at 20% each. The assistant compares up to 12 shortlisted candidates and pins the three highest ranked options. Each preview forces a different action and recalculates the projection. Its swing compares the resulting score with the current projection. If the opponent acts first, the previews assume the projected opponent moves before the next allied slot. Once drafting ends, the score uses the recorded picks and bans.

Open **Why?** on any suggestion to see its current-game Draft Edge swing, the signed GRID and Fearless adjustments, and the shortlist signals. Each card gives a short reason. The GRID ranking applies separate ban and pick weights. The early pick round adds a bounded adjustment for champion win records and contested picks. The final pick round adds role-filtered matchup evidence against already recorded opponent picks. These slot adjustments have their own held-out replay below. Cards show recent team usage, win records, specific matchups and tradeoffs when available. Routine open-role fit stays in **Why?**. **Why?** shows those contributions and any evidence with zero ranking weight. Draft Edge and Win outlook use the previously backtested model. The recommendation replay below tests the rank against observed drafts.

GRID scouting compares the champion's archive-wide record with the relevant team's record and team baseline. All rates show wins and sample sizes. It compares allied pair results, looks for opponent pairs a ban can disrupt, and displays how often an available partner was drafted with and without the targeted champion. These are historical associations across several patches and leagues. For opposing picks it uses game outcomes against one another and, where supported, same-role earned-gold differences near minute 15. Gold is read within 20 seconds of minute 15. Top, Mid and Bot roles are inferred only when a champion has the same role in every valid assignment of its recorded lineup. Matchups with fewer than five observed gold samples carry zero lane weight. Gold also reflects ganks and team play.

Under Full Fearless, picking a champion makes it unavailable to both teams in every later game of the current series. The strategy compares the projected future availability of champions for each option with their recorded pick usage on both teams and configured allied comfort. The adjustment weights the remaining games by how many are expected to be played under even game odds. An ordinary in-game ban still expires. Later game outcomes and full future drafts are outside this estimate.

Build the scouting summaries and retrain the win model with the authorized GRID checkout that matches the local import.

```powershell
python grid_scouting.py ..\stl-hackathon-2026-grid-starter
python evaluate_draft.py ..\stl-hackathon-2026-grid-starter --save-model
```

Restart the app to load both summaries. The ignored `.draft-room` output is tied to the exact imported database. Rebuild it after a fresh import.

The backtest selects regularization on a middle validation period, then scores the latest quarter of series. It uses the recorded starting players and completed drafts. Prior outcomes and champion histories come only from series whose last recorded game was on an earlier day. It scores forecasts with Brier score and log loss (lower is better), measures accuracy at 50%, and resamples whole series for paired uncertainty intervals.

On the current import, the 414 held-out games across 182 series yielded a Brier score of 0.2290 for team and side, 0.2279 when adding roster strength, and 0.2274 when adding the learned draft. The draft improvement of 0.0005 had a 95% interval of −0.0006 to +0.0017. The app marks the draft benefit as uncertain. This backtest covers completed drafts, while the board's early-draft projections and suggested counterfactuals remain untested against observed outcomes.

## Recommendation ranking backtest

```powershell
python backtest_recommendations.py ..\stl-hackathon-2026-grid-starter
```

The evaluator reconstructs the recorded first pick, map sides, ban/pick sequence and best-of format from GRID. It holds out the latest quarter of series and samples one game per holdout series and one decision from each of its four draft phases. Each policy has the same observed prefix and candidate pool. Except for the ablated feature, it uses the live shortlist, draft projection and ranking rules. For earlier scouting, it uses only series whose final game was on an earlier UTC day. Team and player ratings and lineups come from the same earlier history. The game patch is available before the draft. The replay uses the champion catalog and the documented Locke release cutoff. Per-event disabled lists and team-specific comfort settings are unavailable.

The ranking benchmark reports top-one and top-three agreement with the recorded action, plus mean reciprocal rank across the shortlist. It compares the previous ranking, the full ranking and ablations of champion records, pairings, head-to-head game results, inferred lane gold and Fearless strategy. Lane and Fearless also have separate eligible-position summaries. These metrics show agreement with pro decisions. A logged game reveals only the outcome of the draft that was actually played.

A second test compares held-out winner probabilities using the original strength-and-draft features and versions that add evidence for the observed picks and bans. The Fearless outcome feature measures how earlier picks changed the pool entering a later game. Forecasts include the team, recorded starting players and side. Regularization is selected before the holdout. The report includes Brier score, log loss, accuracy and paired 95% intervals that resample whole series. Neither test establishes what would have happened if a team had accepted a different recommendation.

On the January 24–October 13, 2026 holdout, the full ranker put the recorded action in its top three on 8.65% of 728 decisions, versus 7.69% for the previous ranker. The change was +0.96 percentage points with a paired 95% interval of −1.24 to +3.16. The full ranker matched more bans and fewer picks. Every individual top-three ablation interval crossed zero. On 412 completed games, adding the new evidence changed Brier score from 0.227806 to 0.227855, with 61.7% winner accuracy both ways.

The aggregate results are written to `.draft-room/recommendation-backtest.json`. An ignored, database-specific replay cache makes subsequent runs faster. `--workers 1` runs the evaluator without worker processes. [Riot's Fearless rollout](https://lolesports.com/en-PH/news/fearless-draft-takes-over-2025) · [Locke release patch](https://www.leagueoflegends.com/en-us/news/game-updates/league-of-legends-patch-26-13-notes/)

### Role-specific duos

GRID duo counts use drafts where the Bot and Support or Mid and Jungle could each be inferred consistently from the five champions. Pick rate uses those role-resolved team drafts as the denominator. Win rate uses the games played with the duo. Draft Room weighs outcomes with the partner relative to each champion's results with other partners, downweights sparse samples, and weighs Bot–Support more heavily than Mid–Jungle.

When a strong duo is available, recommendations can name specific picks in the same phase. A pick that would expose a heavily used partner to second bans carries a timing penalty when a supported backup is missing. An opponent that has already shown one member of a strong duo can make the remaining partner a second-phase ban target. The duo adjustments affect recommendation ranking. Their separate held-out replay is described below.

## Tune the ban and pick rankings

```powershell
python tune_ranking.py ..\stl-hackathon-2026-grid-starter --save-weights
python tune_ranking.py ..\stl-hackathon-2026-grid-starter --audit-weights
```

The tuner chooses a separate profile for bans and picks by reciprocal rank within the top three, using the middle validation period. The profiles are frozen before replaying the final quarter of series. The audit holds the tuned draft and role/priority weights fixed while removing scouting and Fearless signals. All reports and weights stay in the ignored `.draft-room` directory. Restart Draft Room after saving the new weights. Weight files are tied to the local import.

The tuned ranker matched the recorded action in its top three on 11.68% of 728 held-out decisions, up from 8.65%. Pick agreement rose from 9.07% to 13.46% (95% interval for the change +0.27 to +8.79 percentage points). Ban agreement rose from 8.24% to 9.89% (interval −1.65 to +4.67). Role fit and recent GRID pick priorities accounted for most of the improvement. With those kept and the extra scouting and Fearless adjustments removed, agreement was 9.34% for bans and 13.74% for picks. Every interval for the added signals included or touched zero. Both validation-selected profiles are saved, with zero-weight evidence still available for review. The archive observes wins only for drafts that were played.

## Phase and duo backtest

```powershell
python backtest_phase_duos.py ..\stl-hackathon-2026-grid-starter
```

This replays all picks and second-phase bans in compatible drafts from the same chronological holdout. Each decision uses the recorded prefix, the existing frozen ban and pick weights, and only scouting from series whose final game was on an earlier UTC day. The observed earlier games of a current series supply its known Fearless locks. Four policies share the legal champion pool and projection. They differ in whether phase-specific and lane-duo adjustments apply to the shortlist and final rank.

The report includes top-one and top-three agreement with the recorded action, mean reciprocal rank within the shortlist, and paired 95% top-three intervals that resample entire series. Early and late picks are reported separately. The duo-denial subgroup includes second-phase bans whose full-policy shortlist carried a positive duo bonus. Agreement measures how closely the ranking matches the recorded pro decisions. The archive observes the winner only for the draft that was played.

On the January 24–October 13, 2026 holdout, 421 games from 182 series yielded 4,210 picks and 1,684 second-phase bans. Adding both adjustments moved pick agreement from 13.90% to 15.18% (paired 95% interval for the change +0.42 to +2.11 percentage points). The gain came from early picks, which went from 9.86% to 12.31%. Late picks changed from 19.95% to 19.48%, with the interval crossing zero. Duo weights alone lifted overall pick agreement to 14.99%. Adding phase weights on top of duo weights raised it by 0.19 percentage points (interval −0.39 to +0.74). Second-phase ban agreement rose from 10.45% to 10.93% with duo weights (interval −0.06 to +0.94). Results are saved to `.draft-room/phase-duo-backtest.json`.

## AI connections

The draft board currently operates locally. The following connection instructions apply when the chat interface is enabled.

Open **AI settings** in Draft Room. To use your own key, paste it in **OpenAI API key**, optionally enter a model ID, and click **Use API key**. The default model is GPT-5 mini. The app checks the key when you send a strategy question and reports API errors alongside the local answer. API usage is billed separately to your OpenAI API project. The key lives in server memory for this browser session and is cleared when you disconnect or restart the app. Enter the key only in the local AI settings field. [OpenAI API keys](https://platform.openai.com/api-keys) · [API billing](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)

For ChatGPT plan usage, select **Continue with ChatGPT** from the same dialog, sign in through OpenAI, and grant plan usage if available on your account. The app uses OpenAI's loopback flow for local apps. Either connection can be turned off for typed strategy questions while keeping the full draft and local analysis available.

ChatGPT receives the typed question, manually recorded draft and a locally computed candidate shortlist. Imported GRID rows, team history and match counts stay in the local application. The local rules engine validates actions. Access and refresh tokens stay in server memory. Sign in again after restarting the process. **Forget account** clears the local registration metadata. A hosted deployment requires a separate supported OAuth configuration. [OpenAI sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) · [Inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)

## Import GRID history

The default **Synthetic demo** source uses invented sample drafts. For official historical data, use a GRID checkout under a license that permits your use. The hackathon starter license was tied to the event period, including judging. Check your rights before using event data after that period. Keep the checkout outside the project, and keep the generated database in its ignored runtime directory.

```powershell
python history.py ..\stl-hackathon-2026-grid-starter --team 'Cloud9 Kia' --team 'FlyQuest' --max-series 40
```

To load every team in the checkout, run the same command with no `--team` filters and `--max-series 0`.

The importer reads the series index and completed, valid game and roster metadata. It also reads Zstandard event feeds for bans when available. Games without a complete ban log still count for pick analysis. Re-importing a series replaces its entries. Reload and choose **Local GRID import** under **Scouting data**. Pick either team from the imported roster in **Match settings** and save to load their respective scouting histories. Changing teams during an active series asks before clearing the draft and series results. The two teams can be from different leagues or have zero head-to-head games.

Scouting uses up to 36 recent games per team and prefers the configured map side with at least eight games. The candidate shortlist weighs recent pick frequency, comfort champions, roles, engage, frontline, damage mix, curated pairings, and archive-wide GRID evidence. The final rank adds the current-game draft swing and Fearless pool adjustment. The [coaching instructions](COACHING.md) explain what the assistant looks for. [GRID schema](https://github.com/cloud9esports/stl-hackathon-2026-grid-starter) · [GRID license](https://github.com/cloud9esports/stl-hackathon-2026-grid-starter/blob/main/LICENSE.md)

## Assets and verification

Official square champion icons are served from Riot's Data Dragon endpoint. The app includes Riot's non-endorsement notice and works independently of the game client. Follow Riot's registration and audit process before public rollout and check asset permission for submission footage. [Riot policies](https://developer.riotgames.com/policies/general) · [Data Dragon](https://developer.riotgames.com/docs/lol#data-dragon)

Run the workflow tests with `python -m unittest -v` and the JavaScript syntax check with `node --check web/app.js`. See [HACKATHON.md](HACKATHON.md) for Devpost submission requirements.
