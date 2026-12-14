"""Bounded launcher/QMP acceptance. Only --nvme-proof create requests a guest file write."""
import argparse
import ctypes
import hashlib
import json
import pathlib
import ntpath
import os
import queue
import re
import subprocess
import threading
import time


def origin_environment(args, parent):
    """Never inherit experimental counter initialization into an unrelated run."""
    key = 'MORPH_EXPERIMENTAL_HOST_ORIGIN'
    dual_key = 'MORPH_EXPERIMENTAL_DUAL_GATE'
    env = {k: v for k, v in parent.items() if k.upper() not in (key, dual_key)}
    if getattr(args, 'dual_gate', False):
        if (args.host_origin is not None or args.cpus != 2 or args.tcg or args.terminate_launcher
                or not args.experimental_hashes or not args.boot_seconds or args.diskpart
                or args.firmware_seconds):
            raise ValueError('Dual gate requires a pinned, two-vCPU WHPX cold boot without other diagnostics')
        env[dual_key] = '1'
    if args.host_origin is not None:
        if (args.tcg or args.cpus != 1 or not args.boot_seconds or not args.experimental_hashes
                or args.terminate_launcher):
            raise ValueError('Counter comparison requires a pinned single-vCPU WHPX WinPE boot')
        if args.host_origin == 'on':
            env[key] = '1'
    return env


def check_origin_marker(mode, stderr):
    marker = b'WHPX experimental host-origin initialized'
    count = stderr.splitlines().count(marker)
    if count != int(mode == 'on'):
        raise RuntimeError(f'Host-origin mode {mode}: unexpected initialization count {count}')


def check_dual_gate(stderr):
    # Fail closed before sending keys, and check again after shutdown.
    check_origin_marker('off', stderr)
    # A successful calibration alone cannot prove QEMU accepted its subsequent
    # architectural register writes (in particular GICR base initialization).
    if b'WHPX: Failed' in stderr or b'redistributor mismatch' in stderr:
        raise RuntimeError('QEMU reported a WHPX initialization or execution failure')
    lines = [line for line in stderr.splitlines() if line.startswith(b'MORPH: dual clock')]
    if len(lines) == 2 and lines[1] == b'MORPH: dual clock preflight complete':
        match = re.fullmatch(rb'MORPH: dual clock bounds accepted attempt=([1-9][0-9]?)', lines[0])
        if match and int(match[1]) <= 64:
            return int(match[1])
    raise RuntimeError('Missing, rejected or inconsistent dual-clock preflight')


def local_path_key(path):
    """Compare local Windows DOS paths with QEMU's verbatim path spelling."""
    value = str(path)
    if value.startswith('\\\\?\\') and len(value) >= 7 and value[5:7] == ':\\':
        value = value[4:]
    return ntpath.normcase(ntpath.normpath(ntpath.abspath(value)))


def block_progress(blocks):
    """Keep aggregate I/O counters only; do not store guest data or paths."""
    result = {}
    for block in blocks:
        name = block.get("device")
        if name not in ("install", "private-disk", "pflash0", "pflash1"):
            continue
        stats = block.get("stats", {})
        result[name] = {key: stats[key] for key in (
            "rd_bytes", "wr_bytes", "rd_operations", "wr_operations",
            "rd_total_time_ns", "wr_total_time_ns", "failed_rd_operations",
            "failed_wr_operations") if isinstance(stats.get(key), int)}
    return result


def check_storage_inventory(blocks, private_disk, persistent_flash):
    """Reject unexpected attached media or backing chains in this lab profile."""
    expected = {"install": True}
    if private_disk:
        expected["private-disk"] = False
    if persistent_flash:
        expected.update({"pflash0": True, "pflash1": False})
    actual = {}
    for block in blocks:
        if "inserted" not in block:
            continue
        name = block.get("device")
        image = block["inserted"]
        if (name in actual or name not in expected or image.get("ro") != expected[name]
                or image.get("drv") != "raw" or image.get("backing_file_depth") != 0
                or image.get("backing_file")):
            raise RuntimeError(f"Unexpected block device or backing chain: {name}")
        if name != "install" and image["image"].get("actual-size") != image["image"].get("virtual-size"):
            raise RuntimeError(f"Non-preallocated storage device: {name}")
        actual[name] = image
    if set(actual) != set(expected):
        raise RuntimeError(f"Missing expected storage devices: {set(expected) - set(actual)}")
    return actual


