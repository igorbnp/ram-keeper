"""Adversarial tests for the reclaim policy itself.

These target the accounting and ordering decisions that decide how much memory
one pass may ask for, from whom, and what the pass is allowed to report
afterwards. They are deliberately behavioural: every assertion drives the real
`Steward.relieve()` / `Steward.reclaim_from()` and inspects what was actually
asked of the kernel, instead of grepping the source for a string that looks
like the fix.

Everything here runs against a temporary directory and a stubbed
`reclaim_from`, so it is safe on a CI runner and on a live desktop.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pytest_shim import pytest, install_unittest_bridge  # noqa: E402

PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN / "helper"))

import ram_keeper as rk  # noqa: E402

MB = 1024 * 1024


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_group(name, current, anon=0, reclaimable=0, protected=False,
               swapable=True, pids=1):
    """One entry shaped exactly like a published snapshot's group dict."""
    return {
        "name": name,
        "kind": "scope",
        "label": name,
        "current": current,
        "anon": anon,
        "file": reclaimable,
        "reclaimable_file": reclaimable,
        "swap": 0,
        "reclaimable": reclaimable,
        "protected": protected,
        "swapable": swapable,
        "pids": pids,
        "path": f"/sys/fs/cgroup/fake/{name}",
    }


def _zram_room():
    return {"devices": [{"name": "/dev/zram0", "ram_backed": True,
                         "size": 8192 * MB, "used": 0}]}


def make_snapshot(groups, state="critical", free_percent=5.0, total=8192 * MB,
                  available=400 * MB, forecast=None, zram=None):
    return {
        "state": state,
        "memory_reading_valid": True,
        "free_percent": free_percent,
        "mem_total": total,
        "mem_available": available,
        "mem_used": total - available,
        "groups": groups,
        "forecast": forecast,
        "zram": _zram_room() if zram is None else zram,
    }


class Recorder:
    """Replaces Steward.reclaim_from so no real cgroup is touched."""

    def __init__(self):
        self.asks = []          # (group name, bytes asked)
        self.cache_only = []
        self.budget_left = []

    def __call__(self, group, amount, cache_only=False):
        self.asks.append((group.name, amount))
        self.cache_only.append(bool(cache_only))
        return rk.Action(label=group.label, requested=amount,
                         freed=amount, swapped_out=0, outcome="ok")


def steward_with(**overrides):
    cfg = dict(rk.DEFAULT_CONFIG)
    cfg["reclaim_sleep"] = 0
    cfg.update(overrides)
    return rk.Steward(config=cfg)


@pytest.fixture
def recorder():
    return Recorder()


# ---------------------------------------------------------------------------
# 1. The cache pass must not eat the anon pass
# ---------------------------------------------------------------------------
# max_victim_slice() bounds a REQUEST. It was implemented by skipping a victim
# for the rest of the pass once it had been asked anything, which is stricter
# than the documented ceiling: every cgroup with >=16MB of droppable cache is
# asked in pass 1, and is therefore invisible to pass 2. On a desktop where the
# only thing that can really give memory back is anonymous pages, the anon pass
# never runs — the daemon reports "acted" and the machine stays under pressure.

def test_anon_pass_reaches_a_victim_that_already_gave_cache(monkeypatch, recorder):
    steward = steward_with(max_reclaim_per_pass=1024 * MB)
    monkeypatch.setattr(steward, "reclaim_from", recorder)

    # 50MB of droppable cache and 700MB of anon: the cache pass cannot possibly
    # exhaust this victim's per-pass slice, so anon must be reachable.
    snap = make_snapshot([make_group("app-big-1.scope", current=1024 * MB,
                                     anon=700 * MB, reclaimable=50 * MB)])
    steward.relieve(snap)

    cache_asks = [a for a in recorder.asks if a[0] == "app-big-1.scope"]
    assert cache_asks, "the cache pass asked for nothing at all"
    assert len(cache_asks) >= 2, (
        "the cache pass asked this victim once and the anon pass then skipped "
        f"it: asks={cache_asks}")
    assert sum(amount for _, amount in cache_asks) > 50 * MB, (
        "the pass stopped after the cache was drained, leaving anonymous memory "
        f"untouched: asks={cache_asks}")


def test_total_asked_per_victim_never_exceeds_its_slice(monkeypatch, recorder):
    steward = steward_with(max_victim_fraction=25, max_reclaim_per_pass=4096 * MB)
    monkeypatch.setattr(steward, "reclaim_from", recorder)

    current = 2048 * MB
    snap = make_snapshot(
        [make_group("app-big-2.scope", current=current,
                    anon=1900 * MB, reclaimable=140 * MB)],
        free_percent=1.0, available=100 * MB)
    steward.relieve(snap)

    slice_bytes = steward.max_victim_slice(current)
    asked = sum(amount for name, amount in recorder.asks if name == "app-big-2.scope")
    assert asked <= slice_bytes, (
        f"one victim was asked {asked // MB}MB in a single pass, "
        f"above its {slice_bytes // MB}MB slice")


def test_partial_eagain_charges_bytes_requested_across_victims_and_phases(tmp_path):
    st = steward_with(max_reclaim_per_pass=192 * MB, max_victim_fraction=25)
    st.log_path = tmp_path / "events.jsonl"
    calls = []

    def partial(group, amount, cache_only=False):
        calls.append((group.name, amount))
        # Partial work or rapid refault: the accounting moved only 1 MiB.
        return rk.Action(group.label, amount, MB, 0, "eagain", MB)

    st.reclaim_from = partial
    groups = [make_group(name, 512 * MB, anon=350 * MB, reclaimable=40 * MB)
              for name in ("app-a.scope", "app-b.scope")]
    result = st.relieve(make_snapshot(groups), force=True)
    assert sum(amount for _, amount in calls) == 192 * MB
    assert all(sum(amount for name, amount in calls if name == g["name"]) <= 128 * MB
               for g in groups)
    assert result["freed"] == len(calls) * MB   # Never report the charged budget as freed.


def test_cache_is_asked_before_anon(monkeypatch, recorder):
    """Ordering is the policy: cheap and invisible pages go first."""
    steward = steward_with(max_reclaim_per_pass=4096 * MB)
    monkeypatch.setattr(steward, "reclaim_from", recorder)
    snap = make_snapshot([make_group("app-order-1.scope", current=1024 * MB,
                                     anon=800 * MB, reclaimable=200 * MB)])
    steward.relieve(snap)
    # With one victim and both kinds of memory, the first request must be the
    # whole droppable cache, i.e. the cache pass ran first.
    assert recorder.asks, "nothing was asked"
    assert recorder.asks[0][1] <= 200 * MB


# ---------------------------------------------------------------------------
# 2. A cgroup that vanished must not be reported as memory freed
# ---------------------------------------------------------------------------

def _fake_cgroup(tmp_path, current=100 * MB, with_reclaim_file=False):
    path = tmp_path / "app-gone-1.scope"
    path.mkdir()
    (path / "memory.current").write_text(str(current))
    (path / "memory.swap.current").write_text("0")
    if with_reclaim_file:
        (path / "memory.reclaim").write_text("")
    group = rk.Cgroup(path=path, name="app-gone-1.scope", kind="scope",
                      label="app-gone-1", current=current, anon=current,
                      reclaimable=0, swapable=True, pids=1)
    return path, group


def test_vanished_cgroup_reports_zero_freed(tmp_path):
    """The cgroup disappeared between scan() and the write.

    This is the normal lifecycle of a desktop app, not an error path. The group
    object still holds a path; every read of it now fails. Reporting that as
    "the whole footprint was freed" invents memory, and a pass can stop early
    believing its budget was spent.
    """
    import shutil
    steward = steward_with()
    path, group = _fake_cgroup(tmp_path, current=100 * MB, with_reclaim_file=True)
    shutil.rmtree(path)          # the app exited
    action = steward.reclaim_from(group, 50 * MB)
    assert action.freed == 0, (
        f"a vanished cgroup reported {action.freed // MB}MB freed")
    assert action.cgroup_freed == 0
    assert action.outcome == "gone", (
        f"a vanished cgroup was reported as {action.outcome!r}")


def test_cache_sweep_ignores_unreachable_anon_and_runs_without_cache_first():
    group = make_group("app-noswap.scope", current=4100 * MB, anon=4000 * MB,
                       reclaimable=100 * MB, swapable=False)
    steward = steward_with(cache_first=False, max_reclaim_per_pass=4096 * MB,
                           max_victim_fraction=100, anon_reclaim_cooldown=0)
    recorder = Recorder()
    steward.reclaim_from = recorder
    snap = make_snapshot([group], state="critical", free_percent=5.0)
    steward.relieve(snap, force=True, cache_only=True)
    assert recorder.asks, "Drop cache did nothing when cache_first is off"
    assert recorder.cache_only == [True]
    assert recorder.asks[0][1] == 64 * MB


