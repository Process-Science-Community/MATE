# Changelog

## 1.1.1

- Uploading a file MATE cannot read no longer deletes the model of the same name.
- The reference model, the technique and the buttons are in one row above the result. The model is picked from a list, and the bin next to it deletes it.
- A model that brings its own layout keeps it, with its pools. It used to be drawn anew, and only its first process.
- **Fit to view** centres the diagram when the system asks for reduced motion.
- Hovering a badge in the diagram explains its numbers.
- A check that is running is shown again after you reload the page or come back to it.
- After a reload, the button that starts a check waits until the page knows whether one is still going, so none is started twice.
- The page no longer asks for a check for a moment when the first one has just finished.
- Results that are already on the page stay there when refreshing them in the background fails. An error used to replace them.
- A problem stays on the page until you try again. A result that cannot be loaded says so and offers to try again; the page used to ask for a new model.
- The deviation tables show 100 rows at a time, so a log with thousands of variants stays fast, and a variant opens with the keyboard too.
- The page without a model links to Discovery, where you can mine one.
- The dashboard cards say when their data could not be loaded, instead of asking for a new check.
- An update of the module keeps the stored results. It used to ask for a new check.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.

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
