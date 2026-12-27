# Changelog

## 1.1.0

- With token-based replay, an event whose activity the model does not have counts as a deviation, and its case no longer counts as conforming at the default threshold. The replay passes over such events, so a case full of them used to count as conforming. Fitness and precision are unchanged.
- The deviation table marks such an activity "not in model". With alignments it used to say "not in log".

## 1.0.4

- A BPMN file that defines its own XML entities is refused. Such a file could read other files on the server.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- The top deviations card shows the name of every activity. It used to leave out every other one.
- The link to a variant also shows on touch screens and when reached by keyboard.
- The charts no longer write size warnings to the browser console.

## 1.0.3

- After the log's data changes (a filter on the Events tab, edited cells, a new import), the old result is no longer shown as current. The page asks for a new run, and MATE AI and connected assistants (MCP) do not get the old result either.

## 1.0.2

- Saving a changed setting keeps the stored results. The new value applies from the next run, as before 1.0.1.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
