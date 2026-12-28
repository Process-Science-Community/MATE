# How to use Activity summary

Activity summary counts how often each activity occurs in your event log and in how many cases.

## When to use it

- You want a quick overview of which activities happen most often.
- You want to see in which order activities happen: use Discovery. For cycle times and bottlenecks, use Performance.

## Before you start

- A case-centric event log with `case_id`, `activity` and `timestamp` columns.
- At least one event in one case.

## Settings

The **Settings** card has one control. The module has no configuration on its module page.

| Setting | Default | What it changes |
| --- | --- | --- |
| **Top activities** | 10 | A slider from 1 to 50: how many activities, most frequent first, the table and the bar chart show. |

## Reading the results

### Events and cases per activity

A table with one row per activity: the number of events and the number of distinct cases it appears in, most frequent first.

### Most frequent activities

A bar chart of the same activities. The length of a bar is the number of events.

### Dashboard cards

The module also offers the output **Activity summary** in the **Cards & data** palette of a dashboard.

## Tips and limits

- At most 50 activities are shown. The module counts only; it does not show order or duration.

## Method

The module groups the events by activity and counts the events and the distinct case ids in each group.
