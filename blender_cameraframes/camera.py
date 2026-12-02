# SPDX-License-Identifier: GPL-3.0-or-later
"""Camera settings and event-driven selection; no polling or render callbacks."""
import math
import uuid
import bpy
from bpy.app.handlers import persistent
from . import frames, geometry

PROJECTION = ('type', 'lens', 'sensor_fit', 'sensor_width', 'sensor_height', 'shift_x', 'shift_y', 'ortho_scale')
RENDER = ('resolution_x', 'resolution_y', 'resolution_percentage', 'pixel_aspect_x', 'pixel_aspect_y')
PAPER_RENDER = ('resolution_x', 'resolution_y', 'pixel_aspect_x', 'pixel_aspect_y')

_selection_owner = object()
_observed_windows = {}
_observed_cameras = {}
_synchronizing = False


def registered_index(scene, obj):
    if obj and obj.type == 'CAMERA' and scene.objects.get(obj.name) == obj:
        return next((i for i, entry in enumerate(scene.cf_scene.cameras) if entry.camera == obj), -1)
    return -1


def select_object(view_layer, obj):
    """Select an available camera without changing visibility or collection exclusions."""
    if not obj or view_layer.objects.get(obj.name) != obj or obj.hide_select or obj.hide_get(view_layer=view_layer):
        return
    if view_layer.objects.active == obj and obj.select_get(view_layer=view_layer):
        return
    for selected in tuple(view_layer.objects):
        if selected.select_get(view_layer=view_layer):
            selected.select_set(False, view_layer=view_layer)
    obj.select_set(True, view_layer=view_layer)
    view_layer.objects.active = obj


def _pointer(value):
    return value.as_pointer() if value else 0


def _window_state(window):
    return (_pointer(window.scene), _pointer(window.view_layer), _pointer(window.view_layer.objects.active))


def remember_selection():
    _observed_windows.clear()
    _observed_cameras.clear()
    for window in bpy.context.window_manager.windows:
        _observed_windows[window.as_pointer()] = _window_state(window)
        _observed_cameras[window.scene.as_pointer()] = _pointer(window.scene.camera)


def activate(context, obj):
    """One camera identity in the sidebar, Outliner and scene camera."""
    context.scene.cf_scene.active_index = registered_index(context.scene, obj)
    if not synced(context.scene, obj):
        apply(context.scene, obj)
    select_object(context.view_layer, obj)
    remember_selection()


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'OUTLINER', 'PROPERTIES'}:
                area.tag_redraw()


def _follow(scene, obj, view_layer, *, from_selection):
    index = registered_index(scene, obj)
    changed = scene.cf_scene.active_index != index or scene.camera != obj
    scene.cf_scene.active_index = index
    if index >= 0 and changed and not synced(scene, obj):
        apply(scene, obj)
    if not from_selection:
        select_object(view_layer, obj)


def selection_changed(source='selection'):
    global _synchronizing
    if _synchronizing:
        return
    _synchronizing = True
    try:
        windows = tuple(bpy.context.window_manager.windows)
        # Resolve the event's current window first when windows share a scene.
        windows = sorted(windows, key=lambda window: window != bpy.context.window)
        changes = [(window,
                    _observed_cameras.get(window.scene.as_pointer()) != _pointer(window.scene.camera),
                    _observed_windows.get(window.as_pointer()) != _window_state(window)) for window in windows]
        handled = set()
        for window, scene_changed, object_changed in changes:
            scene, view_layer = window.scene, window.view_layer
            if (not object_changed and not scene_changed) or scene.as_pointer() in handled:
                continue
            obj = view_layer.objects.active
            if scene_changed and (source == 'camera' or not object_changed):
                _follow(scene, scene.camera, view_layer, from_selection=False)
            elif obj and obj.type == 'CAMERA':
                _follow(scene, obj, view_layer, from_selection=True)
            elif active(scene) is None:
                # Leaving an unregistered camera for a mesh restores the current scene camera's panel.
                _follow(scene, scene.camera, view_layer, from_selection=True)
            handled.add(scene.as_pointer())
        remember_selection()
        from . import operators
        operators.cancel_inactive_edits()
        if handled:
            _redraw()
    finally:
        _synchronizing = False


@persistent
def selection_after_undo(_unused):
    selection_changed()


