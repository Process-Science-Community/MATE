# Changelog

## 1.0.4

- The page has the same layout and controls as the other modules, and the class colours are the platform's.
- Only administrators see how to start the graph engine. Everyone else is told to ask an administrator.
- After a reload, a run that is still going shows its progress again. A **Cancel** button stops it, and the reason of a failed run stays on the page.
- After a reload, the button that starts a run waits until the page knows whether one is still going, so none is started twice.
- The rows of **Transitions** open with the keyboard too.
- When the result cannot be loaded, the page says so and offers a retry. Before, it looked as if there was no result.
- The page checks the graph engine every few seconds only for administrators while the engine is down. Others have **Check again**.
- An update of the module keeps the stored result. It used to ask for a new run.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.
- AI guidance and MCP read the same stored result as the page after an update of the module.

## 1.0.3

- After a filter was applied to the log or a cell was edited, the result of the earlier data is no longer shown. The page asks for a new run.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.

## 1.0.2

- The panel's run options are read-only and show the administrator's values when an administrator has locked the settings. Before, the panel let you change them, but the run used the locked values.
- The run button waits for the saved settings. A click before they had loaded replaced them with the defaults.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
