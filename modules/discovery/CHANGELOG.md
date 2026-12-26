# Changelog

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
