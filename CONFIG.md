# ram-keeper — configuration and tuning

You shouldn't need to touch any of this. It's documented so you can see exactly
what the daemon decided, and change it if your machine is unusual.

Edit `~/.config/ram-keeper/config.json`. Only the keys you list are overridden;
the rest keep their defaults. Delete the file to return to defaults.

```json
{
  "target_free_percent": 18.0
}
```

## Thresholds

| Key | Default | What it does |
|---|---|---|
| `target_free_percent` | `18.0` | Free-memory floor. Below this, reclaim starts. This is the number that matters most: set it higher on a machine that must stay responsive, lower to let apps keep more resident. |
| `critical_free_percent` | `10.0` | Below this, reclaim is urgent. Must be lower than `target_free_percent`. |
| `psi_some_percent` | `6.0` | Memory stall (`/proc/pressure/memory`, `some` avg over 60 s) that counts as pressure even when free RAM looks healthy. This catches the case where free memory exists but everything is stalling anyway. Raise it to be more patient; lower it to react sooner. |
| `psi_full_abort_percent` | `10.0` | Full memory stall (`full` avg over 10 s) at or above which anonymous swap passes are aborted (`skipped_anon="psi-full-thrash"`) so reclaim stays cache-only instead of feeding a swap storm. |
| `min_target_bytes` | `100663296` (96 MB) | Cgroups smaller than this are left alone. Reclaiming from a small cgroup costs more than it frees. |
| `max_victim_fraction` | `25` | Largest share of **one** cgroup's memory a single pass may reclaim. **Do not raise this casually** — see below. |
| `max_reclaim_per_pass` | `2147483648` (2 GB) | Ceiling on one pass. Guarantees a spike can't turn into a system-wide swap storm. |

## Cadence

| Key | Default | What it does |
|---|---|---|
| `interval_idle` | `20.0` | Seconds between passes when healthy. |
| `interval_pressure` | `5.0` | Seconds between passes under pressure. |
| `anon_reclaim_cooldown` | `90.0` | Minimum seconds before the same cgroup can lose anonymous memory again. The manual button ignores this pause. Clamped to 0–600. `0` disables it. |
| `reclaim_sleep` | `0.4` | Seconds to wait after asking a cgroup to give memory back, before measuring what actually came back. Cache reclaim is synchronous; anon→zram can take a moment to be accounted. Clamped to 0–5. |

Reading cgroups is cheap (a few dozen small files), so `interval_idle` can go
lower. There's no reason to raise it — the daemon does nothing when healthy.

## Policy

| Key | Default | What it does |
|---|---|---|
| `cache_first` | `true` | Drop page cache before touching anonymous memory. Set to `false` only if you're convinced the cache churn is hurting more than it helps — normally it never does. |

### Observation mode

`observe_only` defaults to `false` on a valid legacy configuration. Toggle it
using the panel or the `--observe-only on|off` command. An unreadable or malformed
configuration cannot authorize reclaim. An opt-in safety latch remains set even
if the config is restored or deleted; only a verified explicit off clears it.
Observation is independent of snooze
and pause; resuming a pause does not turn it off. See
[the observation contract](docs/observation-mode.md) for preview commands and
transition/compatibility limits.

### Pause and snooze recovery

Automatic reclaim never treats a damaged pause record as permission to continue.
A surviving stop marker without its record also means paused. Only a valid
elapsed timed snooze resumes automatically after its record and modern (empty)
marker have been cleared; a legacy explicit stop (`1\n`) or unfamiliar marker
is never removed by expiry. `--doctor --json` distinguishes an invalid pause record from a
valid snooze/stop and reports a timed expiry awaiting cleanup. Present request
timestamps must be finite, nonnegative and no later than the expiry. The
legacy STOP writer uses the same lock as pause cleanup. A marker independently
written during cleanup is rechecked; external writers that ignore the lock
are outside that serialization guarantee. `--plan` uses the
same read-only pause interpretation and does not repair or expire either file.
Use the normal explicit `--resume` action to clear a deliberately retained pause;
that action does not switch observation mode off. An explicit manual request in
active mode is still separate from the automatic pause, as before.

