#!/usr/bin/env python3
"""ram-keeper — automatic RAM steward for a memory-scarce Omarchy desktop.

Reads cgroup v2 accounting and PSI, decides whether the machine is actually
under pressure (not merely "using RAM"), and reclaims proactively from the
cheapest victim first. Designed to run unattended:

  * page cache is thrown away first  — free, instantly re-readable
  * anonymous memory goes to zram    — compressed, CPU-cheap, RAM-resident
  * disk swap is the last resort    — slow, and zram is nearly free here
  * nothing is ever killed           — systemd-oomd owns that decision

Everything runs as the plain user. The daemon only writes cgroup files it
owns; system daemons in system.slice are read for reporting but never
reclaimed (the kernel refuses, and it should).

Invoked by the panel for one-shot snapshots and actions, and run as a loop by
the user systemd unit. See CONFIG.md for the policy and thresholds.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

CGROOT = Path(os.environ.get("RAM_KEEPER_CGROUP_ROOT") or "/sys/fs/cgroup")
_UNSET = object()


def _read_regular_bytes(path: Path, max_bytes: int = 1024 * 1024) -> tuple[bytes | None, str | None]:
    """Read up to max_bytes from a regular file without blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        st_outer = path.stat()
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "oserror"
    if not stat.S_ISREG(st_outer.st_mode):
        return None, "non-regular"
    if st_outer.st_size > max_bytes:
        return None, "oversized"
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "oserror"
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode):
            return None, "non-regular"
        if st_fd.st_size > max_bytes:
            return None, "oversized"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "oversized"
            chunks.append(chunk)
        return b"".join(chunks), None
    except OSError:
        return None, "oserror"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _atomic_replace(src: Path, dst: Path) -> None:
    """Atomically replace dst with src, retrying brief Windows share locks."""
    if os.name != "nt":
        src.replace(dst)
        return
    last_exc: Exception | None = None
    for attempt in range(25):
        try:
            src.replace(dst)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.005 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


@contextlib.contextmanager
def _file_lock(lock_path: Path):
    """Cross-platform exclusive file lock (fcntl on POSIX, msvcrt on Windows)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as fh:
        locked_posix = False
        locked_win = False
        try:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked_posix = True
            except ImportError:
                try:
                    import msvcrt
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"\0")
                        fh.flush()
                    while True:
                        try:
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                            locked_win = True
                            break
                        except OSError:
                            time.sleep(0.01)
                except (ImportError, OSError):
                    pass
            except OSError:
                pass
            yield fh
        finally:
            if locked_posix:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            elif locked_win:
                try:
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass

@contextlib.contextmanager
def _strict_lock(path: Path, *, nonblocking: bool = False):
    """Required kernel lock: never execute the protected work on failure."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield
    finally:
        os.close(fd)


def _reclaim_lock():
    return _strict_lock(state_dir() / ".reclaim.lock", nonblocking=True)


@contextlib.contextmanager
def _pause_lock():
    """Serialize explicit pause/resume with the daemon's expiry cleanup."""
    import fcntl
    path = state_dir() / ".pause.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "pause lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Discovery: where this user's memory actually lives
# ---------------------------------------------------------------------------

def _read(path: Path, default: str = "") -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return default


def _read_int(path: Path, default: int = 0) -> int:
    try:
        return int(_read(path, str(default)))
    except ValueError:
        return default


def self_cgroup() -> str:
    """The cgroup path of this process, relative to the cgroup root."""
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return line.split(":", 2)[2]
    except OSError:
        pass
    return ""


def user_root() -> Path:
    """The user.slice/user-$UID.slice directory, discovered rather than assumed.

    Finding it dynamically keeps the daemon correct if the uid, the systemd
    hierarchy layout, or a future Omarchy migration changes the path shape.
    """
    try:
        uid = os.getuid()
    except AttributeError:
        # Windows / non-POSIX: return a path that will not exist, so scan()
        # returns an empty list rather than walking the entire cgroup tree.
        return CGROOT / "user.slice" / "user-nonposix.slice"
    own = CGROOT / "user.slice" / f"user-{uid}.slice"
    if own.is_dir():
        return own
    # The correct path for this user's slice, even if the directory doesn't
    # exist yet.  Returning the parent (user.slice) would scan OTHER users'
    # slices — exposing their processes and inflating `available`.  Returning
    # a non-existent path is safe: scan() checks is_dir() first.
    return own


@dataclass
class Cgroup:
    """One reclaimable memory container, scored as a victim."""

    path: Path
    name: str
    kind: str                 # "scope" | "slice" | "service"
    label: str
    current: int = 0
    anon: int = 0
    file: int = 0
    reclaimable_file: int = 0
    swap: int = 0
    reclaimable: int = 0      # file pages we could drop for free
    protected: bool = False   # exempt by configuration or by role
    inviolable: bool = False  # no panel button may take this protection off
    swapable: bool = True     # False when MemorySwapMax=0 (anon can never be reclaimed)
    pids: int = 0
    scan_dev: int = 0          # identity of the directory sampled by scan()
    scan_ino: int = 0

    @property
    def reclaim_file(self) -> Path:
        return self.path / "memory.reclaim"


def _stat_field(stat_text: str, key: str, default: int = 0) -> int:
    for line in stat_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == key:
            try:
                return int(parts[1])
            except ValueError:
                return default
    return default


def cgroup_swap(path: Path, default: int = 0) -> int:
    """Bytes this cgroup has in swap.

    `memory.swap.current` is the supported interface and works on every kernel
    cgroup v2 has shipped it on. The `swap` key in memory.stat is NOT: it was
    never upstream, and reading it silently yields 0 on kernels without it
    (this box's 7.2.5 is one), which turns every "I swapped 400MB" report into
    a silent zero. Fall back to memory.stat only for very old kernels that
    lack the file at all.
    """
    value = _read_int(path / "memory.swap.current", -1)
    if value >= 0:
        return value
    value = _stat_field(_read(path / "memory.stat"), "swap", default)
    return value if value >= 0 else default


_TRAILING_ID = re.compile(r"-(?:\d+|[0-9a-f]{8}(?:[0-9a-f]{8}){0,3})$")
# Suffixes that ride on top of the reverse-DNS id but are not part of the
# app's own name.  `.desktop` is the main one (org.telegram.desktop → desktop
# alias collides with every other .desktop app).  `.Client` appears in some
# Flatpak entries (org.telegram.desktop.Client).
_DOTTED_NOISE = frozenset({"desktop", "client"})


def _strip_unit_suffix(name: str) -> str:
    """Drop a systemd unit suffix. Only the kind marker, not escaped text."""
    for suffix in (".service", ".scope", ".slice", ".socket", ".mount", ".desktop"):
        if name.lower().endswith(suffix):
            return name[: -len(suffix)]
    return name


_SYSTEMD_HEX_RUN = re.compile(r"(?:\\x[0-9a-fA-F]{2})+")


def _decode_systemd_escapes(text: str) -> str:
    """Decode all systemd \\xHH hex escapes, handling UTF-8 multi-byte.

    Consecutive \\xHH pairs are decoded as a single byte run so that
    multi-byte UTF-8 sequences like ``\\xc3\\xa9`` produce ``é``
    rather than two Latin-1 characters.
    """
    def _sub(m: re.Match) -> str:
        raw = bytes.fromhex(m.group(0).replace("\\x", ""))
        return "".join(
            ch for ch in raw.decode("utf-8", errors="replace")
            if ord(ch) >= 32 and ord(ch) != 127
        )
    return _SYSTEMD_HEX_RUN.sub(_sub, text)


def unit_aliases(name: str) -> frozenset[str]:
    """Every shape a user could reasonably use to name this cgroup.

    A config entry has to be written against a name the user can actually see:
    "Spotify", not "app-Spotify-1043.scope". Systemd, meanwhile, only ever
    publishes the second form — with a PID or a stable hash glued on, escaped
    hyphens, and (for desktop apps) a reverse-DNS id. Without this expansion,
    `protected: ["spotify"]` silently protects nothing at all, which is the
    worst possible outcome for a setting whose whole purpose is safety.

    Deliberately conservative: aliases only ever REMOVE decoration
    (suffix, `app-` prefix, trailing id, reverse-DNS prefix). A name is never
    split on a hyphen, so protecting "syncthing" cannot accidentally protect
    "syncthing-server".
    """
    if not name or not isinstance(name, str):
        return frozenset()
    text = _decode_systemd_escapes(name.strip())
    if not text:
        return frozenset()
    # Handle @instance service names: app-wayland\\x2dwm@hyprland.service
    # Strip the instance part for matching, keeping the instance name as alias
    instance = ""
    if "@" in text:
        base_part, _, instance_part = text.partition("@")
        instance = _strip_unit_suffix(instance_part)
        # Keep the full name but also add the instance as an alias
        text_without_instance = base_part
    else:
        text_without_instance = text

    aliases: set[str] = {text}
    base = _strip_unit_suffix(text)
    aliases.add(base)
    if instance and not instance.isdigit():
        aliases.add(instance)
        # Do NOT add the template base (e.g. "wayland-wm") alone — it
        # would match ALL instances of that template, so protecting
        # wayland-wm@hyprland would inadvertently protect wayland-wm@sway.
    # For @instance units, expand the base part (without instance) through
    # the app- pipeline so that app-org.chromium.Chromium@12345.service also
    # yields "chromium".  Never expose a bare WM template ("wayland-wm") on
    # its own, or wayland-wm@sway would collide with wayland-wm@hyprland.
    _app_expand_texts = [base]
    if instance and text_without_instance:
        base_no_instance = _strip_unit_suffix(text_without_instance)
        if (base_no_instance
                and base_no_instance not in aliases
                and base_no_instance.casefold() not in ("wayland-wm", "app-wayland-wm")):
            _app_expand_texts.append(base_no_instance)

    _UWSM_PREFIXES = ("hyprland-", "sway-", "niri-", "uwsm-")
    _COMPOSITORS = {"hyprland", "sway", "niri", "uwsm", "wayland-wm"}

    def _add_dotted_aliases(candidate: str) -> str:
        clean = candidate
        while "." in clean:
            tail = clean.rsplit(".", 1)[-1]
            if tail.casefold() in _DOTTED_NOISE:
                clean = clean[: -(len(tail) + 1)]
            else:
                break
        if clean and clean != candidate:
            aliases.add(clean)
        if "." in clean:
            last_part = clean.rsplit(".", 1)[-1]
            rest_part = clean.split(".", 1)[-1]
            if last_part:
                aliases.add(last_part)
            if rest_part and rest_part != last_part:
                aliases.add(rest_part)
        return clean

    for _atext in _app_expand_texts:
        if _atext[:4].casefold() != "app-":
            continue
        rest = _atext[4:]
        aliases.add(rest)
        aliases.add(_TRAILING_ID.sub("", _atext))
        trimmed = _TRAILING_ID.sub("", rest)
        aliases.add(trimmed)
        clean = _add_dotted_aliases(trimmed)
        # uwsm compositor scopes/services: app-Hyprland-chromium-ea8ee5ca.scope
        # After stripping app- and trailing ID, recognise known compositor
        # launcher prefixes and extract the app name without splitting hyphens.
        clean_lower = clean.casefold()
        for pfx in _UWSM_PREFIXES:
            if clean_lower.startswith(pfx) and len(clean) > len(pfx):
                app_after_pfx = clean[len(pfx):]
                if app_after_pfx and app_after_pfx.casefold() not in _COMPOSITORS:
                    aliases.add(app_after_pfx)
                    _add_dotted_aliases(app_after_pfx)
                break  # only one prefix can match

    return frozenset(a.casefold() for a in aliases if a)


def names_match(cgroup_name: str, wanted) -> bool:
    """True if `cgroup_name` is one of the names in `wanted` (see aliases)."""
    if not wanted:
        return False
    theirs = unit_aliases(cgroup_name)
    if not theirs:
        return False
    for candidate in wanted:
        if isinstance(candidate, str) and unit_aliases(candidate) & theirs:
            return True
    return False


def human_label(name: str) -> str:
    """Turn a systemd cgroup name into something worth showing a human."""
    label = name
    if name[:4].casefold() == "app-":
        label = name[4:]
    if label.lower().endswith(".scope"):
        label = label[:-6]
    if label.lower().endswith(".service"):
        label = label[:-8]
    label = _decode_systemd_escapes(label)
    if label.lower().startswith("org.chromium.chromium-"):
        label = "Chromium " + label.rsplit("-", 1)[-1]
    if label[:4].casefold() == "app-":
        label = label[4:]
    return label or name


def scan(root: Path, protected: set[str], min_bytes: int,
         never: set[str] | None = None) -> list[Cgroup]:
    """Enumerate reclaimable leaf cgroups under the user's own hierarchy."""
    found: list[Cgroup] = []
    if not root.is_dir():
        return found

    for cgroup_dir in sorted(root.rglob("*")):
        # TOCTOU: a cgroup can vanish between any two syscalls. is_dir() and
        # exists() swallow ENOENT, but iterdir() RAISES FileNotFoundError, and
        # scan() has no try/ — one cgroup exiting mid-walk would abort the whole
        # pass. Every traversal is therefore guarded, not just the first check.
        try:
            if not cgroup_dir.is_dir() or cgroup_dir.is_symlink():
                continue
            identity = cgroup_dir.stat()
            if not (cgroup_dir / "memory.current").exists():
                continue

            name = cgroup_dir.name
            if name.endswith(".mount"):
                continue

            # Only leaves hold processes we can meaningfully reclaim from; a
            # parent's accounting is the sum of its children, so reclaiming the
            # parent double-counts and can hit protected descendants' floors.
            children = [c for c in cgroup_dir.iterdir()
                        if c.is_dir() and (c / "memory.current").exists()]
            if children:
                continue

            current = _read_int(cgroup_dir / "memory.current")
            if current < min_bytes:
                continue
        except OSError:
            # The cgroup went away mid-scan. A desktop does this constantly —
            # every app launch and exit is a cgroup lifecycle event — so this is
            # the normal case, not an exceptional one.
            continue

        stat_text = _read(cgroup_dir / "memory.stat")
        anon = _stat_field(stat_text, "anon")
        file_pages = _stat_field(stat_text, "file")
        # Only `inactive_file` is droppable without disturbing a running
        # process. Adding `file - active_file` on top of it double-counts: an
        # earlier revision did, and overstated reclaimable cache by ~2% here.
        # The kernel is the authority on what it can actually give back, so the
        # honest figure is the inactive tail alone.
        inactive_file = _stat_field(stat_text, "inactive_file")
        reclaimable = min(file_pages, inactive_file)
        pids = _read_int(cgroup_dir / "pids.current", 0)
        swap = cgroup_swap(cgroup_dir)
        # A cgroup capped at zero swap (MemorySwapMax=0) can never give anon
        # back to zram. Without knowing that we keep asking it for a gigabyte
        # and get EAGAIN every single pass, burning the budget on a victim
        # that was never able to help.
        swap_max_raw = _read(cgroup_dir / "memory.swap.max")
        swapable = swap_max_raw not in ("0", "")

        if name.endswith(".scope"):
            kind = "scope"
        elif name.endswith(".slice"):
            kind = "slice"
        else:
            kind = "service"

        # A delegated subtree inherits its enclosing unit's protection.
        lineage = cgroup_dir.relative_to(root).parts
        inviolable = any(is_inviolable(part) for part in lineage)
        is_protected = inviolable or any(
            names_match(part, protected) or names_match(part, never or set())
            for part in lineage
        )
        found.append(Cgroup(
            path=cgroup_dir,
            name=name,
            kind=kind,
            label=human_label(name),
            current=current,
            anon=anon,
            file=file_pages,
            reclaimable_file=reclaimable,
            swap=swap,
            reclaimable=reclaimable,
            protected=is_protected,
            inviolable=inviolable,
            swapable=swapable,
            pids=pids,
            scan_dev=identity.st_dev,
            scan_ino=identity.st_ino,
        ))
    return found


