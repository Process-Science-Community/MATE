# MATE demo: voice-over script

Total 4:49. Each block starts at the time shown; read it in the scene's window.
Pace: about 2.3 words per second. Regenerate with `node voiceover.mjs` after editing `src/demo/script.json`.

**0:00–0:21** · `intro`

> This is MATE, a modular process science platform. Analysts upload event logs and run research-backed methods on them, and researchers publish their methods as modules that anyone can run. In the next few minutes we build a module, ship it to the platform, and then use MATE to analyse a real process.

**0:20–0:24** · `ch1`

_(no voice-over)_

**0:23–0:37** · `setup` · Set up

> Clone the repository, install the dependencies once, and start the lite dev stack. No Docker and no configuration: a demo login and a sample event log are included.

**0:36–0:51** · `scaffold` · Scaffold

> A new module is one command away. Like generating a component in Angular, make new scaffolds a complete, working module: manifest, Python handler, page layout, user guide and tests.

**0:50–1:12** · `code` · Manifest and handler

> The manifest describes the module: the data it needs, the datasets it exposes, and the paper it comes from. The handler is plain Python against the typed SDK. Routes query the event log with DuckDB, and long computations run as jobs that stream their progress.

**1:11–1:27** · `library` · On the platform

> The platform picks up the new module on its own, without a restart. It appears in the module library of every process, and the generated page already works on the sample log.

**1:26–1:52** · `studio` · Studio

> To build its interface, open the Studio. It edits the module page exactly as users will see it. Drag in the dataset, turn it into a bar chart, place it next to the table, and save. The layout is written back into the module folder. No frontend code needed.

**1:51–2:13** · `settings` · Module settings

> Settings follow the same idea. Declare a parameter in the manifest, here how many activities to show, and accept it as an argument of the handler. MATE renders the control, and every change re-runs the route on the selected log.

**2:12–2:23** · `test` · Test and validate

> Before shipping, make test runs the module's own tests, and validate checks the manifest, the user guide and the layout.

**2:22–2:26** · `ch2`

_(no voice-over)_

**2:25–2:39** · `push` · Pull request

> To share the module, put its folder on a branch and open a pull request. Everything a module needs lives in that one folder, so the change never touches the platform itself.

**2:38–2:54** · `pr` · Pull request #13

> This is how the Temporal Mapper arrived. A contributor opened a pull request with a single module folder. We reviewed it, merged it, and with the next deployment it was available to every MATE user.

**2:53–3:06** · `temporal` · Temporal Mapper on MATE

> Here it is on the platform, running on a real event log, with the authors' citation attached.

**3:06–3:09** · `ch3`

_(no voice-over)_

**3:09–3:34** · `ai` · MATE AI

> Now the analyst's side. We imported the Request for Payment log from the BPI Challenge 2020. Instead of browsing all modules, we ask MATE AI where to start. It knows the log and the installed modules, and points us to the right ones.

**3:34–3:49** · `complexity` · Complexity

> The Complexity module scores the log with entropy-based and structural measures. It implements the 2022 paper by Augusto, Mendling, Vidgof and Wurm in Information Sciences, and the citation travels with the module.

**3:49–4:02** · `pot` · Performance Over Time

> Performance Over Time slices the log along its timeline and tracks cycle times per slice. The shaded bands mark periods in which the process changed.

**4:02–4:24** · `cv4cdd` · CV4CDD

> Those bands come from another module. CV4CDD, by Kraus and van der Aa, turns the event log into a similarity image and uses a trained object-detection model to find drifts. Here it finds a sudden drift in December 2017, followed by an incremental one. Their paper appeared at BPM 2024, and the link is right in the module.

**4:24–4:33** · `synergy` · Cross-module

> That is the cross-module synergy MATE is built for: methods from different papers, working together on the same data.

**4:33–4:49** · `outro`

> MATE is work in progress, and the platform keeps evolving. If you are excited to try it or to contribute your own method, visit mate.uni-muenster.de. We look forward to your module.