def reviewed_frame_matches(directory, phase, digest):
    """Opt-in operator approvals for exact captured frames; never accept commands."""
    path = directory / "approved-frames.json"
    try:
        with path.open("rb") as source:
            data = source.read(8193)
    except FileNotFoundError:
        return False
    if len(data) > 8192:
        raise ValueError("Frame approvals exceed bounded size")
    try:
        approvals = json.loads(data)
    except (UnicodeError, ValueError):
        return False  # An operator may be atomically replacing this file.
    allowed = {"setup", "prompt", "version", "diskpart-start"}
    if not isinstance(approvals, dict) or not set(approvals) <= allowed:
        raise ValueError("Invalid approval phases")
    for values in approvals.values():
        if not isinstance(values, list) or len(values) > 16 or any(
                not isinstance(value, str) or len(value) != 64
                or any(ch not in "0123456789abcdef" for ch in value) for value in values):
            raise ValueError("Invalid exact frame approval digest")
    return digest in approvals.get(phase, [])


def winpe_acceptance(args, execute, start):
    """Only send commands after matching explicit reference frames supplied by the tester."""
    def hashes(paths):
        return {hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}

    setup = hashes(args.setup_reference)
    prompt = hashes(args.prompt_reference)
    version = hashes(args.version_reference)
    captures = args.capture_dir
    serial = args.vm / "serial.log"
    end = start + args.boot_seconds
    keys_sent = 0
    next_key = time.monotonic()
    next_capture = time.monotonic()
    phase = "setup"
    last_digest = None
    version_frame = None
    matched_s = {}
    phase_start = start
    frame_index = 0
    operator_review = getattr(args, "allow_reviewed_frames", False)

    def matched(phase, digest, references):
        return digest in references or (operator_review and reviewed_frame_matches(captures, phase, digest))

    def send(*keys):
        execute("send-key", {"keys": [{"type": "qcode", "data": k} for k in keys],
                             "hold-time": 100})

    security = getattr(args, 'boot_security', None)
    security_command = {
        'secureboot': r'reg query hklm\system\currentcontrolset\control\secureboot\state /v uefisecurebootenabled',
        'tpm': 'tpmtool getdeviceinformation',
    }.get(security)
    proof = getattr(args, 'nvme_proof', None)
    proof_command = {'create': r'if exist c:\morph.id copy c:\morph.id c:\proof.txt',
                     'read': r'type c:\proof.txt'}.get(proof)

    flush_command = r'if exist c:\proof.txt fsutil volume dismount c:'

    def type_command(command):
        # Fixed diagnostic commands only, no caller-provided text.
        if command not in ('ver', 'diskpart', 'list disk', 'set number') and not (
                (security_command and command == security_command and phase == 'version') or
                (proof_command and command == proof_command and phase == 'version') or
                (proof == 'create' and command == flush_command and phase == 'nvme-copy')):
            raise ValueError('Unexpected guest diagnostic')
        for char in command:
            if char == ':':
                send('shift', 'semicolon')
            else:
                send({' ': 'spc', '.': 'dot', '\\': 'backslash', '/': 'slash'}.get(char, char))
            time.sleep(0.18)
        send("ret")

    while time.monotonic() < end:
        now = time.monotonic()
        elapsed = now - start
        if phase == "setup" and keys_sent < 10 and elapsed < 35 and now >= next_key:
            try:
                boot = serial.read_bytes()[-8192:]
            except OSError:
                boot = b""
            if b"BdsDxe: starting Boot" in boot and b"failed to start Boot" not in boot:
                send("ret")
                keys_sent += 1
                print(f"Sent guest-only ISO confirmation {keys_sent}/10", flush=True)
            next_key = now + 0.5
        if now >= next_capture:
            frame_index += 1
            frame = captures / f"frame-{frame_index:04d}-{int(elapsed):04d}s.ppm"
            execute("screendump", {"filename": str(frame.resolve())})
            digest = hashlib.sha256(frame.read_bytes()).hexdigest()
            if getattr(args, "trace_io", False):
                from firmware_probe import available_mib
                sample = {"elapsed_s": round(time.monotonic() - start, 3),
                          "phase": phase, "frame": frame.name, "sha256": digest,
                          "host_available_mib": available_mib(),
                          "blocks": block_progress(execute("query-blockstats"))}
                with (captures / "progress.jsonl").open("a", encoding="utf-8") as progress:
                    progress.write(json.dumps(sample) + "\n")
            if digest != last_digest:
                print(f"{elapsed:.1f}s {phase}: new framebuffer {digest[:16]}", flush=True)
                last_digest = digest
            elif phase == "setup":
                print(f"{elapsed:.1f}s {phase}: unchanged framebuffer", flush=True)
            next_capture = time.monotonic() + (15 if phase == "setup" else 2.7)
            if phase == "setup" and matched(phase, digest, setup):
                print(f"{elapsed:.1f}s: setup reference matched; opening guest prompt", flush=True)
                matched_s[phase] = round(elapsed, 3)
                send("shift", "f10")
                phase, phase_start = "prompt", time.monotonic()
                next_capture = phase_start + 4
            elif phase == "prompt" and matched(phase, digest, prompt):
                print(f"{elapsed:.1f}s: command prompt reference matched; sending ver", flush=True)
                matched_s[phase] = round(elapsed, 3)
                type_command("ver")
                phase, phase_start = "version", time.monotonic()
                next_capture = phase_start + 4
            elif phase == "version" and matched(phase, digest, version):
                matched_s[phase] = round(elapsed, 3)
                version_frame = frame
                print(f"{elapsed:.1f}s: version reference matched", flush=True)
                if security_command:
                    type_command(security_command)
                    phase, phase_start = 'security-result', time.monotonic()
                    next_capture = phase_start + 10
                elif proof_command:
                    type_command(proof_command)
                    phase = 'nvme-copy' if proof == 'create' else 'nvme-result'
                    phase_start = time.monotonic()
                    next_capture = phase_start + 5
                elif getattr(args, 'dual_gate', False):
                    # cmd.exe prints variables starting with NUMBER; no assignment.
                    type_command('set number')
                    phase, phase_start = 'processor-result', time.monotonic()
                    next_capture = phase_start + 5
                elif args.diskpart:
                    type_command('diskpart')
                    phase, phase_start = 'diskpart-start', time.monotonic()
                    next_capture = phase_start + 10
                else:
                    return {"version_frame": str(frame), "version_reference_matched": True,
                            "matched_s": matched_s}
            elif phase == 'security-result' and now - phase_start >= 10:
                print('Captured WinPE security query; operator review required', flush=True)
                return {'version_frame': str(version_frame), 'version_reference_matched': True,
                        'security_query': security, 'security_frame': str(frame),
                        'guest_output_verified': False, 'matched_s': matched_s}
            elif phase == 'nvme-copy' and now - phase_start >= 5:
                # QMP quit cannot flush filesystem metadata cached inside WinPE.
                type_command(flush_command)
                phase, phase_start = 'nvme-result', time.monotonic()
                next_capture = phase_start + 30
            elif phase == 'nvme-result' and now - phase_start >= 5:
                stats = block_progress(execute('query-blockstats'))['private-disk']
                if (stats['failed_wr_operations'] or stats['failed_rd_operations'] or
                        (proof == 'create' and not stats['wr_bytes'])):
                    raise RuntimeError('NVMe proof failed I/O checks')
                return {'version_frame': str(version_frame), 'version_reference_matched': True,
                        'proof_frame': str(frame), 'guest_output_verified': False,
                        'nvme_proof': proof, 'private_disk_stats': stats, 'matched_s': matched_s}
            elif phase == 'processor-result' and now - phase_start >= 5:
                print('Captured guest processor count for visual inspection', flush=True)
                return {'version_frame': str(version_frame), 'version_reference_matched': True,
                        'processor_frame': str(frame), 'processor_count_verified': False,
                        'matched_s': matched_s}
            elif phase == "diskpart-start" and now - phase_start >= 10 and (
                    operator_review and reviewed_frame_matches(captures, phase, digest)):
                matched_s[phase] = round(elapsed, 3)
                type_command("list disk")
                phase, phase_start = "diskpart-result", time.monotonic()
                next_capture = phase_start + 12
            elif phase == "diskpart-result" and now - phase_start >= 12:
                print(f"{elapsed:.1f}s: captured diskpart response for visual inspection", flush=True)
                return {"version_frame": str(version_frame), "version_reference_matched": True,
                        "diskpart_frame": str(frame), "diskpart_driver_verified": False,
                        "matched_s": matched_s}
        if phase != "setup" and time.monotonic() - phase_start > 90:
            raise RuntimeError(f"Timed out in {phase}; stopped sending input")
        time.sleep(0.25)
    raise TimeoutError(f"WinPE acceptance timed out in {phase}; inspect captured frames")


