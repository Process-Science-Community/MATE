# Changelog

## 0.1.3

- The page is rebuilt: a searchable list of plugins, and a list of runs instead of tabs with the new buttons **Stop** and **Run again**. A run is deleted only after you confirm.
- With the keyboard, the focus stays with the run after **Run again** and **Stop**.
- After a reload, **Run** and **Run again** wait until the page knows whether a run is still going, so none is started twice.
- Long tables have pages, and a large graph is drawn as one image, so the page stays fast.
- Stopping a run ends its computation in the ProM engine too, and only that run. Before, it kept a processor core busy until the engine restarted, and other runs on the same log stopped with it.
- The Heuristics Miner finishes in seconds on large logs. It used to spend many minutes on output nobody sees.
- Several runs at once no longer block the engine, and one user's large log no longer delays the runs of others.
- A run that was stopped or cut off by a server restart is shown as failed with the reason. It used to stay "running" or vanish from the list.
- A plugin with several variants keeps them apart and in the same order after an engine restart.
- An update of ProM Bridge no longer deletes your runs.
- A large log no longer loses its session in the ProM engine while it is still being read in, when the engine is short of memory.
- After a change to the log's data, plugins never work with the earlier data.
- Very large Petri nets no longer hold up a run while their file is written: after a minute the result is kept without a download.
- Logs sent to ProM no longer contain two technical counters as attributes.
- Runs are limited to 25 minutes by default (before: 30), so the message says what happened before the server's own limit ends the job.
- Only administrators can point the module at another engine when the platform defines one, and the platform's access token is never sent to another address.
- Uploading a plugin package checks the unpacked size, so a manipulated archive cannot exhaust the engine's memory.
- Descriptions of ProM plugins no longer show HTML such as `<br/>`.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.

## 0.1.2

- Runs on the log's earlier data are cleared when the data changes, as the guide says. They used to stay in the list.

## 0.1.1

- Graphs no longer reach past the bottom of their card.

## 0.1.0

- First version.
