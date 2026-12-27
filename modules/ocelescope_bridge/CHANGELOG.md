# Changelog

## 0.2.2

- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 0.2.1

- A cancelled or interrupted run is shown as failed and can be deleted. It used to stay "running".
- A run that fails while its results are stored no longer leaves files behind.
- A failed run always shows its reason. Some showed "Run not found".
- Deleting a run while another one finishes no longer loses the other run's result.
- Plugins placed in the plugin folder by hand become modules as soon as someone opens the bridge's
  page, without a restart.
- Removing a plugin no longer deletes the unpacked files of a plugin with a similar name.
- A plugin with a very long name no longer breaks the module list, and it can run.
- A newly added plugin is read once instead of twice.
- Output files are stored as they are instead of as text, which takes a quarter less space.
- The run time limit on the bridge applies to every plugin again, as in 0.1.0, unless the plugin has a
  limit of its own.

## 0.2.0

- Every installed plugin is now a module of its own, with its own tile, page, settings and guide.
  The bridge's page only sets up the runtime and manages the plugins.
- Results from 0.1.0 appear on the page of the plugin that made them.
- Of two installed versions of the same plugin, the newer one is used.
- Graphs no longer reach past the bottom of their card.
- Plugins are no longer read again on every server start.

## 0.1.0

- First version.
