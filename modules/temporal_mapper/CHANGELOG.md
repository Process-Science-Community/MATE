# Changelog

## 0.2.2

- Reads only the columns it needs, so large logs need less memory. The results are the same as before.

## 0.2.1

- When an administrator locks the settings, the controls above the map are read-only, show the administrator's values, and the map uses them. Changed values used to be computed anyway.

## 0.2.0

- The mapping parameters (method, similarity, PCA, loops, temporal edges) are settings now, saved per event log.
