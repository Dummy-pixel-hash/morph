"""Local 800x600 lab viewer. Follows the controller's verified cold restarts."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re

from system_boot_lab import validate_action


FRAME = re.compile(r'frame 800x600 ([0-9a-f]{64}) next=(action-\d{4,}\.json)(?: boot=([1-3]))?')


def current(root):
    """Read only the current controller announcement, never search for a VM."""
    with root.with_suffix('.log').open('rb') as stream:
        stream.seek(max(0, stream.seek(0, 2) - 1024))
        tail = stream.read()
    if not tail.endswith(b'\n'):
        return None, 'Waiting for Windows…'
    last = tail.splitlines()[-1].decode(errors='replace')
    if last.startswith('Session ended:') or (last.startswith('{"reason":') and (root/'result.json').exists()):
        return None, 'VM stopped. This is the last captured screen.'
    if last.startswith(('RuntimeError:', 'ValueError:', 'OSError:', 'Session failed')):
        return None, 'Session failed. Check the controller log.'
    match = FRAME.fullmatch(last)
    if not match:
        return None, 'Checking restart…' if (root/'result.json').exists() else 'Waiting for Windows…'
    directory = root.with_name(f'{root.name}-restart-{match[3]}') if match[3] else root
    if (directory/'result-before-tpm.json').exists() or (directory/'result.json').exists():
        return None, 'Finishing boot session…'
    if (directory/match[2]).exists():
        return None, 'Waiting for Windows…'
    return (directory, match[1], match[2]), 'Click, scroll, arrows, Tab or Enter  •  Offline setup  •  No sign-in'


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


def show(root):
    import tkinter as tk
    from PIL import Image, ImageTk

    window = tk.Tk()
    window.title('MORPH  |  Windows 11 ARM64  •  Offline setup')
    window.resizable(False, False)
    photo = ImageTk.PhotoImage(Image.new('RGB', (800, 600), '#17191d'))
    label = tk.Label(window, image=photo, bd=0, highlightthickness=0)
    label.pack()
    bar = tk.Frame(window)
    bar.pack(fill='x')
    message = tk.StringVar(value='Waiting for the guest…')
    tk.Label(bar, textvariable=message).pack(side='left', padx=9, pady=6)
    state = None

    def tick():
        nonlocal state, photo
        try:
            new, text = current(root)
            if new != state:
                state = None
                if new:
                    data = (new[0]/'live.ppm').read_bytes()
                    if hashlib.sha256(data).hexdigest() != new[1]:
                        return
                    with Image.open(io.BytesIO(data)) as image:
                        if image.size != (800, 600):
                            return
                        photo = ImageTk.PhotoImage(image.convert('RGB'))
                    label.configure(image=photo)
                    state = new
            message.set(text)
        except (OSError, ValueError):
            state = None
        finally:
            window.after(100, tick)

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
