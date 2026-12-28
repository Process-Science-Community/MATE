# Changelog

## 1.0.4

- Downloads give the run and the format you chose. Before, every button returned run 1 as CSV.
- The page has the same layout and controls as the other modules. The number of simulated logs is now a number field.
- A **Cancel** button stops a run from the page, and the reason of a failed run stays on the page.
- After a reload, the button that starts a run waits until the page knows whether one is still going, so none is started twice.
- The handover tables are shaded again by probability, and their columns carry the resource names.
- **Activity mix** names every activity, and it and **Time of day** have a legend.
- Chart tooltips are readable in dark mode.
- When the result cannot be loaded, the page and the dashboard cards say so. Before, they offered a new run.
- The page no longer asks the server for new runs every 15 seconds. It looks when you open it or come back to its tab.
- An update of AgentSimulator keeps the stored result. It used to ask for a new run.
- The axis of the cycle time chart uses one unit. It used to change from hours to days on the way, as in `47.1h-2.1d`.
- The names of the five fidelity scores are no longer cut off.
- Cycle times and the run time read like in the other modules, for example `~2 d 1 h` instead of `49.25h`.
- The badge for changed options reads **Re-run to apply**, as in Actor Performance.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.
- AI guidance and MCP read the same stored result as the page after an update of the module.

## 1.0.3

- The same log and settings now give the same simulated logs and scores every time. Before, each run drew new random numbers: on a test log the distance REDD was 14.6 h in one run and 11.4 h in the next.
- After a filter was applied to the log or a cell was edited, the result of the earlier data is no longer shown. The page asks for a new run.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 1.0.2

- The panel's run options are read-only and show the administrator's values when an administrator has locked the settings. Before, the panel let you change them, but the run used the locked values.
- The run button waits for the saved settings. A click before they had loaded replaced them with the defaults.
- Removed upstream files the module does not use (figure, command list, requirements file, a leftover test input).

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