# ---------------------------------------------------------------------------
# System-wide signals
# ---------------------------------------------------------------------------

def meminfo() -> dict:
    values: dict[str, int] = {}
    try:
        lines = Path("/proc/meminfo").read_text().splitlines()
    except OSError:
        return values
    for line in lines:
        try:
            key, rest = line.split(":", 1)
            values[key] = int(rest.split()[0]) * 1024
        except (ValueError, IndexError):
            continue
    return values


def psi(resource: str = "memory") -> dict:
    """Pressure Stall Information plus whether its key signal was readable.

    A real zero and an unavailable file are different things: the former is a
    healthy reading, the latter means pressure cannot be inferred from PSI.
    """
    out = {"available": False, "full_available": False,
           "some_avg10": 0.0, "some_avg60": 0.0, "some_avg300": 0.0,
           "full_avg10": 0.0, "full_avg60": 0.0, "full_avg300": 0.0}
    try:
        text = Path(f"/proc/pressure/{resource}").read_text()
    except OSError:
        return out
    valid_keys: set[str] = set()
    for line in text.strip().splitlines():
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        for token in parts[1:]:
            if "=" not in token:
                continue
            name, _, value = token.partition("=")
            key = f"{kind}_{name}"
            if key in out:
                try:
                    number = float(value)
                except ValueError:
                    continue
                if not math.isfinite(number) or number < 0:
                    continue
                out[key] = number
                valid_keys.add(key)
    out["available"] = "some_avg60" in valid_keys
    out["full_available"] = "full_avg10" in valid_keys
    return out


def zram_stats() -> dict:
    """Swap usage, split by device.

    The one thing this does that a normal system monitor does not: separate
    RAM-backed swap from disk-backed swap. Every desktop shows a single
    combined "swap 40%" figure, which is actively misleading — a full zram is
    compressed RAM and costs nothing but CPU, while 5% of a disk swapfile is a
    slow machine. Collapsing them hides the only distinction that matters.
    """
    devices = []
    complete = False
    try:
        # /proc/swaps reports Size and Used in KiB. No swapon process.
        lines = Path("/proc/swaps").read_text().splitlines()
        complete = bool(lines and lines[0].split() == ["Filename", "Type", "Size", "Used", "Priority"])
        for line in lines[1:]:
            parts = line.split()
            if not parts:
                continue
            if len(parts) != 5:
                complete = False
                continue
            name = parts[0]
            try:
                size_val = int(parts[2]) * 1024
                used_val = int(parts[3]) * 1024
                priority = int(parts[4])
            except ValueError:
                complete = False
                continue
            if not (0 <= used_val <= size_val):
                complete = False
                continue
            # Only a canonical kernel zram block device can authorize the
            # anonymous pass. A swap *file* called zram0 is still disk swap.
            ram_backed = (parts[1] == "partition" and
                          re.fullmatch(r"/dev/zram[0-9]+", name) is not None)
            devices.append({
                "priority": priority,
                "name": name,
                "type": parts[1],
                "size": size_val,
                "used": used_val,
                "ram_backed": ram_backed,
            })
    except (OSError, ValueError, IndexError):
        complete = False
    return {"complete": complete, "devices": devices,
            "used": sum(d["used"] for d in devices),
            "size": sum(d["size"] for d in devices),
            "disk_used": sum(d["used"] for d in devices if not d["ram_backed"]),
            "ram_used": sum(d["used"] for d in devices if d["ram_backed"])}


def zram_anon_budget(zram: dict | None, margin: int = 64 * 1024 * 1024) -> int:
    """Snapshot headroom on zram that the kernel prefers to *every* disk.

    Equal swap priorities can be interleaved. A mixed configuration with
    unreadable priorities cannot prove that zram has precedence. Keep a
    per-device reserve; this is a conservative estimate, not a reservation
    against concurrent kernel or application activity.
    """
    if not isinstance(zram, dict) or zram.get("complete") is False:
        return 0  # An unreadable row may hide disk swap of equal/higher priority.
    devices = zram.get("devices")
    if not isinstance(devices, list) or any(not isinstance(d, dict) for d in devices):
        return 0
    disk_priorities = [d.get("priority") for d in devices if d.get("ram_backed") is not True]
    if any(type(p) is not int for p in disk_priorities):
        return 0
    highest_disk = max(disk_priorities, default=None)
    room = 0
    for dev in devices:
        if dev.get("ram_backed") is not True:
            continue
        priority = dev.get("priority")
        if highest_disk is not None and (type(priority) is not int or priority <= highest_disk):
            continue
        size, used = dev.get("size"), dev.get("used")
        if type(size) is int and type(used) is int and 0 <= used <= size:
            room += max(0, size - used - margin)
    return room


def zram_has_room(zram: dict | None, margin: int = 64 * 1024 * 1024) -> bool:
    return zram_anon_budget(zram, margin) > 0


def _anon_budget_for(pressure: dict, swap: dict, full_abort: float) -> int:
    """Use the same fail-closed PSI/zram eligibility for display and execution."""
    full_valid = pressure.get("full_available", "full_avg10" in pressure)
    full = pressure.get("full_avg10")
    if (not full_valid or not isinstance(full, (int, float)) or isinstance(full, bool)
            or not math.isfinite(full) or not 0 <= full < full_abort):
        return 0
    return zram_anon_budget(swap)



# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    # Free memory below this fraction of total: start reclaiming.
    "target_free_percent": 18.0,
    # Below this, reclaim hard.
    "critical_free_percent": 10.0,
    # PSI memory stall above this (percent of wall time) also triggers, even
    # when free RAM looks fine. Catches the "free RAM is high but every
    # allocation is slow" shape of pressure.
    "psi_some_percent": 6.0,
    # Don't touch cgroups smaller than this; churn costs more than it saves.
    "min_target_bytes": 96 * 1024 * 1024,
    # Seconds between passes when idle.
    "interval_idle": 20.0,
    # Seconds between passes while under pressure.
    "interval_pressure": 5.0,
    # Minimum seconds between anonymous reclaims of the SAME cgroup. Without
    # this, an untouchable hog keeps free memory under the floor and every
    # 5 s pass takes another 25% of the same browser until it is empty.
    "anon_reclaim_cooldown": 90.0,
    # Hard ceiling on how much a single pass may reclaim, so one spike can't
    # turn into a system-wide swap storm.
    "max_reclaim_per_pass": 2 * 1024 * 1024 * 1024,
    # Prefer dropping page cache; only swap anon out when cache is exhausted.
    "cache_first": True,
    # Observation plans bounded requests but never writes to memory.reclaim.
    "observe_only": False,
    # Largest share of a single cgroup's memory one pass may reclaim, in percent.
    # See Steward.max_victim_slice(): asking one process for everything it holds
    # is what got an app OOM-killed during sustained-load testing.
    "max_victim_fraction": 25,
    # cgroups never reclaimed. The compositor and our own infrastructure are
    # added automatically; this is for the user's own additions.
    "protected": [
        "wayland-wm@hyprland.desktop",
        "quickshell",
        "pipewire.service",
        "pipewire-pulse.service",
        "wireplumber.service",
        "syncthing.service",
        "ollama.service",
        "hermes",
        "hermes-gateway",
        "sia",
        "ram-keeper",
        "xdg-desktop-portal",
        "xdg-desktop-portal-hyprland",
        "xdg-desktop-portal-gtk",
        "xdg-desktop-portal-wlr",
        "xdg-desktop-portal-kde",
    ],
    # Seconds to let a cgroup settle after a reclaim request before measuring
    # what actually came back. Reclaim of cache is synchronous; anon→zram can
    # take a moment to be accounted. This knob was read by reclaim_from() while
    # being absent from DEFAULT_CONFIG, so load_config() rejected it as an
    # unknown setting and the documented value never took effect.
    "reclaim_sleep": 0.4,
    # cgroups never reclaimed. The compositor and our own infrastructure are
    # added automatically; this is for the user's own additions. Names are
    # matched through unit_aliases(), so "localsearch" and
    # "localsearch-3.service" are the same setting.
    "never_reclaim": [
        "localsearch-3.service",
    ],
    # Names the user took off the default lists. A non-empty protected list is
    # merged back with the defaults, so removing "ollama" from that list would
    # not stick. This list is subtracted after the merge. Inviolable names are
    # refused.
    "unprotect": [],
    # PSI full_avg10 above this percent aborts anon→zram reclaim entirely for
    # the current pass, to avoid swap thrashing under heavy pressure.
    "psi_full_abort_percent": 10.0,
}

# The compositor and the shell can never be handed to a reclaim sweep, whatever
# the config file says. This list is deliberately NOT part of DEFAULT_CONFIG:
# `protected` is overridden by the user's file, so putting the compositor there
# means a user who adds one app of their own silently un-protects the window
# manager — a machine that kills its compositor has failed, not saved itself.
# A user cannot opt out of this, and that is the point.
INVIOABLE_PROTECTED = frozenset({
    "wayland-wm@hyprland.desktop",   # Hyprland: a dead WM is a dead desktop
    "session",                        # any session-* scope
    "quickshell",                     # the shell that draws this panel
    "ram-keeper",                     # ourselves
    "ram-keeper-notify",              # the notifier; a different unit from the daemon
    # systemd --user's own manager. It is a leaf cgroup holding the thing that
    # would have to act on a problem, so making it a victim is self-defeating:
    # reclaiming from it stalls every unit the user has.
    "init",
})


# uwsm may publish the compositor as app-Hyprland-<pid>.scope or as
# wayland-wm@Hyprland.service, with any capitalisation. The instance has to
# be Hyprland itself: hyprland-gtk-launch and wayland-wm@sway stay ordinary.
_COMPOSITOR_UNIT = re.compile(
    r"^wayland-wm@hyprland(?:\.desktop)?(?:\.(?:service|scope|slice|socket))?$",
    re.IGNORECASE,
)


def is_inviolable(name: str) -> bool:
    """True for cgroups no config file may ever hand to a reclaim sweep.

    `names_match` understands `app-quickshell-<pid>.scope`. A suffix strip
    alone leaves that name unprotected. `session-N.scope` is numbered per
    login, so the session prefix stays as its own check and is not a
    substring search (an app named `minha-session` is not the session).
    The compositor is recognised by the alias `hyprland` and by the
    wayland-wm@ template, so a capitalised or unsuffixed unit is still
    shielded, and a longer name that merely contains those letters is not.
    """
    if not isinstance(name, str) or not name:
        return False
    if names_match(name, INVIOABLE_PROTECTED) or names_match(name, ("hyprland",)):
        return True
    if _COMPOSITOR_UNIT.match(name.strip()):
        return True
    base = _strip_unit_suffix(name.strip()).casefold()
    return base == "session" or base.startswith("session-")


def config_path() -> Path:
    """Where the user's config lives.

    `RAM_KEEPER_CONFIG` points at another file so a test can load and write a
    throwaway config. Without it, the suite used to overwrite the real
    `~/.config/ram-keeper/config.json` and, if the daemon reloaded in that
    window, act on the hostile values.
    """
    override = os.environ.get("RAM_KEEPER_CONFIG")
    if override:
        return Path(override)
    return Path.home() / ".config" / "ram-keeper" / "config.json"


