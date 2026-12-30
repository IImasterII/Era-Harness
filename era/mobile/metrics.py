"""Read-only host counters for the paired phone. All sizes use MiB, rates bytes/s.

Sample on demand from a worker thread. No polling or driver imports at module load.
The rate baseline belongs to the endpoint, not to whichever executor thread serves it.
"""
from __future__ import annotations

import csv
import math
import ntpath
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import psutil

_ERRORS = (OSError, RuntimeError, psutil.Error)
_CACHE_SECONDS = 4
_MAX_GAP = 30
_GPU_FIELDS = ("name", "utilization.gpu", "memory.used", "memory.total", "memory.free",
               "temperature.gpu", "power.draw", "power.limit", "fan.speed")


def _probe(read, *args, **kwargs):
    try:
        return read(*args, **kwargs)
    except _ERRORS:
        # Windows performance counters can be disabled, e.g. for disk I/O or paging.
        return None


def _mib(size):
    return round(size / 2**20, 1) if size is not None else None


def _memory(value, available=False):
    out = dict(used=_mib(getattr(value, "used", None)), total=_mib(getattr(value, "total", None)),
               percent=getattr(value, "percent", None))
    if available:
        out["available"] = _mib(getattr(value, "available", None))
    return out


@lru_cache(maxsize=1)
def _cpu_name():
    if os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            return " ".join(winreg.QueryValueEx(key, "ProcessorNameString")[0].split())[:90]
    return "CPU"


def _disks():
    items = []
    for partition in _probe(psutil.disk_partitions) or ():
        # Skip removable drives, shares, optical media and mounted directories.
        drive = partition.device.rstrip("\\").upper()
        if not re.fullmatch("[A-Z]:", drive) or "fixed" not in partition.opts.split(","):
            continue
        usage = _probe(psutil.disk_usage, partition.mountpoint)
        if usage:
            items.append(dict(drive=drive, free=_mib(usage.free), **_memory(usage)))
    return sorted(items, key=lambda d: d["drive"])


def _number(value, *, percent=False):
    try:
        n = float(value)
    except ValueError:
        return None
    if not math.isfinite(n) or n < 0 or (percent and n > 100):
        return None
    return round(n, 1)


def _gpu_rows(text):
    for fields in csv.reader(text.splitlines(), skipinitialspace=True):
        if len(fields) != len(_GPU_FIELDS):
            continue
        name, usage, used, total, free, temp, watts, limit, fan = fields
        yield dict(name=name.strip()[:90], percent=_number(usage, percent=True),
                   used=_number(used), total=_number(total), free=_number(free),
                   temp=_number(temp), watts=_number(watts), limit=_number(limit),
                   fan=_number(fan, percent=True))


def _gpus():
    # Use the driver's installed executable, never a same-named file in a project.
    locations = ((os.environ.get("SystemRoot"), "System32"),
                 (os.environ.get("ProgramFiles"), "NVIDIA Corporation/NVSMI"))
    for root, folder in locations:
        if not root:
            continue
        path = Path(root) / folder / "nvidia-smi.exe"
        if not path.is_absolute() or not path.is_file():
            continue
        try:
            data = subprocess.check_output(
                [str(path), "--query-gpu=" + ",".join(_GPU_FIELDS), "--format=csv,noheader,nounits"],
                timeout=2, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                encoding="utf-8", errors="replace")
            return list(_gpu_rows(data))
        except (OSError, subprocess.SubprocessError, csv.Error):
            return []
    return []


def _processes():
    # No command lines, document paths, session IDs, usernames, or window titles.
    rows = {}
    for proc in psutil.process_iter(["pid", "create_time", "name", "memory_info", "cpu_times"]):
        p = proc.info
        mem, cpu = p["memory_info"], p["cpu_times"]
        name = ntpath.basename(p["name"] or "")
        if not mem or not p["pid"] or not re.fullmatch(r"[\w. ()+-]{1,70}\.exe", name, re.I):
            continue
        identity = (p["pid"], p["create_time"])
        seconds = cpu.user + cpu.system if cpu and p["create_time"] is not None else None
        rows[identity] = (name, mem.rss, seconds)
    return rows


def _top(rows, previous, elapsed, threads):
    groups = {}
    for ident, (name, rss, seconds) in rows.items():
        entry = groups.setdefault(name.casefold(), dict(name=name, ram=0, cpu=None))
        entry["ram"] += rss
        old = previous.get(ident)
        if (elapsed and threads and seconds is not None and old and old[0] == name
                and old[2] is not None and seconds >= old[2]):
            entry["cpu"] = (entry["cpu"] or 0) + 100 * (seconds - old[2]) / elapsed / threads
    result = sorted(groups.values(), key=lambda row: row["ram"], reverse=True)[:6]
    for entry in result:
        entry["ram"] = _mib(entry["ram"])
        if entry["cpu"] is not None:
            entry["cpu"] = min(100.0, round(entry["cpu"], 1))
    return result


@dataclass
class _Readings:
    when: float
    cpu: object
    disk: object
    net: object
    processes: dict


def _read(adapter, processes):
    net = _probe(psutil.net_io_counters, pernic=bool(adapter), nowrap=False)
    if adapter:
        net = (net or {}).get(adapter)
    disk = _probe(psutil.disk_io_counters, nowrap=False)
    return _Readings(time.monotonic(), _probe(psutil.cpu_times), disk, net, processes)


def _cpu_load(old, new):
    if not old or not new:
        return None
    # Windows already includes interrupts and DPCs in system time.
    active = new.user - old.user + new.system - old.system
    idle = new.idle - old.idle
    if min(active, idle) < 0 or not (active + idle):
        return None
    return round(100 * active / (active + idle), 1)


def _rate(old, new, key, elapsed):
    if old is None or new is None or elapsed <= 0:
        return None
    delta = getattr(new, key) - getattr(old, key)
    return round(delta / elapsed) if delta >= 0 else None


class _Monitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.last = None
        self.adapter = None
        self.cached = None

    def snapshot(self, adapter=""):
        with self.lock:
            last = self.last
            gap = time.monotonic() - last.when if last else None
            if last and adapter == self.adapter and gap < _CACHE_SECONDS:
                return self.cached
            if not last or gap > _MAX_GAP or adapter != self.adapter:
                # Collect the first delta while reading the other sensors.
                last = _read(adapter, {})
            threads = _probe(psutil.cpu_count)
            cards = _gpus()
            processes = _probe(_processes) or {}
            current = _read(adapter, processes)
            elapsed = current.when - last.when
            now = time.time()
            boot = _probe(psutil.boot_time)
            result = dict(
                timestamp=int(now), uptime=max(0, int(now - boot)) if boot else None,
                cpu=dict(name=_probe(_cpu_name) or "CPU", percent=_cpu_load(last.cpu, current.cpu),
                         threads=threads),
                ram=_memory(_probe(psutil.virtual_memory), available=True),
                swap=_memory(_probe(psutil.swap_memory)),
                disks=_disks(),
                io=dict(read=_rate(last.disk, current.disk, "read_bytes", elapsed),
                        write=_rate(last.disk, current.disk, "write_bytes", elapsed)),
                network=dict(down=_rate(last.net, current.net, "bytes_recv", elapsed),
                             up=_rate(last.net, current.net, "bytes_sent", elapsed)),
                gpus=cards, processes=_top(processes, last.processes, elapsed, threads))
            self.adapter, self.last, self.cached = adapter, current, result
            return result


_host = _Monitor()


def snapshot(adapter: str = "") -> dict:
    """Read the latest host measurements, optionally restricting traffic to the paired adapter."""
    return _host.snapshot(adapter)