def test_trending_inside_the_margin_does_not_ask_for_the_floor():
    steward = steward_with(max_reclaim_per_pass=4096 * MB)
    recorder = Recorder()
    steward.reclaim_from = recorder
    total = 8192 * MB
    floor = int(total * 18 / 100)
    group = make_group("app-near.scope", current=800 * MB, anon=700 * MB,
                       reclaimable=100 * MB)
    close = make_snapshot(
        [group], state="trending", free_percent=18.9, total=total,
        available=floor + 76 * MB,
        forecast={"urgency": "imminent", "horizon_seconds": 40})
    result = steward.relieve(close)
    assert recorder.asks == []
    assert result["reason"] == "trending within floor margin"
    assert result["acted"] is False

    recorder.asks.clear()
    wide = make_snapshot(
        [group], state="trending", free_percent=22.0, total=total,
        available=floor + 300 * MB,
        forecast={"urgency": "imminent", "horizon_seconds": 40})
    steward.relieve(wide)
    asked = sum(amount for _, amount in recorder.asks)
    assert asked > 0
    assert asked < 512 * MB


def test_stalling_drops_cache_and_leaves_anonymous_memory():
    steward = steward_with(anon_reclaim_cooldown=0, max_reclaim_per_pass=4096 * MB,
                           max_victim_fraction=60)
    recorder = Recorder()
    steward.reclaim_from = recorder
    group = make_group("app-stall.scope", current=800 * MB, anon=700 * MB,
                       reclaimable=100 * MB)
    result = steward.relieve(make_snapshot([group], state="stalling", free_percent=20.0))
    assert recorder.asks
    assert recorder.cache_only == [True]
    assert result["actions"]


def test_stall_with_an_imminent_forecast_and_a_small_gap_drops_cache(monkeypatch):
    """A stall promoted to trending must still try cache when the gap is small."""
    steward = steward_with()
    total = 8192 * MB
    available = int(total * 18.9 / 100)
    monkeypatch.setattr(rk, "meminfo", lambda: {
        "MemTotal": total, "MemAvailable": available, "Cached": 400 * MB})
    monkeypatch.setattr(rk, "psi", lambda resource="memory": {
        "available": True, "some_avg60": 8.0})
    monkeypatch.setattr(rk, "zram_stats", lambda: {"devices": []})
    monkeypatch.setattr(rk, "user_root", lambda: Path("/no-such-cgroup"))
    group = rk.Cgroup(
        path=Path("/no-such-cgroup/app-stall.scope"),
        name="app-stall.scope", kind="scope", label="stall",
        current=800 * MB, anon=700 * MB, reclaimable=100 * MB, file=100 * MB,
        reclaimable_file=100 * MB)
    monkeypatch.setattr(rk, "scan", lambda *args, **kwargs: [group])

    class _Imminent:
        urgency = "imminent"

        def as_dict(self):
            return {"urgency": "imminent", "horizon_seconds": 40}

    monkeypatch.setattr(steward.tracker, "forecast", lambda target: _Imminent())
    recorder = Recorder()
    steward.reclaim_from = recorder
    snap = steward.snapshot()
    assert snap["state"] == "trending"
    result = steward.relieve(snap)
    assert recorder.asks, "a stall with a small remainder made no attempt"
    assert recorder.cache_only == [True]
    assert result["acted"] is True


def test_stalling_with_imminent_forecast_becomes_trending(monkeypatch):
    steward = steward_with()
    total = 8000 * MB
    monkeypatch.setattr(rk, "meminfo", lambda: {
        "MemTotal": total, "MemAvailable": 2000 * MB, "Cached": 100 * MB})
    monkeypatch.setattr(rk, "psi", lambda resource="memory": {
        "available": True, "some_avg60": 8.0})
    monkeypatch.setattr(rk, "zram_stats", lambda: {"devices": []})
    monkeypatch.setattr(rk, "user_root", lambda: Path("/no-such-cgroup"))
    monkeypatch.setattr(rk, "scan", lambda *args, **kwargs: [])

    class _Imminent:
        urgency = "imminent"

        def as_dict(self):
            return {"urgency": "imminent", "horizon_seconds": 30}

    monkeypatch.setattr(steward.tracker, "forecast", lambda target: _Imminent())
    assert steward.snapshot()["state"] == "trending"


def test_gone_or_denied_does_not_spend_the_budget():
    class _Reply:
        def __init__(self):
            self.names = []

        def __call__(self, group, amount, cache_only=False):
            self.names.append(group.name)
            outcome = "gone" if "gone" in group.name else "denied" if "denied" in group.name else "ok"
            freed = 0 if outcome in ("gone", "denied") else amount
            return rk.Action(label=group.label, requested=amount, freed=freed,
                             swapped_out=0, outcome=outcome)

    steward = steward_with(max_reclaim_per_pass=200 * MB, max_victim_fraction=100,
                           anon_reclaim_cooldown=0, cache_first=False)
    reply = _Reply()
    steward.reclaim_from = reply
    groups = [
        make_group("app-gone.scope", current=800 * MB, anon=800 * MB, reclaimable=0),
        make_group("app-denied.scope", current=500 * MB, anon=500 * MB, reclaimable=0),
        make_group("app-live.scope", current=400 * MB, anon=400 * MB, reclaimable=0),
    ]
    steward.relieve(make_snapshot(groups))
    assert reply.names == ["app-gone.scope", "app-denied.scope", "app-live.scope"]


def test_rejected_cache_only_request_never_retries_with_default_swappiness(tmp_path, monkeypatch):
    import errno
    steward = steward_with()
    path, group = _fake_cgroup(tmp_path, current=100 * MB, with_reclaim_file=True)
    writes = []
    real_open = open

    def fake_open(file, mode="r", *args, **kwargs):
        if Path(file) == path / "memory.reclaim" and "w" in mode:
            class _Handle:
                def write(self, data):
                    writes.append(data)
                    if "swappiness=0" in data:
                        raise OSError(errno.EINVAL, "old kernel")
                    return len(data)

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False
            return _Handle()
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)
    action = steward.reclaim_from(group, 32 * MB, cache_only=True)
    assert writes == [f"{32 * MB} swappiness=0"]
    assert action.outcome == "cache-only-unsupported"
    assert (action.freed, action.cgroup_freed, action.swapped_out) == (0, 0, 0)

    writes.clear()
    action = steward.reclaim_from(group, 32 * MB, cache_only=False)
    assert writes == [str(32 * MB)]
    assert action.outcome == "ok"


def test_disk_swap_named_like_zram_does_not_enable_anon(monkeypatch, tmp_path):
    # Parse kernel-shaped input, then drive the real policy instead of
    # pre-setting ram_backed in the fixture. No real reclaim or kernel writes.
    from unittest.mock import patch
    swaps = ("Filename Type Size Used Priority\n"
             "/swap/zram-backup.swap file 1048576 1024 -2\n"
             "/dev/zram2 file 1048576 1024 -1\n"
             "/dev/zram-old partition 1048576 1024 1\n")
    with patch("pathlib.Path.read_text", return_value=swaps):
        swap = rk.zram_stats()
    assert swap["disk_used"] == 3 * MB and swap["ram_used"] == 0
    steward = steward_with()
    steward.log_path = tmp_path / "events.jsonl"
    recorder = Recorder()
    monkeypatch.setattr(steward, "reclaim_from", recorder)
    group = make_group("app-editor.scope", current=800 * MB, anon=700 * MB)
    steward.relieve(make_snapshot([group], zram=swap))
    assert not recorder.asks

    # A matching multi-digit kernel block device still enables the phase.
    with patch("pathlib.Path.read_text", return_value=swaps + "/dev/zram12 partition 1048576 1024 100\n"):
        good_swap = rk.zram_stats()
    assert good_swap["ram_used"] == MB
    steward.relieve(make_snapshot([group], zram=good_swap))
    assert recorder.asks and recorder.cache_only == [False]


