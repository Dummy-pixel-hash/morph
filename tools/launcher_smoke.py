"""Bounded MORPH launcher/QMP hardware acceptance; never writes guest disk data."""
import argparse
import ctypes
import json
import pathlib
import queue
import subprocess
import threading
import time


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
    messages = queue.Queue()
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)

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
            raise RuntimeError(f"QMP disconnected: launcher exit {proc.poll()}")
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
        print(json.dumps({"status": status, "cpus": cpus, "blocks": blocks,
                          "pci": [{"id": d.get("qdev_id"), "class": d.get("class_info")}
                                  for d in devices]}, indent=2), flush=True)
        media = [b["inserted"] for b in blocks if b.get("device") == "install"]
        if len(media) != 1 or not media[0]["ro"] or media[0]["drv"] != "raw":
            raise RuntimeError("Installer media is not the expected read-only raw block device")
        disks = [b["inserted"] for b in blocks if b.get("device") == "private-disk"]
        nvme = [d for d in devices if d.get("qdev_id") == "morph-nvme"]
        if args.private_disk:
            if len(disks) != 1 or len(nvme) != 1:
                raise RuntimeError("Private disk or NVMe PCI device is absent")
            disk = disks[0]
            if (disk["drv"] != "raw" or disk["ro"] or disk.get("backing_file")
                    or disk["image"]["virtual-size"] != (args.vm / "disk.raw").stat().st_size):
                raise RuntimeError(f"Unexpected private disk configuration: {disk}")
            if args.verify_lock:
                result = subprocess.run([str(args.morph), "disk-create", args.vm.name, "256"],
                                        capture_output=True, text=True, timeout=10)
                if result.returncode == 0 or "VM lock unavailable" not in result.stderr:
                    raise RuntimeError(f"Concurrent disk create was not rejected by VM lock: {result}")
                print("Concurrent disk create rejected by exclusive VM lock.", flush=True)
        elif disks or nvme:
            raise RuntimeError("Unexpected disk attached")
        if args.terminate_launcher:
            verify_interruption(proc, cpus[0])
            return
        execute("quit")
        code = proc.wait(timeout=15)
        if code:
            raise RuntimeError(f"Launcher exited {code}")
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
    run(parser.parse_args())
