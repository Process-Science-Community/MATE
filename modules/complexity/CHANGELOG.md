# Changelog

## 1.0.4

- The **Complexity metrics** card showed **Distinct traces** a hundred times too high, for example 500% instead of 5%. The module page was right.
- The two tables stand side by side on wide screens and fit on a phone without scrolling sideways.
- When loading fails, the page says why and offers **Try again**. Cards say so too.
- When an update of the figures fails, those already shown stay. A failed update used to replace them with an error.

## 1.0.3

- The Lempel-Ziv measure is named after the parsing it uses, LZ78. The texts said LZ76, a different count. The figure is unchanged.
- Opens much faster on large logs and needs less memory. The figures are the same as before.
- The charts no longer write size warnings to the browser console.

## 1.0.2

- After a filter was applied to the log, the page could keep showing the figures of the unfiltered log. They are computed again now.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
