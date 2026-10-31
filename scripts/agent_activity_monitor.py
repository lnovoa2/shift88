#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

_PROC_ROOT = Path('/proc')
_PROCFS_AVAILABLE = _PROC_ROOT.exists() and hasattr(os, "sysconf")

try:
    import psutil  # type: ignore
    _PSUTIL_AVAILABLE = True
except ImportError:
    _PSUTIL_AVAILABLE = False


def _clock_ticks() -> int:
    if not hasattr(os, "sysconf"):
        return 100
    try:
        return int(os.sysconf(os.sysconf_names.get("SC_CLK_TCK", "SC_CLK_TCK")))
    except (OSError, TypeError, ValueError):
        return 100


_CLOCK_TICKS = _clock_ticks()


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def _parse_status(pid: int) -> Dict[str, Any]:
    data: Dict[str, Any] = {'pid': pid}
    for line in _read_text(_PROC_ROOT / str(pid) / 'status').splitlines():
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        value = value.strip()
        if key in {'Name', 'State'}:
            data[key.lower()] = value
        elif key in {'VmRSS', 'VmSize', 'VmSwap'}:
            parts = value.split()
            data[key.lower()] = int(parts[0]) * 1024 if parts and parts[0].isdigit() else 0
        elif key == 'Threads':
            data['threads'] = int(value) if value.isdigit() else 0
    return data


def _parse_stat(pid: int) -> Dict[str, Any]:
    text = _read_text(_PROC_ROOT / str(pid) / 'stat')
    if not text:
        return {}
    try:
        end = text.rfind(')')
        rest = text[end + 2:].split()
        return {
            'state': rest[0],
            'ppid': int(rest[1]),
            'cpu_ticks': int(rest[11]) + int(rest[12]),
            'start_ticks': int(rest[19]),
        }
    except (IndexError, ValueError):
        return {}


def _parse_io(pid: int) -> Dict[str, int]:
    data = {'read_bytes': 0, 'write_bytes': 0, 'syscr': 0, 'syscw': 0}
    for line in _read_text(_PROC_ROOT / str(pid) / 'io').splitlines():
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        key = key.strip()
        if key in data:
            try:
                data[key] = int(value.strip())
            except ValueError:
                pass
    return data


def _iter_pids() -> Iterable[int]:
    if not _PROCFS_AVAILABLE:
        return
    for entry in _PROC_ROOT.iterdir():
        if entry.name.isdigit():
            yield int(entry.name)


def descendants(root_pid: int) -> List[int]:
    parent_map: Dict[int, int] = {}
    for pid in _iter_pids():
        stat = _parse_stat(pid)
        if stat:
            parent_map[pid] = stat.get('ppid', -1)
    found: List[int] = []
    pending = [root_pid]
    while pending:
        parent = pending.pop()
        children = [pid for pid, ppid in parent_map.items() if ppid == parent]
        for child in children:
            if child not in found:
                found.append(child)
                pending.append(child)
    return found


def recent_files(project_root: Path, seconds: int = 120, limit: int = 8) -> List[str]:
    base = project_root / 'output' / 'generated'
    if not base.exists():
        return []
    cutoff = time.time() - seconds
    items: List[tuple[float, str]] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in {'.git', 'node_modules'}]
        for name in files:
            path = Path(root) / name
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                items.append((mtime, str(path.relative_to(project_root))))
    items.sort(reverse=True)
    return [path for _, path in items[:limit]]


def _fmt_bytes(value: float) -> str:
    units = ['B', 'KB', 'MB', 'GB']
    size = float(value)
    for unit in units:
        if abs(size) < 1024 or unit == units[-1]:
            return f'{size:.1f}{unit}' if unit != 'B' else f'{size:.0f}{unit}'
        size /= 1024
    return f'{size:.1f}GB'


