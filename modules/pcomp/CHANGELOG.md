# Changelog

## 1.0.3

- The latest result of a test is shown when you open the page or pick a log. It used to be shown only in the visit that started the test.
- A test that is running is shown again after you reload the page or come back to it, with its two logs and settings.
- After a reload, the button that starts a test waits until the page knows whether one is still going, so none is started twice.
- The page no longer asks for a test for a moment when the first one has just finished.
- Results that are already on the page stay there when refreshing them in the background fails. An error used to replace them.
- **Seed** takes whole numbers only, as the test does.
- Both tests share one row of settings, and your first other log is picked already.
- The tests are about three times faster, with the same p-values, and no longer slow down the rest of MATE while they run.
- Cancelling a test stops its computation.
- Two logs with too many different traces are refused within seconds, with a way out. The test used to run for half an hour and then fail. Traces that differ only in how long their events took count too, where the log has start times.
- An update of Pcomp keeps the stored results.
- The guide says when the permutation test takes the duration of events into account.
- A problem is shown on the page instead of in a browser alert.
- With the keyboard, the focus stays on the run button while a run is going. It used to jump to the top of the page.
- The page says when a result is from an older version of the module. It used to say that a log had changed.

## 1.0.2

- Both tests work again on a new installation: they failed with a newer version of the package that measures the distance between traces. Its version and that of Pcomp are fixed now.
- A stored result is no longer served after one of the two logs has changed.
- A p-value of zero is shown as a bound, for example "p < 0.001" with 1000 samples.
- Values outside the limits of a field are no longer accepted. A resample size of 0 was reported as a highly significant difference.
- After a run, the line at the end of the page describes the new result. It kept naming the one before.
- The page no longer shows a test as running after you cancelled it.

## 1.0.1

- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- Every control has a name a screen reader can read out.

## 1.0.0

- First version.
