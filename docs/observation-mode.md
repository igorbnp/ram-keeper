# Observation mode: safety contract and validation

Build on the selected capacity-ruler interface. Observation answers one
question: what would the current Ram Keeper policy have requested, without
asking the kernel to reclaim memory? It is not a new reclaim strategy and
must not be mistaken for a measurement of RAM that would actually be freed.

## Required invariants

- Explicit opt-in, durable across restarts. A separate safety latch prevents
  restoring or deleting the configuration alone from switching observation
  back to active. The default behavior for an existing valid configuration is
  unchanged when no latch exists. Pausing/resuming automatic
  protection is separate from observation; resume must not disable observation.
- A successfully acknowledged mode change is serialized with reclaim passes
  in this version. Every automatic and manual entry point must use the same
  authoritative mode; a stale panel snapshot cannot grant permission to write.
  No write to `memory.reclaim` while observing, including forced/manual or
  cache-only requests. Invalid or unreadable mode data fails closed.
- A plan uses the existing policy and limits: protected targets, per-victim
  and per-pass budget, pressure and swap headroom. It is a hypothetical
  request based on a snapshot; no kernel reservation or guarantee of effect.
- Real intervention counters, bytes freed, cooldown penalties and last
  successful intervention must not be updated by a hypothetical plan.
- An explicit preview must remain read-only even if the mode is changed
  externally. A pressure warning is still useful during observation, but it
  must not imply that automatic reclaim is protecting the machine.
- Mode state in the panel must remain honest if the service is unreachable,
  a previous snapshot is stale or a transition fails. A physical-reclaim
  safety claim applies only after a compatible implementation is in use;
  this draft does not upgrade a resident older daemon or change installed PCs.

## Use

In this build, set the saved mode with `--observe-only on` or `--observe-only
off`. The command only changes the setting; it does not restart a running
daemon, confirm that an older daemon is compatible, or force a reclaim.
The panel waits for a matching, renewed snapshot from the compatible version
before confirming the mode. A saved `on` also installs a durable veto in the
private state directory. Only successful explicit `off` clears that veto.
If a transition fails, it must be treated as unconfirmed. Deleting both the
configuration and its entire state directory is a full reset; complete storage
failure is not a durability guarantee.

A one-shot preview is always read-only, independently of the persisted mode:

```sh
python3 helper/ram_keeper.py --plan
python3 helper/ram_keeper.py --plan --relieve
python3 helper/ram_keeper.py --plan --sweep-cache
```

The first asks what the automatic policy would decide; the others preview an
explicit all-memory or cache-only request. `--plan` does not advance durable
statistics or expire a persisted pause. Conflicting command verbs are refused.
The decision contains estimated requested/planned bytes and a bounded list of
per-target requests, not actual freed bytes or proof of a successful reclaim.

## Validation plan

Test the public CLI with an isolated fake cgroup root containing a sentinel
file. Observe both automatic and manual entry points, preview with the mode
on and off, conflicting flags, protected groups, corrupt configuration, pause
and resume, restart/persistence, and races between mode changes and reclaim.
Check actual state, config and real-intervention counters, not only the label.
Test valid and unavailable readings in QML, the mode transition and the
preview action without a real service, and notifier text with synthetic events.