## Swap and request safety

Anonymous reclaim requires a complete, readable swap inventory and verified
headroom on higher-priority zram devices when disk swap is active, and a valid
full PSI reading below the abort threshold. The service refreshes these checks
immediately before anonymous requests, uses a 64 MiB logical margin per device
in its estimate, and charges accepted
or partial requests against the full per-pass and per-victim budget, even when
post-write accounting cannot be read. It does not alter swap priorities or
reserve space in the kernel. If `swappiness=0` is rejected, the cache-only
operation does not retry with the default swap policy. The pass lock prevents
manual and automated passes overlapping; target identity and current memory
are checked before each write. This cannot make kernel activity atomic.

## Why `max_victim_fraction` exists

It is not a tuning knob; it is a safety limit, and it exists because of a
measured failure during sustained-load testing.

The anon pass originally asked a cgroup for as much as its entire anonymous
memory. Under sustained load that produced a **1.5 GB request against a Chromium
process holding ~300 MB**. The kernel honoured as much as it could, which
emptied the process: it ended up with almost no resident pages, faulted hard
while touching them, and `systemd-oomd` killed it.

Reclaim had become the thing that killed an app — the exact opposite of its
purpose — and the symptom was invisible: every individual reclaim reported
`outcome: ok`, and the daemon logged healthy passes right up to the kill.

At 25% the same pressure takes four or five short passes spread over a few
seconds. The user cannot tell the difference, and no process is ever emptied
enough to fault fatally. If you raise this above ~35% you are re-enabling the
failure mode; lower values are safe but converge on the situation more slowly.

The per-pass total is separately bounded to 25% of what is actually reclaimable
at that moment, so many victims in one pass cannot add up to the same drain.

## Protected cgroups

`protected` — **never reclaimed**, and listed in the panel so you can see what
it's choosing not to touch. These are the compositor, the shell, and the
services that keep your session alive:

```
  wayland-wm@hyprland.desktop   the compositor; a dead WM is a dead desktop
  quickshell                    the shell that draws the panel
  pipewire.service              audio server
  pipewire-pulse.service        PulseAudio compatibility layer
  wireplumber.service           PipeWire session manager
  xdg-desktop-portal*           desktop portals (screen share, file chooser)
  syncthing.service             file sync (not syncthing-server)
  ollama.service                local model server
  hermes                        the Hermes gateway process
  hermes-gateway                the gateway when it is its own unit
  sia                           SIA
  ram-keeper                    the daemon itself
  ```

`never_reclaim` — also left alone, for a different reason: large background
indexers that rebuild their caches slowly and cost nothing to leave running.

```
localsearch-3.service
```

Names are matched loosely, in the direction that protects more rather than less:
the unit suffix is optional, `app-` is optional, the trailing PID/hash that
systemd glues onto desktop apps is optional, and a reverse-DNS id can be given
by its last component. So all of these are the same setting:

| You write | What it protects |
|---|---|
| `spotify` | `app-Spotify-1043.scope` |
| `chromium` | `app-org.chromium.Chromium-991.scope` |
| `syncthing` | `syncthing.service` |
| `localsearch-3` | `localsearch-3.service` |
| `app-Foo-2.scope` | `Foo` across restarts (the trailing instance ID is stripped by alias matching) |

Hyphens are never split, so protecting `syncthing` cannot accidentally protect
`syncthing-server`. The compositor, the session scope, the shell, the user
manager (`init.scope`) and the daemon itself are protected unconditionally and
cannot be removed by any config file.

To protect something else, add it by the name you see in the panel:

```bash
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py \
  --protected-add your-app
```

To stop protecting one of the defaults (not the compositor, the shell, or the
daemon), use the Release control in the panel, or:

```bash
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py \
  --protected-remove ollama
```

To find a cgroup name:

