"""Drag-and-drop helpers for Unfold: XDS, KDE/Ark D-Bus extraction, URI lists, and safe staging moves."""
import errno
import itertools
import os
import shutil
import stat
import sys
import tempfile
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11
    from Xlib import X, display as xlib_display
except (ImportError, ValueError):
    GdkX11 = None
    X = None
    xlib_display = None

from unfold import sevenzip

TARGET_XDS, TARGET_URI_LIST, TARGET_ARK_SERVICE, TARGET_ARK_PATH = 0, 1, 2, 3

MAX_DRAG_CACHE_ENTRIES = 3
MAX_DRAG_CACHE_BYTES = 256 * 1024 * 1024

XDS_MIME = "XdndDirectSave0"
URI_LIST_MIME = "text/uri-list"
ARK_SERVICE_MIME = "application/x-kde-ark-dndextract-service"
ARK_PATH_MIME = "application/x-kde-ark-dndextract-path"
ARK_DBUS_INTERFACE = "org.kde.ark.DndExtract"
ARK_DBUS_XML = """
<node>
  <interface name="org.kde.ark.DndExtract">
    <method name="extractSelectedFilesTo">
      <arg direction="in" type="s" name="path" />
    </method>
  </interface>
</node>
"""

_ark_object_ids = itertools.count(1)
_debug_start = time.monotonic()


def dnd_log(event, **fields):
    """Logs DnD protocol and timing details to stderr when UNFOLD_DND_DEBUG=1."""
    if os.environ.get("UNFOLD_DND_DEBUG") != "1":
        return
    elapsed_ms = (time.monotonic() - _debug_start) * 1000.0
    details = " ".join(f"{k}={v!r}" for k, v in fields.items())
    line = f"[unfold-dnd] {elapsed_ms:8.1f}ms {event}"
    if details:
        line += " " + details
    print(line, file=sys.stderr, flush=True)


def is_xds_supported(display):
    """Returns True when GdkX11 and python-xlib are available and the display is X11."""
    return GdkX11 is not None and xlib_display is not None and isinstance(display, GdkX11.X11Display)


def build_drag_targets(xds_enabled=False, ark_enabled=False):
    """Builds the drag target list in preference order: XDS, KDE/Ark D-Bus, then text/uri-list."""
    entries = []
    if xds_enabled:
        entries.append(Gtk.TargetEntry.new(XDS_MIME, 0, TARGET_XDS))
    if ark_enabled:
        entries.append(Gtk.TargetEntry.new(ARK_SERVICE_MIME, 0, TARGET_ARK_SERVICE))
        entries.append(Gtk.TargetEntry.new(ARK_PATH_MIME, 0, TARGET_ARK_PATH))
    entries.append(Gtk.TargetEntry.new(URI_LIST_MIME, 0, TARGET_URI_LIST))
    return Gtk.TargetList.new(entries)


def normalize_drop_dir(raw_path):
    """Converts a local path or file:// URI into an existing directory path, or None if invalid."""
    if not raw_path:
        return None
    if raw_path.startswith("file://"):
        path = Gio.File.new_for_uri(raw_path).get_path()
    else:
        path = raw_path
    return path if path and os.path.isdir(path) else None


def get_drag_selection(archive_entries, paths):
    """Returns None if all archive entries are covered by paths, otherwise a copy of paths."""
    if set(archive_entries).issubset(paths):
        return None
    return set(paths)


def get_drop_conflicts(archive, selection, dest_dir, base_folder):
    """Returns covered non-directory entry paths that already exist in dest_dir.
    Directory-vs-file mismatches are refused safely in move_extracted rather than overwritten."""
    prefix = base_folder + "/" if base_folder else ""
    conflicts = []
    for entry in archive.get_covered(selection):
        if entry.is_dir:
            continue
        rel = entry.path[len(prefix):] if prefix and entry.path.startswith(prefix) else entry.path
        if os.path.lexists(os.path.join(dest_dir, rel)):
            conflicts.append(entry.path)
    return conflicts


def move_extracted(src, dst, overwrite, errors=None):
    """Moves an extracted file or folder from staging into dst, honoring overwrite for conflicts.
    Refuses directory-vs-non-directory mismatches instead of recursively deleting existing folders."""
    if not os.path.lexists(dst):
        os.replace(src, dst)
        return
    src_is_dir = os.path.isdir(src) and not os.path.islink(src)
    dst_is_dir = os.path.isdir(dst) and not os.path.islink(dst)
    if src_is_dir and dst_is_dir:
        for name in os.listdir(src):
            move_extracted(os.path.join(src, name), os.path.join(dst, name), overwrite, errors)
        return
    if not overwrite:
        return
    if src_is_dir != dst_is_dir:
        code = errno.EISDIR if dst_is_dir else errno.ENOTDIR
        error = OSError(code, os.strerror(code), dst)
        if errors is not None:
            errors.append(str(error))
            return
        raise error
    os.replace(src, dst)


