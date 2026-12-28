# Changelog

## 1.0.4

- The metric tables are readable at every width: short labels no longer break across lines, and descriptions are shown on phones too.
- The page says when the edit distance and the structural variety use only the most frequent variants.
- The matrix of action pairs shows each probability as a number, and a row's activity links to its page.
- When loading fails, the page and the cards say so. The matrix used to read "No transitions to display."
- When an update of the figures fails, those already shown stay. A failed update used to replace them with an error.

## 1.0.3

- The Lempel-Ziv measure is named after the parsing it uses, LZ78. The texts said LZ76, a different count. The figure is unchanged.
- Reads only the columns it needs, so large logs need less memory. The figures are the same as before.

## 1.0.2

- After a filter was applied to the log, the page could keep showing the figures of the unfiltered log. They are computed again now.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