```bash
for d in /sys/fs/cgroup/user.slice/user-$(id -u).slice/**/*/; do
  n=$(basename "$d")
  m=$(cat "$d/memory.current" 2>/dev/null)
  [ -n "$m" ] && [ "$m" -gt 100000000 ] && echo "$((m/1048576))MB $n"
done
```

---

## Why these values, given what Omarchy already ships

Omarchy 4.0.4 already does several things right, and this app does not undo
any of them:

- **`vm.swappiness = 150`** — correct for a zram machine. Swapping *to* RAM-backed
  zram is cheaper than evicting hot page cache, so the kernel should be eager
  about it. The common "set swappiness to 10" advice is for disk-swap machines
  and actively hurts here. See Chris Down, *In Defence of Swap*.
- **`zram-size = ram`, `swap-priority = 100`** — zram is the same size as RAM
  (thin-provisioned; the real cost is only the compressed pages actually stored)
  and outranks the disk swapfile.
- **`systemd-oomd` with `ManagedOOMMemoryPressure` on `app.slice` only** — the
  compositor is structurally ineligible for killing, which is exactly right.
- **`zswap` disabled** — redundant next to zram.

What Omarchy does *not* do is reclaim **before** pressure arrives. oomd waits for
sustained PSI pressure; by then the machine is already sluggish. This app acts
on the much earlier "free memory is dropping toward the floor" signal, so the
stall never starts in the first place.

## Tuning for a different machine

**More RAM (32 GB+)** — raise `target_free_percent` isn't needed; instead lower
it to `12` and raise `min_target_bytes` to `268435456` (256 MB). Bigger machines
should let apps keep much more resident.

**Less RAM (4 GB)** — raise `target_free_percent` to `25`, drop
`interval_pressure` to `3`. Reclaim earlier and more eagerly.

**A local LLM server you want resident** (llama-server): add its unit
to `never_reclaim`. `ollama.service` is already in the default protected list.
A model that has been swapped out has to be read back from
zram before it can answer, and that is the one workload where paying RAM is
worth it:

```bash
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py \
  --protected-add llama-server.service
```

## Troubleshooting

Run a read-only post-install diagnosis at any time:

```bash
bash ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/install.sh --check
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py --doctor
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py --history 20
```

To snooze or pause automatic reclamation while keeping telemetry and trends warm:

```bash
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py --pause 30
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py --resume
```

**The panel says the daemon is off** — liveness comes from the snapshot the
daemon publishes every pass (5 s under pressure, 20 s idle); no snapshot for
180 s means it stopped. Start it:

```bash
systemctl --user start ram-keeper.service
journalctl --user -u ram-keeper -n 40
```

**Nothing is ever reclaimed** — check the state and free memory:

```bash
python3 ~/.config/omarchy/plugins/io.github.igorbnp.ram-keeper/helper/ram_keeper.py --once | \
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["state"], d["free_percent"], "reclaimable:", d["reclaimable_total"]//1048576, "MB")'
```

`state=ok` with free memory above `target_free_percent` means the daemon is
correctly doing nothing. Force a pass with `--relieve` to confirm it can act.

**Actions report `denied`** — that cgroup isn't yours to reclaim. Expected for
anything in `system.slice`; they're filtered out before they can be attempted.

**Actions report `eagain`** — normal, not a failure. The kernel reclaimed
everything it could and reports EAGAIN for the rest. The panel counts the bytes
that were actually freed.

## The log

Every pass that freed something is one JSON line in
`~/.local/state/ram-keeper/log.jsonl`:

```json
{"event":"reclaim","reason":"state=tight, free=14.5%, target=18.0%","freed":146800640,"swapped_out":44040192,"actions":[{"label":"Chromium 37812","requested":139460608,"freed":146800640,"swapped_out":44040192,"outcome":"ok"}],"ts":1791228677}
```

Note this is what a *correct* entry looks like when only a fraction of the
system's memory is under pressure: the daemon gives back some, free memory
climbs, and it does not escalate. A log full of ever-growing `requested` values
would mean it is asking for too much per pass — lower `target_free_percent` or
raise `min_target_bytes`.