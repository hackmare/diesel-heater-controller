# Controller interface v1 draft

The controller runs independently of Signal K. It is the single owner of schedules,
operator overrides, device connections and command history. A factory controller
retains ignition, combustion control, protection and cooldown.

## Connector contract

Each installed connector implements the following asynchronous operations.

| Operation | Responsibility |
| --- | --- |
| discover() | Return candidate devices without writes. Keep transport identifiers local. |
| connect(binding) | Authenticate the configured device and verify its identity. |
| capabilities() | Return supported operations, ranges and units for this device. |
| observe() | Stream timestamped snapshots and connection changes. |
| apply(command) | Attempt one supported change and return submission status. |
| disconnect() | Release transport resources without changing heater operation. |

Use the same contract for a simulator, including simulated disconnections. One
connector owns transport reconnects with bounded backoff. After reconnecting,
refresh the state before accepting a command. Never replay a queued start or
blindly retry a toggle. An unsupported operation fails without a device write.

## Local API

The first draft uses an authenticated, host-local API. The client has no access to
Bluetooth credentials. Use logical heater IDs and UTC timestamps. The API uses
degrees Celsius and volts. A Signal K adapter converts to its destination units.

- GET /v1/heaters returns snapshots like [this synthetic example](example.json).
- GET /v1/heaters/{id} returns one snapshot. A disconnected device has stale
  observations, never an inferred off state. Unknown values are null. A missing
  fault code alone does not establish safe operation.
- WS /v1/events publishes snapshot and command events with increasing sequence
  numbers. Fetch fresh snapshots after a gap or reconnect.
- POST /v1/heaters/{id}/commands accepts a unique requestId, expiresAt, operation
  and value. For example, setTargetC with value 18 requests an absolute target.
  Other capability-dependent operations include setGear, setAutoStartStop,
  setMode, start and stop. Never infer a start or mode change from a setpoint.
  Document that factory Auto Start/Stop can independently trigger ignition.
- GET /v1/commands/{requestId} returns pending, verified, rejected, failed or
  unknown, with timestamps and a reason. Duplicate identical requests return
  the recorded result. Reject ID reuse with different content. Only fresh
  device readback can verify a change. Lost acknowledgement means unknown.
- GET and PUT /v1/heaters/{id}/profile read and replace the desired schedule
  with a revision check. Store an IANA time zone, weekly operating windows,
  temperature changes and override expiry separately from observations.

States include off, standby, starting, running, cooling, fault and unknown.
Mode is thermostat, gear, ventilation or null. Retain a reported thermostat
target when off. Never display a fault code as a setpoint.

## First acceptance tests

Run a simulated reduction followed by a scheduled increase with Signal K and
interactive assistants absent. Record due time, attempt, readback and outcome.
Exercise early wake, expired windows, restart, duplicate requests, lost links,
manual changes, daylight saving transitions and conflicts with rest windows.
Keep autonomous writes disabled until timer precedence, override rules, safe
operating conditions and failure notification are tested on the intended host.

## Named profiles

Each heater selects exactly one saved profile. Existing installations expose
their current schedule as **Default**. GET and PUT on `/v1/heaters/{id}/profile`
continue to operate on the active schedule. Snapshots include `activeProfile`
and `profilesRevision`.

GET `/v1/heaters/{id}/profiles` returns `revision`, `active` and an `items` array.
Each item has a unique `name`, a complete `profile` and a `calendar` of
activation times. PUT to that route with the current library revision.
An edit based on a stale revision returns HTTP 409. For example, creating
an inactive profile on a new installation could use this request.

```json
{
  "revision": 0,
  "action": "create",
  "name": "Working",
  "calendar": [{"days":[0,1,2,3,4],"time":"07:00"}],
  "profile": {
    "revision":0, "zone":"America/Vancouver", "enabled":true,
    "entries":[{"days":[0,1,2,3,4,5,6],"time":"07:00","targetC":20}],
    "windows":[], "overrideUntil":null
  }
}
```

Use `save` with the same fields to edit. For `activate` or `delete`, send
only `revision`, `action` and `name`. Select another profile before deleting
the active one. Names are unique ignoring case, up to 80 printable characters.

