# Changelog

## 1.0.5

- The dashboard card **Bottlenecks** is called **Slowest steps** and says that it shows only the steps that take far longer than a typical one, not where most time goes. The output of the same name is renamed too.
- One word for each quantity, here and in the modules next to it: cycle time is a time per case, throughput is cases per day, time spent is the time at an activity. So **Activity throughput**, which counts events, is **Activity frequency**, **Activity sojourn times** is **Time spent per activity**, and **Lead time** is **Avg cycle time (lead time)**. The figures are the same.
- The page looks like the other modules now: the same tiles, chart colours and spacing as Performance Metrics (Java).
- **Time span** shows the length of the log as its figure and the first and last day underneath. **Median cycle** and **P90 cycle** are now called **Median cycle time** and **P90 cycle time**.
- The name of an activity in the table opens its activity view. It used to be a small arrow that appeared on hover.
- A long table starts with 25 rows and a **Show all** button, so logs with hundreds of activities stay fast.
- A median, p90 or p95 near the very end of the histogram is marked on the last bar. Its line used to be missing.
- On a phone the p90 and p95 labels no longer overlap, and long activity names leave room for the figures.
- When figures cannot be loaded, the page says why and offers to try again. The other figures stay.
- When an update of the figures fails, those already shown stay. A failed update used to replace them with an error.
- Chart tooltips are readable in dark mode.
- The help of the Activity frequency card says what it counts: events per activity.
- The table of slow steps says that it lists only unusually slow steps, not where most time goes in total.
- The tiles of the **Performance KPIs** card have the names and the unit of the page, for example **Avg cycle time** and `3.3 cases/day`.
- Tiles stand two in a row on a phone.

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