def verify_interruption(proc, cpu):
    """Kill the launcher only; confirm its exact QEMU process is signaled."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenThread.restype = ctypes.c_void_p
    kernel.GetProcessIdOfThread.argtypes = [ctypes.c_void_p]
    kernel.GetProcessIdOfThread.restype = ctypes.c_uint32
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.TerminateProcess.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    thread = kernel.OpenThread(0x0800, False, cpu["thread-id"])
    if not thread:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        pid = kernel.GetProcessIdOfThread(thread)
        if not pid or pid == proc.pid:
            raise RuntimeError("Invalid QEMU child identity")
        child = kernel.OpenProcess(0x00100001, False, pid)
        if not child:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel.WaitForSingleObject(child, 0) != 258:
                raise RuntimeError("QEMU child was not running before interruption")
            proc.kill()
            proc.wait(timeout=10)
            if kernel.WaitForSingleObject(child, 5000) != 0:
                # Cleanup only the verified process whose vCPU thread QMP identified.
                kernel.TerminateProcess(child, 1)
                kernel.WaitForSingleObject(child, 5000)
                raise RuntimeError("QEMU child survived launcher termination")
            print("PASS: exact QEMU child exited after forced launcher termination.", flush=True)
        finally:
            kernel.CloseHandle(child)
    finally:
        kernel.CloseHandle(thread)


def run(args):
    long_boot = args.boot_seconds is not None
    if long_boot:
        if not (60 <= args.boot_seconds <= 1200 and args.capture_dir and
                args.setup_reference and args.prompt_reference and args.version_reference):
            raise ValueError("Long boot requires 60–1200 seconds, a new capture directory and all three explicit reference frame sets")
    if args.diskpart and not (long_boot and args.private_disk and args.allow_reviewed_frames):
        raise ValueError("Diskpart requires a private disk, long boot and --allow-reviewed-frames")
    env = origin_environment(args, os.environ)
    if args.trace_io and not long_boot:
        raise ValueError("I/O tracing requires a bounded long boot")
    if args.allow_reviewed_frames and not long_boot:
        raise ValueError("Reviewed frame approvals require a bounded long boot")
    if args.terminate_launcher and (long_boot or args.firmware_seconds):
        raise ValueError("Forced termination and timed firmware/WinPE boots are separate tests")
    if args.firmware_seconds and (long_boot or not 5 <= args.firmware_seconds <= 60 or not args.capture_dir):
        raise ValueError("Firmware capture requires 5–60 seconds, a new capture directory and no long boot")
    if args.boot_security and not (args.dual_gate and args.experimental_vars_template
                                   and not args.nvme_proof and not args.diskpart):
        raise ValueError('Security query requires paired flash and a standalone gated dual boot')
    if args.nvme_proof:
        import nvme_fixture
        fixture_id = nvme_fixture.prepare(args)
    command = [
        str(args.morph), "boot-test", str(args.qemu), str(args.iso),
        str(args.vm), "--headless", "--experimental-firmware",
        str(args.firmware), "--cpus", str(args.cpus),
        "--memory-mib", str(args.memory_mib),
    ]
    if args.private_disk:
        command.append("--private-disk")
    if args.tcg:
        command.append("--diagnostic-tcg")
    if args.experimental_hashes:
        command.extend(["--experimental-hashes", *args.experimental_hashes])
    if args.experimental_vars_template:
        command.extend(["--experimental-vars-template", *args.experimental_vars_template])
    messages = queue.Queue()
    stderr = None
    if args.capture_dir:
        args.capture_dir.mkdir(parents=True, exist_ok=False)
        stderr = (args.capture_dir / "launcher-stderr.log").open("wb")
    start = time.monotonic()
    try:
        proc = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                stderr=stderr, text=True, encoding="utf-8", errors="replace", bufsize=1)
    except Exception:
        if stderr:
            stderr.close()
        raise

    def read():
        try:
            for line in proc.stdout:
                try:
                    messages.put(json.loads(line))
                except ValueError:
                    print("Non-QMP stdout:", line.rstrip())
        finally:
            messages.put(None)

    threading.Thread(target=read, daemon=True).start()
    ident = 0

    def receive(deadline):
        message = messages.get(timeout=max(0.01, deadline - time.monotonic()))
        if message is None:
            try:
                code = proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = proc.poll()
            details = ""
            if args.capture_dir:
                with (args.capture_dir / "launcher-stderr.log").open("rb") as log:
                    log.seek(max(0, log.seek(0, 2) - 8192))
                    details = log.read().decode("utf-8", "replace").strip()
            raise RuntimeError(f"QMP disconnected: launcher exit {code}; {details}")
        return message

    def execute(name, arguments=None):
        nonlocal ident
        ident += 1
        request = {"execute": name, "id": ident}
        if arguments is not None:
            request["arguments"] = arguments
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            message = receive(deadline)
            if message.get("id") == ident:
                if "error" in message:
                    raise RuntimeError(f"{name}: {message['error']}")
                return message["return"]
        raise TimeoutError(name)

    def pci_devices(buses):
        for bus in buses:
            for device in bus.get("devices", []):
                yield device
                bridge = device.get("pci_bridge", {})
                yield from pci_devices([bridge])

    try:
        greeting = receive(time.monotonic() + 20)
        if "QMP" not in greeting:
            raise RuntimeError(f"Unexpected QMP greeting: {greeting}")
        execute("qmp_capabilities")
        status = execute("query-status")
        if not status["running"]:
            raise RuntimeError(f"Guest not running: {status}")
        cpus = execute("query-cpus-fast")
        if len(cpus) != args.cpus or any(cpu["target"] != "aarch64" for cpu in cpus):
            raise RuntimeError(f"Unexpected CPU inventory: {cpus}")
        blocks = execute("query-block")
        devices = list(pci_devices(execute("query-pci")))
        check_storage_inventory(blocks, args.private_disk, bool(args.experimental_vars_template))
        if any((d.get("class_info", {}).get("class", 0) >> 8) == 2 for d in devices):
            raise RuntimeError("Unexpected PCI network adapter in isolated test")
        print(json.dumps({"status": status, "cpus": cpus, "blocks": blocks,
                          "pci": [{"id": d.get("qdev_id"), "class": d.get("class_info")}
                                  for d in devices]}, indent=2), flush=True)
        media = [b["inserted"] for b in blocks if b.get("device") == "install"]
        if len(media) != 1 or not media[0]["ro"] or media[0]["drv"] != "raw":
            raise RuntimeError("Installer media is not the expected read-only raw block device")
        disks = [b["inserted"] for b in blocks if b.get("device") == "private-disk"]
        nvme = [d for d in devices if d.get("qdev_id") == "morph-nvme"]
        if args.private_disk:
            if (len(disks) != 1 or len(nvme) != 1
                    or nvme[0].get("class_info", {}).get("class") != 0x0108):
                raise RuntimeError("Private disk or NVMe PCI device is absent")
            disk = disks[0]
            if (disk["drv"] != "raw" or disk["ro"] or disk.get("backing_file")
                    or disk["image"]["virtual-size"] != (args.vm / "disk.raw").stat().st_size):
                raise RuntimeError(f"Unexpected private disk configuration: {disk}")
            if args.nvme_proof and (disk['image']['virtual-size'] != nvme_fixture.SIZE or
                    local_path_key(disk['file']) != local_path_key(args.vm / 'disk.raw')):
                raise RuntimeError('NVMe lab image is not the requested fixture')
            if args.verify_lock:
                result = subprocess.run([str(args.morph), "disk-create", args.vm.name, "256"],
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                        capture_output=True, text=True, timeout=10)
                if result.returncode == 0 or "VM lock unavailable" not in result.stderr:
                    raise RuntimeError(f"Concurrent disk create was not rejected by VM lock: {result}")
                print("Concurrent disk create rejected by exclusive VM lock.", flush=True)
        elif disks or nvme:
            raise RuntimeError("Unexpected disk attached")
        if args.experimental_vars_template:
            expected = [("pflash0", args.firmware, True),
                        ("pflash1", args.vm / "experimental-vars.fd", False)]
            for device, path, read_only in expected:
                matches = [b["inserted"] for b in blocks if b.get("device") == device
                           and b.get("inserted", {}).get("file")
                           and local_path_key(b["inserted"]["file"]) == local_path_key(path)]
                if (len(matches) != 1 or matches[0]["ro"] != read_only
                        or matches[0]["drv"] != "raw"
                        or matches[0]["image"]["virtual-size"] != 64 * 1024 * 1024):
                    raise RuntimeError(f"Incorrect flash inventory for {path}: {matches}")
            print("PASS: separate read-only firmware code and writable private variable flash", flush=True)
        if args.terminate_launcher:
            verify_interruption(proc, cpus[0])
            return
        if args.dual_gate:
            gate_log = args.capture_dir / 'launcher-stderr.log'
            gate_attempts = check_dual_gate(gate_log.read_bytes())
            print(f'Dual-clock preflight accepted at attempt {gate_attempts}', flush=True)
        if long_boot:
            result = winpe_acceptance(args, execute, start)
        if args.firmware_seconds:
            time.sleep(args.firmware_seconds)
            execute("screendump", {"filename": str((args.capture_dir / "firmware.ppm").resolve())})
            print("Captured firmware framebuffer; visual inspection required.", flush=True)
        execute("quit")
        code = proc.wait(timeout=15)
        if code:
            raise RuntimeError(f"Launcher exited {code}")
        if long_boot:
            if args.dual_gate:
                if check_dual_gate(gate_log.read_bytes()) != gate_attempts:
                    raise RuntimeError('Clock preflight changed during boot')
                result['dual_gate_attempts'] = gate_attempts
            if args.host_origin is not None:
                check_origin_marker(args.host_origin, (args.capture_dir / 'launcher-stderr.log').read_bytes())
                result['host_origin'] = args.host_origin
            if args.nvme_proof:
                if nvme_fixture.check_fixture(args.vm, True) != fixture_id:
                    raise RuntimeError('NVMe fixture identity changed')
                result['offline_proof_verified'] = True
            (args.capture_dir / 'acceptance.json').write_text(json.dumps(result, indent=2))
            print(json.dumps(result, indent=2), flush=True)
        print("PASS: hardware inventory, read-only installer, clean QMP shutdown.", flush=True)
    finally:
        if proc.poll() is None:
            # Closing the launcher releases the job handle, terminating its QEMU child.
            try:
                execute("quit")
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                proc.wait(timeout=10)
        if stderr:
            stderr.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("morph", "qemu", "iso", "vm", "firmware"):
        parser.add_argument("--" + name, required=True, type=pathlib.Path)
    parser.add_argument("--cpus", type=int, default=1)
    parser.add_argument("--memory-mib", type=int, default=1024)
    parser.add_argument("--private-disk", action="store_true")
    parser.add_argument("--verify-lock", action="store_true")
    parser.add_argument("--terminate-launcher", action="store_true",
                        help="Force-close the launcher after inventory; disposable VM tests only")
    parser.add_argument("--tcg", action="store_true")
    parser.add_argument("--experimental-hashes", nargs=2, metavar=("MANIFEST_SHA256", "FIRMWARE_SHA256"))
    parser.add_argument("--experimental-vars-template", nargs=2, metavar=("VARS_IMAGE", "SHA256"))
    parser.add_argument("--capture-dir", type=pathlib.Path)
    parser.add_argument("--boot-seconds", type=int)
    parser.add_argument('--boot-security', choices=('secureboot', 'tpm'),
                        help='Capture a fixed read-only WinPE security query for manual review')
    parser.add_argument('--nvme-proof', choices=('create', 'read'),
                        help='Create new disposable FAT16 VM for a fixed guest copy, or read its proof after cold boot')
    parser.add_argument('--dual-gate', action='store_true',
                        help='Require two-VP preflight; default diagnostic captures WinPE processor count')
    parser.add_argument('--host-origin', choices=('on', 'off'),
                        help='Experimental single-vCPU WHPX cold boot only; checks QEMU initialization marker')
    parser.add_argument("--trace-io", action="store_true",
                        help="Sample aggregate block I/O and host RAM at framebuffer captures")
    parser.add_argument("--allow-reviewed-frames", action="store_true",
                        help="Allow explicit per-phase SHA256 approvals in capture-dir/approved-frames.json")
    parser.add_argument("--firmware-seconds", type=int, help="Bounded firmware capture without guest keyboard input")
    parser.add_argument("--setup-reference", type=pathlib.Path, action="append", default=[])
    parser.add_argument("--prompt-reference", type=pathlib.Path, action="append", default=[])
    parser.add_argument("--version-reference", type=pathlib.Path, action="append", default=[])
    parser.add_argument("--diskpart", action="store_true",
                        help="Send only diskpart and list disk; inspect the result visually")
    run(parser.parse_args())
