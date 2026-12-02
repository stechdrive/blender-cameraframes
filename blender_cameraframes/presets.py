# SPDX-License-Identifier: GPL-3.0-or-later
"""Small, validated data presets in Blender's persistent user directory."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import uuid
import bpy
from .translations import JA


BUILTINS = (
    ('A4_150', 'A4 Landscape / 150 dpi', dict(width=1754, height=1240, frame_width=1536,
                                 ratio_x=16, ratio_y=9, ppi=150, offset_x=0, offset_y=0)),
    ('A4_200', 'A4 Landscape / 200 dpi', dict(width=2338, height=1654, frame_width=2048,
                                 ratio_x=16, ratio_y=9, ppi=200, offset_x=0, offset_y=0)),
)
LIMITS = dict(width=(4, 30000), height=(4, 30000), frame_width=(1, 1e6),
              ratio_x=(.01, 1000), ratio_y=(.01, 1000), ppi=(1, 10000),
              offset_x=(-1e6, 1e6), offset_y=(-1e6, 1e6))
_state = None
_error = ''
_items = []
_user_items = []
_enum_numbers = {}
_enum_strings = {}
MAX_FILE_BYTES = 512 * 1024
RNA_RATIO_MIN = struct.unpack('=f', struct.pack('=f', .01))[0]
LOAD_ERROR = 'Could not load presets. The saved file has been kept unchanged'


def location():
    if __package__.startswith('bl_ext.'):
        directory = bpy.utils.extension_path_user(__package__)
    else:
        directory = bpy.utils.user_resource('CONFIG', path='camera_frames')
    if not directory:
        raise OSError('Could not locate the user settings directory')
    return Path(directory) / 'camera-presets.json'


def validate(values):
    if not isinstance(values, dict) or set(values) != set(LIMITS):
        raise ValueError('Invalid preset fields')
    result = {}
    for key, (low, high) in LIMITS.items():
        v = values[key]
        if key in {'ratio_x', 'ratio_y'} and v == RNA_RATIO_MIN:
            v = low
        if type(v) not in (int, float) or not low <= v <= high:
            raise ValueError('Preset values are out of range')
        if key in {'width', 'height'} and int(v) != v:
            raise ValueError('Use whole pixels for the paper dimensions')
        result[key] = int(v) if key in {'width', 'height'} else float(v)
    if any(abs(result[axis] / 2 + result[offset]) > 1e6
           for axis, offset in (('width', 'offset_x'), ('height', 'offset_y'))):
        raise ValueError('The FRAME center is out of range')
    return result


def rebuild_items():
    global _items, _user_items
    _items = [(key, name, '', i) for i, (key, name, _) in enumerate(BUILTINS)]
    _user_items = []
    for preset in _state['presets']:
        # Blender keeps the numeric selection and borrows the callback's strings.
        # Keep both valid until the operator classes have been unregistered.
        key = _enum_strings.setdefault(preset['id'], preset['id'])
        name = _enum_strings.setdefault(preset['name'], preset['name'])
        if key not in _enum_numbers:
            slots = (1 << 31) - len(BUILTINS)
            slot = int(key[5:], 16) % slots
            while slot + len(BUILTINS) in _enum_numbers.values():
                slot = (slot + 1) % slots
            _enum_numbers[key] = slot + len(BUILTINS)
        _user_items.append((key, name, '', _enum_numbers[key]))
    _items += _user_items


def default_state():
    return dict(version=1, presets=[], last=BUILTINS[0][0], values=dict(BUILTINS[0][2]))


def read_state(path):
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return default_state()
    try:
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError
        data = json.loads(raw.decode('utf-8'))
        if (not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1
                or not isinstance(data.get('presets'), list) or len(data['presets']) > 128):
            raise ValueError
        ids = {item[0] for item in BUILTINS}
        names = set()
        for p in data['presets']:
            if (not isinstance(p, dict) or set(p) != {'id', 'name', 'values'}
                    or not isinstance(p['id'], str) or not p['id'].startswith('USER_')
                    or len(p['id']) != 37 or p['id'] in ids
                    or not isinstance(p['name'], str) or not 1 <= len(p['name']) <= 64
                    or any(ord(c) < 32 for c in p['name']) or p['name'] in names):
                raise ValueError
            uuid.UUID(p['id'][5:])
            p['name'].encode('utf-8')
            p['values'] = validate(p['values'])
            ids.add(p['id'])
            names.add(p['name'])
        data['values'] = validate(data.get('values'))
        if not isinstance(data.get('last'), str) or data['last'] not in ids:
            raise ValueError
        return {key: data[key] for key in ('version', 'presets', 'last', 'values')}
    except (ValueError, RecursionError) as error:
        raise ValueError(LOAD_ERROR) from error


def refresh():
    global _state, _error
    try:
        state = read_state(location())
        _error = ''
    except (OSError, ValueError):
        state, _error = default_state(), LOAD_ERROR
    if state != _state:
        _state = state
        rebuild_items()


def register():
    refresh()


def unregister():
    global _state, _error
    _state = None
    _error = ''
    _items.clear(); _user_items.clear()
    _enum_numbers.clear()
    _enum_strings.clear()


def items(_self, _context):
    return _items


def user_items(_self, _context):
    return _user_items


def get(key):
    for identifier, _name, values in BUILTINS:
        if key == identifier:
            return dict(values)
    for preset in _state['presets']:
        if preset['id'] == key:
            return dict(preset['values'])
    raise ValueError('The selected preset no longer exists')


def write(path, state):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.camera-presets-', suffix='.json', delete=False) as f:
            temporary = Path(f.name)
            json.dump(state, f, ensure_ascii=False, allow_nan=False, indent=2)
            f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


@contextmanager
def locked_store(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep a separate lock file: replacing the JSON changes its inode.
    # Closing the handle also releases the OS lock if Blender exits.
    with path.with_suffix('.lock').open('a+b') as lock:
        lock.seek(0)
        deadline = time.monotonic() + 2
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise ValueError('Presets are in use by another Blender instance. Try again') from error
                time.sleep(.025)
        yield


@contextmanager
def edit_state():
    global _state, _error
    path = location()
    with locked_store(path):
        try:
            state = read_state(path)
        except (ValueError, OSError):
            _error = LOAD_ERROR
            raise
        _error = ''
        if _state != state:
            _state = state
            rebuild_items()
        # The mutation replaces list entries or top-level fields only.
        edited = dict(state, presets=list(state['presets']))
        yield edited
        if edited != state:
            write(path, edited)
            _state = edited
            rebuild_items()


def remember(key, values):
    values = validate(values)
    with edit_state() as state:
        get(key)
        state.update(last=key, values=values)


def save(name, values):
    name = name.strip()
    if not name or len(name) > 64 or any(ord(c) < 32 for c in name):
        raise ValueError('Use a name of 1 to 64 characters')
    key = 'USER_' + uuid.uuid4().hex
    values = validate(values)
    with edit_state() as state:
        if any(name == p['name'] for p in state['presets']) or any(name in (p[1], JA[p[1]]) for p in BUILTINS):
            raise ValueError('A preset with this name already exists. Choose another name')
        if len(state['presets']) >= 128:
            raise ValueError('You can save up to 128 user presets')
        state['presets'].append(dict(id=key, name=name, values=values))
        state.update(last=key, values=values)
    return key


def remove(key):
    with edit_state() as state:
        if not any(p['id'] == key for p in state['presets']):
            raise ValueError('The user preset to remove does not exist')
        state['presets'] = [p for p in state['presets'] if p['id'] != key]
        if state['last'] == key:
            state.update(last=BUILTINS[0][0], values=dict(BUILTINS[0][2]))
