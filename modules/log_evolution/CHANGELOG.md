# Changelog

## 1.0.3

- The dotted chart is far lighter on the browser: large logs open and scroll smoothly on slower computers.
- The dotted chart is larger, and pointing at a dot also names its activity and the time of day.
- Other is drawn behind the named activities in the dotted chart. It used to cover them.
- Colours follow the rest of the platform. Weeks are labelled with their first day.
- Chart tooltips are readable in dark mode.
- When a chart cannot be loaded, the page says why and offers to try again. It used to look like an empty log.
- When an update of a chart fails, the chart already shown stays. It used to disappear.

## 1.0.2

- The dates below the dotted chart are those of the log. They used to be moved into the time zone of whoever looked at them.
- Opens much faster on large logs and needs less memory. The figures are the same as before.
- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 1.0.1

- After a filter was applied to the log, the page could keep showing the figures of the unfiltered log. They are computed again now.