@persistent
def subscribe_selection(_unused=None):
    bpy.msgbus.clear_by_owner(_selection_owner)
    for key, source in (((bpy.types.LayerObjects, 'active'), 'selection'),
                        ((bpy.types.Scene, 'camera'), 'camera'),
                        ((bpy.types.Window, 'scene'), 'selection'),
                        ((bpy.types.Window, 'view_layer'), 'selection')):
        bpy.msgbus.subscribe_rna(key=key, owner=_selection_owner, args=(source,),
                                notify=selection_changed, options={'PERSISTENT'})
    # Loading/enabling preserves the saved render settings. Only a later switch applies another camera's settings.
    for window in bpy.context.window_manager.windows:
        scene = window.scene
        selected = window.view_layer.objects.active
        if selected and selected.type == 'CAMERA' and registered_index(scene, selected) < 0:
            scene.cf_scene.active_index = -1
        else:
            scene.cf_scene.active_index = registered_index(scene, scene.camera)
    remember_selection()


def register():
    if bpy.app.background:
        return
    subscribe_selection()
    bpy.app.handlers.load_post.append(subscribe_selection)
    bpy.app.handlers.undo_post.append(selection_after_undo)
    bpy.app.handlers.redo_post.append(selection_after_undo)


def unregister():
    bpy.msgbus.clear_by_owner(_selection_owner)
    for handlers, callback in ((bpy.app.handlers.load_post, subscribe_selection),
                               (bpy.app.handlers.undo_post, selection_after_undo),
                               (bpy.app.handlers.redo_post, selection_after_undo)):
        if callback in handlers:
            handlers.remove(callback)
    _observed_windows.clear()
    _observed_cameras.clear()


def dump(group):
    out = {}
    for prop in group.bl_rna.properties:
        name = prop.identifier
        if name == 'rna_type' or prop.is_skip_save:
            continue
        value = getattr(group, name)
        if prop.type == 'COLLECTION':
            if name == 'frames':
                geometry.check_frame_count(value)
            out[name] = [dump(item) for item in value]
        elif prop.type != 'POINTER':
            out[name] = list(value) if getattr(prop, 'is_array', False) else value
    return out


def load(group, values):
    for name, value in values.items():
        prop = group.bl_rna.properties.get(name)
        if not prop or name == 'rna_type' or prop.is_skip_save:
            continue
        if prop.type == 'COLLECTION':
            items = getattr(group, name)
            items.clear()
            for data in value:
                load(items.add(), data)
        elif name in {'frame_index', 'selected'}:
            # Restore a selection snapshot without invoking a new UI selection.
            group[name] = value
        elif prop.type != 'POINTER':
            setattr(group, name, value)


def active(scene):
    state = scene.cf_scene
    if 0 <= state.active_index < len(state.cameras):
        obj = state.cameras[state.active_index].camera
        if obj and obj.type == 'CAMERA' and scene.objects.get(obj.name) == obj:
            return obj
    return None


def dialog_target(scene, obj):
    """Compare live IDs at confirmation without retaining pointers to deleted data."""
    if obj is None:
        return None
    return (scene.session_uid, obj.session_uid, obj.data.session_uid, obj.cf_camera.uid,
            scene.camera.session_uid if scene.camera else None)


def shared_between_scenes(obj):
    """Check collection membership once per call, including excluded collections."""
    if len(bpy.data.scenes) < 2:
        return False
    direct = {}
    matches = 0
    for scene in bpy.data.scenes:
        pending, seen = [scene.collection], set()
        while pending:
            collection = pending.pop()
            if collection in seen:
                continue
            seen.add(collection)
            if collection not in direct:
                # The native ID-reference check avoids RNA iteration through
                # unrelated objects. Verify membership if a reference exists:
                # an object-valued custom property is not a collection member.
                direct[collection] = bool(collection.user_of_id(obj) and
                                          collection.objects.get(obj.name) == obj)
            if direct[collection]:
                matches += 1
                break
            pending.extend(collection.children)
        if matches > 1:
            return True
    return False


def check_camera(obj):
    if not obj or obj.type != 'CAMERA':
        raise ValueError('Select a camera object')
    if obj.library or obj.override_library or obj.data.library or obj.data.override_library:
        raise ValueError('Use a local camera; linked cameras and library overrides are not supported')
    if shared_between_scenes(obj):
        raise ValueError('This camera is shared by multiple scenes. Duplicate the object first')
    if obj.data.type not in {'PERSP', 'ORTHO'}:
        raise ValueError('Use a perspective or orthographic camera')


def check_resize(scene, obj):
    check_camera(obj)
    geometry.check_frame_count(obj.cf_camera.frames)
    if obj.data.users > 1:
        raise ValueError('Camera data is shared. Remove and re-register this camera to make it independent')
    if obj.data.animation_data:
        raise ValueError('Camera data is animated. Resizing the paper requires static projection settings')
    if not synced(scene, obj):
        raise ValueError('Paper and output settings differ. Use Apply Paper Size to Output first')


