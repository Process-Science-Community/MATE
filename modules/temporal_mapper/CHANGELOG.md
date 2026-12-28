# Changelog

## 0.2.3

- The last map is there again when you reload the page or come back to it. It used to be gone, and you had to build it anew.
- The controls look like those of the other modules. Layout, colours, spacing, sizes and arrows moved into the settings gear on the map.
- A map of a large log is built several times faster. The states, arrows and distances are the same as before.
- Maps with thousands of arrows no longer freeze the page.
- Values outside the allowed range are corrected when you leave the field. A map that could not be built says why and offers **Try again**.
- **Most frequent patterns** reads "A → B" instead of the internal name, and an activity links to its page.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.

## 0.2.2

- Reads only the columns it needs, so large logs need less memory. The results are the same as before.

## 0.2.1

- When an administrator locks the settings, the controls above the map are read-only, show the administrator's values, and the map uses them. Changed values used to be computed anyway.

## 0.2.0

- The mapping parameters (method, similarity, PCA, loops, temporal edges) are settings now, saved per event log.
