# Changelog

## 1.0.3

- A filter applied to the other log is followed. The comparison used to keep the figures of the unfiltered log.
- The number on an activity in the process map counts all of its events. It was too low for an activity that ends some cases and not others.
- Variants with the same difference always appear in the same order.

## 1.0.2

- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- Graphs can be downloaded as an image.
- The change next to a figure is easier to read: darker colours in light mode, lighter ones in dark mode.
- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 1.0.1

- A comparison is computed again after the log's data changed, so MATE AI sees the same comparison as the page.