Observation is inspired by the distinction used by [systemd-oomd's dry-run
option](https://freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html#Options):
calculate and inspect a decision without executing its effect. Ram Keeper
never adopts the process-termination policy. Linux [PSI](https://docs.kernel.org/accounting/psi.html)
and cgroup [memory accounting](https://docs.kernel.org/admin-guide/cgroup-v2.html)
remain the actual source of pressure/eligibility. Existing research and
future OFF/ON benchmark criteria are in [design-research.md](design-research.md).

Adaptive feedback based on observed I/O, PSI and useful work is a future
experiment, not enabled by this feature. Native Omarchy, Wayland and recovery
of real RAM remain **not measured** in the cloud fixture.

### Proof so far

A real CLI subprocess check ran against a synthetic cgroup directory and
checked that a sentinel in `memory.reclaim` never changed. `--plan` in active
mode, manual and cache-only requests in observation, conflicting verbs, pause
resume, new processes, restored and deleted configuration, and explicit off
were exercised. The fake 384 MiB file cache produced a 96 MiB planned request
without any measured or reported reclaim. The same process-level test is
retained in `tests/test_reclaim_policy.py`. Independent latch counterexamples
verified that failed configuration write or directory sync, failed latch
removal sync, and stale configuration restore keep the veto in place.

Notifier and installer fixtures verify that a previous reading or changed
configuration cannot support a current mode claim or borrow historical reclaimed
bytes. Observation pressure alerts remain possible.

### Integrated checks

- 107 policy tests (including the real subprocess CLI test); the complete
  isolated suite passed all 14 groups after fixing two fixture-isolation/timing
  issues found during integration. The final UI-only freshness adjustment was
  retested with the affected Node/QML suites: 275, 30 and 39 checks respectively.
- Independently reproduced and retested mode rollback and durability failures,
  and stale/future decision frames, old producer versions and conflicting
  observation/actual-result data. The UI does not confirm a mode transition
  from replayed or mismatched data. Both manual preview commands are read-only
  even if an external actor changes the persisted mode before invocation.
- Actual QML and service logic rendered via Qt with a simulated host/process
  boundary: 28 interaction groups, no warnings, narrow layout at 270 pixels.
- The notification/installer fixture tests include explicit temporary config
  roots, changed-file metadata, observation latch and missing/current amounts.

Engstack staged scan remains `RECUSADO` for the 33 unchanged public baseline
systemd/desktop identifier matches, with no added matched lines (no check
suppressed). Native Omarchy acceptance and any measured improvement in
physical RAM or latency are still separate release prerequisites.

### Pause-record continuity follow-up

A separate local audit against `eb6148d` used a fake critical-memory
snapshot and a recorder replacing every kernel reclaim request. A missing
or malformed pause record with an existing stop marker, duplicate keys,
and an invalid timestamp each led to two recorded requests (125 MiB total)
while the pause marker remained present or was removed as an apparent expiry.
This was not a live reclaim or measured memory gain.

The automatic daemon, read-only plan and doctor now share the same pause
reader; unreadable, malformed, non-regular or ambiguous state conservatively
retains pause. A valid timed expiry still clears the record and modern empty
marker under the existing lock, but cleanup failure does not authorize work.
A separate explicit legacy stop writes a nonempty marker; the retained expired
timed record is not authority to clear it. Unknown nonempty markers likewise
retain the pause. A present `set_at` must be finite, nonnegative and no later
than the deadline; legacy records without it retain compatibility. Expiry
rechecks the marker after unlinking the stale record. The compatibility
QML STOP writer now takes the same pause lock and atomically replaces its
marker, preventing a supported writer from racing cleanup. Arbitrary
external writers ignoring that lock and in-flight kernel operations cannot
be made atomic by these checks. Explicit resume and the existing separation
of manual requests from automatic pause
are preserved. Observation remains the independent stronger veto for all
requests. Counterexamples test marker-only state, malformed and duplicate keys,
invalid deadline types, oversized/non-regular records, failed expiry cleanup,
read-only diagnosis and positive explicit resume.

Additional adversarial replay: the independent fixture inserted a fresh
`1\n` STOP marker while expiry deleted the old record. Before the correction
that marker disappeared and two fictitious requests were recorded. Afterward
it survives and zero requests are recorded. Independent replay also verifies
coherent expiry, contradictory timestamps, corrupt/marker-only state, failed
second unlink and a marker arriving between synthetic requests. The exact
QML compatibility argv writer waits for the shared pause lock in a
disposable directory and leaves its marker intact. With fake cgroups:
129 policy tests, 36 integration tests, Node model and QML structure passed.
This is not native shell/reclaim acceptance, a memory-saving benchmark or
permission to update an active desktop.

Reconciled with official main 5bfe160: its independent oversized-pause test
remains present; its installer/notifier changes are unchanged. The shared
pause reader subsumes the previous unreadable-record-only guard. Final
composed isolated suite (dangerous stress disabled) passed all 14 groups,
including 130 policy tests, integration and the exact legacy QML writer.
The staged Engstack 21dd4f0 scanner still returns RECUSADO on both official
baseline and candidate: 33 e-mail heuristic matches. Comparing type, path,
and SHA-256 of the actual matched line, all 33 are unchanged (zero new or
removed matches), personal-names scope NAO_MEDIDO; no rule was suppressed.
Native shell acceptance, real reclaim and release remain unqualified.
