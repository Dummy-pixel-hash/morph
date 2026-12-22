"""Opt-in counters for the system boot controller. No guest data or process scans."""
import ctypes as ct
import json
import math
import queue
import time
from contextlib import ExitStack

from launcher_smoke import block_progress, local_path_key

MIB = 1 << 20
SECOND = 1_000_000_000
SAMPLE_INTERVAL = 5 * SECOND
DISK_FIELDS = ('rd_bytes', 'wr_bytes', 'rd_operations', 'wr_operations',
               'rd_total_time_ns', 'wr_total_time_ns')


class ProcessMemory(ct.Structure):
    # PROCESS_MEMORY_COUNTERS_EX: two DWORDs followed by nine SIZE_Ts.
    _fields_ = [('cb', ct.c_uint32), ('faults', ct.c_uint32)] + [
        (name, ct.c_size_t) for name in ('peak_ws', 'working_set', 'peak_paged', 'paged',
                                        'peak_nonpaged', 'nonpaged', 'pagefile',
                                        'peak_pagefile', 'private')]


def process_counters(cpus, executable):
    """Only query the process identified by both QMP vCPU threads, never by name."""
    tids = [cpu['thread-id'] for cpu in cpus]
    if (len(tids) != 2 or any(type(t) is not int or not 0 < t < 2**32 for t in tids)
            or tids[0] == tids[1]):
        raise ValueError('Invalid vCPU thread IDs')
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    handle, dword = ct.c_void_p, ct.c_uint32
    kernel.OpenThread.argtypes = kernel.OpenProcess.argtypes = [dword, ct.c_int, dword]
    kernel.OpenThread.restype = kernel.OpenProcess.restype = handle
    kernel.GetProcessIdOfThread.argtypes = [handle]
    kernel.GetProcessIdOfThread.restype = dword
    kernel.QueryFullProcessImageNameW.argtypes = [handle, dword, ct.c_wchar_p, ct.POINTER(dword)]
    kernel.GetProcessTimes.argtypes = [handle] + [ct.POINTER(ct.c_uint64)] * 4
    kernel.K32GetProcessMemoryInfo.argtypes = [handle, ct.POINTER(ProcessMemory), dword]
    kernel.CloseHandle.argtypes = [handle]

    def checked(result):
        if not result:
            raise ct.WinError(ct.get_last_error())
        return result

    with ExitStack() as handles:
        owners = set()
        for tid in tids:
            thread = checked(kernel.OpenThread(0x0800, False, tid))  # QUERY_LIMITED_INFORMATION
            handles.callback(kernel.CloseHandle, thread)
            owners.add(checked(kernel.GetProcessIdOfThread(thread)))
        if len(owners) != 1:
            raise ValueError('vCPU owners differ')
        process = checked(kernel.OpenProcess(0x1000, False, owners.pop()))  # QUERY_LIMITED_INFORMATION
        handles.callback(kernel.CloseHandle, process)
        image = ct.create_unicode_buffer(32768)
        size = dword(len(image))
        checked(kernel.QueryFullProcessImageNameW(process, 0, image, ct.byref(size)))
        if local_path_key(image.value) != local_path_key(executable):
            raise ValueError('Unexpected vCPU owner image')
        created, exited, system, user = (ct.c_uint64() for _ in range(4))
        checked(kernel.GetProcessTimes(process, ct.byref(created), ct.byref(exited),
                                       ct.byref(system), ct.byref(user)))
        memory = ProcessMemory(cb=ct.sizeof(ProcessMemory))
        checked(kernel.K32GetProcessMemoryInfo(process, ct.byref(memory), memory.cb))
        return created.value, (system.value + user.value) * 100, memory.working_set, memory.private


def disk_counters(blocks):
    counters = block_progress(blocks)['private-disk']
    if any(type(counters.get(k)) is not int or counters[k] < 0 for k in DISK_FIELDS):
        raise ValueError('Incomplete disk counters')
    return {k: counters[k] for k in DISK_FIELDS}