@pytest.mark.parametrize("disk_prio,expected_anon_mb", [
    ("101", 0), ("100", 0), ("?", 0), ("99", 48),
])
def test_mixed_swap_priority_and_remaining_room_bound_the_actual_requests(
        tmp_path, disk_prio, expected_anon_mb):
    from unittest.mock import patch
    swaps = ("Filename Type Size Used Priority\n"
             "/dev/zram3 partition 114688 0 100\n"
             f"/swap/swapfile file 1048576 0 {disk_prio}\n")
    with patch("pathlib.Path.read_text", return_value=swaps):
        swap = rk.zram_stats()
    steward = steward_with(max_victim_fraction=25, max_reclaim_per_pass=512 * MB)
    steward.log_path = tmp_path / "events.jsonl"
    recorder = Recorder()
    steward.reclaim_from = recorder
    groups = [make_group("app-a.scope", 100 * MB, anon=96 * MB),
              make_group("app-b.scope", 100 * MB, anon=96 * MB)]
    steward.relieve(make_snapshot(groups, zram=swap), force=True)
    assert sum(amount for _, amount in recorder.asks) == expected_anon_mb * MB
    if expected_anon_mb:
        assert [amount // MB for _, amount in recorder.asks] == [25, 23]


def test_partial_swap_table_never_authorizes_anon_even_when_zram_looks_suitable():
    from unittest.mock import patch
    table = ("Filename Type Size Used Priority\n"
             "/dev/zram0 partition 524288 0 1\n"
             "/swap/fast file unreadable 0 100\n")
    with patch("pathlib.Path.read_text", return_value=table):
        swap = rk.zram_stats()
    assert swap["complete"] is False
    assert not rk.zram_has_room(swap)


def test_denied_request_is_not_credited_for_concurrent_release(tmp_path, monkeypatch):
    path, group = _fake_cgroup(tmp_path, current=100 * MB, with_reclaim_file=True)
    st = steward_with()
    real_open = open

    def denied(file, mode="r", *args, **kwargs):
        if Path(file) == group.reclaim_file and "w" in mode:
            (path / "memory.current").write_text(str(20 * MB))
            raise PermissionError("kernel rejected this request")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", denied)
    action = st.reclaim_from(group, 80 * MB)
    assert (action.outcome, action.freed, action.cgroup_freed) == ("denied", 0, 0)


def _make_scannable(path, current=512 * MB):
    path.mkdir(parents=True, exist_ok=True)
    (path / "memory.current").write_text(str(current))
    (path / "memory.stat").write_text(
        f"anon {current // 2}\nfile {current // 2}\ninactive_file {current // 2}\n")
    (path / "memory.reclaim").write_text("untouched")
    (path / "memory.swap.current").write_text("0")
    (path / "memory.swap.max").write_text("max")
    return path


def test_nested_protected_units_cannot_expose_their_descendants(tmp_path):
    root = tmp_path / "tree"
    for name in ("session-7.scope", "quickshell.service", "protected-app.service", "ordinary.service"):
        _make_scannable(root / name)
        _make_scannable(root / name / "worker")
    groups = {g.path.parent.name: g for g in rk.scan(root, {"protected-app"}, 1)}
    assert groups["session-7.scope"].inviolable and groups["session-7.scope"].protected
    assert groups["quickshell.service"].inviolable and groups["quickshell.service"].protected
    assert groups["protected-app.service"].protected
    assert not groups["ordinary.service"].protected


@pytest.mark.parametrize("change", ["shrink", "replace", "delegated"])
def test_reclaim_revalidates_live_leaf_and_accounting_before_write(tmp_path, change):
    root = tmp_path / "tree"
    path = _make_scannable(root / "app.scope")
    group, = rk.scan(root, set(), 1)
    if change == "shrink":
        (path / "memory.current").write_text(str(32 * MB))
    elif change == "replace":
        path.rename(root / "old.scope")
        _make_scannable(path)
    else:
        _make_scannable(path / "new-child.scope")
    result = steward_with(max_victim_fraction=25).reclaim_from(group, 64 * MB, cache_only=True)
    assert not result.freed and (path / "memory.reclaim").read_text() == "untouched"


def test_valid_live_leaf_still_accepts_bounded_request(tmp_path):
    path = _make_scannable(tmp_path / "tree" / "app.scope")
    group, = rk.scan(path.parent, set(), 1)
    result = steward_with(max_victim_fraction=25).reclaim_from(group, 64 * MB, cache_only=True)
    assert result.outcome == "ok"
    assert (path / "memory.reclaim").read_text() == f"{64 * MB} swappiness=0"


def test_manual_reclaim_cannot_overlap_another_active_pass(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    first = steward_with(max_reclaim_per_pass=64 * MB)
    second = steward_with(max_reclaim_per_pass=64 * MB)
    group = make_group("app-a.scope", current=512 * MB, anon=400 * MB, reclaimable=100 * MB)
    snap = make_snapshot([group])
    entered, release = Event(), Event()
    def blocked(g, amount, cache_only=False):
        entered.set()
        if not release.wait(5):
            raise RuntimeError("test synchronization failed")
        return rk.Action(g.label, amount, amount, 0, "ok", amount)
    first.reclaim_from = blocked
    second.reclaim_from = Recorder()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(first.relieve, snap, True)
        try:
            assert entered.wait(3)
            result = second.relieve(snap, force=True)
            assert result["acted"] is False
            assert second.reclaim_from.asks == []
            assert "busy" in result["reason"]
        finally:
            release.set()
        assert pending.result(timeout=3)["acted"] is True


@pytest.mark.parametrize("reading,pressure,expected", [
    (True, {"available": True, "some_avg60": 0.0, "full_avg10": 0.0, "full_available": True}, 48),
    (True, {"available": True, "some_avg60": 0.0, "full_avg10": 10.0, "full_available": True}, 0),
    (True, {"available": False, "some_avg60": 0.0, "full_avg10": 0.0, "full_available": False}, 0),
    (True, {"available": True, "some_avg60": 0.0, "full_avg10": 0.0, "full_available": False}, 0),
    (False, {"available": True, "some_avg60": 0.0, "full_avg10": 0.0, "full_available": True}, 0),
])
def test_published_anon_budget_uses_same_eligibility_as_the_pass(
        monkeypatch, reading, pressure, expected):
    st = steward_with(cache_first=False)
    monkeypatch.setattr(rk, "meminfo", lambda: (
        {"MemTotal": 8192 * MB, "MemAvailable": 128 * MB} if reading else {}))
    monkeypatch.setattr(rk, "psi", lambda *_: pressure)
    monkeypatch.setattr(rk, "zram_stats", lambda: {"devices": [
        {"ram_backed": True, "size": 112 * MB, "used": 0}]})
    monkeypatch.setattr(rk, "scan", lambda *_:
                        [rk.Cgroup(Path("/tmp/fake-a"), "app-a.scope", "scope", "a",
                                   current=512 * MB, anon=400 * MB)])
    st.reclaim_from = Recorder()
    snap = st.snapshot()
    assert snap["anon_reclaim_budget_bytes"] == expected * MB
    st.relieve(snap, force=True)
    assert sum(amount for _, amount in st.reclaim_from.asks) == expected * MB


def test_resume_reports_unlink_failure_instead_of_false_success(tmp_path, monkeypatch):
    pause = rk.state_dir() / "pause.json"
    pause.parent.mkdir(parents=True, exist_ok=True)
    pause.write_text('{"paused_until": null}')
    real_unlink = Path.unlink
    def fail(path, *args, **kwargs):
        if path == pause:
            raise PermissionError("filesystem refused")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail)
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    with pytest.raises(PermissionError):
        rk.resume_daemon()
    assert pause.exists()


def test_expiry_cannot_delete_a_concurrently_requested_new_pause(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    path = rk.state_dir() / "pause.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"paused_until": 1}')
    read_old, done = Event(), Event()
    real_read = rk._read_regular_bytes
    def read(p, *args, **kwargs):
        value = real_read(p, *args, **kwargs)
        if p == path and not read_old.is_set():
            read_old.set()
            # Without serialization the new request finishes before expiry
            # unlinks the stale path. Inside the lock it must wait.
            done.wait(0.3)
        return value
    monkeypatch.setattr(rk, "_read_regular_bytes", read)
    def renew():
        assert read_old.wait(3)
        try:
            return rk.pause_daemon()
        finally:
            done.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        renewed = pool.submit(renew)
        steward_with()._check_pause()
        assert renewed.result(timeout=3)["paused"]
    assert path.exists()
    assert json.loads(path.read_text())["paused_until"] is None


@pytest.mark.parametrize("live_swap,full_psi,expect_write", [
    (True, 0.0, True), (False, 0.0, False), (True, 10.0, False), (True, None, False),
])
def test_anon_rechecks_live_swap_and_psi_after_sampling(
        tmp_path, monkeypatch, live_swap, full_psi, expect_write):
    path = _make_scannable(tmp_path / "tree" / "app.scope")
    group, = rk.scan(path.parent, set(), 1)
    # The pass had sampled ample room earlier; the kernel readings may have
    # changed during prior cache operations or other application activity.
    monkeypatch.setattr(rk, "zram_stats", lambda: {"devices": [
        {"ram_backed": True, "size": (512 if live_swap else 64) * MB, "used": 0}]})
    monkeypatch.setattr(rk, "psi", lambda *_: {
        "available": True, "full_available": full_psi is not None,
        "full_avg10": full_psi})
    steward_with(max_victim_fraction=25).reclaim_from(group, 64 * MB)
    assert (path / "memory.reclaim").read_text() == (
        str(64 * MB) if expect_write else "untouched")


def test_unreadable_swap_sample_does_not_credit_unverified_ram(tmp_path, monkeypatch):
    path, group = _fake_cgroup(tmp_path, current=300 * MB, with_reclaim_file=True)
    def settle(_self):
        (path / "memory.current").write_text(str(200 * MB))
        (path / "memory.swap.current").write_text("unreadable")
    monkeypatch.setattr(rk.Steward, "_settle", settle)
    action = steward_with().reclaim_from(group, 100 * MB)
    assert (action.outcome, action.freed) == ("accounting-unavailable-after-write", 0)


def test_session_stats_empty_label_clears_prior_target():
    ss = rk.SessionStats()
    ss.record(MB, "Previous app")
    ss.record(2 * MB, "")
    assert ss.last_relief_label == ""
    assert ss.last_relief_bytes == 2 * MB


def test_new_pause_during_sampling_blocks_the_first_automatic_reclaim(monkeypatch):
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    st = steward_with(max_reclaim_per_pass=256 * MB)
    st.reclaim_from = Recorder()
    g = make_group("app-a.scope", 1024 * MB, anon=400 * MB, reclaimable=256 * MB)
    def sampling():
        rk.pause_daemon()
        return make_snapshot([g])
    st.snapshot = sampling
    st.supervise_once()
    assert not st.reclaim_from.asks


def test_oversized_pause_file_fails_closed_in_both_preview_and_execution(monkeypatch):
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    rk.pause_daemon()
    (rk.state_dir() / "pause.json").write_bytes(b" " * 65537)
    st = steward_with(max_reclaim_per_pass=256 * MB)
    st.reclaim_from = Recorder()
    g = make_group("app-a.scope", 1024 * MB, anon=400 * MB, reclaimable=256 * MB)
    snap = make_snapshot([g])
    rk.set_observe_only(True)
    preview = st.relieve(snap)
    rk.set_observe_only(False)
    result = st.relieve(snap)
    assert rk._peek_paused() is True
    assert st._paused is True
    assert preview["reason"] == "paused"
    assert result["reason"] == "paused"
    assert not result["acted"]
    assert not st.reclaim_from.asks


def test_new_pause_between_requests_stops_auto_pass_but_explicit_manual_still_works(monkeypatch):
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    st = steward_with(max_reclaim_per_pass=256 * MB, max_victim_fraction=5)
    groups = [make_group(f"app-{i}.scope", 1024 * MB, anon=400 * MB, reclaimable=256 * MB)
              for i in range(2)]
    calls = []
    def first_pauses(group, amount, cache_only=False):
        calls.append(group.name)
        rk.pause_daemon()
        return rk.Action(group.label, amount, amount, 0, "ok", amount)
    st.reclaim_from = first_pauses
    result = st.relieve(make_snapshot(groups))
    assert len(calls) == 1 and result["acted"]
    manual = steward_with(max_reclaim_per_pass=256 * MB)
    manual.reclaim_from = Recorder()
    assert manual.relieve(make_snapshot(groups), force=True)["acted"]
    assert manual.reclaim_from.asks


def test_newly_protected_unit_is_rechecked_after_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    path = _make_scannable(tmp_path / "tree" / "app-garden.scope")
    group, = rk.scan(path.parent, set(), 1)
    st = steward_with(max_victim_fraction=25)
    rk.add_never_reclaim("app-garden.scope")
    result = st.reclaim_from(group, 64 * MB, cache_only=True)
    assert result.outcome == "target-changed"
    assert (path / "memory.reclaim").read_text() == "untouched"


def test_observation_matches_bounded_active_plan_without_reclaim_or_side_effects(monkeypatch):
    g = make_group("app-a.scope", 1024 * MB, anon=700 * MB, reclaimable=100 * MB)
    protected = make_group("session-3.scope", 2048 * MB, anon=1000 * MB, reclaimable=500 * MB)
    snap = make_snapshot([g, protected])
    active = steward_with(max_reclaim_per_pass=256 * MB, max_victim_fraction=25)
    active.reclaim_from = Recorder()
    active.relieve(snap, force=True)
    st = steward_with(max_reclaim_per_pass=256 * MB, max_victim_fraction=25)
    st.reclaim_from = Recorder()
    st._anon_ready_at["unchanged"] = 1.0
    st._swap_history["unchanged"] = (2, 1.0)
    before = st.session_stats.as_dict()
    monkeypatch.setattr(st, "log", lambda *_: (_ for _ in ()).throw(AssertionError("logged plan")))
    rk.set_observe_only(True)
    for cache in (False, True):
        result = st.relieve(snap, force=True, cache_only=cache)
        d = result["decision"]
        assert result["observe_only"] is True and d["mode"] == "observe"
        assert result["actions"] == [] and result["acted"] is False and result["freed"] == 0
        assert result["swapped_out"] == 0 and not st.reclaim_from.asks
        assert d["planned_bytes"] == sum(t["requested_bytes"] for t in d["targets"])
        assert d["planned_bytes"] <= d["requested_bytes"] <= 256 * MB
        assert all(t["label"] == "app-a.scope" for t in d["targets"])
        if not cache:
            assert d["planned_bytes"] == sum(a for _, a in active.reclaim_from.asks)
        else:
            assert all(t["kind"] == "cache" for t in d["targets"])
    assert st.session_stats.as_dict() == before
    assert st.actions_today == st.bytes_reclaimed_today == 0
    assert st._anon_ready_at == {"unchanged": 1.0}
    assert st._swap_history == {"unchanged": (2, 1.0)}


@pytest.mark.parametrize("content", [
    '{"observe_only":"false"}', '{"observe_only":0}', '{"observe_only":null}',
    '{"observe_only":true,"observe_only":false}', 'not-json', '[]',
])
def test_ambiguous_observation_config_fails_closed_for_stale_steward(tmp_path, content):
    st = steward_with()
    config = rk.config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(content)
    assert rk.load_config()["observe_only"] is True
    path = _make_scannable(tmp_path / "tree" / "app.scope")
    group, = rk.scan(path.parent, set(), 1)
    result = st.reclaim_from(group, 32 * MB, cache_only=True)
    assert result.outcome == "observation-blocked"
    assert (path / "memory.reclaim").read_text() == "untouched"


def test_live_mode_config_toggle_preserves_unknown_fields_and_resume_does_not_disable(monkeypatch):
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    p = rk.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"other": {"custom": 5}, "cache_first": false}')
    st = steward_with()
    assert not st.observe_only()
    assert rk.set_observe_only(True) == {"observe_only": True}
    rk.pause_daemon()
    rk.resume_daemon()
    assert st.observe_only() and rk.Steward().observe_only()
    persisted = json.loads(p.read_text())
    assert persisted == {"other": {"custom": 5}, "cache_first": False, "observe_only": True}
    assert rk.set_observe_only(False) == {"observe_only": False}
    assert not st.observe_only() and not rk.Steward().observe_only()


def test_mode_change_busy_until_active_pass_releases_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    st = steward_with()
    snap = make_snapshot([make_group("app.scope", 512 * MB, anon=400 * MB, reclaimable=100 * MB)])
    entered, release = Event(), Event()
    def active(group, amount, cache_only=False):
        entered.set()
        assert release.wait(3)
        return rk.Action(group.label, amount, amount, 0, "ok", amount)
    st.reclaim_from = active
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(st.relieve, snap, True)
        try:
            assert entered.wait(2)
            with pytest.raises(BlockingIOError):
                rk.set_observe_only(True)
            assert not rk.config_path().exists()
        finally:
            release.set()
        assert pending.result(timeout=3)["acted"]
    rk.set_observe_only(True)
    st.reclaim_from = Recorder()
    assert st.relieve(snap, force=True)["observe_only"]
    assert st.reclaim_from.asks == []


@pytest.mark.parametrize("contents,marker", [
    (None, True),  # legacy pause marker or missing pause record after a restore
    ("{", True),
    ("{}", False),
    ('{"paused_until":"never"}', True),
    ('{"paused_until":false}', False),
    ('{"paused_until":null,"paused_until":1}', True),
    ('{"paused_until":1e999}', True),
    ('{"paused_until":-1}', True),
])
def test_ambiguous_pause_preserves_user_intent(contents, marker):
    state = rk.state_dir()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    if contents is not None:
        pause.write_text(contents, encoding="utf-8")
    flag = state / "paused-by-user"
    if marker:
        flag.touch()
    before = {p.name: p.read_bytes() for p in state.iterdir()}
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    s = steward_with()
    s.reclaim_from = Recorder()
    # The plan is hypothetical and may not repair/erase the record.
    decision = s.plan(snap)["decision"]
    assert decision["planned_bytes"] == 0 and decision["reason"] == "paused"
    assert before == {p.name: p.read_bytes() for p in state.iterdir()}
    result = s.relieve(snap)
    assert not result["acted"] and not s.reclaim_from.asks and s._paused
    assert result["reason"] == "paused"
    assert all((state / name).read_bytes() == data for name, data in before.items())
    # Explicit manual relief still has its documented meaning in active mode;
    # observation is an independent veto, not changed by a pause/resume.
    s.relieve(snap, force=True)
    assert s.reclaim_from.asks


@pytest.mark.parametrize("kind", ["oversized", "directory", "broken-link"])
def test_unreadable_pause_record_is_conservative(kind):
    state = rk.state_dir()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    if kind == "oversized":
        pause.write_bytes(b" " * (64 * 1024 + 1))
    elif kind == "directory":
        pause.mkdir()
    else:
        try:
            pause.symlink_to(state / "missing-record")
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable")
    s = steward_with()
    s.reclaim_from = Recorder()
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    assert s.plan(snap)["decision"]["planned_bytes"] == 0
    assert not s.relieve(snap)["acted"] and s._paused and not s.reclaim_from.asks
    assert pause.is_symlink() or pause.exists()


def test_ambiguous_pause_doctor_and_resume(monkeypatch):
    state = rk.state_dir()
    state.mkdir(parents=True)
    (state / "paused-by-user").touch()
    (state / "pause.json").write_text("{", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in state.iterdir()}
    _, receipt = rk.doctor(as_json=True)
    pause_check = next(c for c in json.loads(receipt)["checks"] if c["name"] == "pause")
    assert not pause_check["ok"] and "paused" in pause_check["detail"].lower()
    assert before == {p.name: p.read_bytes() for p in state.iterdir()}
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    assert rk.resume_daemon()["paused"] is False
    assert not (state / "paused-by-user").exists()
    assert not (state / "pause.json").exists()
    s = steward_with()
    s.reclaim_from = Recorder()
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    assert s.plan(snap)["decision"]["planned_bytes"] > 0
    assert s.relieve(snap)["acted"] and s.reclaim_from.asks


@pytest.mark.parametrize("record", [
    '{"set_at":2,"paused_until":1}',
    '{"set_at":true,"paused_until":1}',
    '{"set_at":-1,"paused_until":1}',
    '{"set_at":1e999,"paused_until":1}',
    '{"set_at":"1","paused_until":2}',
])
def test_inconsistent_pause_cannot_auto_expire(record):
    state = rk.state_dir()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    pause.write_text(record, encoding="utf-8")
    flag = state / "paused-by-user"
    flag.touch()
    s = steward_with()
    s.reclaim_from = Recorder()
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    assert s.plan(snap)["decision"]["planned_bytes"] == 0
    assert not s.relieve(snap)["acted"] and s._paused and not s.reclaim_from.asks
    assert pause.read_text() == record and flag.exists()


@pytest.mark.parametrize("marker", [b"1\n", b"incomplete"])
def test_expired_pause_does_not_supersede_legacy_stop_marker(marker):
    state = rk.state_dir()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    flag = state / "paused-by-user"
    pause.write_text('{"paused_until":1}', encoding="utf-8")
    flag.write_bytes(marker)
    s = steward_with()
    s.reclaim_from = Recorder()
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    # Legacy QML's explicit stop writes 1\n, not the empty modern marker.
    # An unrelated expired record must not override this deliberate stop.
    assert s.plan(snap)["decision"]["planned_bytes"] == 0
    assert not s.relieve(snap)["acted"] and s._paused and not s.reclaim_from.asks
    assert pause.read_text() == '{"paused_until":1}' and flag.read_bytes() == marker


def test_expiry_preserves_late_legacy_stop(monkeypatch):
    state = rk.state_dir()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    flag = state / "paused-by-user"
    pause.write_text('{"set_at":0,"paused_until":1}', encoding="utf-8")
    flag.touch()
    real_unlink = Path.unlink
    def late_marker(path, *args, **kwargs):
        if path == pause:
            flag.write_bytes(b"1\n")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", late_marker)
    s = steward_with()
    s.reclaim_from = Recorder()
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    assert not s.relieve(snap)["acted"]
    assert s._paused and not s.reclaim_from.asks
    assert flag.read_bytes() == b"1\n"
    assert s.plan(snap)["decision"]["planned_bytes"] == 0


def test_legacy_qml_stop_writer_serializes_with_pause_lock():
    # Execute the exact QML argv script, never a systemctl or reclaim command.
    # A child writer must not overwrite the marker while the reader owns lock.
    import re
    import subprocess
    import time
    state = rk.state_dir()
    state.mkdir(parents=True)
    marker = state / "paused-by-user"
    marker.touch()
    qml = (PLUGIN / "qml" / "Service.qml").read_text()
    match = re.search(r'("[^"\n]*import pathlib,sys,os,fcntl,stat,tempfile[^"\n]*")', qml)
    assert match is not None
    script = json.loads(match.group(1))
    child = None
    try:
        with rk._pause_lock():
            child = subprocess.Popen([sys.executable, "-c", script, str(marker)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # A bounded wait detects a writer that ignores the shared lock.
            time.sleep(.3)
            assert child.poll() is None
            assert marker.read_bytes() == b""
        _, err = child.communicate(timeout=5)
        assert child.returncode == 0, err
        assert marker.read_bytes() == b"1\n"
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_expired_pause_cleanup_failure_retains_pause(monkeypatch):
    state = rk.state_dir()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    flag = state / "paused-by-user"
    pause.write_text('{"paused_until":1}', encoding="utf-8")
    flag.touch()
    real_unlink = Path.unlink
    def refused(path, *args, **kwargs):
        if path == pause:
            raise PermissionError("retained pause")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", refused)
    s = steward_with()
    s.reclaim_from = Recorder()
    snap = make_snapshot([make_group("fictional.scope", 512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    assert not s.relieve(snap)["acted"]
    assert s._paused and not s.reclaim_from.asks
    assert pause.exists() and flag.exists()


def test_readonly_plan_does_not_remove_expired_pause_or_create_state(monkeypatch):
    state = rk.state_dir()
    st = steward_with()
    snap = make_snapshot([make_group("app.scope", 512 * MB, anon=400 * MB, reclaimable=100 * MB)])
    st.reclaim_from = Recorder()
    result = st.plan(snap, force=True)
    assert result["observe_only"] is False and result["decision"]["mode"] == "observe"
    assert result["decision"]["planned_bytes"] > 0 and not state.exists()
    state.mkdir(parents=True)
    pause = state / "pause.json"
    marker = state / "paused-by-user"
    pause.write_text('{"paused_until":1}')
    marker.touch()
    st.plan(snap)
    assert pause.read_text() == '{"paused_until":1}' and marker.exists()
    assert {p.name for p in state.iterdir()} == {"pause.json", "paused-by-user"}
    assert not st.reclaim_from.asks


def test_refused_mode_write_preserves_config(monkeypatch):
    p = rk.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"observe_only": true, "keep": 42}')
    before = p.read_bytes()
    monkeypatch.setattr(rk, "_atomic_replace", lambda *_: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        rk.set_observe_only(False)
    assert p.read_bytes() == before and rk.Steward().observe_only()
    assert not list(p.parent.glob(".*.mode.*"))


@pytest.mark.parametrize("args", [
    ("--observe-only","off","--relieve"),
    ("--plan","--daemon"), ("--observe-only","on","--protected-add","foo"),
    ("--plan","--relieve","--sweep-cache"), ("--pause","10","--resume"),
])
def test_conflicting_mode_verbs_are_rejected_before_any_mutation(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["ram-keeper", *args])
    assert rk.main() == 2
    assert not rk.state_dir().exists() and not rk.config_path().exists()


def test_observation_latch_survives_legacy_config_restore_deletion_and_restart():
    p = rk.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"cache_first": false}')
    rk.set_observe_only(True)
    p.write_text('{"cache_first": false}')
    assert rk.Steward().observe_only()
    p.unlink()
    assert rk.Steward().observe_only()
    rk.set_observe_only(False)
    assert not rk.Steward().observe_only()


def test_failed_off_after_config_replace_leaves_observation_latched(monkeypatch):
    import os
    import stat
    import errno
    p = rk.config_path()
    rk.set_observe_only(True)
    real_fsync = os.fsync
    def fail_target_dir(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) and json.loads(p.read_text()).get("observe_only") is False:
            raise OSError(errno.EIO, "simulated durability failure after replace")
        return real_fsync(fd)
    monkeypatch.setattr(os, "fsync", fail_target_dir)
    with pytest.raises(OSError):
        rk.set_observe_only(False)
    assert json.loads(p.read_text())["observe_only"] is False
    assert rk.Steward().observe_only()


def test_failed_on_after_latch_creation_fails_closed(monkeypatch):
    p = rk.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"observe_only": false}')
    monkeypatch.setattr(rk, "_atomic_replace", lambda *_: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        rk.set_observe_only(True)
    assert json.loads(p.read_text())["observe_only"] is False
    assert rk.Steward().observe_only()


def test_failed_latch_removal_sync_restores_veto(monkeypatch):
    import errno
    rk.set_observe_only(True)
    latch = rk.state_dir() / "observe-only"
    real = rk._fsync_directory
    def fail_unlinked_state(path):
        if path == latch.parent and not latch.exists():
            raise OSError(errno.EIO, "simulated post-unlink fsync failure")
        return real(path)
    monkeypatch.setattr(rk, "_fsync_directory", fail_unlinked_state)
    with pytest.raises(OSError):
        rk.set_observe_only(False)
    assert latch.exists() and rk.Steward().observe_only()


def test_nonregular_latch_is_a_veto_not_a_reason_to_rearm():
    latch = rk.state_dir() / "observe-only"
    latch.mkdir(parents=True)
    assert rk.Steward().observe_only()
    with pytest.raises(OSError):
        rk.set_observe_only(False)
    assert latch.is_dir() and rk.Steward().observe_only()


def test_plan_target_display_is_bounded_but_totals_are_complete():
    st = steward_with(max_reclaim_per_pass=4096 * MB)
    groups = [make_group(f"app-{i}.scope", 128 * MB, reclaimable=128 * MB)
              for i in range(40)]
    d = st.plan(make_snapshot(groups), force=True, cache_only=True)["decision"]
    assert len(d["targets"]) == 32 and d["target_count"] == 40
    assert d["planned_bytes"] == 40 * 32 * MB
    assert sum(t["requested_bytes"] for t in d["targets"]) == 32 * 32 * MB
    assert d["planned_bytes"] <= d["requested_bytes"]


def test_unreadable_after_value_is_not_treated_as_zero(tmp_path, monkeypatch):
    """A real 0 after a reclaim is meaningful; an unreadable file is not."""
    steward = steward_with()
    path, group = _fake_cgroup(tmp_path, current=100 * MB, with_reclaim_file=True)

    real_read_int = rk._read_int
    calls = {"n": 0}

    def flaky_read_int(p, default=0):
        if Path(p) == path / "memory.current":
            calls["n"] += 1
            if calls["n"] == 2:          # the after-read
                return default
        return real_read_int(p, default)

    monkeypatch.setattr(rk, "_read_int", flaky_read_int)
    action = steward.reclaim_from(group, 10 * MB)
    assert action.outcome == "accounting-unavailable-after-write"
    assert action.freed == 0, (
        "an unreadable memory.current after the write was reported as if the "
        f"cgroup had emptied: {action.freed // MB}MB")


# ---------------------------------------------------------------------------
# 3. Who may never be a victim
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "init.scope",              # systemd --user itself
    "session-2.scope",         # the compositor's session
    "wayland-wm@hyprland.desktop.service",
    "ram-keeper.service",
    "quickshell",
])
def test_never_a_victim(name):
    assert rk.is_inviolable(name), f"{name} can be handed to a reclaim sweep"


def test_scan_marks_init_scope_protected(tmp_path):
    root = tmp_path / "user.slice" / "user-1000.slice"
    init = root / "init.scope"
    init.mkdir(parents=True)
    (init / "memory.current").write_text(str(200 * MB))
    (init / "memory.stat").write_text("anon 0\nfile 0\ninactive_file 0\n")
    (init / "pids.current").write_text("1\n")
    (init / "memory.swap.max").write_text("max\n")

    found = rk.scan(root, set(), 16 * MB)
    assert found, "scan found no groups at all"
    assert all(g.protected for g in found if g.name == "init.scope"), (
        "the user manager (init.scope) is offered as a reclaim victim")


# ---------------------------------------------------------------------------
# 4. Names in the config must actually match real cgroup names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cgroup,wanted", [
    ("app-Spotify-1043.scope", "spotify"),
    ("app-spotify-1043.scope", "spotify"),
    ("app-org.chromium.Chromium-991.scope", "chromium"),
    ("app-Hyprland-gtk\\x2dlaunch-1aa92790.scope", "hyprland-gtk-launch"),
    ("syncthing.service", "syncthing"),
    ("ollama", "ollama.service"),
])
def test_config_names_match_real_cgroups(cgroup, wanted):
    assert rk.names_match(cgroup, {wanted}), (
        f"a user protecting {wanted!r} would not protect {cgroup!r}")


@pytest.mark.parametrize("cgroup,wanted", [
    ("app-firefox-1.scope", "spotify"),
    ("syncthing.service", "syncthing-server"),
    ("syncthing-server.service", "syncthing"),
    ("pipewire-pulse.service", "pipewire.service"),
    ("hermes-gateway.service", "hermes"),
    ("siamese.service", "sia"),
    ("asia.service", "sia"),
])
def test_config_names_do_not_over_match(cgroup, wanted):
    assert not rk.names_match(cgroup, {wanted})


@pytest.mark.parametrize("cgroup,wanted", [
    ("pipewire.service", "pipewire.service"),
    ("syncthing.service", "syncthing.service"),
    ("ollama.service", "ollama.service"),
    ("hermes.service", "hermes"),
    ("app-hermes-1043.scope", "hermes"),
    ("hermes-gateway.service", "hermes-gateway"),
    ("sia.service", "sia"),
    ("app-sia-1043.scope", "sia"),
])
def test_documented_units_match_the_real_cgroup(cgroup, wanted):
    assert rk.names_match(cgroup, {wanted})


def test_defaults_protect_what_the_docs_name():
    protected = set(rk.DEFAULT_CONFIG["protected"])
    for name in ("pipewire.service", "pipewire-pulse.service", "wireplumber.service",
                 "syncthing.service", "ollama.service", "hermes", "hermes-gateway", "sia"):
        assert name in protected
    for cgroup in ("pipewire.service", "pipewire-pulse.service", "wireplumber.service",
                   "syncthing.service", "ollama.service", "hermes.service",
                   "hermes-gateway.service", "sia.service"):
        assert rk.names_match(cgroup, protected)
    for stranger in ("pipewire-extra.service", "syncthing-server.service",
                     "siamese.service"):
        assert not rk.names_match(stranger, protected)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_anon_cooldown_holds_while_an_untouchable_culprit_keeps_pressure():
    """Several passes, free memory stays critical, the hog cannot be touched."""
    clock = _Clock()
    steward = steward_with(anon_reclaim_cooldown=90, max_reclaim_per_pass=4096 * MB,
                           max_victim_fraction=60)
    steward._clock = clock
    recorder = Recorder()
    steward.reclaim_from = recorder
    hog = make_group("untouchable.scope", current=6800 * MB, anon=6800 * MB,
                     reclaimable=0, protected=True)
    browser = make_group("app-browser.scope", current=800 * MB, anon=700 * MB,
                         reclaimable=0)
    snap = make_snapshot([hog, browser], state="critical", free_percent=5.0)

    def asked(name):
        return sum(amount for victim, amount in recorder.asks if victim == name)

    steward.relieve(snap)
    assert asked("untouchable.scope") == 0
    assert asked("app-browser.scope") > 0
    first = asked("app-browser.scope")

    clock.now = 5
    steward.relieve(snap)
    assert asked("app-browser.scope") == first, (
        "a second pass inside the cooldown drained the same app again")

    clock.now = 10
    steward.relieve(snap)
    assert asked("app-browser.scope") == first

    clock.now = 90
    steward.relieve(snap)
    assert asked("app-browser.scope") > first, (
        "the pause never expired")

    after_wait = asked("app-browser.scope")
    clock.now = 95
    steward.relieve(snap, force=True)
    assert asked("app-browser.scope") > after_wait, (
        "the manual button was blocked by the pause")


def test_critical_shortens_the_per_victim_pause_to_fifteen_seconds():
    clock = _Clock()
    steward = steward_with(anon_reclaim_cooldown=90, max_reclaim_per_pass=200 * MB,
                           max_victim_fraction=25, cache_first=False)
    steward._clock = clock
    recorder = Recorder()
    steward.reclaim_from = recorder
    first = make_group("app-first.scope", current=900 * MB, anon=900 * MB, reclaimable=0)
    second = make_group("app-second.scope", current=800 * MB, anon=800 * MB, reclaimable=0)
    snap = make_snapshot([first, second], state="critical", free_percent=5.0)

    def asked(name):
        return [amount for victim, amount in recorder.asks if victim == name]

    steward.relieve(snap)
    assert asked("app-first.scope") == [200 * MB]
    assert asked("app-first.scope")[0] <= steward.max_victim_slice(900 * MB)
    assert asked("app-second.scope") == []

    clock.now = 5
    steward.relieve(snap)
    assert asked("app-first.scope") == [200 * MB]
    assert asked("app-second.scope") == [200 * MB]
    assert asked("app-second.scope")[0] <= steward.max_victim_slice(800 * MB)

    clock.now = 14
    steward.relieve(snap)
    assert len(asked("app-first.scope")) == 1

    clock.now = 15
    steward.relieve(snap)
    assert len(asked("app-first.scope")) == 2
    assert asked("app-first.scope")[-1] <= steward.max_victim_slice(900 * MB)

    quiet_clock = _Clock()
    quiet = steward_with(anon_reclaim_cooldown=90, max_reclaim_per_pass=200 * MB,
                         max_victim_fraction=25, cache_first=False)
    quiet._clock = quiet_clock
    quiet_rec = Recorder()
    quiet.reclaim_from = quiet_rec
    quiet.relieve(make_snapshot([first], state="tight", free_percent=12.0))
    quiet_clock.now = 15
    quiet.relieve(make_snapshot([first], state="tight", free_percent=12.0))
    assert [name for name, _ in quiet_rec.asks].count("app-first.scope") == 1


def test_anon_pass_requires_free_zram():
    steward = steward_with(max_reclaim_per_pass=4096 * MB, max_victim_fraction=60,
                           anon_reclaim_cooldown=0)
    recorder = Recorder()
    steward.reclaim_from = recorder
    group = make_group("app-disk.scope", current=800 * MB, anon=700 * MB,
                       reclaimable=100 * MB)
    full = {"devices": [{"name": "/dev/zram0", "ram_backed": True,
                         "size": 200 * MB, "used": 200 * MB}]}
    disk = {"devices": [{"name": "/swap/swapfile", "ram_backed": False,
                         "size": 8192 * MB, "used": 0}]}
    steward.relieve(make_snapshot([group], zram=full))
    # With zram full, available only counts reclaimable cache (100 MB).
    # Budget = max(100M * 0.25, 64M) = 64M, so ask is capped at 64 MB.
    assert len(recorder.asks) == 1
    assert recorder.asks[0][1] <= 100 * MB, recorder.asks
    recorder.asks.clear()
    steward.relieve(make_snapshot([group], zram=disk))
    assert len(recorder.asks) == 1
    assert recorder.asks[0][1] <= 100 * MB, recorder.asks
    recorder.asks.clear()
    steward.relieve(make_snapshot([group], zram={"devices": []}))
    assert len(recorder.asks) == 1
    assert recorder.asks[0][1] <= 100 * MB
    recorder.asks.clear()
    steward.relieve(make_snapshot([group]))
    assert [name for name, _ in recorder.asks] == ["app-disk.scope", "app-disk.scope"]
    assert recorder.asks[0][1] == 100 * MB
    assert recorder.asks[1][1] >= 16 * MB


def test_critical_without_a_reachable_victim_names_the_protected_apps(monkeypatch):
    steward = steward_with()
    total = 8192 * MB
    monkeypatch.setattr(rk, "meminfo", lambda: {
        "MemTotal": total, "MemAvailable": int(total * 0.05), "Cached": 100 * MB})
    monkeypatch.setattr(rk, "psi", lambda resource="memory": {
        "available": True, "some_avg60": 0.0})
    monkeypatch.setattr(rk, "zram_stats", lambda: {"devices": []})
    monkeypatch.setattr(rk, "user_root", lambda: Path("/no-such-cgroup"))
    holders = [
        rk.Cgroup(path=Path("/no/ollama.service"), name="ollama.service",
                  kind="service", label="ollama", current=6 * 1024 * MB,
                  anon=6 * 1024 * MB, protected=True),
        rk.Cgroup(path=Path("/no/hermes.service"), name="hermes.service",
                  kind="service", label="hermes", current=1024 * MB,
                  anon=1024 * MB, protected=True),
        rk.Cgroup(path=Path("/no/app-small.scope"), name="app-small.scope",
                  kind="scope", label="small", current=20 * MB, anon=20 * MB,
                  protected=False),
    ]
    monkeypatch.setattr(rk, "scan", lambda *args, **kwargs: holders)
    snap = steward.snapshot()
    assert snap["state"] == "critical"
    assert snap["held_by"] == ["ollama", "hermes"]

    browser = rk.Cgroup(path=Path("/no/app-browser.scope"), name="app-browser.scope",
                        kind="scope", label="browser", current=900 * MB,
                        anon=800 * MB, reclaimable=100 * MB,
                        reclaimable_file=100 * MB, file=100 * MB,
                        protected=False)
    monkeypatch.setattr(rk, "scan", lambda *args, **kwargs: holders + [browser])
    assert steward.snapshot()["held_by"] == []


def test_critical_without_zram_room_does_not_push_to_disk_swap():
    shapes = [
        {"devices": [{"name": "/dev/zram0", "ram_backed": True,
                      "size": 200 * MB, "used": 200 * MB}]},
        {"devices": [{"name": "/swap/swapfile", "ram_backed": False,
                      "size": 8192 * MB, "used": 0}]},
        {"devices": []},
    ]
    for zram in shapes:
        steward = steward_with(max_reclaim_per_pass=4096 * MB, max_victim_fraction=60,
                               anon_reclaim_cooldown=0)
        recorder = Recorder()
        steward.reclaim_from = recorder
        # Use a larger reclaimable so budget doesn't run out in Pass 1
        group = make_group("app-disk.scope", current=800 * MB, anon=700 * MB,
                           reclaimable=400 * MB)
        result = steward.relieve(make_snapshot([group], state="critical",
                                               free_percent=5.0, zram=zram))
        # All reclaims must be cache-only; anon must NOT go to disk swap
        assert all(c is True for c in recorder.cache_only), (recorder.asks, recorder.cache_only)
        # With enough reclaimable, budget reaches Pass 2 and skipped_anon is set
        if result.get("skipped_anon"):
            assert result["skipped_anon"] == "no-zram-room"
        logged = steward.log_path.read_text(encoding="utf-8") if steward.log_path.exists() else ""
        # Either skipped_anon logged or all budget spent on cache
        assert "no-zram-room" in logged or not result.get("skipped_anon")

    steward = steward_with(max_reclaim_per_pass=4096 * MB, max_victim_fraction=60,
                           anon_reclaim_cooldown=0)
    recorder = Recorder()
    steward.reclaim_from = recorder
    bare = make_group("app-anon.scope", current=800 * MB, anon=800 * MB, reclaimable=0)
    result = steward.relieve(make_snapshot(
        [bare], state="critical", free_percent=5.0, zram={"devices": []}))
    assert recorder.asks == []
    assert result["acted"] is False
    published = {}
    steward.publish = lambda snap: published.update(snap)
    steward.snapshot = lambda: make_snapshot(
        [bare], state="critical", free_percent=5.0, zram={"devices": []})
    steward.supervise_once()
    assert published["relief"]["acted"] is False


def test_scan_honours_protection_by_short_name(tmp_path):
    root = tmp_path / "user.slice" / "user-1000.slice"
    app = root / "app-Spotify-1043.scope"
    app.mkdir(parents=True)
    (app / "memory.current").write_text(str(300 * MB))
    (app / "memory.stat").write_text("anon 100\nfile 200\ninactive_file 150\n")
    (app / "pids.current").write_text("12\n")
    (app / "memory.swap.max").write_text("max\n")

    found = rk.scan(root, {"spotify"}, 16 * MB)
    assert found and found[0].protected, (
        "protected: ['spotify'] did not protect app-Spotify-1043.scope")


def test_never_reclaim_is_also_matched_by_short_name(tmp_path, monkeypatch):
    steward = steward_with(never_reclaim=["spotify"], max_reclaim_per_pass=1024 * MB)
    rec = Recorder()
    monkeypatch.setattr(steward, "reclaim_from", rec)
    snap = make_snapshot([make_group("app-Spotify-1043.scope", current=512 * MB,
                                     anon=400 * MB, reclaimable=100 * MB)])
    steward.relieve(snap)
    assert not rec.asks, "a never_reclaim entry was reclaimed anyway"


# ---------------------------------------------------------------------------
# 5. Documented knobs must exist in the config
# ---------------------------------------------------------------------------

def test_reclaim_sleep_is_a_real_setting(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"reclaim_sleep": 0.05}))
    monkeypatch.setattr(rk, "config_path", lambda: cfg_file)
    cfg = rk.load_config()
    assert cfg.get("reclaim_sleep") == 0.05, (
        "reclaim_sleep is read by reclaim_from() but rejected by load_config() "
        "as an unknown setting, so the documented knob never takes effect")
    assert not any("reclaim_sleep" in w and "unknown" in w
                   for w in rk.config_warnings())


