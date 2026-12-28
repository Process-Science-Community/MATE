# Changelog

## 1.2.1

- The page stays usable while a Petri net or heuristics net is arranged. On a slow computer it used to freeze for many seconds.
- The prefix tree of a log with many variants opens. It shows the 400 most frequent nodes and says how many there are; drawing all of them froze the browser.
- When a model cannot be mined, for example because the ILP Miner is refused, **Graph settings** stays available and there is a **Try again** button.
- The whole graph and its toolbar fit on a small laptop screen without scrolling.
- The process map says "Working…" while a Backbone or Layered layout is computed.
- Graphs move to a new layout without animation when your system asks for reduced motion.
- The BPMN diagram opens centred when your system asks for reduced motion. It used to be partly outside the canvas. On a phone its legend no longer covers the toolbar.
- A graph is framed again when you change its direction. It used to end up in a corner of the canvas.
- Nodes of the prefix tree are as wide as their names need and no longer cover each other. A very long name is cut and shown on hover. Short names in the Petri net are no longer cut.
- The page opens faster: the part that draws BPMN diagrams is loaded only when you open the BPMN view.
- Results that are already on the page stay there when refreshing them in the background fails. An error used to replace them.
- The **Activity frequency** card's tooltip is readable in dark mode.
- The views can be switched with the arrow keys, and dashboard cards say when they could not be loaded.

## 1.2.0

- The page opens with the process map after a moment, also on very large logs. It used to wait until every model was mined, which took minutes on logs with many activities.
- The other models are mined when you open their view. The Petri net, process tree and BPMN diagram of the Inductive Miner are mined together, once.
- A model that was mined while the log's data changed is mined again instead of being shown.
- The AI interpretation is based on the process map alone, not on the size of the Petri net.
- The models are the same as before.
- After a filter was applied to the log or a cell was edited, the process map and every other model could keep showing the earlier data. They are computed again now.
- The number on an activity in the process map counts all of its events. It was too low for an activity that ends some cases and not others.
- Arranging a graph still works on a dashboard someone shared with you, where everything else is now for viewing only.

## 1.1.3

- Computes the first time you open it for a log, no longer right after every import. An administrator can switch that back on.
- Reads only the columns it needs, so large logs need less memory. The models are the same as before.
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
