# How to use Pcomp

Pcomp tests whether two event logs differ by more than chance. You pick a second log, run a permutation test or a bootstrap test, and get a p-value for the difference between the traces of the two logs.

## When to use it

- You have two logs, such as two departments, two periods or the data before and after a change, and you want to know whether they behave differently instead of judging two process maps by eye.
- You want to know what differs, not only whether something does. Pcomp returns one p-value and no picture. For the overlaid process map, the variant differences and the per-activity changes, use Process Comparison.
- You want to compare speed. Pcomp looks at no waiting times, and at service times only in a log with a `start_timestamp` column, so compare the Performance figures of both logs instead.

> [!WARNING] The bootstrap test compares activity sequences only. The permutation test also compares how long the events took, but only in logs with a `start_timestamp` column. Without it every event counts as instantaneous, and two logs with the same traces and very different timing show no difference.

## Before you start

- The log you open the module on is the baseline. It must be case-centric, with `case_id`, `activity` and `timestamp` columns, at least 50 events and at least 2 cases. Otherwise the module's card in the process's module list shows an **Unavailable** badge and cannot be opened; hover the card to read the reason.
- You need a second log in your account that is ready and case-centric. Object-centric logs and the baseline itself are not offered. If there is none, the panel reads "A second log is needed" and offers **Import another log** and **Open Process Comparison**, which compares two groups of cases of one log.
- Nothing is precomputed. A test runs only when you start it, as a background job. It goes on when you leave or reload the page; when you come back, the page shows it again, with the log, the test and the settings it runs with. You can cancel it in the list of running jobs. This page has no filter bar.
- Each log is used as it stands. A filter applied on a log's **Events** tab narrows that log in the comparison, because an applied filter is active across all modules.

## Settings

One row of controls above the result, locked while a test runs.

| Setting | Default | What it changes |
| --- | --- | --- |
| **Compare this log with** | Your first other log | The second log. Each entry shows the log's name and its number of cases. The log you opened the module on is the baseline. |
| **Test** | Permutation test | **Permutation test** or **Bootstrap test**. |
| **Distribution size** | 1000 | How many random distances make up the reference distribution: permutations or resamples. From 100 to 20000; a typed value outside is corrected to the nearest limit. More give a more precise p-value and take longer. |
| **Resample size (0.1–1)** (Bootstrap test) | 1 | The size of each resample as a share of the baseline's cases, in steps of 0.1. At 1 a resample has as many cases as the baseline. |
| **Seed** | 42 | Seeds the random sampling (a whole number, 0 or higher). The same seed on the same logs repeats a run; another seed shows how far the p-value moves with the sampling. |
| **Weighted time cost** (Permutation test) | On | Divides the time part of the trace distance by the number of time bins, so that control flow and time count equally. On logs without a `start_timestamp` column, which have no service times, it only rescales the distances by a constant factor and leaves the p-value unchanged. |

Start the test with **Run permutation test** or **Run bootstrap test**. The button reads "Running…" until it has finished.

## Reading the results

### The result card

A card titled "Permutation test result" or "Bootstrap test result" shows the p-value with four decimals, for example `p = 0.0123`. It is red below 0.01, amber below 0.05 and green from 0.05 up, and a badge puts it into words:

- p below 0.01: "Highly significant difference (p < 0.01)".
- p below 0.05: "Significant difference (p < 0.05)".
- p below 0.10: "Marginal difference (p < 0.10)".
- Otherwise: "No significant difference (p ≥ 0.10)".

Below it the card lists the settings the run used: Distribution size, Seed and Weighted time cost for the permutation test; Distribution size, Resample size and Seed for the bootstrap test. It shows no distance and no plot of the reference distribution.

A small p-value means the distance between the two logs is larger than nearly every distance the test produces by chance, so the difference is unlikely to be random. A large p-value only says that no difference was detected; it does not prove the logs are the same. The two tests build different reference distributions, so their p-values are not interchangeable.

The card shows the latest run of the picked test against the picked log, also from an earlier visit. It is kept until one of the two logs changes, also when Pcomp is updated, and running the same test against the same log again replaces it. The settings under the p-value are those of that run, not those in the controls above. Without a stored result the page reads "Do these two logs really differ?" and explains the test.

### Permutation test

The test pools the cases of both logs, splits them at random into two groups of the original sizes **Distribution size** times and measures the distance each time. The p-value is the share of those distances that are larger than the distance between your two logs. It treats the two logs alike, so swapping them changes the p-value at most slightly.

### Bootstrap test

The panel calls it the P-P-UP test for control-flow similarity: it asks whether the two logs could come from the same unknown process. Its reference distribution comes from the baseline alone. **Distribution size** times it draws a resample of the baseline's cases, with replacement, and measures its distance to the baseline. The p-value is the share of those distances that are at least as large as the distance between the baseline and the second log. Because only the baseline is resampled, swapping the two logs can change the p-value.

## Tips and limits

- Start with the defaults. If the p-value lands near a threshold such as 0.05, raise the size of the distribution and run again for a firmer value. When none of the sampled distances reached the observed one, the card shows a bound instead of a value, for example `p < 0.001` with 1000 samples: a larger distribution is needed to say more.
- Only activities and their order count, and in the permutation test the service times where the log has a `start_timestamp` column. Other columns, such as the resource, are not used. To compare speed, open Performance for each log.
- A significant result is not necessarily an important one: with large logs a small difference gets a tiny p-value, and with small logs a real difference can be missed. Use Process Comparison to see what differs and by how much.
- Both tests first compute the distance between every pair of distinct traces, so run time and memory grow with the square of the number of distinct traces, more than with the number of events. The sampling then grows with the distribution size. In a log with service times, two cases with the same activities count as different traces when their events took differently long. A test with too many pairs is refused within seconds: about 3,000 distinct traces in both logs together are the limit for the permutation test, and 20 million pairs, baseline traces times the traces of both logs, for the bootstrap test. Narrow a log with a filter on its **Events** tab to get below it.
- How much of a test is done is not known in advance, so its progress bar shows no percentage. The line above it names the current step, such as "Running permutation test" or "Running bootstrap test", until the test finishes.
- If a run cannot start or fails, a red notice under the controls gives the reason.

## Method

Pcomp wraps the hypothesis test of Pitsch et al., Hypothesis Testing for Processes (2025). Each log is described as a distribution over its traces, and the distance between two logs is the Earth Mover's Distance: the least total effort needed to turn one distribution into the other, where moving weight between two traces costs the distance between those traces. Traces are compared with a Levenshtein distance that counts inserted, deleted and renamed activities and is divided by the length of the longer trace. The timed variant used by the permutation test describes every trace by its activities and the binned service time of each event, the time from an event's start to its timestamp. In a log without a `start_timestamp` column that time is zero for every event.

The p-value is then the share of reference distances that exceed the observed distance: strictly larger for the permutation test, at least as large for the bootstrap test. The formal citations are in the info popover next to the module name.