def test_reclaim_sleep_is_clamped(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"reclaim_sleep": 999}))
    monkeypatch.setattr(rk, "config_path", lambda: cfg_file)
    cfg = rk.load_config()
    assert 0 <= cfg["reclaim_sleep"] <= 5.0


def test_reclaim_from_uses_the_configured_sleep(tmp_path, monkeypatch):
    steward = steward_with(reclaim_sleep=0.123)
    _path, group = _fake_cgroup(tmp_path, current=100 * MB, with_reclaim_file=True)
    slept = []
    monkeypatch.setattr(rk.time, "sleep", lambda s: slept.append(s))
    steward.reclaim_from(group, 10 * MB)
    assert slept == [0.123], f"reclaim_from slept {slept}"


# ---------------------------------------------------------------------------
# 6. The published snapshot must not lie about what it can touch
# ---------------------------------------------------------------------------

def test_never_reclaim_is_excluded_from_the_published_victim_total(tmp_path, monkeypatch):
    """reclaimable_total must describe what a pass may actually touch."""
    steward = steward_with(never_reclaim=["localsearch-3.service"])
    groups = [
        rk.Cgroup(path=tmp_path / "a", name="app-A-1.scope", kind="scope",
                  label="A", current=500 * MB, anon=0, reclaimable=120 * MB),
        rk.Cgroup(path=tmp_path / "b", name="localsearch-3.service", kind="service",
                  label="ls", current=500 * MB, anon=0, reclaimable=300 * MB),
    ]
    monkeypatch.setattr(rk, "user_root", lambda: tmp_path)
    monkeypatch.setattr(rk, "scan", lambda root, protected, min_bytes, never=None: groups)
    monkeypatch.setattr(rk, "meminfo", lambda: {"MemTotal": 8192 * MB,
                                                "MemAvailable": 4096 * MB,
                                                "Cached": 100 * MB})
    snap = steward.snapshot()
    assert snap["reclaimable_total"] == 120 * MB, (
        "a never_reclaim cgroup was counted as reclaimable: "
        f"{snap['reclaimable_total'] // MB}MB")