def state_dir() -> Path:
    """Where the daemon publishes state and logs.

    Overridable with RAM_KEEPER_STATE_DIR so a test suite cannot write into the
    real ~/.local/state/ram-keeper. It did: the unit tests built a real Steward
    with synthetic snapshots and appended fabricated "reclaim" events to the
    production log, which is an audit trail. A test that pollutes the data it is
    meant to protect is worse than no test.
    """
    override = os.environ.get("RAM_KEEPER_STATE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".local/state/ram-keeper"


# Bounds every user-supplied number is clamped into. A config file is the one
# place a typo becomes a machine-wide problem: a negative interval would make
# the daemon spin, and a zero budget would make it reclaim nothing while
# reporting that it worked. Clamping here means a bad file degrades to a
# working app instead of a dead one.
CONFIG_BOUNDS = {
    "target_free_percent": (5.0, 60.0),
    "critical_free_percent": (1.0, 55.0),
    "psi_some_percent": (0.5, 90.0),
    "min_target_bytes": (4 * 1024 * 1024, 4 * 1024 * 1024 * 1024),
    "interval_idle": (1.0, 3600.0),
    "interval_pressure": (0.5, 600.0),
    "anon_reclaim_cooldown": (0.0, 600.0),
    "max_reclaim_per_pass": (16 * 1024 * 1024, 32 * 1024 * 1024 * 1024),
    "max_victim_fraction": (5, 60),
    "reclaim_sleep": (0.0, 5.0),
    "psi_full_abort_percent": (1.0, 80.0),
}

_CONFIG_WARNINGS: list[str] = []


def _coerce_number(key: str, value, fallback):
    """Return `value` as a usable number, or the default if it isn't one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _CONFIG_WARNINGS.append(f"{key}: expected a number, got {value!r}; using {fallback}")
        return fallback
    try:
        number = float(value)
    except (OverflowError, ValueError):
        # A 400-digit integer is valid JSON and parses to a Python int, but
        # float() on it raises OverflowError — which nothing above catches.
        _CONFIG_WARNINGS.append(f"{key}: {value!r} is too large; using {fallback}")
        return fallback
    if not math.isfinite(number):
        _CONFIG_WARNINGS.append(f"{key}: not a finite number ({value!r}); using {fallback}")
        return fallback
    low, high = CONFIG_BOUNDS[key]
    if number < low or number > high:
        clamped = max(low, min(high, number))
        _CONFIG_WARNINGS.append(
            f"{key}: {value} outside [{low}, {high}]; clamped to {clamped}")
        return type(fallback)(clamped) if isinstance(fallback, int) else clamped
    return type(fallback)(number) if isinstance(fallback, int) else number


def _coerce_strlist(key: str, value, fallback):
    """A list of names. A bare string is a common typo for a one-item list, so
    accept it rather than iterating its characters and silently protecting
    nothing (or protecting single letters)."""
    if isinstance(value, str):
        name = value.strip()
        if not name:
            _CONFIG_WARNINGS.append(f"{key}: blank name; using default list")
            return list(fallback)
        return [name]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        names = [name for v in value if (name := v.strip())]
        if len(names) != len(value):
            _CONFIG_WARNINGS.append(f"{key}: blank name in list; using default when no names remain")
            if value and not names:
                return list(fallback)
        return names
    _CONFIG_WARNINGS.append(f"{key}: expected a list of names, got {value!r}; using default")
    return list(fallback)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate configuration key")
        result[key] = value
    return result


def _observe_setting(raw: bytes | None, err: str | None) -> bool | None:
    """Absent legacy setting -> None; invalid/unreadable present config -> observe."""
    if err == "missing" and not config_path().is_symlink():
        return None
    if err is not None or raw is None:
        return True
    try:
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return True
    if not isinstance(obj, dict):
        return True
    if "observe_only" not in obj:
        return None
    value = obj["observe_only"]
    return value if type(value) is bool else True


def _mode_latch_path() -> Path:
    return state_dir() / "observe-only"


def _observation_latched() -> bool:
    # Only proven absence clears this veto. No content is trusted or required.
    try:
        _mode_latch_path().lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def live_observe_setting() -> bool | None:
    if _observation_latched():
        return True
    return _observe_setting(*_read_regular_bytes(config_path(), max_bytes=1024 * 1024))



def _pause_entry_present(path: Path) -> bool:
    """Prove absence without following a broken symlink or hiding I/O errors."""
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _pause_reading() -> tuple[str, float | None, float | None]:
    """Read one pause record, returning (state, deadline, observed mtime).

    A damaged record or a surviving legacy stop marker cannot silently
    authorize automatic reclaim. Only a valid finite expiry may auto-resume;
    absence of both the record and marker allows legacy unpaused behavior.
    This reader never creates locks, repairs files or expires a pause.
    """
    pause = state_dir() / "pause.json"
    marker = state_dir() / "paused-by-user"
    try:
        observed = pause.lstat()
    except FileNotFoundError:
        return ("marker" if _pause_entry_present(marker) else "absent", None, None)
    except OSError:
        return "uncertain", None, None
    mtime = observed.st_mtime
    if not stat.S_ISREG(observed.st_mode):
        return "uncertain", None, mtime
    raw, err = _read_regular_bytes(pause, max_bytes=64 * 1024)
    if raw is None or err is not None:
        return "uncertain", None, mtime
    def _reject_constant(token: str) -> None:
        raise ValueError(f"non-finite JSON constant: {token}")

    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        if not isinstance(data, dict) or "paused_until" not in data:
            return "uncertain", None, mtime
        when: float | None = None
        if "set_at" in data:
            set_at = data["set_at"]
            if type(set_at) not in (int, float):
                return "uncertain", None, mtime
            when = float(set_at)
            if not math.isfinite(when) or when < 0:
                return "uncertain", None, mtime
        value = data["paused_until"]
        if value is None:
            return "indefinite", None, mtime
        if type(value) not in (int, float):
            return "uncertain", None, mtime
        until = float(value)
        if not math.isfinite(until) or until < 0:
            return "uncertain", None, mtime
        # Modern records carry the time of the explicit request. An impossible
        # expiry must never override a stop. Older records without set_at
        # retain their documented finite-deadline compatibility.
        if when is not None and when > until:
            return "uncertain", None, mtime
    except (UnicodeDecodeError, ValueError, OverflowError, RecursionError):
        return "uncertain", None, mtime
    if time.time() < until:
        return "timed", until, mtime
    # A modern snooze writes an empty marker. The legacy UI instead writes
    # "1\n" when explicitly stopping the daemon. An expired record must not
    # erase that independent stop; an unfamiliar marker is also a veto.
    try:
        if not stat.S_ISREG(marker.lstat().st_mode):
            return "uncertain", None, mtime
    except FileNotFoundError:
        return "expired", until, mtime
    except OSError:
        return "uncertain", None, mtime
    marker_bytes, marker_err = _read_regular_bytes(marker, max_bytes=64 * 1024)
    if marker_err is not None or marker_bytes is None:
        return "uncertain", None, mtime
    if marker_bytes == b"1\n":
        return "marker", None, mtime
    if marker_bytes != b"":
        return "uncertain", None, mtime
    return "expired", until, mtime


def _peek_paused() -> bool:
    """Plan without cleaning up an expired pause or creating locks/state."""
    return _pause_reading()[0] not in ("absent", "expired")


def load_config() -> dict:
    """Defaults, overlaid with the user's file, every value validated.

    The two relationships the logic depends on are enforced HERE, not assumed:
    critical must sit below target (otherwise a state can be reachable that no
    reclaim path handles), and the pressure interval must be shorter than the
    idle one (otherwise the daemon sleeps through the very pressure it exists
    to respond to).
    """
    _CONFIG_WARNINGS.clear()
    cfg = dict(DEFAULT_CONFIG)

    # Read BYTES, then decode. `read_text()` raises UnicodeDecodeError (a
    # ValueError, not an OSError) on a file some editor, sync tool or bad
    # copy left with invalid UTF-8 — and that would escape every caller,
    # including the daemon's reload and the panel's --once, as a traceback
    # instead of a warning. Same for a pathologically nested document:
    # json.loads raises RecursionError (a RuntimeError), which `except
    # ValueError` does not catch.
    raw, read_err = _read_regular_bytes(config_path(), max_bytes=1024 * 1024)
    mode_setting = _observe_setting(raw, read_err)
    cfg["observe_only"] = _observation_latched() or mode_setting is True
    if read_err == "non-regular":
        _CONFIG_WARNINGS.append("config.json is not a regular file; using defaults")
    elif read_err == "oversized":
        _CONFIG_WARNINGS.append("config.json exceeds 1 MiB limit; using defaults")
    if raw is not None:
        text: str | None = None
        try:
            text = raw.decode("utf-8-sig")   # tolerates a BOM, which json.loads rejects
        except UnicodeDecodeError as exc:
            _CONFIG_WARNINGS.append(f"config.json is not valid UTF-8 ({exc}); using defaults")
        user = None
        if text is not None:
            try:
                user = json.loads(text)
            except RecursionError:
                _CONFIG_WARNINGS.append("config.json is nested too deeply; using defaults")
                user = None
            except ValueError as exc:
                _CONFIG_WARNINGS.append(f"config.json is not valid JSON ({exc}); using defaults")
                user = None
        if isinstance(user, dict):
            for key, value in user.items():
                if key not in DEFAULT_CONFIG:
                    _CONFIG_WARNINGS.append(f"unknown setting {key!r} ignored")
                    continue
                if key in ("protected", "never_reclaim", "unprotect"):
                    cfg[key] = _coerce_strlist(key, value, DEFAULT_CONFIG[key])
                    # Merge, never replace. If a user adds their own app to
                    # `protected`, replacing the default list would silently
                    # un-protect everything the defaults protected — including
                    # (before the INVIOABLE_PROTECTED guard existed) the
                    # compositor. Adding to the defaults is also what the user
                    # meant. An explicit empty list is still honoured, since
                    # that is an unambiguous statement.
                    if value and key != "unprotect":
                        merged = list(DEFAULT_CONFIG[key])
                        for item in cfg[key]:
                            if item not in merged:
                                merged.append(item)
                        cfg[key] = merged
                elif key == "observe_only":
                    # Already evaluated strictly, including duplicate keys.
                    if type(value) is not bool:
                        _CONFIG_WARNINGS.append("observe_only must be true/false; refusing live reclaim")
                elif key == "cache_first":
                    if isinstance(value, bool):
                        cfg[key] = value
                    else:
                        _CONFIG_WARNINGS.append(f"cache_first must be true/false; using default")
                else:
                    cfg[key] = _coerce_number(key, value, DEFAULT_CONFIG[key])

    # Critical below target, always. If the user inverted them, the floor wins
    # and the target is pulled down under it.
    if cfg["critical_free_percent"] >= cfg["target_free_percent"]:
        _CONFIG_WARNINGS.append(
            "critical_free_percent must be below target_free_percent; "
            f"target lowered to {cfg['critical_free_percent'] + 1:.0f}%")
        cfg["target_free_percent"] = min(60.0, cfg["critical_free_percent"] + 1.0)

    # Pressure must be checked more often than idle.
    if cfg["interval_pressure"] >= cfg["interval_idle"]:
        _CONFIG_WARNINGS.append(
            "interval_pressure must be below interval_idle; "
            f"pressure interval set to {max(0.5, cfg['interval_idle'] / 2)}s")
        cfg["interval_pressure"] = max(0.5, cfg["interval_idle"] / 2)

    blocked = []
    for name in cfg.get("unprotect") or []:
        if is_inviolable(name):
            _CONFIG_WARNINGS.append(f"{name} stays protected")
            continue
        blocked.append(name)
    cfg["unprotect"] = blocked
    if blocked:
        cfg["protected"] = [item for item in cfg["protected"]
                            if not names_match(item, blocked)]
        cfg["never_reclaim"] = [item for item in cfg["never_reclaim"]
                                if not names_match(item, blocked)]

    for warning in _CONFIG_WARNINGS:
        print(f"ram-keeper config: {warning}", file=sys.stderr)
    return cfg


def config_warnings() -> list[str]:
    return list(_CONFIG_WARNINGS)


# ---------------------------------------------------------------------------
# Forecast: the part a threshold cannot do
# ---------------------------------------------------------------------------

@dataclass
class Forecast:
    """Where memory is heading, and whether it will matter.

    A threshold reacts to a number crossing a line. This reacts to the
    number's *direction*, which is the only way to act before the line is
    crossed. A process quietly climbing from 400 MB to 2 GB over ten minutes is
    exactly the case a floor-based trigger handles badly: free memory looks
    fine right up until the moment it doesn't, and then every reclaim is
    already too late.
    """

    horizon_seconds: float = 0.0
    rate_bytes_per_sec: float = 0.0
    will_cross: bool = False
    confidence: float = 0.0       # 0..1, from the fit of the samples
    samples: int = 0
    trend: str = "flat"           # "rising" | "flat"
    culprit: str = ""             # who is growing

    @property
    def urgency(self) -> str:
        if not self.will_cross:
            return "none"
        if self.horizon_seconds < 120:
            return "imminent"       # under two minutes
        if self.horizon_seconds < 600:
            return "soon"           # under ten minutes
        return "eventual"

    def as_dict(self) -> dict:
        return {**asdict(self), "urgency": self.urgency}


class TrendTracker:
    """Ring buffer of (timestamp, free_bytes, per-cgroup anon) samples.

    Deliberately memoryless: samples fall out of the window, and the cgroup
    name itself encodes the PID, so a process restarting shows up as a new key
    rather than as growth down to zero.
    """

    def __init__(self, capacity: int = 240, clock=time.monotonic):
        self.capacity = capacity
        self.samples: list[tuple[float, int, dict[str, int]]] = []
        # Injectable so the trend maths can be tested against a known timeline
        # instead of twelve samples taken in the same millisecond.
        self._clock = clock

    def record(self, free_bytes: int, anon_by_group: dict[str, int]) -> None:
        self.samples.append((self._clock(), free_bytes, anon_by_group))
        if len(self.samples) > self.capacity:
            del self.samples[:-self.capacity]

    def reset(self) -> None:
        self.samples.clear()

    def forecast(self, target_bytes: int) -> Forecast:
        """Least-squares slope of free memory, extrapolated to the floor."""
        if len(self.samples) < 4:
            return Forecast(samples=len(self.samples))

        now = self._clock()
        # Only the recent window matters: a machine's memory use changes shape
        # over minutes, and a 40-minute-old sample would bias the slope toward
        # a regime that no longer exists.
        window = [s for s in self.samples if now - s[0] <= 600.0]

        # Discard samples before a >180s gap (post-suspension, hibernate, etc.)
        # so we don't mix pre- and post-sleep regimes.
        if len(window) >= 2:
            last_valid = 0
            for i in range(1, len(window)):
                if window[i][0] - window[i - 1][0] > 180.0:
                    last_valid = i
            if last_valid > 0:
                window = window[last_valid:]
        if len(window) < 4:
            return Forecast(samples=len(window))

        t0 = window[0][0]
        xs = [s[0] - t0 for s in window]
        ys = [float(s[1]) for s in window]
        n = len(xs)

        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        var_x = sum((x - mean_x) ** 2 for x in xs)
        if var_x <= 0:
            return Forecast(samples=n)

        cov = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
        slope = cov / var_x                     # bytes per second
        intercept = mean_y - slope * mean_x

        # R² as a cheap confidence proxy: a straight line through noisy data is
        # not a trend worth acting on.
        ss_tot = sum((y - mean_y) ** 2 for y in ys)
        ss_res = sum((ys[i] - (intercept + slope * xs[i])) ** 2 for i in range(n))
        r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0
        confidence = max(0.0, min(1.0, r2))

        forecast = Forecast(rate_bytes_per_sec=slope, confidence=confidence, samples=n)
        # "rising" means free memory is falling. Below ~0.05%/s of the current
        # level it is indistinguishable from noise, so report flat rather than
        # crying wolf.
        noise_floor = -abs(mean_y) * 0.0005
        forecast.trend = "rising" if slope < noise_floor else "flat"

        # Only compute horizon when the slope is below the noise floor AND
        # meaningful. The old `slope < -1.0` override would fire on a trivial
        # -20 KB/s, overriding the noise_floor check above.
        if slope < noise_floor and slope < 0:
            distance = ys[-1] - target_bytes     # bytes still above the floor
            if distance > 0:
                forecast.horizon_seconds = distance / (-slope)
                forecast.will_cross = True
                forecast.trend = "rising"
                forecast.culprit = self._fastest_growing(window)

        # An imminent crossing on a poor fit is probably a coincidence. Report
        # it as eventual so the daemon does not react to noise.
        # Require confidence >= 0.3 to call anything "imminent".
        if forecast.will_cross and forecast.confidence < 0.3:
            if forecast.horizon_seconds < 300:
                forecast.horizon_seconds = max(forecast.horizon_seconds, 300.0)
        return forecast

    def _fastest_growing(self, window: list) -> str:
        """Which cgroup is responsible for the trend.

        Ranked by its own growth rate, not absolute size: the largest process is
        usually not the one that is growing, and blaming the biggest is exactly
        the wrong advice.

        Uses the recent tail of the window (last ~120s) for burst detection,
        so a leak starting 5 minutes into a 10-minute window is not diluted
        by the first 5 minutes of flat data.
        """
        if len(window) < 4:
            return ""
        # Use the recent tail for burst detection
        recent_cutoff = window[-1][0] - 120.0
        recent = [s for s in window if s[0] >= recent_cutoff]
        if len(recent) < 3:
            recent = window[-4:]
        last = recent[-1]
        first_recent = recent[0]
        best_name, best_rate = "", 0.0
        for name, value in last[2].items():
            # Present in the last few samples, measured from when it appeared.
            # Requiring it in the first sample hid a leak that started later.
            if any(name not in sample[2] for sample in recent[-3:]):
                continue
            first_val_sample = next(
                (sample for sample in recent if name in sample[2]),
                first_recent,
            )
            if name not in first_val_sample[2]:
                continue
            span = last[0] - first_val_sample[0]
            if span < 15.0:
                continue
            rate = (value - first_val_sample[2][name]) / span
            if rate > best_rate:
                best_name, best_rate = name, rate
        # Only name a culprit when the growth is real, not noise.
        if best_rate > 4 * 1024 * 1024:      # >4 MB/s sustained
            return human_label(best_name)
        return ""


# ---------------------------------------------------------------------------
# The steward
# ---------------------------------------------------------------------------

@dataclass
class Action:
    label: str
    requested: int
    # RAM actually returned to the system. Smaller than cgroup_freed when pages
    # went to zram, because compressed storage is not RAM.
    freed: int
    swapped_out: int
    outcome: str
    cgroup_freed: int = 0   # the raw per-cgroup drop, kept for auditing

    @property
    def freed_ok(self) -> bool:
        return self.outcome in ("ok", "eagain")


def manifest_path() -> Path:
    """The manifest shipped next to this plugin, on disk."""
    return Path(__file__).resolve().parent.parent / "manifest.json"


def plugin_version() -> str:
    """The version the installed manifest claims, or nothing if it is unreadable."""
    try:
        data = json.loads(manifest_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    version = data.get("version") if isinstance(data, dict) else ""
    return version if isinstance(version, str) else ""


@dataclass
class SessionStats:
    """Tracks activity within the current daemon lifetime, replacing the
    dead *_today counters that never reset."""
    started_at: float = field(default_factory=time.time)
    actions: int = 0
    bytes_freed: int = 0
    last_relief_ts: float | None = None
    last_relief_bytes: int = 0
    last_relief_label: str = ""

    def record(self, freed: int, label: str = "") -> None:
        self.actions += 1
        self.bytes_freed += max(0, freed)
        self.last_relief_ts = time.time()
        self.last_relief_bytes = max(0, freed)
        self.last_relief_label = label

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> SessionStats | None:
        if not isinstance(data, dict):
            return None

        def _nonneg_int(val: object) -> int | None:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                return None
            try:
                if not math.isfinite(val) or val < 0:
                    return None
                return int(val)
            except OverflowError:
                return None

        started = data.get("started_at")
        if started is None:
            started_f = time.time()
        elif isinstance(started, bool) or not isinstance(started, (int, float)):
            return None
        else:
            try:
                started_f = float(started)
            except OverflowError:
                return None
            if not math.isfinite(started_f) or started_f <= 0:
                return None
        actions = _nonneg_int(data.get("actions", 0))
        freed = _nonneg_int(data.get("bytes_freed", 0))
        last_bytes = _nonneg_int(data.get("last_relief_bytes", 0))
        if actions is None or freed is None or last_bytes is None:
            return None
        raw_ts = data.get("last_relief_ts")
        if raw_ts is None:
            last_ts = None
        elif isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return None
        else:
            try:
                ts_f = float(raw_ts)
            except OverflowError:
                return None
            if not math.isfinite(ts_f) or ts_f < 0:
                return None
            last_ts = ts_f
        raw_lbl = data.get("last_relief_label", "")
        label = raw_lbl if isinstance(raw_lbl, str) else ""
        return cls(
            started_at=started_f,
            actions=actions,
            bytes_freed=freed,
            last_relief_ts=last_ts,
            last_relief_bytes=last_bytes,
            last_relief_label=label[:128],
        )


def _pos_mem_int(info: dict, key: str) -> int:
    val = info.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0


@dataclass
class Steward:
    config: dict = field(default_factory=load_config)
    log_path: Path = field(
        default_factory=lambda: state_dir() / "log.jsonl")
    state_path: Path = field(
        default_factory=lambda: state_dir() / "state.json")
    actions_today: int = 0           # kept for backward compat, fed by session_stats
    bytes_reclaimed_today: int = 0   # kept for backward compat, fed by session_stats
    tracker: TrendTracker = field(default_factory=TrendTracker)
    last_forecast: Forecast = field(default_factory=Forecast)
    session_stats: SessionStats = field(default_factory=SessionStats)
    _session_store_active: bool = field(default=False, repr=False, compare=False)
    # Rotate the reclaim log at 4 MB; two generations are kept.
    max_log_bytes: int = 4 * 1024 * 1024
    # Injectable so a test can walk several passes without waiting.
    _clock: object = field(default=time.monotonic, repr=False, compare=False)
    _anon_ready_at: dict = field(default_factory=dict, repr=False, compare=False)
    # Swap-thrash guard state: per-cgroup (name → (strikes, cooldown_until))
    _swap_history: dict = field(default_factory=dict, repr=False, compare=False)
    # Pause/snooze state
    _paused: bool = field(default=False, repr=False, compare=False)
    _paused_until: float | None = field(default=None, repr=False, compare=False)
    _seen_pause_mtime: float | None = field(default=None, repr=False, compare=False)
    # Captured once. A later edit of manifest.json must not make this process
    # claim it is already the new build: the panel compares this string with
    # the file it reads itself, and restarts the unit when they differ.
    started_version: str = field(default_factory=plugin_version, repr=False, compare=False)

    # -- logging ---------------------------------------------------------
    def log(self, event: dict) -> None:
        event.setdefault("ts", time.time())
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            # Rotate by size. At ~42 reclaim events/hour this file reached ~30 MB
            # a day and grew forever inside a MemoryMax=384M unit — the unit that
            # exists to protect the machine was itself a slow leak. Two
            # generations is enough to inspect a trend; the JSON on disk is not
            # an archive.
            if (self.log_path.exists()
                    and self.log_path.stat().st_size > self.max_log_bytes):
                previous = self.log_path.with_suffix(".jsonl.1")
                try:
                    previous.unlink()
                except OSError:
                    pass
                _atomic_replace(self.log_path, previous)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def publish(self, snapshot: dict) -> None:
        """Write the live snapshot where the panel can read it.

        The panel used to run `--once` every few seconds, which meant spawning a
        fresh Python process, re-walking every cgroup, and — fatally for the
        forecast — starting with an empty trend history each time. The forecast
        only exists inside the long-running daemon, so the panel could never
        show it. Publishing from here fixes both: the panel reads a file, and
        the forecast it shows is the daemon's real one.
        """
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic replace: a reader must never see a half-written file.
            # PID-stamped to avoid collision between concurrent CLI invocations.
            tmp = self.state_path.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(snapshot, default=str), encoding="utf-8")
            _atomic_replace(tmp, self.state_path)
        except OSError:
            pass

    # -- assessment ------------------------------------------------------
    def observe_only(self) -> bool:
        mode = live_observe_setting()
        if mode is None:
            return self.config.get("observe_only", False) is not False
        return mode

    def snapshot(self) -> dict:
        info = meminfo()
        # A partial /proc/meminfo read is not "zero free memory" — it is "we do
        # not know". Treating the missing keys as 0 produced free_percent 0.0,
        # i.e. permanent `critical`, which had the daemon demanding ~688 MB every
        # 5 seconds off the biggest app on a completely healthy machine. An
        # unreadable signal must degrade to inaction, never to the most
        # aggressive response available.
        raw_total = info.get("MemTotal", 0)
        raw_available = info.get("MemAvailable", 0)
        readings_valid = (raw_total > 0 and "MemAvailable" in info
                          and 0 <= raw_available <= raw_total)

        # Keep one harmless internal denominator for forecast arithmetic, but
        # never publish it as real memory data when the source read is invalid.
        total = raw_total if raw_total > 0 else 1
        available = raw_available if readings_valid else 0
        free_percent = (100.0 * available / total) if readings_valid else None
        pressure = psi("memory")
        swap = zram_stats()

        protected = set(self.config["protected"])
        never = set(self.config["never_reclaim"])
        groups = scan(user_root(), protected, int(self.config["min_target_bytes"]), never)

        victims = [g for g in groups if not g.protected and not names_match(g.name, never)]
        victims.sort(key=lambda g: g.reclaimable, reverse=True)

        state = "ok"
        if not readings_valid:
            # No trustworthy reading: report it and do nothing. The forecaster is
            # fed nothing either, so a bad read cannot pollute the trend.
            state = "unknown"
        elif free_percent < self.config["critical_free_percent"]:
            state = "critical"
        elif free_percent < self.config["target_free_percent"]:
            state = "tight"
        elif pressure.get("available", True) and pressure["some_avg60"] > self.config["psi_some_percent"]:
            # High stall time with free RAM available means the free memory is
            # in the wrong place (fragmented, or a hot cgroup under pressure).
            state = "stalling"

        # Feed the forecaster. Sampling on every pass means the window holds
        # several minutes of history within a couple of minutes of uptime.
        if readings_valid:
            anon_by_group = {g.name: g.anon for g in groups}
            self.tracker.record(available, anon_by_group)
            target_bytes = int(total * self.config["target_free_percent"] / 100.0)
            self.last_forecast = self.tracker.forecast(target_bytes)
        else:
            # A missing sample breaks the current forecast chain. Keep old trend
            # points for the next valid sample, but never publish a stale verdict.
            self.last_forecast = Forecast()

        # An imminent crossing is pressure the floor does not show yet. Treat
        # it as its own state so the daemon acts before the number moves rather
        # than after — which is the entire reason for having a forecast.
        # Remember a stall that this promotion hides. The small-gap trending
        # path would otherwise return without touching the cache the stall
        # was supposed to drop.
        psi_stalling = state == "stalling"
        if state in ("ok", "stalling") and self.last_forecast.urgency == "imminent":
            state = "trending"

        # A critical machine whose only large cgroups are protected has
        # nothing the pass can ask. Name those apps so the panel does not
        # say that nothing is needed.
        reachable_floor = 64 * 1024 * 1024
        # If the full-PSI signal is absent, do not offer anonymous reclaim
        # as an available action. A real zero is valid, missing is not zero.
        anon_reclaim_budget = (_anon_budget_for(
            pressure, swap, self.config["psi_full_abort_percent"]) if readings_valid else 0)
        _zram_ok = anon_reclaim_budget > 0
        reachable = [
            g for g in groups
            if not g.protected and (
                g.reclaimable > reachable_floor
                or (g.anon > reachable_floor and g.swapable and _zram_ok)
            )
        ]
        held_by: list[str] = []
        if state == "critical" and not reachable:
            seen: list[str] = []
            big = [g for g in groups
                   if g.protected and g.current >= int(self.config["min_target_bytes"])]
            big.sort(key=lambda g: g.current, reverse=True)
            for holder in big:
                label = (holder.label or holder.name or "").strip()
                if label and label not in seen:
                    seen.append(label)
            held_by = seen[:8]

        # MemAvailable already excludes reclaimable cache, so the honest split of
        # "used" is: real anon+kernel, cache, then free-and-available. `Cached`
        # from meminfo includes pages held by processes' file mappings, and on a
        # healthy machine it approaches the whole of MemUsed — so the two are
        # reported separately and never allowed to imply that apps use nothing.
        if readings_valid:
            mem_used = raw_total - raw_available
        else:
            mem_used = None

        raw_cached = info.get("Cached")
        raw_free = info.get("MemFree")
        breakdown_valid = False
        cached = anon_and_kernel = None
        if (readings_valid and isinstance(raw_cached, int)
                and not isinstance(raw_cached, bool)
                and 0 <= raw_cached <= raw_total):
            breakdown_valid = True
            if (isinstance(raw_free, int)
                    and not isinstance(raw_free, bool)
                    and 0 <= raw_free <= raw_total):
                # In Linux /proc/meminfo, MemAvailable already includes reclaimable
                # page cache, so subtracting Cached from (MemTotal - MemAvailable)
                # double-counted cache and collapsed Apps to 0 B on cache-rich desktops.
                # Partition MemTotal into physical buckets (procps-ng convention):
                #   Free  = MemFree
                #   Cache = max(0, Cached + Buffers + SReclaimable - Shmem)
                #   Apps  = MemTotal - Free - Cache
                reclaim_cache = max(
                    0,
                    raw_cached
                    + _pos_mem_int(info, "Buffers")
                    + _pos_mem_int(info, "SReclaimable")
                    - _pos_mem_int(info, "Shmem"),
                )
                cached = min(reclaim_cache, raw_total - raw_free)
                anon_and_kernel = (raw_total - raw_free) - cached
            else:
                # Fallback when synthetic mocks omit MemFree.
                cached = min(raw_cached, raw_total - raw_available, raw_total)
                anon_and_kernel = (raw_total - raw_available) - cached

        return {
            "state": state,
            "observe_only": self.observe_only(),
            "memory_reading_valid": readings_valid,
            "memory_breakdown_valid": breakdown_valid,
            "free_percent": round(free_percent, 1) if free_percent is not None else None,
            "mem_total": raw_total if raw_total > 0 else None,
            "mem_available": raw_available if readings_valid else None,
            "mem_used": mem_used,
            "anon_and_kernel": anon_and_kernel,
            "cached": cached,
            "zram": swap,
            "anon_reclaim_budget_bytes": anon_reclaim_budget,
            "psi": pressure,
            "forecast": self.last_forecast.as_dict() if readings_valid else None,
            "groups": [
                asdict(g) | {
                    "path": str(g.path),
                    "thrashing": self._swap_history.get(g.name, (0, 0.0))[1] > self._clock(),
                }
                for g in groups
            ],
            "reclaimable_total": sum(g.reclaimable for g in victims),
            "checked_at": time.time(),
            "version": self.started_version,
            "psi_stalling": psi_stalling,
            "held_by": held_by,
            "interval_idle": float(self.config.get("interval_idle", 20.0)),
            "session_stats": self.session_stats.as_dict(),
            "paused": self._paused,
            "paused_until": self._paused_until,
            "paused_remaining_s": (
                max(0, int(self._paused_until - time.time()))
                if self._paused and self._paused_until is not None
                else None
            ),
        }

    # -- reclamation -----------------------------------------------------
    def reclaim_from(self, group: Cgroup, amount: int, cache_only: bool = False) -> Action:
        """Revalidate a scanned cgroup immediately before issuing a request.

        Keep the directory open so deletion/recreation cannot redirect either
        the request or its accounting to another directory with the same name.
        The kernel may still change memory or hierarchy concurrently.
        """
        if not getattr(group, "scan_ino", 0):  # internal callers with synthetic cgroup fixtures
            return self._reclaim_at(group, group.path, amount, cache_only)
        refused = Action(group.label, amount, 0, 0, "target-changed")
        lineage = group.path.parts
        protected = set(self.config["protected"]) | set(self.config["never_reclaim"])
        if group.protected or any(is_inviolable(part) or names_match(part, protected)
                                  for part in lineage):
            return refused
        try:
            fd = os.open(group.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return refused
        try:
            try:
                actual = os.fstat(fd)
                if (actual.st_dev, actual.st_ino) != (group.scan_dev, group.scan_ino):
                    return refused
                anchor = Path(f"/proc/self/fd/{fd}")
                if any(child.is_dir() and (child / "memory.current").exists()
                       for child in anchor.iterdir()):
                    return refused
                current = _read_int(anchor / "memory.current", -1)
                if current <= self.config["min_target_bytes"] or amount > self.max_victim_slice(current):
                    return refused
                if not cache_only:
                    if _read(anchor / "memory.swap.max") in ("0", ""):
                        return refused
                    # Cache operations, allocations, and other kernel activity
                    # may invalidate the initial pass estimate. Re-check the
                    # current signals before each anonymous request.
                    if amount > _anon_budget_for(
                            psi("memory"), zram_stats(), self.config["psi_full_abort_percent"]):
                        return refused
            except OSError:
                return refused
            # The panel or another CLI may have protected this unit after
            # the pass sampled its configuration. Keep both old and new
            # protections; a later pass can use any removal deliberately.
            latest = load_config()
            new_protected = set(latest["protected"]) | set(latest["never_reclaim"])
            if any(names_match(part, new_protected) for part in lineage):
                return refused
            return self._reclaim_at(group, anchor, amount, cache_only)
        finally:
            os.close(fd)

    def _reclaim_at(self, group: Cgroup, path: Path, amount: int, cache_only: bool) -> Action:
        """Ask one cgroup to give back `amount`. Cache comes off first.

        Accounting rule: every number reported here must be something the
        kernel actually showed us. A cgroup can disappear between scan() and
        this call — an app closing is the normal case on a desktop — and then
        `memory.current` is simply gone. Reading a missing file as "0 bytes"
        makes `before - after` equal the victim's entire footprint, so a write
        that failed with ENOENT is reported as hundreds of megabytes freed, the
        log records an event that never happened, and the pass stops early
        believing its budget was spent.
        """
        if self.observe_only():
            return Action(group.label, amount, 0, 0, "observation-blocked")
        before = _read_int(path / "memory.current", -1)
        before_swap = cgroup_swap(path, default=-1)
        # Do not silently downgrade the explicit cache request to the
        # kernel's default reclaim policy (which can swap anonymous pages).
        payload = f"{int(amount)} swappiness=0" if cache_only else str(int(amount))
        if self.observe_only():
            return Action(group.label, amount, 0, 0, "observation-blocked")
        try:
            with open(path / "memory.reclaim", "w", encoding="utf-8") as handle:
                handle.write(payload)
            outcome = "ok"
        except FileNotFoundError:
            return Action(group.label, amount, 0, 0, "gone")
        except PermissionError:
            return Action(group.label, amount, 0, 0, "denied")
        except OSError as e:
            if cache_only and e.errno == errno.EINVAL:
                # Rejected before reclaim: do not attribute concurrent changes
                # in this cgroup to a request the kernel did not accept.
                return Action(label=group.label, requested=amount, freed=0,
                              swapped_out=0, outcome="cache-only-unsupported")
            # Only EAGAIN documents partially completed reclaim. Unknown
            # errors still cost a request, but never earn a claim of freed RAM.
            if e.errno != errno.EAGAIN:
                return Action(group.label, amount, 0, 0, f"error:{e.errno}")
            outcome = "eagain"

        self._settle()
        after = _read_int(path / "memory.current", -1)
        after_swap = cgroup_swap(path, default=-1)

        if before < 0 or after < 0 or before_swap < 0 or after_swap < 0:
            # The cgroup (or its accounting file) is not there any more. A real
            # 0 is a legitimate reading; an unreadable file is not.
            freed = 0
            swapped = 0
            # We already submitted a request. Unlike ENOENT before a write,
            # losing an accounting sample must not refund the request budget.
            if outcome in ("ok", "eagain"):
                outcome = "accounting-unavailable-after-write"
        else:
            freed = max(0, before - after)
            swapped = max(0, after_swap - before_swap)

        # `freed` from the cgroup is not the same as RAM returned to the system
        # when the pages went to zram. The cgroup drops the UNCOMPRESSED size;
        # zram then holds `swapped / ratio` bytes of real RAM (measured 4.34x
        # compression on this box), so moving 300MB of anon returns ~231MB, not
        # 300 and certainly not 300 - 300*4.34.
        #
        # The direction matters more than it looks: multiplying by the ratio
        # makes the result negative for any swap-heavy reclaim, clamps it to 0,
        # and therefore reports a pass that moved 150MB as having freed
        # NOTHING — "acted: false" in the panel, no log entry, no counter. The
        # whole anon pass looked like a no-op. Verified on a real 600MB cgroup:
        # 150MB reclaimed into zram, reported 0MB.
        ratio = self.zram_ratio()
        if not math.isfinite(ratio) or ratio <= 0:
            ratio = 1.0
        effective = max(0, freed - int(swapped / ratio))
        action = Action(label=group.label, requested=amount,
                        freed=effective,
                        swapped_out=swapped, outcome=outcome,
                        cgroup_freed=freed)
        return action

    def _settle(self) -> None:
        """Pause so the kernel's accounting catches up with the request.

        Configurable (and clamped): a negative or NaN value here is a
        `ValueError` from time.sleep, which would escape the daemon's own
        except clause while it is holding a pass's state.
        """
        try:
            value = float(self.config.get("reclaim_sleep", 0.4))
        except (TypeError, ValueError):
            value = 0.4
        if not math.isfinite(value):
            value = 0.4
        time.sleep(max(0.0, min(5.0, value)))

    @staticmethod
    def zram_ratio() -> float:
        """Least favorable observed zram ratio, not the exact ratio of a pass.

        mem_used_total includes allocator overhead. If the data is missing or
        unreadable, count no estimated compression savings rather than invent a
        typical 3:1 ratio. This remains an estimate of net RAM, because the
        kernel does not attribute device compression to each cgroup request.
        """
        ratios: list[float] = []
        try:
            for entry in Path("/sys/block").iterdir():
                if not re.fullmatch(r"zram[0-9]+", entry.name):
                    continue
                fields = (entry / "mm_stat").read_text().split()
                orig, mem_used = int(fields[0]), int(fields[2])
                if orig > 0 and mem_used > 0:
                    ratios.append(orig / mem_used)
                elif orig != 0 or mem_used != 0:
                    return 1.0
        except (OSError, IndexError, ValueError):
            return 1.0
        return min(ratios) if ratios else 1.0

    def max_victim_slice(self, victim_bytes: int | None = None) -> int:
        """Return the configured fraction of one victim's current memory.

        Pass the cgroup's ``current`` bytes for every reclaim request. With no
        argument, return the system-wide equivalent as a planning ceiling only.
        A measured regression showed why this must be victim-relative: a 1.5 GB
        request against a Chromium cgroup holding ~300 MB emptied the process,
        which then faulted hard and was killed by systemd-oomd. The per-victim
        cap spreads pressure across passes instead of draining one app at once.
        """
        try:
            if victim_bytes is None:
                victim_bytes = int(meminfo().get("MemTotal") or (8 * 1024 * 1024 * 1024))
            size = max(0, int(victim_bytes))
            fraction = max(0.0, min(100.0, float(self.config["max_victim_fraction"])))
        except (TypeError, ValueError, OverflowError):
            return 0
        return int(fraction * size // 100)

    def _plan(self, snap: dict, force: bool, cache_only: bool, mode: str) -> dict:
        """Same selection/budget flow, without fake actions or accounting."""
        targets: list[dict] = []
        result = self._relieve_locked(snap, force, cache_only, preview=targets)
        reason = str(result.get("reason") or "")
        requested = result.get("requested", 0)
        planned = sum(t["requested_bytes"] for t in targets)
        return {
            "mode": mode,
            "reason": reason,
            "requested_bytes": requested,
            "planned_bytes": planned,
            "targets": targets[:32],
            "target_count": len(targets),
            "blocked_reason": str(result.get("skipped_anon") or
                                  (reason if not planned else "")),
            "checked_at": snap.get("checked_at", time.time()),
        }

    def plan(self, snapshot: dict | None = None, force: bool = False,
             cache_only: bool = False) -> dict:
        """Read-only preview; even an active configuration cannot reclaim here."""
        snap = snapshot or self.snapshot()
        decision = self._plan(snap, force, cache_only, "observe")
        return {"observe_only": self.observe_only(), "mode": "observe",
                "decision": decision, "acted": False, "freed": 0,
                "swapped_out": 0, "actions": [], "reason": decision["reason"]}

    def relieve(self, snapshot: dict | None = None, force: bool = False,
                cache_only: bool = False) -> dict:
        """Serialize real passes and mode changes; observation is stronger than force."""
        acquired = False
        try:
            with _reclaim_lock():
                acquired = True
                snap = snapshot or self.snapshot()
                observing = self.observe_only()
                decision = self._plan(snap, force, cache_only, "observe" if observing else "active")
                if observing:
                    return {"mode": "observe", "observe_only": True, "decision": decision,
                            "acted": False, "freed": 0, "swapped_out": 0, "actions": [],
                            "reason": decision["reason"], "requested": decision["requested_bytes"]}
                result = self._relieve_locked(snap, force, cache_only)
                result.update(mode="active", observe_only=False, decision=decision)
                return result
        except (OSError, ImportError):
            if acquired:
                raise  # a post-acquisition error is not a lock refusal
            observing = self.observe_only()
            why = "reclaim busy or lock unavailable"
            decision = {"mode": "observe" if observing else "active", "reason": why,
                        "requested_bytes": 0, "planned_bytes": 0, "targets": [],
                        "target_count": 0, "blocked_reason": why, "checked_at": time.time()}
            return {"acted": False, "reason": why, "actions": [], "freed": 0,
                    "swapped_out": 0, "decision": decision, "observe_only": observing,
                    "mode": decision["mode"]}

    def _relieve_locked(self, snapshot: dict | None = None, force: bool = False,
                        cache_only: bool = False, *, preview: list[dict] | None = None) -> dict:
        """One reclamation pass. Returns what it did, for the panel.

        `cache_only` is the "Drop cache" button: page cache and nothing else.
        Without it, force=True skipped the early return but still ran the anon
        passes, so a cache sweep on a healthy desktop swapped out Chromium and
        the Hyprland launcher — 658 MB into zram for no memory benefit and a
        real slowdown, under a button labelled "Drop cache".
        """
        snap = snapshot or self.snapshot()

        def auto_paused() -> bool:
            if force:
                return False  # deliberately requested manual action
            if preview is not None:
                return _peek_paused()
            self._check_pause()
            return self._paused

        if auto_paused():
            return {"acted": False, "reason": "paused", "actions": []}
        paused_during_pass = False
        state = snap["state"]
        free_percent = snap["free_percent"]
        target_free = self.config["target_free_percent"]
        # "trending" means the forecast says the floor is about to be crossed even
        # though it hasn't been yet. Reclaiming then is the entire point of
        # forecasting; waiting for the floor would make the forecast pointless.
        # Note it is NOT in this list, so a trending state acts.
        if state == "unknown":
            return {"acted": False,
                    "reason": "memory reading unavailable; refusing to reclaim",
                    "actions": []}
        if state == "ok" and not force:
            return {"acted": False, "reason": f"no pressure (state={state}, free={free_percent}%)",
                    "actions": []}
        # PSI says the machine is waiting, but the floor is not crossed and the
        # forecast is not imminent. Drop cache only: swapping anon here is what
        # turns a stall into the thrash the stall was warning about.
        if state == "stalling" and not force:
            cache_only = True

        # How much do we actually need? Under real pressure the deficit is the
        # honest number: ask for the shortfall plus headroom, not a fixed
        # slice. A fixed ask starves exactly when it matters most — with a 3GB
        # hog and 400MB free, "256MB please" is a rounding error.
        deficit_percent = max(0.0, target_free - free_percent)
        needed = int(snap["mem_total"] * (deficit_percent / 100.0))
        # One pass frees a fraction of the deficit: reclaiming the whole thing
        # at once would swap out far more than the system can hold in cache and
        # turn a slowdown into a stall.
        needed = max(needed // 2, 512 * 1024 * 1024)

        # Predicted pressure has no deficit yet — the floor is still ahead of us.
        # Reclaim a slice sized to the predicted arrival instead of doing nothing,
        # so the crossing is pre-empted rather than merely predicted.
        forecast = snap.get("forecast") or {}
        floor_bytes = int(snap["mem_total"] * target_free / 100.0)
        gap = max(0, snap["mem_available"] - floor_bytes)
        # Only act on a prediction when there is something to predict AROUND.
        # Without this, a forecast on a machine with 3.6 GB free fell through to
        # the 64 MB floor and reclaimed from a healthy system — the forecast
        # would have been the cause of the pressure it exists to prevent.
        trending_sized = False
        if (state == "trending"
                and forecast.get("urgency") in ("soon", "imminent")
                and forecast.get("horizon_seconds")
                and gap >= 128 * 1024 * 1024):
            # Bounded by the horizon, not by the distance to the floor: `gap`
            # grows as the machine gets healthier, so a 70%-free box used to
            # reclaim MORE than a 20%-free one (measured 1254 MB vs 210 MB),
            # which is exactly backwards. Inside a ten-minute horizon take a
            # third of the gap; beyond that, pre-empt only a little.
            horizon = float(forecast.get("horizon_seconds") or 0)
            # The forecast pass has a small machine-wide planning ceiling;
            # each actual cgroup request is separately capped to that victim's
            # configured fraction of its current memory below.
            headroom = self.max_victim_slice()
            slice_of_gap = gap // 3 if horizon < 600 else min(gap // 3, headroom // 2)
            needed = max(min(slice_of_gap, headroom), 64 * 1024 * 1024)
            trending_sized = True

        # Inside the margin the 512 MB floor would ask for MORE, not less.
        # A forecast that close to the floor waits; it does not lunge.
        if state == "trending" and not force and not trending_sized:
            if snap.get("psi_stalling"):
                cache_only = True
            else:
                return {"acted": False, "reason": "trending within floor margin",
                        "actions": []}

        if force:
            needed = int(self.config["max_reclaim_per_pass"])

        snap_groups = snap["groups"]

        needed = min(needed, int(self.config["max_reclaim_per_pass"]))

        # Bound the pass by what is actually available to reclaim. Reclaiming
        # more than the machine can spare in one go is what turns a slowdown
        # into an OOM: every page pulled is a page some process will fault back
        # in immediately, and a process that faults hard enough crosses the
        # oomd threshold. A fraction per pass, repeated every few seconds, is
        # indistinguishable to the user and cannot kill anything.
        # MUST use the same predicate as `candidates` below. An earlier version
        # filtered only `protected`, so the ceiling was computed partly from
        # memory this pass can never touch — measured 1241 MB claimed against
        # 1062 MB genuinely reachable, 180 MB of it fiction from a single
        # service that is itself protected.
        protected_names = set(self.config["never_reclaim"]) | set(self.config["protected"])
        if preview is not None:
            latest = load_config()
            protected_names |= set(latest["never_reclaim"]) | set(latest["protected"])

        def protected_at(name, path):
            return any(is_inviolable(part) or names_match(part, protected_names)
                       for part in (name, *Path(path).parts))

        _floor = int(self.config["min_target_bytes"])
        anon_room = zram_anon_budget(snap.get("zram"))
        # Runtime snapshots carry the same eligibility limit shown in the UI.
        # Older test inputs do not have the field; their policy fixtures can
        # still exercise particular reclaim branches.
        published_budget = snap.get("anon_reclaim_budget_bytes", anon_room)
        if type(published_budget) is int:
            anon_room = min(anon_room, max(0, published_budget))
        else:
            anon_room = 0
        available = sum(
            (g.get("reclaimable") or 0)
            + ((g.get("anon") or 0) if (not cache_only and g.get("swapable", True) and anon_room > 0) else 0)
            for g in snap_groups
            if not g.get("protected")
            and not protected_at(g.get("name") or "", g.get("path") or "")
            and (g.get("current") or 0) > _floor)
        # No floor when there is nothing reachable: a phantom budget reads as
        # work the pass could do, on a pass that can do nothing.
        if available > 0:
            needed = min(needed, max(int(available * 0.25), 64 * 1024 * 1024))
        else:
            needed = 0
        needed = min(needed, int(self.config["max_reclaim_per_pass"]))
        actions: list[Action] = []
        budget = needed
        # Per-VICTIM accounting, in the unit the kernel is asked in.
        #
        # max_victim_slice() bounds what ONE cgroup may be asked in ONE pass.
        # It was first implemented as "skip a victim once it has been asked
        # anything", which is much stricter than that: every cgroup with 16MB+
        # of droppable cache is asked in pass 1, so pass 2 could never ask it
        # for anonymous memory — while the whole point of pass 2 is that cache
        # alone is often not enough. Measured on a 6-cgroup desktop, the pass
        # reported "acted" and left the anon pass as dead code.
        #
        # Track the bytes already asked per victim instead, and let the next
        # pass ask only up to the remaining slice. The shared ceiling is
        # preserved exactly; the policy is not silently reduced to cache-only.
        asked_bytes: dict[str, int] = {}

        def remaining_slice(group) -> int:
            return max(0, self.max_victim_slice(group.current)
                       - asked_bytes.get(group.name, 0))

        # Filter out extra keys that snapshot() adds but Cgroup doesn't accept
        _cgroup_fields = {f.name for f in Cgroup.__dataclass_fields__.values()}
        groups = [Cgroup(**{k: (Path(v) if k == "path" else v)
                           for k, v in g.items() if k in _cgroup_fields})
                  for g in snap["groups"]]
        # Final barrier, independent of the `protected` flag above. Every
        # reclaim path goes through this list, so the compositor cannot be
        # reached even if a future edit, a config change, or a bug in scan()
        # gets the protection flag wrong. Reclaim is a best-effort optimisation;
        # evicting the compositor is a dead desktop, and there is no amount of
        # memory pressure that makes that an acceptable trade.
        candidates = [g for g in groups
                      if not g.protected
                      and not protected_at(g.name, g.path)
                      and g.current > self.config["min_target_bytes"]]

        # Pass 1: page cache, cheapest and invisible to the user.
        if self.config["cache_first"] or cache_only:
            for group in sorted(candidates, key=lambda g: g.reclaimable, reverse=True):
                if budget <= 0:
                    break
                if group.reclaimable < 16 * 1024 * 1024:
                    continue
                ask = min(budget, group.reclaimable, remaining_slice(group))
                if ask < 16 * 1024 * 1024:
                    continue
                if auto_paused():
                    paused_during_pass = True
                    break
                if preview is not None:
                    preview.append({"label": group.label, "kind": "cache", "requested_bytes": ask})
                    budget -= ask
                    asked_bytes[group.name] = asked_bytes.get(group.name, 0) + ask
                    continue
                action = self.reclaim_from(group, ask, cache_only=True)
                actions.append(action)
                # ENOENT, permission denial, and an explicitly rejected
                # cache-only mode did not submit reclaim work. EAGAIN can
                # mean partially completed work. Charge requests, not the
                # observed drop (which concurrent allocations can mask).
                if action.outcome not in ("gone", "denied", "cache-only-unsupported", "target-changed", "observation-blocked"):
                    budget -= ask
                    asked_bytes[group.name] = asked_bytes.get(group.name, 0) + ask

        # Pass 2: anonymous memory to zram. Target the single biggest holder
        # rather than spreading thin slices across everything: one process
        # giving up 500MB in one go is far cheaper than ten processes each
        # faulting a little back in, and it keeps the reclaimed pages
        # together in zram where the compressor works on a contiguous run.
        skipped_anon = ""
        if paused_during_pass:
            cache_only = True  # do not start the second phase
        # F1: Swap-Thrash Guard — abort anon reclaim when PSI full is high
        psi_data = snap.get("psi") or {}
        psi_full_abort = float(self.config.get("psi_full_abort_percent", 10.0))
        if (budget > 0 and not cache_only
                and psi_data.get("available")
                and psi_data.get("full_avg10", 0.0) >= psi_full_abort):
            skipped_anon = "psi-full-thrash"
            cache_only = True
        elif budget > 0 and not cache_only and not anon_room:
            # Disk swap is not a fallback. Cache was the action that was
            # allowed; anonymous pages stay where they are, and the pass says so.
            skipped_anon = "no-zram-room"
        elif budget > 0 and not cache_only and anon_room:
            for group in sorted(candidates, key=lambda g: g.anon, reverse=True):
                if budget <= 0:
                    break
                if group.anon < 64 * 1024 * 1024:
                    continue
                # Skip victims that cannot swap: asking them for anon is a
                # guaranteed EAGAIN that wastes the pass's budget.
                if not group.swapable:
                    continue
                ask = min(budget, anon_room, group.anon, remaining_slice(group))
                if ask < 16 * 1024 * 1024:
                    continue
                if not force:
                    ready_at = self._anon_ready_at.get(group.name, 0.0)
                    if self._clock() < ready_at:
                        continue
                if auto_paused():
                    paused_during_pass = True
                    break
                if preview is not None:
                    preview.append({"label": group.label, "kind": "anon", "requested_bytes": ask})
                    anon_room -= ask
                    budget -= ask
                    asked_bytes[group.name] = asked_bytes.get(group.name, 0) + ask
                    continue
                action = self.reclaim_from(group, ask)
                actions.append(action)
                if action.outcome in ("gone", "denied", "target-changed", "observation-blocked"):
                    continue
                # Charge the full request against the observed swap headroom.
                # A partial reclaim can move pages even when memory.current
                # barely changes because the victim is allocating concurrently.
                anon_room -= ask
                budget -= ask
                asked_bytes[group.name] = asked_bytes.get(group.name, 0) + ask
                try:
                    pause = float(self.config.get("anon_reclaim_cooldown", 90.0))
                except (TypeError, ValueError):
                    pause = 90.0
                # Critical is the state that cannot wait a minute and a half
                # for the same victim. The ceiling is per cgroup, and a
                # shorter configured pause stays shorter.
                if state == "critical" and math.isfinite(pause):
                    pause = min(pause, 15.0)
                if math.isfinite(pause) and pause > 0:
                    self._anon_ready_at[group.name] = self._clock() + pause

                # F1: Refault detection — if we swapped out pages but the
                # cgroup freed very little (pages faulted right back in),
                # increment strikes and apply exponential cooldown.
                if action.swapped_out > 0 and action.cgroup_freed < action.swapped_out * 0.5:
                    strikes, _ = self._swap_history.get(group.name, (0, 0.0))
                    strikes += 1
                    cooldown = min(600.0, 30.0 * (2 ** min(strikes, 5)))
                    self._swap_history[group.name] = (strikes, self._clock() + cooldown)
                    self._anon_ready_at[group.name] = self._clock() + cooldown

        # Pass 3: cgroups with swap disabled are NOT reclaimed.
        # Asking them for anon is a guaranteed EAGAIN that wastes the pass's budget.
        # Their cache was already tried in pass 1; if they still owe us, the kernel
        # will refuse with EAGAIN, which is the honest answer that there is nothing left to take.
        # NOTE: This pass is intentionally empty. The original implementation asked
        # non-swapable cgroups for anon, which always fails with EAGAIN and wastes
        # the pass's budget. The test expects non-swapable victims to NOT be reached.

        if preview is not None:
            reason = f"state={state}, free={free_percent}%, target={target_free}%"
            if paused_during_pass:
                reason = "paused during planning"
            elif not preview:
                reason = "no eligible requests" if needed else "no reachable pages"
            return {"requested": needed, "reason": reason, "skipped_anon": skipped_anon,
                    "acted": False, "actions": []}

        # Prune expired entries from _anon_ready_at and _swap_history to prevent
        # unbounded growth over long uptimes and stale strike penalties.
        now_mono = self._clock()
        expired = [k for k, v in self._anon_ready_at.items() if now_mono >= v]
        for k in expired:
            del self._anon_ready_at[k]
        expired_swap = [k for k, (_, until) in self._swap_history.items() if now_mono >= until]
        for k in expired_swap:
            del self._swap_history[k]

        real = [a for a in actions if a.freed > 0]
        total_freed = sum(a.freed for a in real)
        self.actions_today += len(real)
        self.bytes_reclaimed_today += total_freed
        if real:
            self._record_session_stats(total_freed, label=real[0].label if len(real) == 1 else "")
        reason = f"state={state}, free={free_percent}%, target={target_free}%"
        if cache_only and actions and all(a.outcome == "cache-only-unsupported" for a in actions):
            reason = "Kernel rejected cache-only reclaim; no unrestricted retry was made"
        if skipped_anon:
            if skipped_anon == "psi-full-thrash":
                reason = "PSI full indicates system thrashing; anonymous reclaim aborted to avoid worsening pressure"
            else:
                reason = "No verified higher-priority zram headroom; skipped anonymous reclaim"
        if paused_during_pass:
            reason = "paused during pass; no further reclaim requested"
        summary = {
            "acted": bool(real),
            "reason": reason,
            "skipped_anon": skipped_anon,
            "requested": needed,
            "freed": sum(a.freed for a in real),
            "swapped_out": sum(a.swapped_out for a in real),
            "actions": [asdict(a) for a in actions],
        }
        if real:
            self.log({"event": "reclaim", **summary})
        if skipped_anon:
            self.log({"event": "anon-skipped", "skipped_anon": skipped_anon,
                      "reason": reason, "state": state})
        return summary

    def _session_stats_paths(self) -> tuple[Path, Path]:
        sdir = state_dir()
        return sdir / "session_stats.json", sdir / ".session_stats.lock"

    def _read_session_stats_unlocked(self, path: Path) -> SessionStats | None:
        raw, err = _read_regular_bytes(path, max_bytes=64 * 1024)
        if raw is None or err is not None:
            return None
        try:
            return SessionStats.from_dict(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None

    def _write_session_stats_unlocked(self, path: Path, stats: SessionStats) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".session_stats.json.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(stats.as_dict(), allow_nan=False), encoding="utf-8")
        _atomic_replace(tmp, path)

    def _init_session_stats_store(self) -> None:
        """Reset the shared session_stats store for a new daemon lifetime."""
        self._session_store_active = True
        self.session_stats = SessionStats()
        path, lock_path = self._session_stats_paths()
        try:
            with _file_lock(lock_path):
                self._write_session_stats_unlocked(path, self.session_stats)
        except OSError:
            pass

    def _sync_session_stats_from_store(self) -> bool:
        """Pull cumulative session_stats (including manual CLI actions) into memory."""
        path, lock_path = self._session_stats_paths()
        if not self._session_store_active and not path.exists():
            return False
        try:
            with _file_lock(lock_path):
                stored = self._read_session_stats_unlocked(path)
        except OSError:
            stored = None
        if stored is not None:
            self.session_stats = stored
            return True
        return False

    def _record_session_stats(self, freed: int, label: str = "") -> None:
        """Record a reclaim action in memory and, when the daemon store is active, on disk.

        Only the long-running daemon (`_session_store_active=True`) writes here;
        manual CLI passes (`--relieve` / `--sweep-cache`) commit atomically via
        `record_manual_session_stats()` so a corrupt `session_stats.json` falls
        back to `state.json` instead of being clobbered with `actions=1`.
        """
        prior = SessionStats(**self.session_stats.as_dict())
        self.session_stats.record(freed, label=label)
        if not self._session_store_active:
            return
        path, lock_path = self._session_stats_paths()
        try:
            with _file_lock(lock_path):
                base = self._read_session_stats_unlocked(path)
                if base is None:
                    base = prior
                base.record(freed, label=label)
                self._write_session_stats_unlocked(path, base)
                self.session_stats = base
        except OSError:
            pass

    def record_manual_session_stats(self, result: dict, existing_snapshot: dict) -> dict | None:
        """Merge a manual CLI --relieve/--sweep-cache pass into session_stats.json."""
        path, lock_path = self._session_stats_paths()
        existing_ss = SessionStats.from_dict(existing_snapshot.get("session_stats"))
        acted = bool(result.get("acted")) and int(result.get("freed") or 0) > 0
        if not acted:
            if path.exists():
                try:
                    with _file_lock(lock_path):
                        stored = self._read_session_stats_unlocked(path)
                        if stored is not None:
                            return stored.as_dict()
                except OSError:
                    pass
            return existing_ss.as_dict() if existing_ss is not None else None

        try:
            with _file_lock(lock_path):
                stored = self._read_session_stats_unlocked(path)
                base = stored if stored is not None else existing_ss
                if base is None:
                    base = SessionStats(started_at=self.session_stats.started_at)
                actions = result.get("actions") or []
                credited = [a for a in actions if isinstance(a, dict) and (a.get("freed") or 0) > 0]
                label = str(credited[0].get("label") or "") if len(credited) == 1 else ""
                base.record(int(result.get("freed") or 0), label=label)
                self._write_session_stats_unlocked(path, base)
                self.session_stats = base
                return base.as_dict()
        except OSError:
            return self.session_stats.as_dict()

    def sweep_cache(self) -> dict:
        """Manual, user-requested cleanup: drop page cache and nothing else.

        Cheap, reversible, and no process's anonymous memory is touched — which
        is what the button in the panel promises.
        """
        return self.relieve(force=True, cache_only=True)

    def supervise_once(self) -> dict:
        """One measurement, one reclaim when there is pressure, then publish.

        The panel and the notifier read the file this writes. Publishing
        before the pass used to let them say a reclaim was under way on a
        pass that had refused to move anything.
        """
        self._check_pause()
        self._sync_session_stats_from_store()
        snap = self.snapshot()
        if self._paused:
            relief = {"acted": False, "reason": "paused", "skipped_anon": ""}
        elif snap["state"] == "ok":
            relief = {"acted": False, "reason": "no pressure", "skipped_anon": ""}
        else:
            relief = self.relieve(snap)
            if relief.get("acted"):
                # Re-read state for the panel, but do NOT feed the post-reclaim
                # readings into TrendTracker — the sudden +N MB jump from our
                # own reclaim would destroy R² and mask real leaks.
                saved_samples = list(self.tracker.samples)
                snap = self.snapshot()
                self.tracker.samples = saved_samples
        observing = relief.get("observe_only", snap.get("observe_only", self.observe_only()))
        snap["observe_only"] = observing
        decision = relief.get("decision")
        if decision is None:
            decision = self._plan(snap, False, False, "observe" if observing else "active")
        snap["decision"] = decision
        if observing:
            relief.update(acted=False, freed=0)
        # A pause can be requested during sampling or between requests.
        # Reflect the observation made by the pass before publishing.
        if self._paused:
            snap["paused"] = True
            snap["paused_until"] = self._paused_until
            snap["paused_remaining_s"] = (max(0, int(self._paused_until - time.time()))
                                           if self._paused_until is not None else None)
        snap["relief"] = {
            "acted": bool(relief.get("acted")),
            "reason": str(relief.get("reason") or ""),
            "skipped_anon": str(relief.get("skipped_anon") or ""),
        }
        if type(relief.get("freed")) is int:
            snap["relief"]["freed"] = relief["freed"]
        self.publish(snap)
        return snap

    def _check_pause(self) -> None:
        """Observe or expire a pause without racing a later user request."""
        pause_path = state_dir() / "pause.json"
        marker_path = state_dir() / "paused-by-user"
        # A routine check with neither record nor marker creates no lock/state.
        if not (_pause_entry_present(pause_path) or _pause_entry_present(marker_path)):
            self._paused = False
            self._paused_until = None
            self._seen_pause_mtime = None
            return
        try:
            with _pause_lock():
                self._check_pause_locked()
        except OSError:
            # We could not safely adjudicate a present pause. Fail closed.
            self._paused = True
            self._paused_until = None
            try:
                self._seen_pause_mtime = pause_path.lstat().st_mtime
            except OSError:
                self._seen_pause_mtime = None

    def _check_pause_locked(self) -> None:
        status, until, mtime = _pause_reading()
        self._seen_pause_mtime = mtime
        self._paused_until = until if status == "timed" else None
        self._paused = status != "absent"
        if status != "expired":
            return
        # An expired valid record resumes only after clearing both files.
        # If a cleanup fails, retain the pause and let the caller explicitly
        # resume or retry rather than start asking the kernel for memory.
        pause, marker = state_dir() / "pause.json", state_dir() / "paused-by-user"
        try:
            pause.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return
        # Revalidate after removing the old record. A legacy STOP observed
        # here must survive and veto expiry. All supported user-control
        # writers serialize on .pause.lock; arbitrary external writers that
        # ignore that lock cannot be made atomic with a kernel reclaim.
        if _pause_entry_present(pause):
            return
        if _pause_entry_present(marker):
            marker_bytes, marker_err = _read_regular_bytes(marker, max_bytes=64 * 1024)
            if marker_err is not None or marker_bytes != b"":
                return
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                return
        self._paused = False
        self._seen_pause_mtime = None

    # -- loop ------------------------------------------------------------
    def run_forever(self) -> None:
        """The supervision loop.

        Hardened against the two ways a background daemon dies badly: dying
        quietly (which looks identical to "nothing to do"), and spinning hot
        (which turns a bug into a machine-wide slowdown). Every pass is
        individually guarded, failures back off, and a broken config reloads
        from disk so an edit takes effect without a restart.
        """
        self._init_session_stats_store()
        self.log({"event": "start", "pid": os.getpid(), "cgroup": self_cgroup()})
        consecutive_failures = 0
        seen_mtime = None

        while True:
            try:
                # A panel click writes the config and should be visible on the
                # next pass, not five minutes later. The sleep also returns
                # early when the file's mtime changes.
                try:
                    mtime = config_path().stat().st_mtime
                except OSError:
                    mtime = None
                if mtime != seen_mtime:
                    self.config = load_config()
                    seen_mtime = mtime
                    if _CONFIG_WARNINGS:
                        self.log({"event": "config-warning",
                                  "warnings": list(_CONFIG_WARNINGS)})

                snap = self.supervise_once()

                consecutive_failures = 0
                # Only states that relieve() will actually act on. `stalling`
                # is refused by relieve (the stall is not attributable to any
                # one cgroup), so ticking at the 5s pressure rate for it just
                # bought a full 51-cgroup walk and a swap read every
                # five seconds, forever, doing nothing.
                pressure = snap["state"] in ("tight", "critical", "trending", "stalling")
                self._sleep(
                    self.config["interval_pressure"] if pressure
                    else self.config["interval_idle"],
                    seen_config=seen_mtime,
                    seen_pause=self._seen_pause_mtime,
                )

            except KeyboardInterrupt:
                break
            except Exception as exc:
                # Never let one bad pass kill the process: with Restart=always
                # a crash loop would burn CPU and hide the real error behind a
                # restart storm. Back off instead, and say so.
                consecutive_failures += 1
                self.log({"event": "error", "error": repr(exc),
                          "consecutive_failures": consecutive_failures})
                # Exponential backoff, capped, so a persistent failure costs a
                # few wake-ups a minute rather than thousands.
                backoff = min(300.0, self.config["interval_idle"]
                              * (2 ** min(consecutive_failures, 5)))
                if consecutive_failures in (1, 5, 25):
                    print(f"ram-keeper: pass failed ({exc!r}); retrying in {backoff:.0f}s",
                          file=sys.stderr, flush=True)
                self._sleep(backoff, seen_config=seen_mtime,
                            seen_pause=self._seen_pause_mtime)

        self.log({"event": "stop"})

    def _sleep(self, seconds: float, seen_config: object = _UNSET,
               seen_pause: object = _UNSET) -> None:
        """Sleep, refusing to pass a value time.sleep would reject.

        load_config clamps intervals, but this is the last line of defence:
        a negative or NaN interval raises ValueError, and an exception thrown
        from inside the sleep would escape the loop's own except clause.
        """
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            value = 20.0
        if not (value == value) or value <= 0 or value == float("inf"):
            value = 20.0
        remaining = min(value, 3600.0)
        if seen_config is _UNSET:
            try:
                seen_config = config_path().stat().st_mtime
            except OSError:
                seen_config = None
        pause_path = state_dir() / "pause.json"
        if seen_pause is _UNSET:
            try:
                seen_pause = pause_path.lstat().st_mtime
            except OSError:
                seen_pause = None
        while remaining > 0:
            try:
                cur_config = config_path().stat().st_mtime
            except OSError:
                cur_config = None
            # Wake on ANY transition: creation (None → float), modification
            # (float → float), or deletion (float → None).
            if cur_config != seen_config:
                return
            try:
                cur_pause = pause_path.lstat().st_mtime
            except OSError:
                cur_pause = None
            if cur_pause != seen_pause:
                return
            step = min(1.0, remaining)
            time.sleep(step)
            remaining -= step


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def published_snapshot(max_age: float = 120.0) -> dict | None:
    """The daemon's own last snapshot, if it is fresh.

    Preferred over re-measuring because it carries the trend history, which
    only exists inside the long-running daemon. A short-lived process would
    always report "no forecast yet" — the panel would show a permanently
    useless row and nobody would trust it.
    """
    path = state_dir() / "state.json"
    try:
        st = path.stat()
        # Reject non-regular files (FIFO would block), oversized files (OOM
        # under MemoryMax=384M), and future mtime (clock skew).
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > 10 * 1024 * 1024:   # 10 MB cap
            return None
        age = time.time() - st.st_mtime
        if age > max_age or age < -60:       # future mtime = clock skew
            return None
        raw, err = _read_regular_bytes(path, max_bytes=10 * 1024 * 1024)
        if raw is None or err is not None:
            return None
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and data.get("mem_total"):
            return data
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        pass
    return None


def _sync_state_after_ctl() -> None:
    """Update state.json after a CLI control mutation (--pause/--resume/--protected-*).

    Preserves the daemon's forecast, session_stats, relief, and checked_at
    heartbeat while recalculating pause fields and cgroup protection flags.
    """
    try:
        existing = published_snapshot(max_age=86400)
        steward = Steward()
        steward._check_pause()
        loaded_from_store = steward._sync_session_stats_from_store()
        fresh = steward.snapshot()
        paused_rem = (
            max(0, int(steward._paused_until - time.time()))
            if steward._paused and steward._paused_until is not None
            else None
        )

        if existing is not None:
            if fresh.get("memory_reading_valid") and fresh.get("groups"):
                out = dict(fresh)
                for key in ("forecast", "relief", "checked_at", "observe_only", "decision"):
                    if existing.get(key) is not None:
                        out[key] = existing[key]
                for key in ("observe_only", "decision"):
                    if key not in existing:
                        out.pop(key, None)
                if not loaded_from_store and existing.get("session_stats") is not None:
                    valid_existing_ss = SessionStats.from_dict(existing.get("session_stats"))
                    if valid_existing_ss is not None:
                        out["session_stats"] = valid_existing_ss.as_dict()
            else:
                out = dict(existing)
                if loaded_from_store:
                    out["session_stats"] = steward.session_stats.as_dict()
                elif "session_stats" in out and SessionStats.from_dict(out.get("session_stats")) is None:
                    out["session_stats"] = steward.session_stats.as_dict()
                prot_set = set(steward.config["protected"])
                never_set = set(steward.config["never_reclaim"])
                raw_groups = out.get("groups")
                if isinstance(raw_groups, list):
                    reclaimable_total = 0
                    updated_groups = []
                    for g in raw_groups:
                        if not isinstance(g, dict):
                            continue
                        g_copy = dict(g)
                        gname = str(g_copy.get("name") or "")
                        raw_path = g_copy.get("path")
                        lineage = (gname, *(Path(raw_path).parts if isinstance(raw_path, str) else ()))
                        inv = any(is_inviolable(part) for part in lineage)
                        is_prot = inv or any(names_match(part, prot_set) or names_match(part, never_set)
                                             for part in lineage)
                        g_copy["inviolable"] = inv
                        g_copy["protected"] = is_prot
                        if not is_prot:
                            try:
                                reclaimable_total += max(0, int(g_copy.get("reclaimable") or 0))
                            except (TypeError, ValueError):
                                pass
                        updated_groups.append(g_copy)
                    out["groups"] = updated_groups
                    out["reclaimable_total"] = reclaimable_total
            out["paused"] = steward._paused
            out["paused_until"] = steward._paused_until
            out["paused_remaining_s"] = paused_rem
            out["interval_idle"] = float(steward.config.get("interval_idle", 20.0))
            steward.publish(out)
        elif fresh.get("memory_reading_valid"):
            # No prior state.json on Linux: publish fresh without spoofing a
            # running daemon's heartbeat if no daemon is active yet.
            fresh["checked_at"] = 0
            steward.publish(fresh)
    except OSError:
        pass


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_observation_latch() -> None:
    """Make observation the safe fallback before starting a mode transaction."""
    path = _mode_latch_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        # Existing regular latch is sufficient. Refuse odd files, without
        # deleting or following symlinks; their presence still vetoes reclaim.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "observation latch is not a regular file")
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_directory(path.parent)


def _clear_observation_latch() -> None:
    """Commit verified OFF. If durability is uncertain, restore the veto."""
    path = _mode_latch_path()
    try:
        path.unlink()
        _fsync_directory(path.parent)
    except OSError:
        # In particular, unlink may succeed and then directory fsync fail.
        # Restore the latch immediately. A total filesystem failure can still
        # prevent restoration: report failure, never claim an OFF receipt.
        try:
            _ensure_observation_latch()
        except OSError:
            pass
        raise


def set_observe_only(enabled: bool) -> dict:
    """Persist the mode atomically; share the pass lock so ACK is quiescent.

    An existing legacy daemon cannot honor this new flag. This confirms the
    configuration, not that another installed executable has restarted.
    """
    if type(enabled) is not bool:
        raise ValueError("observe_only must be boolean")
    with _reclaim_lock():
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with _strict_lock(path.parent / f".{path.name}.lock"):
            if path.is_symlink() and not path.exists():
                raise ValueError("config.json is a broken symlink")
            target = path.resolve() if path.is_symlink() else path
            raw, err = _read_regular_bytes(target, max_bytes=1024 * 1024)
            if err == "missing":
                current = {}
            elif raw is None or err is not None:
                raise ValueError(f"cannot safely modify config.json ({err})")
            else:
                try:
                    current = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
                except (ValueError, UnicodeDecodeError, RecursionError) as exc:
                    raise ValueError("invalid config.json; repair it before changing mode") from exc
                if not isinstance(current, dict):
                    raise ValueError("config.json root must be a JSON object")
            current["observe_only"] = enabled
            encoded = (json.dumps(current, indent=2, allow_nan=False) + "\n").encode("utf-8")
            # Keep the durable veto across a missing/replaced configuration
            # and any failed ON/OFF write. Only completed OFF removes it.
            _ensure_observation_latch()
            fd, name = tempfile.mkstemp(prefix=f".{target.name}.mode.", dir=target.parent)
            tmp = Path(name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                _atomic_replace(tmp, target)
                _fsync_directory(target.parent)
                persisted = _observe_setting(*_read_regular_bytes(config_path(), max_bytes=1024 * 1024))
                if persisted is not enabled:
                    raise OSError(errno.EIO, "mode config could not be verified after write")
                if not enabled:
                    _clear_observation_latch()
                if live_observe_setting() is not enabled:
                    raise OSError(errno.EIO, "mode could not be verified after write")
            finally:
                try:
                    tmp.unlink()
                except FileNotFoundError:
                    pass
    return {"observe_only": enabled}


def add_never_reclaim(name: str) -> list[str]:
    """Add one cgroup name to `never_reclaim`, safely.

    Three properties, each of which the naive `read → modify → write_text`
    version did not have:
      * a lock, so two concurrent calls (the panel's button and a CLI call)
        cannot lose one of the two additions;
      * an atomic replace, so the daemon's 300-second config reload can never
        read a half-written file and fall back to DEFAULTS — which would
        silently un-protect everything the user had protected;
      * validation, so an empty or multi-line argument cannot be written into
        the config as a setting that matches nothing.
    """
    name = (name or "").strip()
    if not name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("cgroup name must be one non-blank line")

    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f".{path.name}.lock"
    with _strict_lock(lock_path):
        if path.is_symlink() and not path.exists():
            raise ValueError(
                "config.json is a broken symlink; fix it before changing protection"
            )
        target = path.resolve() if path.is_symlink() else path
        target.parent.mkdir(parents=True, exist_ok=True)

        existing: dict = {}
        raw, err = _read_regular_bytes(target, max_bytes=1024 * 1024)
        if err == "missing":
            existing = {}
        elif raw is None or err is not None:
            raise ValueError(f"cannot safely modify config.json ({err})")
        else:
            try:
                loaded = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
            except (ValueError, UnicodeDecodeError, RecursionError) as exc:
                raise ValueError(
                    f"config.json is invalid ({exc}); fix it before changing protection"
                ) from exc
            if not isinstance(loaded, dict):
                raise ValueError(
                    "config.json root must be a JSON object; fix it before changing protection"
                )
            existing = loaded

        current = existing.get("never_reclaim")
        if isinstance(current, str):
            current = [current]
        if not isinstance(current, list):
            current = []
        names = [v.strip() for v in current
                 if isinstance(v, str) and v.strip()]

        if name not in names:
            names.append(name)
        existing["never_reclaim"] = names
        raw_unprotect = existing.get("unprotect")
        if isinstance(raw_unprotect, str):
            raw_unprotect = [raw_unprotect]
        if not isinstance(raw_unprotect, list):
            raw_unprotect = []
        existing["unprotect"] = [
            v.strip() for v in raw_unprotect
            if isinstance(v, str) and v.strip() and not names_match(v, [name])
        ]

        tmp = target.parent / f".{target.name}.tmp.{os.getpid()}"
        try:
            tmp.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
            _atomic_replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    _sync_state_after_ctl()
    return names


def remove_protection(name: str) -> list[str]:
    """Take one name off both lists, and keep a default from coming back.

    The stored protected list is merged with the defaults whenever it is
    non-empty, so deleting ollama from that list would not last. The name is
    recorded in `unprotect`, which is subtracted after the merge. An inviolable
    name is refused.
    """
    name = (name or "").strip()
    if not name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError("cgroup name must be one non-blank line")
    if is_inviolable(name):
        raise ValueError(f"{name} stays protected")

    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f".{path.name}.lock"
    with _strict_lock(lock_path):
        if path.is_symlink() and not path.exists():
            raise ValueError(
                "config.json is a broken symlink; fix it before changing protection"
            )
        target = path.resolve() if path.is_symlink() else path
        target.parent.mkdir(parents=True, exist_ok=True)

        existing: dict = {}
        raw, err = _read_regular_bytes(target, max_bytes=1024 * 1024)
        if err == "missing":
            existing = {}
        elif raw is None or err is not None:
            raise ValueError(f"cannot safely modify config.json ({err})")
        else:
            try:
                loaded = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
            except (ValueError, UnicodeDecodeError, RecursionError) as exc:
                raise ValueError(
                    f"config.json is invalid ({exc}); fix it before changing protection"
                ) from exc
            if not isinstance(loaded, dict):
                raise ValueError(
                    "config.json root must be a JSON object; fix it before changing protection"
                )
            existing = loaded

        def _listed(key: str) -> list[str]:
            current = existing.get(key)
            if isinstance(current, str):
                current = [current]
            if not isinstance(current, list):
                current = []
            return [v.strip() for v in current if isinstance(v, str) and v.strip()]

        def _drop_name(key: str) -> None:
            if key not in existing:
                return
            original = _listed(key)
            if not original:
                # Was already empty — an explicit user choice. Preserve so
                # defaults don't come back.
                return
            kept = [v for v in original if not names_match(v, [name])]
            if kept:
                existing[key] = kept
            else:
                # Was non-empty, now empty after removing the target.
                # Pop the key so load_config() falls back to defaults.
                existing.pop(key, None)

        _drop_name("protected")
        _drop_name("never_reclaim")
        gone = _listed("unprotect")
        if not any(names_match(v, [name]) for v in gone):
            gone.append(name)
        existing["unprotect"] = gone

        tmp = target.parent / f".{target.name}.tmp.{os.getpid()}"
        try:
            tmp.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
            _atomic_replace(tmp, target)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    _sync_state_after_ctl()
    return existing["unprotect"]


def pause_daemon(minutes: float | str | None = None) -> dict:
    """Write pause.json and paused-by-user so the daemon skips reclaim passes.

    minutes=None / 'indefinite' / -1 → indefinite pause.
    minutes=0 / '0' → resume (deletes pause.json and paused-by-user).
    minutes>0 → pause for that many minutes (clamped to 1..1440).
    """
    parsed_minutes: float | None
    if minutes is None:
        parsed_minutes = None
    elif isinstance(minutes, bool):
        raise ValueError("pause minutes must be a number or 'indefinite'")
    elif isinstance(minutes, str):
        token = minutes.strip()
        if not token:
            raise ValueError("pause minutes cannot be empty")
        if token.casefold() == "indefinite":
            parsed_minutes = None
        else:
            try:
                num = float(token)
            except ValueError as exc:
                raise ValueError(f"expected minutes or 'indefinite', got {minutes!r}") from exc
            if not math.isfinite(num):
                raise ValueError(f"pause minutes must be finite, got {minutes!r}")
            if num == -1.0:
                parsed_minutes = None
            elif num < 0.0:
                raise ValueError(f"pause minutes must be >= 0 (or -1 for indefinite), got {minutes!r}")
            else:
                parsed_minutes = num
    elif isinstance(minutes, (int, float)):
        num = float(minutes)
        if not math.isfinite(num):
            raise ValueError(f"pause minutes must be finite, got {minutes!r}")
        if num == -1.0:
            parsed_minutes = None
        elif num < 0.0:
            raise ValueError(f"pause minutes must be >= 0 (or -1 for indefinite), got {minutes!r}")
        else:
            parsed_minutes = num
    else:
        raise ValueError(f"unsupported pause minutes {minutes!r}")

    sdir = state_dir()
    pause_path = sdir / "pause.json"
    marker_path = sdir / "paused-by-user"
    sdir.mkdir(parents=True, exist_ok=True)

    with _pause_lock():
        if parsed_minutes is not None and parsed_minutes == 0.0:
            # Only absence is success. A real unlink failure must reach the CLI,
            # not produce {"paused": false} while the existing pause persists.
            for path in (pause_path, marker_path):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            result = {"paused": False}
        else:
            now = time.time()
            data: dict = {"set_at": now}
            if parsed_minutes is not None:
                clamped = max(1.0, min(1440.0, parsed_minutes))
                data["paused_until"] = now + clamped * 60.0
            else:
                data["paused_until"] = None

            tmp_pause = sdir / f".pause.json.tmp.{os.getpid()}"
            tmp_pause.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
            _atomic_replace(tmp_pause, pause_path)

            tmp_marker = sdir / f".paused-by-user.tmp.{os.getpid()}"
            try:
                tmp_marker.write_text("", encoding="utf-8")
                _atomic_replace(tmp_marker, marker_path)
            except OSError:
                pass
            result = {"paused": True, **data}
    _sync_state_after_ctl()
    return result


def resume_daemon() -> dict:
    """Remove pause.json and paused-by-user to resume the daemon."""
    return pause_daemon(minutes=0)


def doctor(as_json: bool = False) -> tuple[int, str]:
    """Read-only health check. Returns (exit_code, report_text).

    exit 0 = all ok, exit 1 = at least one problem found.
    """
    checks: list[dict] = []

    # 1. cgroup v2
    cg2 = CGROOT.is_dir() and (CGROOT / "cgroup.controllers").exists()
    checks.append({"name": "cgroup_v2", "ok": cg2,
                    "detail": "cgroup v2 mounted" if cg2 else "cgroup v2 not found"})

    # 2. user slice
    try:
        uid = os.getuid()
        uslice = CGROOT / "user.slice" / f"user-{uid}.slice"
        us_ok = uslice.is_dir()
    except AttributeError:
        uslice = Path("N/A")
        us_ok = False
    checks.append({"name": "user_slice", "ok": us_ok,
                    "detail": str(uslice) if us_ok else "user slice not found"})

    # 3. memory.reclaim writable
    reclaim_ok = False
    if us_ok:
        try:
            # Find at least one leaf with memory.reclaim
            for d in uslice.rglob("*"):
                try:
                    rf = d / "memory.reclaim"
                    if rf.exists() and os.access(str(rf), os.W_OK):
                        reclaim_ok = True
                        break
                except OSError:
                    continue
        except OSError:
            pass
    checks.append({"name": "memory_reclaim_writable", "ok": reclaim_ok,
                    "detail": "at least one writable reclaim file" if reclaim_ok else "no writable memory.reclaim found"})

    # 4. /proc/meminfo
    mi = meminfo()
    mi_ok = mi.get("MemTotal", 0) > 0 and "MemAvailable" in mi
    checks.append({"name": "meminfo", "ok": mi_ok,
                    "detail": f"MemTotal={mi.get('MemTotal', 0)}" if mi_ok else "cannot read /proc/meminfo"})

    # 5. PSI
    psi_data = psi("memory")
    psi_ok = psi_data.get("available", False)
    checks.append({"name": "psi", "ok": psi_ok,
                    "detail": f"some_avg60={psi_data.get('some_avg60', 0)}" if psi_ok else "PSI not available"})

    # 6. zram
    zram = zram_stats()
    zram_ok = any(d.get("ram_backed") for d in (zram.get("devices") or []))
    checks.append({"name": "zram", "ok": zram_ok,
                    "detail": f"ram_used={zram.get('ram_used', 0)}" if zram_ok else "no RAM-backed swap device"})

    # 7. config
    cfg = load_config()
    warnings = config_warnings()
    cfg_ok = not warnings
    checks.append({"name": "config", "ok": cfg_ok,
                    "detail": "clean" if cfg_ok else f"{len(warnings)} warnings"})

    # 8. state.json age (prefer daemon checked_at over file mtime so CLI writes
    #    cannot spoof a live heartbeat; scale with interval_idle and allow small NTP jitter)
    state_path = state_dir() / "state.json"
    state_ok = False
    state_detail = "no state.json"
    max_state_age = max(120.0, float(cfg.get("interval_idle", 20.0)) * 3.0)
    try:
        st = state_path.stat()
        if stat.S_ISREG(st.st_mode):
            raw_st, err_st = _read_regular_bytes(state_path, max_bytes=10 * 1024 * 1024)
            if raw_st is None or err_st is not None:
                state_detail = f"unreadable ({err_st})"
            else:
                try:
                    parsed_st = json.loads(raw_st.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    parsed_st = _UNSET
                if parsed_st is _UNSET:
                    state_detail = "corrupt JSON"
                elif not isinstance(parsed_st, dict):
                    state_detail = "invalid JSON root"
                else:
                    ref_ts: float | None = st.st_mtime
                    if "checked_at" in parsed_st:
                        cb = parsed_st.get("checked_at")
                        if (isinstance(cb, (int, float))
                                and not isinstance(cb, bool)
                                and math.isfinite(cb)
                                and cb > 0):
                            ref_ts = float(cb)
                        else:
                            ref_ts = None
                    if ref_ts is None:
                        state_detail = "stale (no daemon heartbeat)"
                    else:
                        age = time.time() - ref_ts
                        if -60.0 <= age <= max_state_age:
                            state_ok = True
                            state_detail = f"age={max(0.0, age):.0f}s"
                        else:
                            state_detail = f"stale (age={age:.0f}s)"
        else:
            state_detail = "not a regular file"
    except OSError:
        pass
    checks.append({"name": "state_freshness", "ok": state_ok, "detail": state_detail})

    # 9. pause state uses the same read-only authority as the plan/daemon.
    pause_status, _, _ = _pause_reading()
    detail = ("paused (invalid or unreadable pause record; explicit resume needed)"
              if pause_status == "uncertain" else
              "paused (stop marker only)" if pause_status == "marker" else
              "timed pause expired; cleanup pending" if pause_status == "expired" else
              "not paused" if pause_status == "absent" else "paused")
    checks.append({"name": "pause", "ok": pause_status != "uncertain", "detail": detail})

    all_ok = all(c["ok"] for c in checks)
    exit_code = 0 if all_ok else 1

    if as_json:
        result = {"ok": all_ok, "checks": checks}
        if warnings:
            result["config_warnings"] = warnings
        return exit_code, json.dumps(result, indent=2)

    lines = []
    for c in checks:
        mark = "✓" if c["ok"] else "✗"
        lines.append(f"  {mark} {c['name']}: {c['detail']}")
    if warnings:
        lines.append("")
        lines.append("  Config warnings:")
        for w in warnings:
            lines.append(f"    - {w}")
    header = "ram-keeper doctor: " + ("all ok" if all_ok else "problems found")
    return exit_code, header + "\n" + "\n".join(lines)


def history(count: int = 20, as_json: bool = False) -> str:
    """Read the last N events from the reclaim log.

    Returns a human-readable summary (or JSON when as_json=True).
    count <= 0 returns an empty shown list (not all events).
    """
    log_path = state_dir() / "log.jsonl"
    log_prev = state_dir() / "log.jsonl.1"
    events: list[dict] = []

    for path in (log_prev, log_path):
        raw, err = _read_regular_bytes(path, max_bytes=10 * 1024 * 1024)
        if raw is None or err is not None:
            continue
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    events.append(parsed)
            except (ValueError, RecursionError):
                continue

    reclaims = [e for e in events if e.get("event") == "reclaim"]
    tail = reclaims[-count:] if count > 0 else []

    if as_json:
        return json.dumps({"total_events": len(reclaims), "shown": tail}, indent=2, default=str)

    if not tail:
        return "ram-keeper history: no reclaim events found"

    def _safe_nonneg_num(val) -> int:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return 0
        try:
            if not math.isfinite(val) or val <= 0:
                return 0
            return int(val)
        except OverflowError:
            return 0

    total_freed = sum(_safe_nonneg_num(e.get("freed")) for e in tail)
    total_swapped = sum(_safe_nonneg_num(e.get("swapped_out")) for e in tail)
    lines = [f"ram-keeper history: last {len(tail)} of {len(reclaims)} reclaim events"]
    lines.append(f"  Total freed: {total_freed / (1024*1024):.1f} MB, swapped: {total_swapped / (1024*1024):.1f} MB")
    lines.append("")

    # Top victims by freed bytes
    victim_freed: dict[str, int] = {}
    for ev in tail:
        raw_actions = ev.get("actions")
        if not isinstance(raw_actions, list):
            continue
        for action in raw_actions:
            if not isinstance(action, dict):
                continue
            raw_lbl = action.get("label")
            label = raw_lbl if isinstance(raw_lbl, str) and raw_lbl else "?"
            victim_freed[label] = victim_freed.get(label, 0) + _safe_nonneg_num(action.get("freed"))
    top = sorted(victim_freed.items(), key=lambda x: x[1], reverse=True)[:5]
    if top:
        lines.append("  Top victims:")
        for label, freed in top:
            lines.append(f"    {label}: {freed / (1024*1024):.1f} MB")
        lines.append("")

    # Recent events
    for ev in tail[-5:]:
        ts = ev.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
            try:
                dt_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
            except (OSError, ValueError, OverflowError):
                dt_str = str(ts)
        else:
            dt_str = "?"
        freed = _safe_nonneg_num(ev.get("freed")) / (1024 * 1024)
        raw_reason = ev.get("reason")
        reason = raw_reason if isinstance(raw_reason, str) else ""
        lines.append(f"  [{dt_str}] freed {freed:.1f} MB — {reason}")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="ram-keeper")
    parser.add_argument("--once", action="store_true",
                        help="assess once, print JSON, exit")
    parser.add_argument("--daemon", action="store_true",
                        help="run the supervision loop")
    parser.add_argument("--relieve", action="store_true",
                        help="force one reclamation pass")
    parser.add_argument("--sweep-cache", action="store_true",
                        help="drop reclaimable page cache now")
    parser.add_argument("--protected-add", metavar="CGROUP",
                        help="add a cgroup to the never-reclaim list")
    parser.add_argument("--protected-remove", metavar="CGROUP",
                        help="stop protecting a cgroup the defaults would keep")
    parser.add_argument("--doctor", action="store_true",
                        help="read-only health check; exit 0=ok, 1=problem")
    parser.add_argument("--history", nargs="?", const=20, type=int, metavar="N",
                        help="show last N reclaim events (default: 20)")
    parser.add_argument("--pause", nargs="?", const="indefinite", type=str,
                        metavar="MINUTES",
                        help="pause reclaim for MINUTES (omit or 'indefinite' "
                             "for indefinite, 0 to resume)")
    parser.add_argument("--resume", action="store_true",
                        help="resume reclaim (alias for --pause 0)")
    parser.add_argument("--observe-only", choices=("on", "off"),
                        help="persist observation mode; does not restart a running daemon")
    parser.add_argument("--plan", action="store_true",
                        help="read-only preview; combine with --relieve or --sweep-cache")
    parser.add_argument("--json", action="store_true",
                        help="output as JSON (for --doctor and --history)")
    args = parser.parse_args()

    verbs = [args.once, args.daemon, args.relieve, args.sweep_cache,
             args.protected_add is not None, args.protected_remove is not None,
             args.doctor, args.history is not None, args.pause is not None,
             args.resume, args.observe_only is not None]
    if (sum(bool(v) for v in verbs) > 1 or
            (args.plan and any(verbs) and not (args.relieve or args.sweep_cache))):
        print("ram-keeper: conflicting command verbs", file=sys.stderr)
        return 2

    if args.observe_only is not None:
        try:
            result = set_observe_only(args.observe_only == "on")
        except ValueError as exc:
            print(f"ram-keeper: {exc}", file=sys.stderr)
            return 2
        except (OSError, ImportError) as exc:
            print(f"ram-keeper: mode could not be confirmed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, allow_nan=False))
        return 0

    if args.protected_remove:
        try:
            lst = remove_protection(args.protected_remove)
        except ValueError as exc:
            print(f"ram-keeper: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"ram-keeper: could not write config: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"unprotect": lst}))
        return 0

    if args.protected_add:
        try:
            lst = add_never_reclaim(args.protected_add)
        except ValueError as exc:
            print(f"ram-keeper: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"ram-keeper: could not write config: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"protected": lst}))
        return 0

    if args.doctor:
        code, text = doctor(as_json=getattr(args, "json", False))
        print(text)
        return code

    if args.history is not None:
        text = history(count=args.history,
                       as_json=getattr(args, "json", False))
        print(text)
        return 0

    if args.resume:
        try:
            result = resume_daemon()
        except OSError as exc:
            print(f"ram-keeper: could not clear pause state: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, allow_nan=False))
        return 0

    if args.pause is not None:
        try:
            result = pause_daemon(minutes=args.pause)
        except ValueError as exc:
            print(f"ram-keeper: invalid --pause value: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"ram-keeper: could not write pause state: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, allow_nan=False))
        return 0

    steward = Steward()

    if args.plan:
        print(json.dumps(steward.plan(force=args.relieve or args.sweep_cache,
                                     cache_only=args.sweep_cache), allow_nan=False))
        return 0

    if args.once:
        # Prefer the daemon's published snapshot: it carries the forecast.
        published = published_snapshot()
        if published is not None:
            print(json.dumps(published, default=str))
        else:
            check_pause = getattr(steward, "_check_pause", None)
            if callable(check_pause):
                check_pause()
            snap = steward.snapshot()
            snap["decision"] = steward._plan(
                snap, False, False, "observe" if snap.get("observe_only") else "active")
            print(json.dumps(snap, default=str))
        return 0

    if args.relieve or args.sweep_cache:
        result = steward.sweep_cache() if args.sweep_cache else steward.relieve(force=True)
        print(json.dumps(result, default=str))
        if result.get("observe_only") is True:
            return 0  # no simulated state/session/log mutations
        existing = published_snapshot(max_age=86400) or {}
        rec_manual = getattr(steward, "record_manual_session_stats", None)
        merged_stats = (
            rec_manual(result, existing)
            if callable(rec_manual)
            else existing.get("session_stats")
        )
        check_pause = getattr(steward, "_check_pause", None)
        if callable(check_pause):
            check_pause()
        fresh = steward.snapshot()
        if fresh.get("memory_reading_valid") is False and existing.get("mem_total"):
            merged = dict(existing)
            merged["paused"] = getattr(steward, "_paused", False)
            merged["paused_until"] = getattr(steward, "_paused_until", None)
            merged["paused_remaining_s"] = fresh.get("paused_remaining_s")
            merged["interval_idle"] = fresh.get("interval_idle", existing.get("interval_idle", 20.0))
            if merged_stats is not None:
                merged["session_stats"] = merged_stats
            fresh = merged
        else:
            # Preserve the live daemon's forecast and checked_at heartbeat while
            # publishing merged session_stats, never forging a running daemon
            # heartbeat from a one-shot CLI action.
            if existing.get("forecast") is not None:
                fresh["forecast"] = existing["forecast"]
            if merged_stats is not None:
                fresh["session_stats"] = merged_stats
            prior_hb = existing.get("checked_at")
            if (isinstance(prior_hb, (int, float))
                    and not isinstance(prior_hb, bool)
                    and math.isfinite(prior_hb)
                    and prior_hb > 0):
                fresh["checked_at"] = prior_hb
            else:
                fresh["checked_at"] = 0
        if "observe_only" in result:
            fresh["observe_only"] = result["observe_only"]
        if "decision" in result:
            fresh["decision"] = result["decision"]
        fresh["relief"] = {
            "acted": bool(result.get("acted")),
            "reason": str(result.get("reason") or ""),
            "skipped_anon": str(result.get("skipped_anon") or ""),
        }
        if type(result.get("freed")) is int:
            fresh["relief"]["freed"] = result["freed"]
        steward.publish(fresh)
        return 0

    if args.daemon:
        steward.run_forever()
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