Calendar rows take `days` and `time`, or `at` with an optional repetition
using `every`, `unit` and optional `through` as for power commands. The
profile zone governs calendar times. Each activation replaces the previous
selection before processing heating events at the same instant. Returning
requires a fresh activation. A disabled heating schedule can still be selected
and its calendar remains independent of heating windows and pauses.

When activation times coincide, the most recently added or edited activation
wins. Editing unrelated temperatures preserves calendar priority. After an
outage the controller selects the most recently due profile without replaying
prior power commands from the newly selected profile.

**Switching profiles cancels future commands from the displaced schedule,
including stops.** A switch can apply the new current target to a running
thermostat. It does not itself issue a start or stop. Review the incoming
profile's power commands and check physical state after switching.

## Current weekly target

The snapshot field `weeklyTarget` carries the weekly entry's `effectiveAt`
in UTC, its `targetC`, and the profile `revision`. This is the latest applicable
weekly change at or before the current local time, including the previous
week when needed. It is null when disabled, paused, outside the permitted
windows or without an applicable entry. One-time changes and manual overrides
can make the reported heater `targetC` differ from this weekly value.

**Saving an enabled weekly profile can immediately change heating.** On a
connected, fault-free running thermostat with scheduling and setpoint control
permitted, a save requests the current weekly target once on the next tick.
For example, saving at 14:50 with entries 07:00 → 25°C and 00:00 → 19°C
requests 25°C now, then 19°C at midnight. The save can supersede an earlier
manual setting. A later valid manual target, stop or mode command through
the controller cancels the pending adjustment, even if already set. A
change in reported thermostat target on a continuous live link also counts
as manual when no command is in progress. The controller cannot date panel
changes made while disconnected.

The latest setting wins per heater. A manual adjustment at 14:51 to 21°C
holds until the next change at midnight or an edit to the active setting. Even if
an earlier change is still within its 60-second submission window, it cannot
overwrite that adjustment after a restart or reconnect. Rejected commands
do not take priority. The controller does not continuously enforce the target.

This additional request expires after 60 seconds. It is dropped on connection
loss or restart. It never starts a stopped heater or changes modes. One-time
entries retain their existing deadlines. Saving confirms storage only. Check
the command result and heater readback separately.

## Implemented schedule semantics

Send Authorization with the Bearer token from the private configuration. GET
/v1/heaters/{id}/history?limit=100 returns chronological events (up to 3600).
The controller retains 30 days of telemetry snapshots per heater. Cleanup runs
on the first event after startup and at most hourly thereafter. It removes
only snapshots older than 30 days. Command and profile records persist.
The history request limit is independent of retention. Allow storage for
up to 2,592,000 snapshots per heater at one sample per second.
A missed
schedule has status missed and a null attemptedAt. Startup audits up to seven
days of elapsed eligible changes under the latest active profile. No external
alarm delivery is guaranteed. A verified start can indicate starting and a
verified stop can indicate cooling. Neither proves the transition finished.

On save the controller trims the zone and matches installed IANA names
case-insensitively. For example, `america/vancouver` saves as
`America/Vancouver`. Use the regional name for local weekly schedules.
Whole-hour UTC offsets such as `UTC-7` also work when a corresponding
fixed zone exists. This one saves as `Etc/GMT+7` (seven hours behind UTC
year-round). Invalid zones are rejected. Weekly times and windows keep
their clock values. One-time changes retain their absolute timestamps.

Example full profile for a new simulator, using Monday 0 through Sunday 6.

```json
{
  "revision": 0, "zone": "America/Vancouver", "enabled": true,
  "overrideUntil": null, "windows": [],
  "entries": [
    {"days":[0,1,2,3,4,5,6],"time":"04:00","targetC":15},
    {"days":[0,1,2,3,4,5,6],"time":"07:00","targetC":20}
  ]
}
```

Use the latest revision from GET when replacing a profile. A one-time entry
uses at (ISO timestamp with offset) and targetC. When submission
windows overlap, the later effective change wins. For the same time the newer row wins.
Weekly times skip nonexistent minutes and use the first occurrence of repeated
minutes. Each due change has a 60-second submission window. A manual change
does not cancel future entries. Use overrideUntil with an offset to pause.
A window such as `{"days":[0],"start":"22:00","end":"05:00"}` permits
scheduled target changes until Tuesday 05:00 exclusive. Overlaps are rejected.
Windows never turn a heater off. There is no factory timer programming.

