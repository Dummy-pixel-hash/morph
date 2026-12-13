"""Bounded, reproducible ARM64 QEMU firmware diagnostics."""
import argparse
import ctypes
import json
import pathlib
import queue
import shutil
import socket
import subprocess
import threading
import time
import sys


def available_mib():
    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32)] + [(name, ctypes.c_uint64) for name in ('total_phys', 'avail_phys', 'total_page', 'avail_page', 'total_virtual', 'avail_virtual', 'avail_extended')]
    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError('GlobalMemoryStatusEx failed')
    return status.avail_phys // (1024 * 1024)


def probe(qemu, root, accel, seconds, memory, display, dma, serial_only=False, iso=None, controller='nec-usb-xhci', capture=False, vars_template=None, bios=False, payload=None, inspect=False, serial_input=False, machine='virt,gic-version=3,msi=gicv2m,acpi=on,highmem=off', cpus=1, serial_disabled=False, firmware_override=None, boot_key=False, winpe_key_at=None):
    free = available_mib()
    if free < memory + 768:
        raise RuntimeError(f'Insufficient available host RAM: {free} MiB; require {memory + 768} MiB for this probe')
    # Multiple short bare-metal probes may finish within the same second.
    run = root / (accel + '-' + time.strftime('%Y%m%d-%H%M%S') + f'-{time.time_ns() % 1000000000:09d}')
    run.mkdir(parents=True, exist_ok=False)
    share = qemu.parent / 'share'
    firmware = firmware_override or (share / 'edk2-aarch64-code.fd')
    template = vars_template or next(p for p in (share / 'edk2-aarch64-vars.fd', share / 'edk2-arm-vars.fd') if p.is_file())
    vars_file = run / 'vars.fd'
    if not bios and payload is None:
        shutil.copyfile(template, vars_file)
    args = [str(qemu), '-L', str(share), '-machine', machine, '-accel', accel, '-cpu', 'max', '-smp', str(cpus), '-m', str(memory), '-drive', f'if=pflash,format=raw,readonly=on,file={firmware}', '-drive', f'if=pflash,format=raw,file={vars_file}', '-nic', 'none', '-display', 'none', '-serial', f'file:{run / "serial.log"}', '-qmp', 'stdio', '-monitor', 'none', '-no-reboot', '-S']
    if bios or payload is not None:
        first = args.index('-drive')
        del args[first:first+4]
        if payload is not None:
            args += ['-device', f'loader,file={str(payload).replace(chr(44), chr(44)*2)},addr=0x40200000,force-raw=on,cpu-num=0']
        else:
            args += ['-bios', str(firmware)]
    if display:
        args += ['-device', 'ramfb']
    if not dma:
        args += ['-global', 'fw_cfg_mem.dma_enabled=off']
    if iso is not None:
        args += ['-device', controller, '-device', 'usb-kbd', '-device', 'usb-tablet', '-drive', f'if=none,media=cdrom,format=raw,readonly=on,id=install,file={str(iso).replace(chr(44), chr(44)*2)}', '-device', 'usb-storage,drive=install,bootindex=1']
    if serial_disabled:
        args[args.index('-serial') + 1] = 'none'
    listener = None
    if serial_input:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(10)
        args[args.index('-serial') + 1] = f'tcp:127.0.0.1:{listener.getsockname()[1]},server=off'
    (run / 'command.json').write_text(json.dumps(args, indent=2))
    messages = queue.Queue()
    start = time.monotonic()
    with (run / 'stderr.log').open('wb') as err, (run / 'qmp.jsonl').open('w', encoding='utf-8') as log:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                text=True, encoding='utf-8', errors='replace', bufsize=1)
        def reader():
            for line in proc.stdout:
                try:
                    messages.put(json.loads(line))
                except ValueError:
                    messages.put({'raw': line.rstrip()})
            messages.put(None)
        threading.Thread(target=reader, daemon=True).start()
        ident = 0
        def receive(timeout):
            item = messages.get(timeout=timeout)
            if item is None:
                details = (run / 'stderr.log').read_text(encoding='utf-8', errors='replace').strip()
                raise RuntimeError(f'QMP disconnected (exit={proc.poll()}): {details or "no QEMU error output"}; artifacts: {run}')
            log.write(json.dumps({'elapsed': round(time.monotonic()-start, 3), 'message': item})+'\n')
            log.flush()
            return item
        def execute(command, arguments=None):
            nonlocal ident
            ident += 1
            msg = {'execute': command, 'id': ident}
            if arguments is not None:
                msg['arguments'] = arguments
            proc.stdin.write(json.dumps(msg)+'\n')
            proc.stdin.flush()
            deadline = time.monotonic()+8
            while time.monotonic() < deadline:
                reply = receive(max(.01, deadline-time.monotonic()))
                if reply.get('id') == ident:
                    if 'error' in reply:
                        raise RuntimeError(f'{command}: {reply["error"]}')
                    return reply
            raise TimeoutError(command)
        connection = None
        serial_thread = None
        sent_input = False
        try:
            if listener is not None:
                connection, _ = listener.accept()
                listener.close()
                def serial_reader():
                    with (run / 'serial.log').open('wb') as output:
                        try:
                            while True:
                                data = connection.recv(4096)
                                if not data:
                                    break
                                output.write(data)
                                output.flush()
                        except OSError:
                            pass
                serial_thread = threading.Thread(target=serial_reader, daemon=True)
                serial_thread.start()
            receive(15)
            execute('qmp_capabilities')
            execute('cont')
            end = time.monotonic()+seconds
            next_capture = time.monotonic()+1
            next_boot_key = time.monotonic()+0.5
            boot_key_count = 0
            winpe_key_sent = False
            while time.monotonic() < end and proc.poll() is None:
                free = available_mib()
                if free < 256:
                    raise RuntimeError(f'Aborting probe: only {free} MiB host RAM available')
                reply = {} if serial_only else execute('human-monitor-command', {'command-line':'info registers'})
                serial = run / 'serial.log'
                print(accel, round(time.monotonic()-start, 1), 's', 'serial bytes:', serial.stat().st_size if serial.exists() else 0, 'host free MiB:', free, flush=True)
                if 'return' in reply:
                    for line in reply['return'].splitlines():
                        if 'PC=' in line or 'PC =' in line:
                            print(line.strip(), flush=True)
                if connection is not None and not sent_input and time.monotonic()-start >= 60:
                    print('Sending diagnostic carriage return to guest serial console', flush=True)
                    connection.sendall(b'\r')
                    sent_input = True
                if boot_key and boot_key_count < 10 and time.monotonic()-start < 25 and time.monotonic() >= next_boot_key:
                    serial_text = serial.read_bytes() if serial.exists() else b''
                    if b'BdsDxe: starting Boot' in serial_text and b'failed to start Boot' not in serial_text:
                        execute('send-key', {'keys': [{'type': 'qcode', 'data': 'ret'}], 'hold-time': 100})
                        boot_key_count += 1
                        print('Sent guest boot confirmation key', boot_key_count, flush=True)
                    next_boot_key = time.monotonic()+0.5
                if winpe_key_at is not None and not winpe_key_sent and time.monotonic()-start >= winpe_key_at:
                    execute('send-key', {'keys': [{'type': 'qcode', 'data': 'shift'}, {'type': 'qcode', 'data': 'f10'}], 'hold-time': 200})
                    winpe_key_sent = True
                    next_capture = time.monotonic()+5
                    print('Sent guest-only Shift+F10 diagnostic', flush=True)
                if capture and time.monotonic() >= next_capture:
                    elapsed = int(time.monotonic()-start)
                    try:
                        execute('screendump', {'filename': str(run / f'frame-{elapsed:04d}.png'), 'format': 'png'})
                    except RuntimeError as exc:
                        if 'PNG support' in str(exc):
                            try:
                                execute('screendump', {'filename': str(run / f'frame-{elapsed:04d}.ppm'), 'format': 'ppm'})
                            except RuntimeError as fallback_exc:
                                print('Framebuffer capture:', fallback_exc, flush=True)
                        else:
                            print('Framebuffer capture:', exc, flush=True)
                    next_capture = time.monotonic()+15
                if payload is not None and serial.exists() and b'PASS\n' in serial.read_bytes():
                    print('Bare-metal payload PASS', flush=True)
                    break
                time.sleep(min(0.5 if boot_key and time.monotonic()-start < 25 else (1 if capture and time.monotonic()-start < 15 else 5), max(0, end-time.monotonic())))
            spontaneous_exit = proc.poll()
            if spontaneous_exit is not None:
                print(f'Guest process exited before probe deadline: {spontaneous_exit} (0x{spontaneous_exit & 0xffffffff:08x})', flush=True)
                (run / 'early-exit.json').write_text(json.dumps({'returncode': spontaneous_exit, 'elapsed': time.monotonic()-start}))
            if inspect and proc.poll() is None:
                execute('stop')
                for command in ('info registers', 'x /24i $pc-0x30', 'x /48i $x30-0x60', 'x /32i $x2', 'x /24gx $sp', 'xp /1wx 0x09000018', 'xp /1wx 0x09000030', 'info irq'):
                    try:
                        print(command, execute('human-monitor-command', {'command-line': command}).get('return'), flush=True)
                    except RuntimeError as exc:
                        print(command, exc, flush=True)
        finally:
            if proc.poll() is None:
                try:
                    execute('quit')
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if connection is not None:
                connection.close()
            if serial_thread is not None:
                serial_thread.join(timeout=2)
            if listener is not None:
                listener.close()
    print('Results:', run, flush=True)
    if (run / 'early-exit.json').exists():
        raise RuntimeError(f"Unexpected QEMU exit: {(run / 'early-exit.json').read_text()}; artifacts: {run}")
    if payload is not None:
        serial = run / 'serial.log'
        if not serial.is_file() or b'PASS\n' not in serial.read_bytes():
            raise RuntimeError(f'Payload did not report PASS: {run}')
    return run


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--qemu', type=pathlib.Path, required=True)
    p.add_argument('--out', type=pathlib.Path, required=True)
    p.add_argument('--accel', choices=['whpx','tcg'], required=True)
    p.add_argument('--seconds', type=int, default=45)
    p.add_argument('--memory', type=int, default=256)
    p.add_argument('--ramfb', action='store_true')
    p.add_argument('--no-dma', action='store_true')
    p.add_argument('--serial-only', action='store_true', help='Avoid guest register reads that may perturb acceleration timing')
    p.add_argument('--iso', type=pathlib.Path)
    p.add_argument('--boot-key', action='store_true', help='Send bounded guest Enter key presses during ISO boot confirmation')
    p.add_argument('--winpe-key-at', type=int, help='Send a single guest Shift+F10 at a specified elapsed second')
    p.add_argument('--controller', choices=['nec-usb-xhci', 'qemu-xhci'], default='nec-usb-xhci')
    p.add_argument('--capture', action='store_true')
    p.add_argument('--vars-template', type=pathlib.Path)
    p.add_argument('--bios', action='store_true', help='Use direct firmware loading rather than writable pflash')
    p.add_argument('--payload', type=pathlib.Path, help='Boot a raw AArch64 payload instead of UEFI')
    p.add_argument('--inspect', action='store_true', help='Pause and inspect guest instructions at the end')
    p.add_argument('--serial-input', action='store_true', help='Use loopback serial transport and send one carriage return after 60 seconds')
    p.add_argument('--machine', default='virt,gic-version=3,msi=gicv2m,acpi=on,highmem=off')
    p.add_argument('--cpus', type=int, choices=[1, 2], default=1)
    p.add_argument('--serial-disabled', action='store_true', help='Disable the serial backend for firmware diagnostics')
    p.add_argument('--firmware', type=pathlib.Path, help='Alternative ARM64 firmware image for controlled comparisons')
    a = p.parse_args()
    if a.firmware and (not a.firmware.is_file() or a.payload or not a.bios):
        p.error('--firmware requires an existing image and --bios, without a bare-metal payload')
    if a.serial_disabled and (a.serial_input or a.payload):
        p.error('--serial-disabled conflicts with serial input and payload diagnostics')
    if a.serial_input and a.payload:
        p.error('--serial-input is for firmware diagnostics only')
    if a.payload and (not a.payload.is_file() or a.bios or a.vars_template or a.iso):
        p.error('--payload requires an existing raw image and excludes firmware overrides and ISO')
    if a.capture and not a.ramfb:
        p.error('--capture requires --ramfb')
    if a.winpe_key_at is not None and (not a.iso or not a.capture or not 30 <= a.winpe_key_at <= a.seconds-15):
        p.error('--winpe-key-at requires ISO, capture and at least 15 seconds of observation afterward')
    if a.boot_key and (not a.iso or a.serial_disabled):
        p.error('--boot-key requires ISO and serial logging')
    if a.iso and not a.iso.is_file():
        p.error('ISO does not exist')
    if a.bios and a.vars_template:
        p.error('--bios and --vars-template are mutually exclusive')
    if a.vars_template and not a.vars_template.is_file():
        p.error('NVRAM template does not exist')
    if a.ramfb and a.no_dma:
        p.error('ramfb requires fw_cfg DMA; omit --ramfb when testing --no-dma')
    if not 128 <= a.memory <= 4096 or not 5 <= a.seconds <= 600:
        p.error('memory must be 128–4096 MiB, duration 5–600 seconds')
    probe(a.qemu.resolve(), a.out.resolve(), a.accel, a.seconds, a.memory, a.ramfb, not a.no_dma, a.serial_only, a.iso.resolve() if a.iso else None, a.controller, a.capture, a.vars_template.resolve() if a.vars_template else None, a.bios, a.payload.resolve() if a.payload else None, a.inspect, a.serial_input, a.machine, a.cpus, a.serial_disabled, a.firmware.resolve() if a.firmware else None, a.boot_key, a.winpe_key_at)
