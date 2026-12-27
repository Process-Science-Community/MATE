# Changelog

## 1.0.3

- After a filter was applied to the log or a cell was edited, the result of the earlier data is no longer shown. The page asks for a new run.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.

## 1.0.2

- The panel's run options are read-only and show the administrator's values when an administrator has locked the settings. Before, the panel let you change them, but the run used the locked values.
- The run button waits for the saved settings. A click before they had loaded replaced them with the defaults.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