# ---------------------------------------------------------------------------
# 7. Reported "freed" must be RAM, not the cgroup's drop
# ---------------------------------------------------------------------------
# A cgroup that moves 100MB of anon to zram drops 100MB of `memory.current`, but
# zram then occupies 100/ratio MB of real RAM. The correction was multiplied by
# the ratio instead of divided by it, which made every swap-heavy reclaim report
# zero (clamped from a negative number): the panel said "nothing to do" after a
# pass that genuinely returned memory. Measured live: 150MB reclaimed, 0MB
# reported.

def _settle_into(path, after_current, after_swap):
    def settle(self):
        (path / "memory.current").write_text(str(after_current))
        (path / "memory.swap.current").write_text(str(after_swap))
    return settle


def test_anon_reclaim_reports_ram_net_of_compression(tmp_path, monkeypatch):
    steward = steward_with()
    path, group = _fake_cgroup(tmp_path, current=300 * MB, with_reclaim_file=True)
    monkeypatch.setattr(rk.Steward, "zram_ratio", staticmethod(lambda: 4.0))
    monkeypatch.setattr(rk.Steward, "_settle",
                        _settle_into(path, 200 * MB, 100 * MB))
    action = steward.reclaim_from(group, 100 * MB)
    assert action.cgroup_freed == 100 * MB
    assert action.swapped_out == 100 * MB
    assert action.freed == 75 * MB, (
        "expected 100MB moved minus 25MB held by zram, got "
        f"{action.freed // MB}MB")
    assert action.freed > 0, "a pass that moved 100MB must not report zero"


