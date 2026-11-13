# MATE demo: voice-over script

Total 3:51. Times are when each line starts in the video.
Edit `src/demo/script.json`, then run `node tts.mjs && node voiceover.mjs`.

**0:00** · `intro`

> MATE is an open-source platform for process science. Researchers add methods as modules, and analysts run them on event logs. We build one, share it, then use MATE on a real process.

**0:15** · `ch1`

_(no voice-over)_

**0:17** · `setup` · Set up

> Clone the repository and run make install once. Then make lite starts MATE locally with a sample log.

**0:26** · `scaffold` · Scaffold

> Like generating a component in Angular, the command make new creates a module folder with a manifest, a Python handler, a page layout, a user guide and tests.

**0:39** · `devnav` · Into the Studio

> The new module loads without a restart. From the Dev page, one click opens the module in the Studio.

**0:48** · `studio` · Studio

> Here we build an example page. Dragging in the dataset adds a card. We shrink the table and make the new card a bar chart. Saving writes the layout to the module folder.

**1:05** · `backend` · Backend and settings

> Behind both cards is one dataset. The manifest declares it with a parameter called top, and a Python route computes it from the event log with DuckDB. The parameter becomes a slider, and moving it reruns the route.

**1:24** · `ch2`

_(no voice-over)_

**1:26** · `push` · Pull request

> To share the module, run make test and make validate, then commit its folder and open a pull request. Nothing outside that folder changes.

**1:38** · `contrib` · Review and release

> The MATE team reviews every pull request. After the merge, the next deployment brings the module to every user, and its citation appears wherever it is used.

**1:50** · `ch3`

_(no voice-over)_

**1:53** · `modules` · Module library

> Now we use MATE as an analyst would. Our example is the Request for Payment process from the BPI Challenge 2020. Its library groups modules into process discovery, intelligence and comparison.

**2:09** · `complexity` · Sources

> Modules name their sources. The Complexity module implements a paper by Augusto, Mendling, Vidgof and Wurm. It appeared in Information Sciences in 2022.

**2:23** · `ai` · MATE AI

> Now a business question. A process owner suspects that payment requests have taken longer since early 2018. We ask MATE AI. It points to drift detection and Performance Over Time, and links to both.

**2:43** · `pot` · Performance Over Time

> Performance Over Time plots the average cycle time per period. The shaded bands mark the drift periods detected in the log.

**2:53** · `cv4cdd` · CV4CDD

> Those bands come from CV4CDD. It implements the paper Looking for Change by Kraus and van der Aa, from BPM 2024. It detects a sudden drift on 19 December 2017, and incremental change until October 2018. Its About panel links the papers and the training data.

**3:17** · `synergy` · Two modules, one answer

> Two modules work together here. For the process owner, the answer is a change starting in December 2017.

**3:26** · `dashboard` · Dashboards

> For the payment process, a dashboard collects results from several modules in one place. Start from a template, pick the log, and arrange the cards.

**3:39** · `outro`

> MATE is a work in progress. If you have your own method, turn it into a module and send us a pull request. Try MATE at mate.uni-muenster.de.