def synced(scene, obj):
    s, r = obj.cf_camera, scene.render
    return (scene.camera == obj and r.resolution_x == s.width and r.resolution_y == s.height and
            abs(r.pixel_aspect_x - s.aspect_x) < 1e-6 and
            abs(r.pixel_aspect_y - s.aspect_y) < 1e-6)


def apply(scene, obj):
    s, r = obj.cf_camera, scene.render
    scene.camera = obj
    r.resolution_x, r.resolution_y = s.width, s.height
    r.pixel_aspect_x, r.pixel_aspect_y = s.aspect_x, s.aspect_y


def output_size(scene, obj):
    """Use Blender's scene-wide output scale without a second stored value."""
    s = obj.cf_camera
    percentage = scene.render.resolution_percentage
    return s.width * percentage // 100, s.height * percentage // 100


def projection(obj):
    return {key: getattr(obj.data, key) for key in PROJECTION}


def bounds(scene, obj):
    points = obj.data.view_frame(scene=scene)
    if obj.data.type == 'PERSP':
        if any(p.z == 0 or not math.isfinite(p.z) for p in points):
            raise ValueError('Camera projection has no usable width or height')
        points = [p / -p.z for p in points]
    if not all(math.isfinite(p.x) and math.isfinite(p.y) for p in points):
        raise ValueError('Camera projection has no usable width or height')
    l, r = min(p.x for p in points), max(p.x for p in points)
    b, t = min(p.y for p in points), max(p.y for p in points)
    if r <= l or t <= b:
        raise ValueError('Camera projection has no usable width or height')
    return l, r, b, t


def check_frame_focal(scene, obj):
    check_camera(obj)
    if obj.data.type != 'PERSP':
        raise ValueError('Use a perspective camera to set a 35mm equivalent focal length')
    if obj.data.users > 1:
        raise ValueError('Camera data is shared. Remove and re-register this camera to make it independent')
    if obj.data.animation_data:
        raise ValueError('Camera data has animation or drivers. Use a camera with static projection settings')
    if not synced(scene, obj):
        raise ValueError('Paper and output settings differ. Use Apply Paper Size to Output first')
    s = obj.cf_camera
    if not s.frames:
        raise ValueError('Add a shooting FRAME first')
    if len(frames.selected_indices(s)) != 1:
        raise ValueError('Select exactly one FRAME as the field-of-view reference')


def frame_lens_values(scene, obj):
    from . import geometry
    s = obj.cf_camera
    frame = frames.active(s)
    if frame is None:
        raise ValueError('Select a FRAME as the field-of-view reference')
    return geometry.frame_lens(frame, s.ratio_x / s.ratio_y, bounds(scene, obj),
                               s.width, s.height, s.frame_lens_axis, s.lens_reference)


def set_frame_angle(scene, obj, target, *, clamp=False):
    """Convert the selected angle into a lens scale, independently of the mm basis."""
    check_frame_focal(scene, obj)
    if not math.isfinite(target) or not 0 < target < 180:
        raise ValueError('Field of view must be greater than 0 and less than 180 degrees')
    focal, angle = frame_lens_values(scene, obj)
    target_focal = focal * math.tan(math.radians(angle) / 2) / math.tan(math.radians(target) / 2)
    return _set_frame_focal(scene, obj, target_focal, clamp=clamp)


def set_frame_focal(scene, obj, target, *, clamp=False):
    """Change the actual lens through the FRAME's mm reference, regardless of FOV axis."""
    check_frame_focal(scene, obj)
    return _set_frame_focal(scene, obj, target, clamp=clamp)


def _set_frame_focal(scene, obj, target, *, clamp):
    if not math.isfinite(target) or target <= 0:
        raise ValueError('Equivalent focal length must be positive')
    current = frame_lens_values(scene, obj)[0]
    if not math.isfinite(current) or current <= 0:
        raise ValueError('Could not calculate the FRAME field of view')
    old = obj.data.lens
    value = old * target / current
    prop = obj.data.bl_rna.properties['lens']
    if clamp and math.isfinite(value):
        value = max(prop.hard_min, min(prop.hard_max, value))
        target = current * value / old
    if not math.isfinite(value) or not prop.hard_min <= value <= prop.hard_max:
        raise ValueError("The requested focal length is outside Blender's supported range")
    if value == old:
        return old
    try:
        obj.data.lens = value
        actual = frame_lens_values(scene, obj)[0]
        if not math.isfinite(actual) or abs(actual - target) > max(1e-4, target * 1e-5):
            raise ValueError('Could not reach the requested value. Check the camera settings')
    except Exception:
        obj.data.lens = old
        raise
    return obj.data.lens


