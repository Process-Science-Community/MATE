# Changelog

## 1.0.2

- Only administrators can upload and delete detection models. Every account shares them, and a model file can contain operations that read files on the server. Choosing a model stays open to everyone.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
