# Changelog

## 1.0.4

- The process map of a process with loops is readable again. Its activities were drawn many screens apart, so only one was in view. Connections now go around the activities instead of through them.
- All five similarity scores are on one page, each with an explanation, instead of one at a time.
- Two identical sides offer the next step: compare with another log, or compare the two halves of the log's time range, with the filters you have set.
- **Swap** moves the filters and the time range with their side. The time slider used to stay behind.
- A notice says when the two sides have no activity in common.
- **Mean throughput** is called **Avg cycle time**, as in Performance. It is a time per case, while throughput is cases per day everywhere else. **Sojourn time** is called **time spent**. The figures are the same.
- A shorter average cycle time is green and a longer one red. It was the other way round, next to "lower is better".
- **Fit to view** centres a BPMN diagram when the system asks for reduced motion.
- Hovering a badge in a BPMN diagram shows both counts, as the guide says.
- A tab that fails offers to try again.
- Results that are already on the page stay there when refreshing them in the background fails. An error used to replace them.
- In a dense map shown side by side, the faint connections are drawn stronger the more often they occur, like the others.
- Only **Mean throughput** is green or red. More cases, events, activities or variants are neither good nor bad and used to be green.
- **Mean throughput** says that it is the time per case. A shorter time reads `-13 min`, not `-~13 min`.

## 1.0.3

- A filter applied to the other log is followed. The comparison used to keep the figures of the unfiltered log.
- The number on an activity in the process map counts all of its events. It was too low for an activity that ends some cases and not others.
- Variants with the same difference always appear in the same order.

## 1.0.2

- Reads only the columns it needs, so large logs need less memory. The results are the same as before.
- Graphs can be downloaded as an image.
- The change next to a figure is easier to read: darker colours in light mode, lighter ones in dark mode.
- Every control has a name a screen reader can read out.
- The charts no longer write size warnings to the browser console.

## 1.0.1

- A comparison is computed again after the log's data changed, so MATE AI sees the same comparison as the page.