def test_anon_reclaim_with_no_compression_reports_zero(tmp_path, monkeypatch):
    """ratio 1.0 means zram costs as much RAM as it returned: net zero, honestly."""
    steward = steward_with()
    path, group = _fake_cgroup(tmp_path, current=300 * MB, with_reclaim_file=True)
    monkeypatch.setattr(rk.Steward, "zram_ratio", staticmethod(lambda: 1.0))
    monkeypatch.setattr(rk.Steward, "_settle",
                        _settle_into(path, 200 * MB, 100 * MB))
    assert steward.reclaim_from(group, 100 * MB).freed == 0


def test_cache_only_reclaim_reports_the_full_amount(tmp_path, monkeypatch):
    steward = steward_with()
    path, group = _fake_cgroup(tmp_path, current=300 * MB, with_reclaim_file=True)
    monkeypatch.setattr(rk.Steward, "zram_ratio", staticmethod(lambda: 4.0))
    monkeypatch.setattr(rk.Steward, "_settle",
                        _settle_into(path, 220 * MB, 0))
    action = steward.reclaim_from(group, 80 * MB)
    assert action.swapped_out == 0
    assert action.freed == 80 * MB, f"{action.freed // MB}MB"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux cgroup path fixture")
def test_observation_cli_real_processes_never_write_fake_cgroup(tmp_path):
    """Public CLI, not a mocked command handler; fake root prevents kernel I/O."""
    import os
    import subprocess
    cfg = tmp_path / "config.json"
    state = tmp_path / "state"
    cgroot = tmp_path / "cgroups"
    group = cgroot / "user.slice" / f"user-{os.getuid()}.slice" / "app-synthetic.scope"
    group.mkdir(parents=True)
    sentinel = group / "memory.reclaim"
    sentinel.write_text("ORIGINAL-SENTINEL\n")
    for name, value in {
        "memory.current": str(1024 * MB),
        "memory.stat": f"anon {512 * MB}\nfile {512 * MB}\ninactive_file {384 * MB}\n",
        "memory.swap.max": "max", "memory.swap.current": "0", "pids.current": "1",
    }.items():
        (group / name).write_text(value)
    original = json.dumps({"protected": ["test-preserve"], "max_reclaim_per_pass": 128 * MB})
    cfg.write_text(original)
    env = dict(os.environ, RAM_KEEPER_CONFIG=str(cfg), RAM_KEEPER_STATE_DIR=str(state),
               RAM_KEEPER_CGROUP_ROOT=str(cgroot), PYTHONDONTWRITEBYTECODE="1")

    def cli(*args, expected=0):
        p = subprocess.run([sys.executable, str(PLUGIN / "helper" / "ram_keeper.py"), *args],
                           env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20)
        assert p.returncode == expected, (args, p.returncode, p.stderr[:200])
        assert sentinel.read_text() == "ORIGINAL-SENTINEL\n"
        return json.loads(p.stdout) if expected == 0 else None

    def no_actual_effect(result):
        assert result["acted"] is False
        assert result["freed"] == result["swapped_out"] == 0
        assert result["actions"] == []
        assert result["decision"]["planned_bytes"] > 0
        assert all(t["kind"] == "cache" for t in result["decision"]["targets"])

    cli("--plan")
    for flag in ("--relieve", "--sweep-cache"):
        no_actual_effect(cli("--plan", flag))
    assert not state.exists() and cfg.read_text() == original
    cli("--plan", "--daemon", expected=2)
    assert not state.exists() and cfg.read_text() == original
    cli("--observe-only", "on")
    assert json.loads(cfg.read_text())["observe_only"] is True
    assert json.loads(cfg.read_text())["protected"] == ["test-preserve"]
    before = {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in tmp_path.rglob("*") if f.is_file()}
    for flag in ("--relieve", "--sweep-cache"):
        result = cli(flag)
        assert result["observe_only"] is True
        no_actual_effect(result)
        assert {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in tmp_path.rglob("*") if f.is_file()} == before
    cli("--observe-only", "off", "--relieve", expected=2)
    assert json.loads(cfg.read_text())["observe_only"] is True
    cli("--pause", "indefinite")
    cli("--resume")
    assert cli("--once")["observe_only"] is True
    cfg.write_text(original)
    assert cli("--relieve")["observe_only"] is True
    cfg.unlink()
    assert cli("--sweep-cache")["observe_only"] is True
    cfg.write_text(original)
    cli("--observe-only", "off")
    assert json.loads(cfg.read_text())["observe_only"] is False
    assert not (state / "observe-only").exists()


