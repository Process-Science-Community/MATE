# Changelog

## 1.0.4

- Times are shown as they are in the log. They used to be moved into the time zone of whoever looked at them.
- After a filter was applied to the log or a cell was edited, drifts found in the earlier data are no longer listed.
- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- The panel no longer recomputes its drift list on every render.

## 1.0.3

- Viewers of a shared dashboard see the drifts of the log's owner. The **Concept drifts** card always asked them to run the detection first.
- A new explanation removes those of the log's earlier data. They used to stay next to it.

## 1.0.2

- Saving a changed limit keeps the stored explanations and chats. The new value applies from the next analysis, as before 1.0.1.
- A document whose file name contains a path is refused.

## 1.0.1

- Analysis settings (thresholds, methods) are saved per event log instead of per account. Change them on the log's Settings tab.