def snapshot(scene, obj):
    return {'settings': dump(obj.cf_camera), 'projection': projection(obj),
            'render': {key: getattr(scene.render, key) for key in RENDER}}


def restore(scene, obj, state):
    load(obj.cf_camera, state['settings'])
    for key, value in state['projection'].items():
        setattr(obj.data, key, value)
    for key, value in state['render'].items():
        setattr(scene.render, key, value)


def register_camera(scene, obj):
    check_camera(obj)
    entries = scene.cf_scene.cameras
    for i, entry in enumerate(entries):
        if entry.camera == obj:
            scene.cf_scene.active_index = i
            apply(scene, obj)
            return obj
    s, r = obj.cf_camera, scene.render
    if not s.uid and not (4 <= r.resolution_x <= 30000 and 4 <= r.resolution_y <= 30000):
        raise ValueError('Paper dimensions must be between 4 and 30000 pixels')
    if obj.data.users > 1:
        obj.data = obj.data.copy()
    # Native duplicates retain settings, but must receive a fresh identity.
    copied = bool(s.uid) and any(o != obj and o.type == 'CAMERA' and o.cf_camera.uid == s.uid for o in bpy.data.objects)
    if not s.uid:
        s.next_frame_color = 1
        s.width, s.height = r.resolution_x, r.resolution_y
        s.aspect_x, s.aspect_y = r.pixel_aspect_x, r.pixel_aspect_y
        f = s.frames.add()
        f.name, f.x, f.y = 'FRAME A', s.width / 2, s.height / 2
        f.width, f.selected = min(s.width * 0.8, s.height * 0.8 * 16 / 9), True
    if not s.uid or copied:
        s.uid = uuid.uuid4().hex
        s.origin = (0, 0)
    entries.add().camera = obj
    scene.cf_scene.active_index = len(entries) - 1
    apply(scene, obj)
    return obj


def copy_actions(owner, created):
    anim = owner.animation_data
    if not anim:
        return
    copies = {}
    def independent(action):
        if action not in copies:
            copies[action] = action.copy()
            created.append(copies[action])
        return copies[action]
    if anim.action:
        slot = anim.action_slot.identifier if anim.action_slot else None
        anim.action = independent(anim.action)
        if slot:
            anim.action_slot = anim.action.slots.get(slot)
    def copy_strips(strips):
        for strip in strips:
            if strip.type == 'META':
                copy_strips(strip.strips)
            if strip.type == 'CLIP' and strip.action:
                slot = strip.action_slot.identifier if strip.action_slot else None
                strip.action = independent(strip.action)
                if slot:
                    strip.action_slot = strip.action.slots.get(slot)
    for track in anim.nla_tracks:
        copy_strips(track.strips)


def duplicate(scene, obj):
    check_camera(obj)
    geometry.check_frame_count(obj.cf_camera.frames)
    previous_camera, previous_index = scene.camera, scene.cf_scene.active_index
    previous_render = {key: getattr(scene.render, key) for key in RENDER}
    copied = obj.copy()
    data, actions, entry_added = None, [], False
    try:
        data = obj.data.copy()
        copied.data = data
        copied.name = obj.name + ' Copy'
        load(copied.cf_camera, dump(obj.cf_camera))
        copied.cf_camera.uid = uuid.uuid4().hex
        copy_actions(copied, actions)
        copy_actions(data, actions)
        copied.cf_camera.origin = (0, 0)
        scene.collection.objects.link(copied)
        scene.cf_scene.cameras.add().camera = copied
        entry_added = True
        scene.cf_scene.active_index = len(scene.cf_scene.cameras) - 1
        apply(scene, copied)
    except Exception:
        if entry_added:
            scene.cf_scene.cameras.remove(len(scene.cf_scene.cameras) - 1)
        scene.cf_scene.active_index, scene.camera = previous_index, previous_camera
        for key, value in previous_render.items():
            setattr(scene.render, key, value)
        bpy.data.objects.remove(copied, do_unlink=True)
        if data and data.users == 0:
            bpy.data.cameras.remove(data)
        for action in actions:
            if action.users == 0:
                bpy.data.actions.remove(action)
        raise
    return copied