def copy_extracted(src, dst, overwrite, errors=None, cancelled=None):
    """Copies an extracted file, symlink, or folder from staging into dst, honoring overwrite.
    Refuses directory-vs-non-directory mismatches instead of recursively deleting existing folders."""
    if cancelled and cancelled():
        raise sevenzip.Cancelled()
    src_is_dir = os.path.isdir(src) and not os.path.islink(src)
    dst_exists = os.path.lexists(dst)
    if dst_exists:
        dst_is_dir = os.path.isdir(dst) and not os.path.islink(dst)
        if not (src_is_dir and dst_is_dir):
            if not overwrite:
                return
            if src_is_dir != dst_is_dir:
                code = errno.EISDIR if dst_is_dir else errno.ENOTDIR
                error = OSError(code, os.strerror(code), dst)
                if errors is not None:
                    errors.append(str(error))
                    return
                raise error
    if src_is_dir:
        if not dst_exists:
            os.makedirs(dst, exist_ok=True)
        for name in os.listdir(src):
            copy_extracted(os.path.join(src, name), os.path.join(dst, name),
                           overwrite, errors, cancelled)
        return
    if os.path.islink(src):
        target = os.readlink(src)
        if dst_exists:
            os.unlink(dst)
        os.symlink(target, dst)
        return
    if not dst_exists:
        shutil.copy2(src, dst)
        return
    parent = os.path.dirname(dst) or "."
    fd, tmp = tempfile.mkstemp(prefix=".unfold-copy-", dir=parent)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def get_staged_size(path):
    """Returns total regular-file bytes under path without following symlinks."""
    total = 0
    for root, _dirs, names in os.walk(path, followlinks=False):
        for name in names:
            full = os.path.join(root, name)
            try:
                info = os.lstat(full)
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
            except OSError:
                pass
    return total


def paths_to_uris(staging_dir, paths):
    """Converts existing extracted paths under staging_dir into sorted file:// URIs."""
    uris = []
    for path in sorted(paths):
        full_path = os.path.join(staging_dir, path)
        if os.path.lexists(full_path):
            uris.append(Gio.File.new_for_path(full_path).get_uri())
    return uris


def format_move_errors(errors):
    """Formats collected move errors using sevenzip's bounded error formatter."""
    return sevenzip.format_error_lines(errors)


class XdsHelper:
    """Reads and writes the XdndDirectSave0 property on an X11 drag source window."""

    def __init__(self, display):
        self.display = display
        self._xlib_display = None

    @property
    def supported(self):
        return is_xds_supported(self.display)

    def _get_display(self):
        if self._xlib_display is None:
            self._xlib_display = xlib_display.Display()
        return self._xlib_display

    def close(self):
        """Closes the cached X11 connection if open."""
        if self._xlib_display is not None:
            try:
                self._xlib_display.close()
            except Exception:
                pass
            self._xlib_display = None

    def _with_window(self, gdk_window, callback):
        if not gdk_window or not self.supported:
            return None
        for attempt in range(2):
            try:
                dpy = self._get_display()
                win = dpy.create_resource_object("window", GdkX11.X11Window.get_xid(gdk_window))
                prop = dpy.intern_atom(XDS_MIME)
                mime = dpy.intern_atom("text/plain")
                result = callback(win, prop, mime)
                dpy.sync()
                return result
            except Exception:
                self.close()
                if attempt == 1:
                    return None
        return None

    def set_filename(self, gdk_window, name):
        """Advertises the suggested filename for XdndDirectSave0."""
        encoded = name.encode("utf-8")
        self._with_window(gdk_window, lambda win, prop, mime: win.change_property(prop, mime, 8, encoded))

    def get_destination_dir(self, gdk_window):
        """Reads the target URI written by the file manager and returns its parent directory."""
        def read(win, prop, _mime):
            data = win.get_full_property(prop, X.AnyPropertyType)
            if not data:
                return None
            raw = data.value
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw).decode("utf-8", errors="replace").rstrip("\x00")
            return str(raw).rstrip("\x00")

        uri = self._with_window(gdk_window, read)
        if not uri:
            return None
        path = Gio.File.new_for_uri(uri).get_path()
        return os.path.dirname(path) if path else None


class ArkDndService:
    """Exposes org.kde.ark.DndExtract on the session bus for Dolphin and Plasma Desktop drops."""

    def __init__(self, on_extract):
        self.on_extract = on_extract
        self.connection = None
        self.registration_id = 0
        self.service_name = None
        self.object_path = None

    @property
    def active(self):
        return self.registration_id != 0 and self.service_name is not None and self.object_path is not None

    def register(self):
        """Exports the D-Bus object on the session bus. Returns False cleanly if unavailable."""
        if self.active:
            return True
        try:
            connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            node_info = Gio.DBusNodeInfo.new_for_xml(ARK_DBUS_XML)
            iface_info = node_info.lookup_interface(ARK_DBUS_INTERFACE)
            object_path = "/org/x/unfold/DndExtract/%d" % next(_ark_object_ids)
            reg_id = connection.register_object(object_path, iface_info, self._on_method_call, None, None)
        except GLib.Error:
            return False
        if not reg_id:
            return False
        self.connection = connection
        self.registration_id = reg_id
        self.service_name = connection.get_unique_name()
        self.object_path = object_path
        return True

    def unregister(self):
        """Unexports the D-Bus object if registered."""
        if self.connection and self.registration_id:
            try:
                self.connection.unregister_object(self.registration_id)
            except GLib.Error:
                pass
        self.connection = None
        self.registration_id = 0
        self.service_name = None
        self.object_path = None

    def _on_method_call(self, _connection, _sender, _path, interface_name, method_name, parameters, invocation):
        if interface_name == ARK_DBUS_INTERFACE and method_name == "extractSelectedFilesTo":
            raw_path = parameters.unpack()[0]
            dest_dir = normalize_drop_dir(raw_path)
            dnd_log("ark_dbus_call", raw_path=raw_path, dest_dir=dest_dir)
            invocation.return_value(None)
            if dest_dir:
                GLib.idle_add(self.on_extract, dest_dir)
            return
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            "Unknown method: %s.%s" % (interface_name, method_name),
        )