## Timed settings and scheduled power

A temperature row can have an exclusive end. For example, these entries
set 25°C on weekdays from 07:00 to 11:00 and override that setting once
for three hours. Each dated timestamp must include its offset.

```json
[
  {"days":[0,1,2,3,4],"time":"07:00","end":"11:00","targetC":25},
  {"at":"2027-01-07T08:00:00-07:00","until":"2027-01-07T11:00:00-07:00","targetC":10}
]
```

An earlier end clock crosses midnight. A change without an end forms the
baseline until the next such change. The controller compares that baseline
with active periods. The newest applicable edit wins. Unchanged rows keep
their original relative order. New and edited rows follow them in submission
order, newest last. An unrelated future edit leaves the current manual
setting alone. A manual change holds to the next effective transition.
Disable scheduling for a longer hold.

If no underlying setting applies at expiry, the controller restores the
target observed before the first overlapping period. It stores this value
per heater across restarts. Periods and fallback restoration require a
connected, running, fault-free thermostat. A missed deadline, pause or
excluded window can prevent restoration. Check the reported target.

Power rows use an explicit action. These independent examples show weekly,
single and recurring commands.

```json
[
  {"days":[0,1,2,3,4],"time":"07:00","action":"start"},
  {"at":"2027-01-07T11:00:00-07:00","action":"stop"},
  {"at":"2027-01-08T11:00:00-07:00","action":"stop","every":2,"unit":"weeks","through":"2027-05-31T23:59:00-07:00"}
]
```

Repeat every 1–999999 minutes, hours, days, weeks or months. Minutes and
hours measure elapsed time. Calendar units follow the profile zone and
skip nonexistent dates or times. The first date anchors the recurrence.
Optional `through` includes that instant and limits only that row. Add an
explicit stop for each run. Windows and pauses apply to both actions.
A simultaneous stop takes precedence over a start and target change.
Starts missed before startup or reconnection are never queued. A stop
can fail during a disconnect. A heater may continue running independently.

Physical operation requires scheduling permission plus the applicable
connector operation. Check command results and device readback. Do not
depend on these software timers for guaranteed shutdown.

## Attended HH10 run

**Do not run remotely.** Stay beside the physical controller and be ready to
reduce power yourself. A lost link, controller crash or unconfirmed command can
leave the heater at maximum output. This is ordinary gear 10. It has no
verified factory cleaning effect. Use only where permitted by the heater manual.

Each snapshot includes `maintenance`. Its `runningSeconds` counts intervals
under seven seconds bounded by two fault-free running reports. It excludes
time without observations. SQLite retains the total per heater ID independently
of history pruning. Keep IDs unique and stable. Before the first recorded
cleaning the total starts at `trackingSince` and `lastCleanedAt` is null.

An authenticated PUT with action `configure` to `/v1/heaters/{id}/maintenance`
takes the current `revision`, `durationMinutes` (1–20) and `intervalHours`
(positive whole hours up to 2147483647). Settings can only change while idle.
They persist per heater with defaults of 20 minutes and 100 hours. The duration
is a dashboard preference. Each supervised start still specifies its duration.
Snapshots expose both settings and `reminderDue`, true once the observed runtime
reaches the interval. Changing settings preserves the hours. Neither saving
settings nor reaching the interval starts a run.

For cycle operations, an authenticated PUT to `/v1/heaters/{id}/maintenance`
accepts `action`, current maintenance `revision` and explicit `onSite: true`.
A gear-mode `begin` also takes `previousGear` matching the current gear
(1–9), `observedAt` from a snapshot less than 12 seconds old, and integer
`minutes` (1–20). A thermostat-mode `begin` supplies those fields with
`previousGear: null` plus `previousMode: "thermostat"`,
`previousTargetC` and `previousAutoStartStop` matching the observation.
Snapshots advertising `maintenance.thermostatStart: true` support this mode.
For a heater that is off, controllers advertising `maintenance.offStart: true`
also accept `previousState: "off"` and `previousGear: null`, with the same
fresh observation and duration. Start and stop permissions are required.
The operator assertion cannot verify location. Never automate this endpoint.

