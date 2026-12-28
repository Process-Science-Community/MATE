# Changelog

## 1.0.3

- **Dwell** is called **time spent** now, as in Performance: it is the same quantity. The figures are the same.
- The page looks like the other modules now, with the same tiles and chart colours as Performance. Throughput reads `cases/day`.
- The chart grows with the number of rows, so names no longer overlap when you rank 25 of them. On a phone the names take less of the chart, and the hand-offs table shows both activities.
- The hand-offs tab explains what the wait measures.
- The chart tooltip is readable in dark mode.
- When a ranking cannot be loaded, the page says why and offers to try again.
- When an update of the figures fails, those already shown stay. A failed update used to replace them with an error.
- **Total time spent** and **Share**, by which the table is ranked, come right after the activity; the same for the waits of hand-offs. On a phone they were out of sight.
- Tiles stand two in a row on a phone, and their texts are no longer cut off.

## 1.0.2

- The bar chart shows the name of every activity. It used to leave out every other one.
- The charts no longer write size warnings to the browser console.

## 1.0.1

- Rebuilt on the current Java SDK.
