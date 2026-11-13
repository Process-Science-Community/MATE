# MATE demo: voice-over script

Total 4:59. Times are when each line starts in the video.
Edit `src/demo/script.json`, then run `node tts.mjs && node voiceover.mjs`.

**0:00** · `intro`

> This is MATE, an open-source, modular platform for process science. Analysts upload event logs and analyze them in the browser. Researchers publish their methods as modules that anyone can run. We will build a module, ship it to the platform, and then use MATE on a real process.

**0:21** · `ch1`

_(no voice-over)_

**0:24** · `setup` · Set up

> We clone the repository and run make install. Then make lite starts a local development stack. It needs no Docker and no configuration file. A sample log is already loaded.

**0:37** · `scaffold` · Scaffold

> Make new creates a working module, the way Angular generates a component. It writes the manifest, the Python handler, the layout, a user guide, and tests.

**0:50** · `code` · Manifest and handler

> The manifest holds the name, the license, and the required columns. It also declares one dataset with its route and a parameter. The handler is a Python class, and its routes query the event log with DuckDB. Long computations run as jobs that report progress.

**1:11** · `library` · On the platform

> In development mode, MATE loads the new module without a restart. We find it in the sample log's library. The page already has a slider, a Recount button, and a table.

**1:26** · `studio` · Studio

> In the Studio, we edit the page as users will see it. We drag the dataset onto the board and shrink the table to half width. Then we turn the new card into a bar chart beside the table. Save writes layout.json into the module folder. We wrote no frontend code.

**1:50** · `settings` · Module settings

> This is a module setting. The manifest declares a parameter called top, with a default of ten. On the page it becomes a slider, and the handler receives it as an argument. Each change reruns the route, so the table and the chart update.

**2:11** · `test` · Test and validate

> Make test runs three tests, and all pass. Make validate checks each manifest, user guide, and layout. All 19 modules are valid.

**2:23** · `ch2`

_(no voice-over)_

**2:26** · `push` · Pull request

> A module lives entirely in its own folder. Adding one leaves the platform code untouched. We commit the folder on a branch and open a pull request.

**2:37** · `pr` · Pull request #13

> Here is a real one. Pull request 13 came from an external contributor and added the Temporal Mapper module. All 14 files sit in the module's own folder. It was merged after review.

**2:52** · `temporal` · Temporal Mapper on MATE

> Temporal Mapper now runs on MATE, here on a BPI Challenge 2020 log. The method is by Zhang, Chowdhury, and Saggar.

**3:04** · `ch3`

_(no voice-over)_

**3:07** · `ai` · MATE AI

> Our example is the Request for Payment log from the BPI Challenge 2020. We ask MATE AI how complex the process is and whether it changed. The answer cites the event and activity counts, then recommends modules with links. We click through to Complexity.

**3:33** · `complexity` · Complexity

> The Complexity module implements a paper by Augusto, Mendling, Vidgof, and Wurm. It appeared in Information Sciences in 2022. It reports entropy measures and others, like magnitude, variety, and structure. Its About panel shows the citation.

**3:54** · `pot` · Performance Over Time

> Performance Over Time splits the log into time slices. Here it shows the average cycle time per slice. The shaded bands mark drift periods from CV4CDD, the next module.

**4:09** · `cv4cdd` · CV4CDD

> CV4CDD implements a method by Kraus and van der Aa. Their BPM 2024 paper is called Looking for Change. It turns the log into a similarity image, where a trained model detects drifts. Here it finds a sudden drift in December 2017. An incremental drift runs from then until October 2018. The module links to their paper and the training data.

**4:38** · `synergy` · Cross-module

> CV4CDD finds the drift. Performance Over Time draws it as bands over the cycle time chart.

**4:48** · `outro`

> MATE is still a work in progress. If you want to try it or contribute a method of your own, visit mate.uni-muenster.de. The code is on GitHub.

