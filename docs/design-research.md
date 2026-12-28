# Memory pressure: design research and acceptance criteria

Research date: 2026-12-28. Baseline: `4fee4ec` (manifest 1.2.2).

Ram Keeper is an unprivileged Omarchy plugin, not an OOM killer or a general
system monitor. Its purpose is a responsive desktop, not the largest possible
number of bytes reclaimed. Keep its existing protected groups, per-victim
budget, cooldown, fail-closed inputs, and one user-owned service. No upstream
code or assets were copied; these are independently implemented ideas.

## References and decisions

| Project / source | Idea to borrow | Decision |
| --- | --- | --- |
| [GNOME Resources](https://gitlab.gnome.org/GNOME/Incubator/resources) | Focused overview, inspection on demand | Keep one RAM overview and one obvious primary action; move technical diagnostics and less frequent controls into details. |
| [below](https://github.com/facebookincubator/below) | Separate live view from recorded investigation | Distinguish current pressure from the last actual intervention, not a speculative success. Reuse existing events, no additional recorder. |
| [systemd-oomd](https://www.freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html), [earlyoom](https://github.com/rfjakob/earlyoom) | Dry-run diagnostics and observability before action | Use read-only snapshots and deterministic fixtures; never import their process-killing policy. |
| [Meta Senpai](https://github.com/facebookincubator/oomd/blob/main/src/oomd/plugins/Senpai.cpp), [TMO](https://engineering.fb.com/2022/06/20/data-infrastructure/transparent-memory-offloading-more-memory-at-a-fraction-of-the-cost-and-power/) | Adjust reclaim to pressure and latency cost | Preserve existing PSI safeguards, study memory and I/O pressure backoff in replay before changing live policy. Server results do not establish desktop gains. |
| [Linux DAMON reclaim](https://www.kernel.org/doc/html/latest/admin-guide/mm/damon/reclaim.html) | Bound attempted work and time windows rather than apparent bytes returned | Preserve conservative per-pass request budget; investigate partial reclaim accounting and repeated requests before any automatic increase. Do not install DAMON or require root. |
| [nohang](https://github.com/hakavlad/nohang), [kernel zram documentation](https://docs.kernel.org/admin-guide/blockdev/zram.html), [swapon priority](https://man7.org/linux/man-pages/man2/swapon.2.html) | Distinguish compressed memory, logical capacity and disk swap | Test actual device identification and swap priority; fail closed when a cache-only request cannot be honored. Do not change swap configuration. |
| [resctl-bench](https://github.com/facebookexperimental/resctl-demo/blob/main/resctl-bench/doc/protection.md) | Evaluate useful work and response latency, not free RAM alone | Use a bounded desktop experiment before claiming better real-world performance. |

The original project is MIT. Above are architectural observations, not a
license to copy implementations, icons or documentation. In particular,
Resources and Senpai have GPL licensing; do not transplant their code into
this MIT project. No new runtime dependencies are proposed.

## Validation and promotion

- Run the existing unattended test suite with real-memory stress disabled;
  use positive and negative fixtures for swap classification and reclaim policy.
- Confirm panel actions, protected-group visibility and unknown/paused states;
  separate model tests, actual QML rendering, and native shell acceptance.
- Read-only `--once` on a Linux runner must produce a valid snapshot without
  pretending absent PSI/cgroups or zram exist. This is not a live reclaim test.
- On a disposable Omarchy machine, conduct interleaved OFF/ON runs with the
  same bounded workload and settings. Measure p95 response latency, PSI-full,
  disk-swap delta, kernel OOM events, useful work and daemon CPU/RSS. Record
  per-run raw values and baseline configuration. Use a strict stop condition
  for pressure/stalls; zero OOM kills and no regressions are required. A larger
  reclaim number alone is not success.
- Native Wayland/Omarchy, real cgroup reclaim, zram device behavior, and
  performance improvement remain **not measured** until the target experiment
  is performed. Do not publish a release based on a synthetic fixture alone.

Stop researching once source, local behavior, counterexamples, and independent
review agree on the minimal safe scope. Keep additional policies in the
experiment queue, not the running service.

## Candidate proof record (cloud Linux)

- Baseline and candidate: 14 suite groups completed, with the dangerous live
  memory-pressure test disabled. The unit-test fallback was used rather than
  installing pytest globally. Independent engine review: 282 unit tests and
  five additional counterexample groups passed; four of those groups failed
  against the earlier candidate and were corrected before integration.
- The Qt 6 offscreen exercise used the actual QML with a simulated service and
  shell host, including the upstream `PanelKeyCatcher` keyboard routing. This
  exercises the new disclosure and labels, not installation, focus transfer or
  rendering under the full Omarchy shell. Native acceptance remains pending.
- A read-only CLI run on the cloud host returned a valid snapshot with no
  exposed cgroups, PSI or swap. Seven repetitions were valid. Do not infer
  real reclaim behavior from that snapshot or extrapolate daemon RSS.
- Git whitespace: clean. Engstack's staged-tree scan returned `RECUSADO` on
  both the public baseline and candidate: the same 33 unchanged lines, all
  matched tokens shaped like systemd units or desktop identifiers (25 and 9
  tokens respectively). No new matched line; no checks disabled or exemptions
  added. Personal-name matching not measured. Treat this as a pre-existing
  scanner false-positive blocker to automatic promotion, not a green gate.

## Second iteration: adversarial correction and re-test

Starting point: public PR #10, `3ca3a090` (all three hosted workflows passed).
The following independent fixture failures were reproduced before repair:

- Protected subtrees, replaced/resized cgroups, newly created descendants and
  overlapping manual/automatic passes: validate ancestor protection, directory
  identity and leaf/current memory immediately before reclaim; serialize passes.
- New pause/protection during sampling or between requests: recheck live controls.
  A manual forced request remains distinct from automatic protection. An in-flight
  kernel request cannot be cancelled atomically by this user-level guard.
- Unreadable full PSI, changed swap headroom and incomplete swap accounting:
  conservative refusal and accounting, rather than an assumed compression gain.
  Publish the eligible anonymous headroom for the panel, not a reservation.
- Corrupt or inconsistent snapshot, nested JSON types, invalid metadata and
  legacy swap name lookalikes: no false Healthy, 150% or restart from a coerced
  object. Preserve unknown readings, distinguish available vs unused and report
  eligible pages, not guaranteed freed bytes.
- Installer, service and notification: no successful installation message when
  the daemon/reading is invalid; preserve a confirmed pause against stale or
  future-dated repeated frames; distinguish selection for termination from a
  confirmed kill; notify using the current measured result, not an earlier pass;
  enforce a shared anti-flood ceiling while the notifier is running.

Independent follow-up: engine's 84 policy + 128 core tests passed, including
reproduction of pause/protection races. Model review ran 104,658 assertions
(including 50,005 valid rounded snapshots) in addition to its own suite. Final
Node model/Service harness: 236 checks; unknown UI: 30; QML structure: 37. Outer
review repeated both orders of pause-marker/future-frame replay and a genuinely
new heartbeat (4/4). Installer 6/6, notifier focal tests and full fixture suite
passed. A bounded 600-pass synthetic exercise with recorded requests found no
violations of the tested request limits in those cases. This is not exhaustive.

No live memory stress, no installation, no PC1 access, no real kernel reclaim.
All tests use isolated inputs/stubs/read-only queries. The final native release
still requires Omarchy/Wayland, actual cgroup/zram pressure and performance
acceptance on an appropriate machine. Stop expanding this patch after the
confirmed counterexamples and independent retests, not after a claim of zero bugs.

### Visual direction chosen in this iteration

The refined single-ruler layout preserves the selected economical overview,
with a larger available-memory readout, calibrated ticks and a restrained
accent-driven primary action. Physical-free versus available memory remain
separate, and advanced controls stay under disclosure. No synthetic history
or threshold is displayed. Other tested explorations (digital memory-cell
map and editorial atlas) remain independent alternatives, not extra runtime
controls.

Verified Qt with an isolated host: dark/light, compact/expanded and 270 px
variants; contrast of the primary control text measured 9.86:1 on the dark
fixture and 7.49:1 on the light fixture. Actual integration tree rendered
424×315 and 270×341 screenshots, with 19 public input/visibility checks and
no Qt warnings. Node model/Service 238 checks, unknown UI 30, QML structure 37.
Native shell keyboard traversal and real Omarchy remain unmeasured.
