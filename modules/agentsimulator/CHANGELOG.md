# Changelog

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
