# MATE demo: voice-over script

Total 3:37. Times are when each line starts in the video.
Edit `src/demo/script.json`, then run `node tts.mjs && node voiceover.mjs`.

**0:00** · `intro`

> MATE is an open-source platform for process science. Researchers turn their methods into modules, and analysts run them. We build a module, share it, and use modules on a real process.

**0:14** · `ch1`

_(no voice-over)_

**0:17** · `setup` · Set up

> Clone the repository and run make install once. Make lite then starts MATE locally, with a sample log already loaded.

**0:26** · `scaffold` · Scaffold

> The command make new creates a working module in its own folder, much like generating a component in Angular. It holds a manifest, a Python handler, a layout, a guide and tests.

**0:41** · `code` · Manifest and handler

> The manifest cites the paper and lists the data the method needs. The handler is a Python class. It runs long computations as jobs and queries the log with DuckDB.

**0:55** · `library` · On the platform

> In development mode the module appears without a restart. Its page already runs on the sample log.

**1:05** · `studio` · Studio

> In the Studio, we edit the page as users see it, without frontend code. We drag in the dataset, shrink the table, and make the new card a bar chart. Saving writes the layout file.

**1:23** · `settings` · Module settings

> A parameter declared in the manifest becomes a control on the page. The handler receives it as an argument. Each change reruns the analysis on the selected log.

**1:38** · `test` · Test and validate

> Make test runs the module's tests. Make validate checks the manifest, guide and layout.

**1:46** · `ch2`

_(no voice-over)_

**1:49** · `push` · Pull request

> A module is one folder, so sharing it leaves the platform code unchanged. We commit it and open a pull request.

**1:58** · `contrib` · From pull request to platform

> The MATE team reviews each contribution. After the merge, the module reaches every user with the next deployment. Your paper is cited wherever the module appears.

**2:10** · `ch3`

_(no voice-over)_

**2:13** · `ai` · MATE AI

> Now the analyst's side. The log is Request for Payment, from the BPI Challenge 2020. We ask MATE AI about complexity and change. It answers with figures from the log and links to modules.

**2:31** · `complexity` · Complexity

> The Complexity module computes entropy and related measures from a 2022 paper by Augusto, Mendling, Vidgof and Wurm. Its About panel cites and links the paper.

**2:46** · `pot` · Performance Over Time

> Performance Over Time shows the average cycle time per period. Shaded bands mark when the process changed.

**2:54** · `cv4cdd` · CV4CDD

> The bands come from CV4CDD, which implements the paper Looking for Change, by Kraus and van der Aa. It reads the log as a similarity image, and a trained model detects drifts. Here, a sudden drift in December 2017, then incremental change. The module links their paper and training data.

**3:19** · `synergy` · Cross-module

> Each method stays its own module, and their results combine in one view.

**3:26** · `outro`

> MATE is a work in progress. Turn your own method or paper into a module and contribute it. Try MATE at mate.uni-muenster.de.