class ProcessActivityMonitor:
    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root)
        self._last: Dict[int, Dict[str, Any]] = {}
        self._last_time = 0.0
        self._last_procs: Dict[int, Any] = {}  # reuse psutil.Process objects for cpu_percent

    def sample(self, root_pid: Optional[int], last_output_at: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic()
        if not _PROCFS_AVAILABLE:
            if _PSUTIL_AVAILABLE:
                return self._sample_psutil(root_pid, last_output_at)
            self._last = {}
            self._last_time = now
            return {"active": False, "summary": "Agent monitor unavailable on this platform", "details": "", "files": recent_files(self.project_root)}
        if not root_pid or not (_PROC_ROOT / str(root_pid)).exists():
            self._last = {}
            self._last_time = now
            return {'active': False, 'summary': 'No active agent', 'details': '', 'files': []}

        pids = [root_pid] + descendants(root_pid)
        processes: List[Dict[str, Any]] = []
        total_cpu = 0.0
        total_rss = 0
        total_threads = 0
        total_read = 0
        total_write = 0
        total_syscr = 0
        total_syscw = 0
        dt = max(now - self._last_time, 0.001) if self._last_time else 0.0

        for pid in pids:
            status = _parse_status(pid)
            stat = _parse_stat(pid)
            if not status or not stat:
                continue
            io = _parse_io(pid)
            cpu_ticks = stat.get('cpu_ticks', 0)
            previous = self._last.get(pid, {})
            cpu_pct = 0.0
            if dt and previous:
                cpu_pct = max(0.0, (cpu_ticks - previous.get('cpu_ticks', cpu_ticks)) / _CLOCK_TICKS / dt * 100.0)
            item = {
                'pid': pid,
                'name': status.get('name', '?'),
                'state': status.get('state', stat.get('state', '?')),
                'rss': status.get('vmrss', 0),
                'threads': status.get('threads', 0),
                'cpu_pct': cpu_pct,
                **io,
                'cpu_ticks': cpu_ticks,
            }
            processes.append(item)
            total_cpu += cpu_pct
            total_rss += int(item['rss'])
            total_threads += int(item['threads'])
            total_read += int(io['read_bytes'])
            total_write += int(io['write_bytes'])
            total_syscr += int(io['syscr'])
            total_syscw += int(io['syscw'])

        previous_totals = self._last.get(-1, {})
        read_rate = write_rate = 0.0
        if dt and previous_totals:
            read_rate = max(0.0, (total_read - previous_totals.get('read_bytes', total_read)) / dt)
            write_rate = max(0.0, (total_write - previous_totals.get('write_bytes', total_write)) / dt)

        self._last = {p['pid']: p for p in processes}
        self._last[-1] = {'read_bytes': total_read, 'write_bytes': total_write}
        self._last_time = now

        output_age = None if not last_output_at else max(0.0, now - last_output_at)
        dominant = max(processes, key=lambda p: p.get('cpu_pct', 0.0), default={})
        files = recent_files(self.project_root, seconds=120, limit=8)
        status = 'ACTIVE'
        if output_age is not None and output_age > 180 and total_cpu < 1.0 and read_rate < 1 and write_rate < 1:
            status = 'POSSIBLE_WAIT'
        elif output_age is not None and output_age > 60:
            status = 'NO_RECENT_OUTPUT'

        summary = (
            f"{status} | pid={root_pid} procs={len(processes)} cpu={total_cpu:.1f}% "
            f"rss={_fmt_bytes(total_rss)} threads={total_threads}"
        )
        if output_age is not None:
            details = (
                f"io read={_fmt_bytes(total_read)} ({_fmt_bytes(read_rate)}/s) "
                f"write={_fmt_bytes(total_write)} ({_fmt_bytes(write_rate)}/s) "
                f"syscalls r/w={total_syscr}/{total_syscw} last_output={output_age:.0f}s"
            )
        else:
            details = (
                f"io read={_fmt_bytes(total_read)} ({_fmt_bytes(read_rate)}/s) "
                f"write={_fmt_bytes(total_write)} ({_fmt_bytes(write_rate)}/s) "
                f"syscalls r/w={total_syscr}/{total_syscw}"
            )
        if dominant:
            details += f" | top={dominant.get('name')}[{dominant.get('pid')}] {dominant.get('cpu_pct', 0.0):.1f}%"
        return {
            'active': True,
            'summary': summary,
            'details': details,
            'files': files,
            'processes': processes,
            'read_rate': read_rate,
            'write_rate': write_rate,
            'status': status,
        }

    def _sample_psutil(self, root_pid: Optional[int], last_output_at: Optional[float] = None) -> Dict[str, Any]:
        """Fallback sampling using psutil (Windows and other non-procfs platforms)."""
        now = time.monotonic()
        if not root_pid or not psutil.pid_exists(root_pid):
            self._last = {}
            self._last_time = now
            self._last_procs = {}
            return {'active': False, 'summary': 'No active agent', 'details': '', 'files': []}

        try:
            root_proc = self._last_procs.get(root_pid) or psutil.Process(root_pid)
            children = root_proc.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            self._last = {}
            self._last_time = now
            self._last_procs = {}
            return {'active': False, 'summary': 'No active agent', 'details': '', 'files': []}

        all_procs_raw = [root_proc] + children
        # Reuse previous psutil.Process objects so cpu_percent(interval=0)
        # has a prior measurement and returns real values instead of 0.0.
        all_procs = []
        new_procs: Dict[int, Any] = {}
        for proc in all_procs_raw:
            pid = proc.pid
            reused = self._last_procs.get(pid, proc)
            all_procs.append(reused)
            new_procs[pid] = reused
        processes: List[Dict[str, Any]] = []
        total_cpu = 0.0
        total_rss = 0
        total_threads = 0
        total_read = 0
        total_write = 0

        for proc in all_procs:
            try:
                with proc.oneshot():
                    pid = proc.pid
                    name = proc.name()
                    cpu_pct = proc.cpu_percent(interval=0)
                    mem = proc.memory_info()
                    threads = proc.num_threads()
                    try:
                        io = proc.io_counters()
                        read_bytes = io.read_bytes
                        write_bytes = io.write_bytes
                    except (psutil.AccessDenied, AttributeError):
                        read_bytes = 0
                        write_bytes = 0
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

            item = {
                'pid': pid,
                'name': name,
                'state': 'running',
                'rss': mem.rss,
                'threads': threads,
                'cpu_pct': cpu_pct,
                'read_bytes': read_bytes,
                'write_bytes': write_bytes,
            }
            processes.append(item)
            total_cpu += cpu_pct
            total_rss += mem.rss
            total_threads += threads
            total_read += read_bytes
            total_write += write_bytes

        dt = max(now - self._last_time, 0.001) if self._last_time else 0.0
        previous_totals = self._last.get(-1, {})
        read_rate = write_rate = 0.0
        if dt and previous_totals:
            read_rate = max(0.0, (total_read - previous_totals.get('read_bytes', total_read)) / dt)
            write_rate = max(0.0, (total_write - previous_totals.get('write_bytes', total_write)) / dt)

        self._last = {p['pid']: p for p in processes}
        self._last[-1] = {'read_bytes': total_read, 'write_bytes': total_write}
        self._last_time = now
        self._last_procs = new_procs

        output_age = None if not last_output_at else max(0.0, now - last_output_at)
        files = recent_files(self.project_root, seconds=120, limit=8)
        status = 'ACTIVE'
        if output_age is not None and output_age > 180 and total_cpu < 1.0 and read_rate < 1 and write_rate < 1:
            status = 'POSSIBLE_WAIT'
        elif output_age is not None and output_age > 60:
            status = 'NO_RECENT_OUTPUT'

        summary = (
            f"{status} | pid={root_pid} procs={len(processes)} cpu={total_cpu:.1f}% "
            f"rss={_fmt_bytes(total_rss)} threads={total_threads}"
        )
        details = (
            f"io read={_fmt_bytes(total_read)} ({_fmt_bytes(read_rate)}/s) "
            f"write={_fmt_bytes(total_write)} ({_fmt_bytes(write_rate)}/s)"
        )
        if output_age is not None:
            details += f" last_output={output_age:.0f}s"
        dominant = max(processes, key=lambda p: p.get('cpu_pct', 0.0), default={})
        if dominant:
            details += f" | top={dominant.get('name')}[{dominant.get('pid')}] {dominant.get('cpu_pct', 0.0):.1f}%"

        return {
            'active': True,
            'summary': summary,
            'details': details,
            'files': files,
            'processes': processes,
            'read_rate': read_rate,
            'write_rate': write_rate,
            'status': status,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description='Monitor local agent activity without LLM calls.')
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--project-root', type=Path, default=Path.cwd())
    parser.add_argument('--watch', type=float, default=0.0)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    monitor = ProcessActivityMonitor(args.project_root)
    while True:
        sample = monitor.sample(args.pid)
        if args.json:
            print(json.dumps(sample, ensure_ascii=False))
        else:
            print(sample['summary'])
            if sample.get('details'):
                print(sample['details'])
            for file in sample.get('files', []):
                print(f'file {file}')
        if not args.watch:
            return 0
        time.sleep(args.watch)


if __name__ == '__main__':
    raise SystemExit(main())