def resize(scene, obj, width, height):
    """Translation in pixel space, preserving ray direction per original pixel."""
    check_resize(scene, obj)
    if not (4 <= width <= 30000 and 4 <= height <= 30000):
        raise ValueError('Supported paper dimensions are 4 to 30000 pixels')
    s, data = obj.cf_camera, obj.data
    l, r, b, t = bounds(scene, obj)
    ax, ay = int(s.paper_anchor) % 3 / 2, int(s.paper_anchor) // 3 / 2
    left, top = round((width - s.width) * ax), round((height - s.height) * ay)
    dx, dy = (r - l) / s.width, (t - b) / s.height
    l, r = l - left * dx, r + (width - s.width - left) * dx
    b, t = b - (height - s.height - top) * dy, t + top * dy
    span = r - l
    if span <= 0 or t <= b:
        raise ValueError('Camera projection has no usable width or height')
    values = {'sensor_fit': 'HORIZONTAL', 'shift_x': (l + r) / (2 * span), 'shift_y': (b + t) / (2 * span)}
    values['sensor_width' if data.type == 'PERSP' else 'ortho_scale'] = data.lens * span if data.type == 'PERSP' else span
    for key, value in values.items():
        prop = data.bl_rna.properties[key]
        if isinstance(value, (int, float)) and (not math.isfinite(value) or not prop.hard_min <= value <= prop.hard_max):
            raise ValueError('Camera projection limit reached. Reduce the paper dimensions')
    for frame in s.frames:
        if not (-1000000 <= frame.x + left <= 1000000 and -1000000 <= frame.y + top <= 1000000):
            raise ValueError('FRAME coordinate limit reached')
    for key, value in values.items():
        setattr(data, key, value)
    for frame in s.frames:
        frame.x += left
        frame.y += top
    s.origin = (s.origin[0] + left, s.origin[1] + top)
    s.width, s.height = width, height
    apply(scene, obj)
    return left, top


def horizon_normal(obj):
    """Horizontal-plane covector in Blender's scale-normalized camera basis.

    A quaternion would discard the shear inherited from a scaled parent.
    Dotting world up with each normalized basis column preserves that shear.
    Translation does not affect a vanishing line.
    """
    matrix = obj.matrix_world.to_3x3().normalized()
    determinant = matrix.determinant()
    if not math.isfinite(determinant) or abs(determinant) < 1e-12:
        return None
    return tuple(matrix[2])


def auxiliary(scene, obj, *, include_axis=True, include_horizon=True):
    s = obj.cf_camera
    if not (include_axis or include_horizon):
        return None, None
    l, r, b, t = bounds(scene, obj)
    axis = (-l / (r - l) * s.width, t / (t - b) * s.height) if include_axis else None
    horizon = None
    up = horizon_normal(obj) if include_horizon and obj.data.type == 'PERSP' else None
    if up is not None:
        # dot(world_up, camera_basis @ ray) == 0 at infinity.
        nx, ny, nz = up
        aa, bb, cc = nx * (r - l) / s.width, -ny * (t - b) / s.height, nx * l + ny * t - nz
        norm = math.hypot(aa, bb)
        if norm < 1e-15:
            return axis, None
        aa, bb, cc = aa / norm, bb / norm, cc / norm
        hits = []
        if abs(bb) > 1e-10:
            hits += [(x, -(aa * x + cc) / bb) for x in (0, s.width)]
        if abs(aa) > 1e-10:
            hits += [(-(bb * y + cc) / aa, y) for y in (0, s.height)]
        hits = [p for p in hits if -1e-5 <= p[0] <= s.width + 1e-5 and -1e-5 <= p[1] <= s.height + 1e-5]
        if len(hits) >= 2:
            horizon = max(((a, b) for a in hits for b in hits), key=lambda pair: math.dist(*pair))
    return axis, horizon


def export_auxiliary(scene, obj):
    """Evaluate requested auxiliary guides and explain any omitted layer.

    Display toggles deliberately do not participate in export selection.
    """
    s = obj.cf_camera
    if not (s.export_axis or s.export_horizon):
        return None, None, []
    try:
        axis, horizon = auxiliary(scene, obj, include_axis=s.export_axis, include_horizon=s.export_horizon)
    except ValueError:
        return None, None, ['Auxiliary guides omitted because the camera projection has no usable width or height']
    omitted = []
    if s.export_axis and not (0 <= axis[0] <= s.width and 0 <= axis[1] <= s.height):
        omitted.append('Optical axis omitted: outside the paper')
    if s.export_horizon:
        if obj.data.type != 'PERSP':
            omitted.append('Eye level omitted: orthographic camera')
        elif horizon_normal(obj) is None:
            omitted.append('Eye level omitted: degenerate camera transform')
        elif horizon is None:
            omitted.append('Eye level omitted: outside the paper')
    return axis, horizon, omitted
