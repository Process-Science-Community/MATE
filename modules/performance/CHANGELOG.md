# Changelog

## 1.0.4

- The number on an activity in the process map counts all of its events. It was too low for an activity that ends some cases and not others.
- The share of total time counts only events that were followed by another one, as the average does. The last event of a case has no time of its own.
- A cycle time is counted in the bar of the histogram whose range holds it. Some were counted one bar further on.
- Variants are counted the same way every time when two events of a case have the same timestamp.
- With a filter applied to the log, the tiles Cases, Events, Variants and Time span show the filtered log, like all other figures on the page. They used to show the whole log.

## 1.0.3

- Opens much faster on large logs and needs a fraction of the memory: the figures are the same as before.
- Logs with events that have no activity name no longer end in an error.
- The bottleneck card shows the name of every activity. It used to leave out every other one.
- The link to an activity also shows on touch screens and when reached by keyboard.
- The charts no longer write size warnings to the browser console.

## 1.0.2

- The card help no longer says that running cases are excluded and that medians are used. Every case counts: a running or cancelled case is measured up to its last event, and nights and waiting are included. Bottlenecks use the average time until the next event.
- The page no longer shows a Lead time tile, because it was the same number as Avg cycle time. The Lead time card figure stays and is now labelled "Lead time (same as avg cycle)".
- The page heading "Critical bottlenecks" is now "Slowest steps compared with the others".

## 1.0.1

- After a filter was applied to the log, the page could keep showing the figures of the unfiltered log. They are computed again now.
