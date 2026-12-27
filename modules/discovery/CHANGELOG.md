# Changelog

## 1.1.3

- Large graphs move smoothly while you pan and zoom.
- Graphs can be downloaded as an image.
- The activity frequency card shows the name of every activity. It used to leave out every other one.
- The activity frequency card no longer writes size warnings to the browser console.

## 1.1.2

- The noise and heuristics sliders are read-only when an administrator locked the settings or the log is not yours. They used to jump back without a message.
- Changing two thresholds quickly after each other keeps both.

## 1.1.1

- The heuristics net shows only the connections its thresholds keep. It used to draw every
  directly-follows pair, whatever the thresholds were.
- Dashboard cards and background runs use the log's own noise threshold instead of always 0.2.

## 1.1.0

- New setting `imf_noise_threshold` for the Infrequent Inductive Miner.
- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
