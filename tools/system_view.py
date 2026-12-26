"""Local 800x600 lab viewer. Follows the controller's verified cold restarts."""
import argparse
import hashlib
import json
from pathlib import Path
import re

from system_boot_lab import validate_action


FRAME = re.compile(r'frame 800x600 ([0-9a-f]{64}) next=(action-\d{4,}\.json)(?: boot=([1-3])(?: clock=([12]))?)?'
                   r'(?: network=(?P<network>isolated|nat):(?P<stage>attached|rndis|ncm|dhcp-ack))?'
                   r'(?P<low_ram> low-ram)?')
NETWORK_LABEL = {None: 'Offline setup', 'isolated': 'Isolated Ethernet', 'nat': 'IPv4 NAT'}
NETWORK_STAGE = {'attached': 'adapter attached', 'rndis': 'RNDIS observed', 'ncm': 'NCM interface active',
                 'dhcp-ack': 'DHCP ACK observed'}


def current(root):
    """Read only the current controller announcement, never search for a VM."""
    with root.with_suffix('.log').open('rb') as stream:
        stream.seek(max(0, stream.seek(0, 2) - 1024))
        tail = stream.read()
    if not tail.endswith(b'\n'):
        return None, 'Waiting for Windows…'
    last = tail.splitlines()[-1].decode(errors='replace')
    if last.startswith('Paused: low host RAM'):
        return None, 'Paused — free host RAM now. Resumes at 1,536 MiB available.'
    if last.startswith('Paused: low host storage'):
        return None, 'Paused — low host storage. Waiting for free space.'
    if last.endswith('Resource guard stopped VM: host-ram'):
        return None, 'VM stopped — host RAM stayed below 1,024 MiB. Close unused apps before restarting.'
    if last.endswith('Resource guard stopped VM: host-storage'):
        return None, 'VM stopped — host storage reserve reached.'
    if last.startswith('Session ended:') or (last.startswith('{"reason":') and (root/'result.json').exists()):
        return None, 'VM stopped. This is the last captured screen.'
    if last.endswith('Network setup failed; VM stopped without fallback'):
        return None, 'VM stopped — could not configure the requested network adapter.'
    if last.startswith('Retrying cold restart'):
        return None, 'Windows requested a restart. Rechecking both virtual CPU clocks…'
    if 'ClockAttemptLimit:' in last:
        return None, 'VM stopped — the virtual CPU clocks did not pass preflight.'
    if last.startswith(('RuntimeError:', 'ValueError:', 'OSError:', 'Session failed')):
        return None, 'Session failed. Check the controller log.'
    match = FRAME.fullmatch(last)
    if not match:
        return None, 'Checking restart…' if (root/'result.json').exists() else 'Waiting for Windows…'
    directory = root.with_name(f'{root.name}-restart-{match[3]}') if match[3] else root
    if match[4]:
        directory = directory.with_name(f'{directory.name}-clock-{match[4]}')
    if (directory/'result-before-tpm.json').exists() or (directory/'result.json').exists():
        return None, 'Finishing boot session…'
    if (directory/match[2]).exists():
        return None, 'Waiting for Windows…'
    network = NETWORK_LABEL[match['network']]
    if match['stage']:
        network += ' — ' + NETWORK_STAGE[match['stage']]
    text = ('Low host RAM — close unused apps to avoid a pause or stop.' if match['low_ram'] else
            f'Click, scroll, arrows, Tab or Enter  •  {network}  •  No sign-in')
    return (directory, match[1], match[2]), text


def submit(root, state, fields):
    # Include the boot directory in equality: two boots can have identical
    # first frames and both start at action-0001.json.
    if not state or current(root)[0] != state:
        return False
    directory, digest, name = state
    if hashlib.sha256((directory/'live.ppm').read_bytes()).hexdigest() != digest:
        return False
    value = dict(fields, hash=digest)
    if not validate_action(value, digest, 800, 600):
        return False
    with (directory/name).open('x') as out:
        json.dump(value, out)
    return True


def valid_ppm(data, digest):
    header = b'P6\n800 600\n255\n'
    return (len(data) == len(header) + 800 * 600 * 3 and data.startswith(header)
            and hashlib.sha256(data).hexdigest() == digest)


def show(root):
    import tkinter as tk

    window = tk.Tk()
    window.title('MORPH  |  Windows 11 ARM64  •  Setup')
    window.resizable(False, False)
    photo = tk.PhotoImage(width=800, height=600)
    displayed = None
    label = tk.Label(window, image=photo, bg='#17191d', bd=0, highlightthickness=0)
    label.pack()
    bar = tk.Frame(window)
    bar.pack(fill='x')
    message = tk.StringVar(value='Waiting for the guest…')
    tk.Label(bar, textvariable=message).pack(side='left', padx=9, pady=6)
    state = None

    def tick():
        nonlocal state, displayed
        try:
            new, text = current(root)
            if new != state:
                state = None
                if new:
                    if new[:2] != displayed:
                        data = (new[0]/'live.ppm').read_bytes()
                        if not valid_ppm(data, new[1]):
                            return
                        photo.configure(data=data, format='PPM')
                        displayed = new[:2]
                    state = new
            if message.get() != text:
                message.set(text)
        except (OSError, ValueError, tk.TclError):
            state = None
        finally:
            window.after(30, tick)

    def send(**fields):
        nonlocal state
        try:
            if state and submit(root, state, fields):
                state = None
                message.set('Waiting for Windows…')
        except OSError:
            message.set('Refreshing — try again.')

    keys = {'Return': 'ret', 'Tab': 'tab', 'space': 'spc', 'Escape': 'esc',
            'Left': 'left', 'Right': 'right', 'Up': 'up', 'Down': 'down'}
    label.bind('<Button-1>', lambda e: send(x=e.x, y=e.y))
    label.bind('<MouseWheel>', lambda e: send(x=e.x, y=e.y, wheel=-12 if e.delta > 0 else 12))
    window.bind('<KeyPress>', lambda e: send(key=keys[e.keysym]) if e.keysym in keys else None)
    tk.Button(bar, text='Stop VM', command=lambda: send(stop=True)).pack(side='right', padx=6)
    tick()
    window.mainloop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture_dir', type=Path, help='Initial capture directory with sibling .log')
    show(parser.parse_args().capture_dir.absolute())