install_unittest_bridge(globals())


def test_non_finite_json_constants_in_pause_record_retain_pause_and_block_reclaim(monkeypatch):
    monkeypatch.setattr(rk, "_sync_state_after_ctl", lambda: None)
    for payload in (
        '{"paused_until":1,"x":NaN}',
        '{"paused_until":1,"x":Infinity}',
        '{"paused_until":1,"nested":{"y":-Infinity}}',
    ):
        d = rk.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        pause = d / "pause.json"
        marker = d / "paused-by-user"
        pause.write_text(payload, encoding="utf-8")
        marker.write_text("", encoding="utf-8")
        st = steward_with(max_reclaim_per_pass=256 * MB)
        st.reclaim_from = Recorder()
        snap = make_snapshot([make_group("x.scope", 512 * MB, anon=400 * MB, reclaimable=100 * MB)])
        assert rk._pause_reading()[0] == "uncertain"
        res = st.relieve(snap)
        assert not res["acted"] and res["reason"] == "paused"
        assert not st.reclaim_from.asks
        assert pause.exists() and marker.exists()


def test_indefinite_pause_with_invalid_set_at_reports_uncertain():
    d = rk.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "pause.json").write_text('{"paused_until":null,"set_at":false}', encoding="utf-8")
    assert rk._pause_reading()[0] == "uncertain"
    assert rk._peek_paused() is True