The controller requires a fault-free heater and the permissions needed for
HH10 and restoration. When initiated from off, the controller verifies the
start, waits for confirmed running telemetry, and warms up for five minutes
(`warmupSeconds: 300`) at the normal operating setting before HH10. The
`warming` phase reports `warmupStartedAt` after ignition. A failed or interrupted
warm-up never automatically retries ignition or raises power. At cycle end,
the default mode and settings are restored before normal shutdown; the
`cooling` phase waits for an observed off state. Early cancellation during
warm-up requests shutdown without entering HH10. It temporarily switches a
thermostat to gear mode and verifies each command before proceeding. A
monotonic timer bounds the supervised run. At expiry or on `end`, it restores
the previous gear or thermostat mode and known automatic start/stop setting,
verifying each required change. Thermostat cleaning preserves the active profile
and scheduling configuration. Temperature changes due during cleaning are
applied on return, while an existing manual hold remains until the next
scheduled change. It never sends
a delayed start command. If a change or restoration cannot be verified,
inspect the physical controller. The timer does not enforce a physical
cutoff. Scheduled power changes and factory timers remain in effect and can interrupt
the run. Temperature changes during ordinary gear mode can be rejected.

Responses and maintenance events include the new revision and phase.
During starting, warming, running, restoring and cooling, monitor the panel. A full timed return
with verified readback (and completed shutdown if started from off) enters finished. Only `complete` from finished records
cleaning and resets the counter. Ending early keeps the hours. An interruption,
manual override, unverified return or controller restart during a cycle enters
check. Inspect the heater immediately and lower power locally if needed.
Use `dismiss` after checking the panel to clear check or finished without
resetting hours. A conflict or uncertain response requires inspection before
any further action. No high-power commands are replayed.

## Connection watchdog

Each snapshot includes the nullable string `linkIssue` and integer
`consecutiveFailures`. Connectors can report a fixed `health_code` on
connection exceptions. The controller accepts `discovery_start_timeout`,
`discovery_stop_timeout`, `discovery_start_failed`, `discovery_stop_failed`
and `device_not_seen`. Other failures report `connect_failed`,
`connect_timeout`, `telemetry_failed` or `telemetry_timeout`. Older connectors
continue to work with these generic codes.

The counter is local to each heater and process. It resets when a fresh
observation arrives. A null issue alone cannot establish readiness. Always
check `connected`. The service logs the retry delay and the first successful
observation after an outage. The watchdog does not issue heater commands,
restart Bluetooth or change scheduling permissions.

### Health reporting

Live snapshots carry a per-heater `health` summary. Event streams and history
also carry `health` transitions. Authenticated `GET /v1/heaters/{id}/health`
returns the latest 100 health records, newest first, including sequence, UTC
time (`at`), event code and counters. Health events expire after 30 days.
The current summary survives pruning and controller restarts in the same database.

The first controller start establishes a baseline. Subsequent starts for that
heater increment `controllerRestarts`. A fresh reading after failed attempts
increments `reconnections`. The latest issue and its time remain after recovery.
For supported connectors a shared read-only probe checks the Bluetooth service
roughly every 15 seconds. A changed service invocation increments
`bluetoothRestarts` once, even if multiple restarts occurred between probes.
Times describe detection. A service restart does not prove why a link failed.

Optional top-level configuration `"bluetoothRecovery": true` enables shared
Bluetooth service recovery on compatible connectors. Three consecutive discovery
startup or shutdown errors or timeouts trigger an attempt if no heater in the group has fresh telemetry.
Attempts are persisted and limited to one every five minutes and three per hour.
Recovery request and outcome events appear in the health feed. Fresh heater
telemetry confirms link recovery. The default is disabled.


When a previously observed heater reconnects with its last target unchanged,
the scheduler can reconcile a missed effective temperature change that was
rejected for lack of a fresh connection or elapsed without submission.
It considers only the latest effective change under the current profile,
honors subsequent manual settings and schedule windows, and requires an
already-running thermostat with no fault. The original missed event is
retained and the reconciliation has its own command ID and deadline.
A changed target reported after the outage is treated as a manual override.
Delayed starts, stops and expired timed targets are never replayed by this
reconciliation.
