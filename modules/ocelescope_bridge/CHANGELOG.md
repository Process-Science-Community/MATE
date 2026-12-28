# Changelog

## 0.2.3

- A plugin's page is rebuilt: a list of runs instead of tabs, with **Stop** and **Run again**, and a run is deleted only after you confirm.
- A run that fails because of its settings names the fields and what is wrong with each, for example `Top: should be less than or equal to 50`. It used to show the plugin library's raw error.
- With the keyboard, the focus stays with the run after **Run again** and **Stop**. It used to jump to the top of the page.
- After a reload, **Run** and **Run again** wait until the page knows whether a run is still going, so none is started twice.
- Long tables have pages, and a large graph is drawn as one image, so the page stays fast.
- After a reload, a setup of the runtime that is still going shows its progress again and cannot be started twice.
- An update of Ocelescope Bridge no longer deletes the results of your plugins.
- Choice lists a plugin computes appear at once when you open its page again.
- Removing or updating a plugin no longer breaks a run of it that is in progress.
- A plugin that starts programs of its own no longer leaves them running after its run.
- Objects related without a qualifier no longer add an empty choice to the qualifier list.
- A new runtime always gets the package versions the bridge was tested with. An installed one stays.
- When memory runs out, the server stops the plugin first.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.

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