def summarize(samples):
    """Use actual elapsed time, not the nominal interval or a mean of rates."""
    if not samples:
        return None
    cumulative = ('qemu_cpu_ns', 'controller_cpu_ns', *DISK_FIELDS)
    for prev, row in zip(samples, samples[1:]):
        if (row['elapsed_ns'] <= prev['elapsed_ns'] or row['cpu_sample_ns'] <= prev['cpu_sample_ns']
                or any(row[k] < prev[k] for k in cumulative)):
            raise ValueError('Clock or counter reset')
    first, last = samples[0], samples[-1]
    summary = {'samples': len(samples),
               'min_host_available_mib': min(r['host_available_mib'] for r in samples),
               'max_sampled_working_set_mib': round(max(r['working_set'] for r in samples) / MIB, 2),
               'max_sampled_private_mib': round(max(r['private'] for r in samples) / MIB, 2)}
    if len(samples) < 2:
        return summary
    dt = last['elapsed_ns'] - first['elapsed_ns']
    summary['sample_window_s'] = round(dt / SECOND, 3)
    cpu_dt = last['cpu_sample_ns'] - first['cpu_sample_ns']
    for name in ('qemu', 'controller'):
        key = name + '_cpu_ns'
        summary[name + '_cpu_cores'] = round((last[key] - first[key]) / cpu_dt, 4)
    for prefix, name in (('rd', 'read'), ('wr', 'write')):
        size, ops, ns = (last[prefix + k] - first[prefix + k]
                         for k in ('_bytes', '_operations', '_total_time_ns'))
        summary[name + '_mib_s'] = round(size * SECOND / (dt * MIB), 3)
        summary[name + '_iops'] = round(ops * SECOND / dt, 2)
        summary[name + '_mean_ms'] = round(ns / (ops * 1_000_000), 3) if ops else None
    return summary


def timings(durations):
    if not durations:
        return {'count': 0}
    ordered = sorted(durations)
    return {'count': len(ordered), 'p50_ms': round(ordered[(len(ordered) - 1) // 2] / 1e6, 3),
            'p95_ms': round(ordered[math.ceil(.95 * len(ordered)) - 1] / 1e6, 3)}


class SystemProfile:
    """Keep numeric observations in memory; write once, after the controller stops."""
    def __init__(self):
        self.start = time.monotonic_ns()
        self.next_sample = self.start
        self.samples = []
        self.owner = None
        self.failure = None
        self.first_frame_ms = None
        self.dumps = []
        self.preparation = []
        self.dispatch = []
        self.rejected = 0

    def sample(self, cpus, executable, available, execute):
        if self.failure or time.monotonic_ns() < self.next_sample:
            return
        try:
            owner, cpu, working_set, private = process_counters(cpus, executable)
            cpu_time = time.monotonic_ns()
            controller_cpu = time.process_time_ns()
            if self.owner is not None and self.owner != owner:
                raise ValueError('Process changed')
            self.owner = owner
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            self.failure = 'process-counters-unavailable'
            return
        try:
            # Do not turn a slow diagnostics request into a 12-second watchdog gap.
            blocks = execute('query-blockstats', timeout=.5)
            disk = disk_counters(blocks)
        except (queue.Empty, TimeoutError, RuntimeError, KeyError, AttributeError, ValueError, TypeError):
            self.failure = 'disk-counters-unavailable'
            return
        now = time.monotonic_ns()
        self.samples.append(dict(elapsed_ns=now - self.start, cpu_sample_ns=cpu_time - self.start,
                                 host_available_mib=available, qemu_cpu_ns=cpu, controller_cpu_ns=controller_cpu,
                                 working_set=working_set, private=private, **disk))
        self.next_sample = now + SAMPLE_INTERVAL

    def frame(self, started, dumped):
        now = time.monotonic_ns()
        if self.first_frame_ms is None:
            self.first_frame_ms = round((now - self.start) / 1e6, 3)
        self.dumps.append(dumped - started)
        self.preparation.append(now - dumped)

    def save(self, directory):
        try:
            summary = summarize(self.samples)
        except ValueError:
            self.failure = 'counter-reset'
            summary = None
        report = {'version': 1, 'sampling_error': self.failure, 'summary': summary,
                  'first_capture_ms': self.first_frame_ms, 'screendump': timings(self.dumps),
                  'frame_preparation': timings(self.preparation), 'input_dispatch': timings(self.dispatch),
                  'rejected_inputs': self.rejected, 'samples': self.samples}
        with (directory / 'performance.json').open('x', encoding='utf-8') as out:
            json.dump(report, out, indent=2)
