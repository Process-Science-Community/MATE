# Changelog

## 1.0.3

- A detection needs much less computing time, because the model loads faster. The detected drifts are the same as before.
- The page tells apart that no detection has run, that it ran and found nothing, and that the results could not be loaded. The last case offers **Try again**; it used to read "No drifts detected yet". When only an update fails, the drifts already shown stay.
- With fewer cases than windows, a notice says how many windows are empty and which setting fixes it. The empty part of the map looked like a change of the process.
- Drift types have the same colours in the list, on the drift map and in the over-time modules. Labels on the map are easier to read.
- The notice about empty windows links to the log's Settings tab.

## 1.0.2

- Times are shown as they are in the log. They used to be moved into the time zone of whoever looked at them.
- After a filter was applied to the log or a cell was edited, the drifts of the earlier data are no longer shown. The page asks for a new run.
- Only administrators can upload and delete detection models. Every account shares them, and a model file can contain operations that read files on the server. Choosing a model stays open to everyone.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
