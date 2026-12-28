# Changelog

## 1.0.4

- The controls are called **Slice by**, **Period**, **Slices**, **Metrics** and **Same scale (0–1)**, and look like those of the other modules.
- The chart stays visible while new slices are computed. When loading fails, the page says so, offers **Try again** and keeps the controls.
- A drift in the last slice was counted in the legend but not drawn. With slices shorter than a day, drifts could be shaded in the wrong place. Both are fixed, and the tooltip names the drift.
- Metrics keep their colour when another one is removed. One chart shows at most 8 metrics, so no two lines share a colour.
- The page says when slices lack a value and when a sliding window stops before the end of the log.
- The dashboard card uses the platform's chart colours and says when it could not load.

## 1.0.3

- The Lempel-Ziv measure is named after the parsing it uses, LZ78. The texts said LZ76, a different count. The figure is unchanged.
- Reads only the columns it needs, so large logs need less memory. The figures are the same as before.
- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 1.0.2

- After a filter was applied to the log, the page could keep showing the figures of the unfiltered log. They are computed again now.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
