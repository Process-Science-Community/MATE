# Changelog

## 1.1.0

- Without an OpenAI or a Pinecone key, the page says which one is missing, what each is for and where to add it. **Run analysis**, **Re-index** and the chat stay off until then. They used to fail only after a click.
- After a reload, an analysis or an indexing that is still going shows its progress again. Before, a second one could be started next to it, and the providers charged for both. **Run analysis** and **Re-index** wait until the page knows whether one is going.
- An analysis and an indexing show their progress in the panel. Failed uploads, removals, indexing runs and chat questions show the reason; they used to fail without a message.
- "No drifts to explain" and "Drift detection has not run on this data" are two different messages now, on the page and on the dashboard card. A failed request offers **Try again**. When only an update fails, what is already shown stays.
- The earlier conversation about a drift is there again after a reload. It used to come back only with the next question. Only the owner of the log sees it.
- After the log's data has changed, explanations and conversations about the earlier data are no longer shown or continued. An update of the module keeps them; the next analysis used to delete the explanations of the version before.
- Drift types have the same colours as in CV4CDD. A drift can be selected with the keyboard.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.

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
