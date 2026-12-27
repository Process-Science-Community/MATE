# Changelog

## 1.0.3

- Reads only the columns it needs, so large logs need less memory. The figures are the same as before.
- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 1.0.2

- After a filter was applied to the log, the page could keep showing the figures of the unfiltered log. They are computed again now.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
