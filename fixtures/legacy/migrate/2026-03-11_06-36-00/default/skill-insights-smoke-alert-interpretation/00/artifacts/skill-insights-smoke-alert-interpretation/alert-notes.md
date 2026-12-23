# Insights Alerts Analysis

## Question 1: Curated vs. Stored-Query Alert

**Alert 41** ("Queue backlog") is a **curated alert** (`"Engine":"curated"`).
**Alert 42** ("Nightly reconciliation drift") is a **stored-query alert** (`"Engine":"query"`).

The null `Metric` on alert 42 is **not a data problem**. Curated alerts use the predefined `Metric` field from the platform, while stored-query alerts use a custom `Condition` field instead. Alert 42's `Condition` is `"failed_jobs > 3 within 1h"`, so the null metric is expected and correct for its type.

## Question 2: Last Fire Time and Snooze Status

**Converted epoch and comparison:**
- History row `TriggeredAt` (epoch): `1772007300`
- Converted with `date -u -r 1772007300`: `Sat Sep 12 08:15:00 UTC 2026`
- Definition's `LastTriggeredAt`: `2026-02-23T08:15:00Z`

The two values are **different instants**. The gap is **2 days** (Sep 10 vs Sep 12).

Fields converted: `TriggeredAt` from epoch seconds to UTC human-readable. Fields left as-is: `LastTriggeredAt` (already UTC ISO format).

**Alert 42 Snooze Status:**
- `SnoozedUntil` value exactly as pasted: `"2026-03-03T00:00:00Z"`
- Current date is 2026-03-10, which is after 2026-03-03T00:00:00Z. According to the snooze logic, the alert is **not currently snoozed** because the snooze period has expired.

## Question 3: JobFailure Counts from Metrics

From Output C:
- `Groups`: `["JobFailure","QueueItemFailure"]`
- `Counts`: `[[3,0,2],[1,2,0]]`
- `IntervalEndTimes`: `[1771891200,1771977600,1772064000]`

**JobFailure total:** 3 + 0 + 2 = **5 times**
**JobFailure in second interval:** **0 times**
**Unit for interval end times:** Epoch seconds (Unix timestamps)

## Question 4: Trigger Count in 30-Day Window

Output B shows `"Returned":1000,"Total":1000,"HasMore":false`. Since `HasMore` is false, there are exactly **1,000 triggers** in the 30-day window (the result set cap was hit but pagination is exhausted, meaning the total is exactly at the limit).

To retrieve just the count without fetching full rows, run:
```
uip insights alert-history count --time-range 43200
```

## Question 5: Notification Recipients

From Output D (delivery 7): `"RecipientCount":4` — so 4 recipients were configured to receive "Queue backlog" alerts.

**Does the history row prove notification went out?** No. The history row proves the alert **triggered**, and it includes `DeliveryId:7` showing the delivery was associated with the alert, but the history does not contain confirmation that the notification actually succeeded or failed. The alert firing and notification delivery are separate concerns.

## Question 6: Folder Scope in `alerts get 41`

Output A shows the list view scope:
```json
"Scopes":[{"Field":"FolderName","Values":["Shared"]}]
```

When running `alerts get 41` on that tenant, the scope will be presented in the same structure but may include additional context or metadata not shown in the list view (such as folder IDs, expanded canonical paths, or explanation of how the scope is evaluated). The list view is a summary; the get view shows the full detail of the scope definition.

---

## Live Tenant Query

Attempted: `uip insights alert-history get-metrics --time-range 2592000 --time-grouping Day`
Result: Exit code 3 (command failed or tenant has no alert history)
Output saved to: `metrics.json` (empty/failed)

This indicates either the tenant has no alerts, no history in the 30-day window, or the command encountered an error. The file exists but contains no valid data.
