"""Closed V2 manager protocol. Saved preferences are hints, never launch consent."""
from dataclasses import dataclass
import os
import re
import uuid

import lab_prerequisites as inputs
from engine_transition import pin, require
from enroll_lab_keys import CODE

# The installed CODE pin is the original three-mode RAMFB build. Do not infer
# support for a wide table from the viewer, a saved choice or a firmware path.
MODES = ('default', '640x480', '800x600', '1024x768')
WIDE_MODES = MODES + ('1280x720', '1280x800', '1600x900', '1920x1080')
# No wide image has passed hardware qualification. This list grants no new
# firmware trust: the controller still requires its independent CODE pin.
QUALIFIED_SELECTORS = frozenset()


def direct_selector():
    return CODE in QUALIFIED_SELECTORS

@dataclass(frozen=True)
class Selection:
    mode: str = 'default'
    internet: bool = False
    clipboard: bool = False
    remember: bool = False

    def fields(self):
        return [self.mode, str(int(self.internet)), str(int(self.clipboard))]


def direct_clipboard(profile):
    return profile.schema == 'MORPH-DESKTOP-3'


def capabilities(profile):
    net = '1' if profile.network_capability == 'ncm' else '0'
    if direct_clipboard(profile):
        require(profile.clipboard_helper_pin != 'off', 'Direct sharing requires a pinned helper')
        return net + 'd'
    return net + ('1' if profile.clipboard_helper_pin != 'off' else '0')


def validate(profile, mode, internet, clipboard, remember):
    modes = WIDE_MODES if direct_selector() else MODES
    require(mode in modes and internet in ('0', '1') and clipboard in ('0', '1')
            and remember in ('0', '1'), 'Unsupported desktop choice')
    net, clip = capabilities(profile)
    require((internet == '0' or net == '1') and (clipboard == '0' or clip in ('1', 'd')),
            'Desktop choice not available')
    return Selection(mode, internet == '1', clipboard == '1', remember == '1')


def response(profile, raw):
    # One line from the pinned manager. No whitespace normalization or V1 fallback.
    prefix = b'MORPH_START_V3' if direct_clipboard(profile) else b'MORPH_START_V2'
    match = re.fullmatch(prefix + rb' ([a-z0-9-]+) ([a-z0-9]+) ([01]) ([01]) ([01])\r?\n', raw)
    require(match and match[1] == profile.vm.encode('ascii'), 'Unexpected manager response')
    return validate(profile, *(part.decode('ascii') for part in match.groups()[1:]))


def preference_path(args):
    # The profile pin includes the exact VM, component pins and receipt. A new
    # profile starts fresh, even if a previous VM used the same display name.
    return inputs.local(args.profile).with_name('morph-' + pin(args.profile_pin) + '.prefs')


def saved(profile, path):
    try:
        source = inputs.local(path)
    except FileNotFoundError:
        return Selection()
    with source.open('rb') as stream:
        raw = stream.read(65)
    match = re.fullmatch(rb'MORPH_PREFS_V1 ([a-z0-9]+) ([01]) ([01])\n', raw)
    require(match, 'Invalid desktop preferences')
    return validate(profile, *(part.decode('ascii') for part in match.groups()), '0')


def store(profile, path, choice):
    # Do not touch an unrecognized file or a redirected path. Clearing saved
    # hints writes the neutral record rather than deleting a user file.
    previous = saved(profile, path)
    values = choice.fields() if choice.remember else Selection().fields()
    if values == previous.fields():
        return
    temporary = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('xb') as stream:
        stream.write(('MORPH_PREFS_V1 ' + ' '.join(values) + '\n').encode('ascii'))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
