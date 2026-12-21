import os
import shutil
import tempfile
from gettext import ngettext

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11
    from Xlib import X, display as xlib_display
except (ImportError, ValueError):
    GdkX11 = None
    X = None
    xlib_display = None

from unfold import _, sevenzip
from unfold.config import DATA_DIR
from unfold.dialogs import (ask_conflicts, create_archive_task, extract_task, get_icon, message,
                            open_archive_task, unlock)

# The types that the file chooser offers as archives
ARCHIVE_TYPES = [
    "application/gzip",
    "application/vnd.comicbook+zip",
    "application/vnd.ms-cab-compressed",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-archive",
    "application/x-bzip2",
    "application/x-bzip-compressed-tar",
    "application/x-compressed-tar",
    "application/x-cpio",
    "application/x-iso9660-image",
    "application/x-lzma",
    "application/x-lzma-compressed-tar",
    "application/x-rar",
    "application/x-tar",
    "application/x-xz",
    "application/x-xz-compressed-tar",
    "application/x-zstd-compressed-tar",
    "application/zip",
    "application/zstd",
    "application/x-zip",
    "application/x-zip-compressed",
    "application/x-rar-compressed",
    "application/x-gzip",
    "application/bzip2",
    "application/x-bzip",
    "application/x-gtar",
    "application/x-tarz",
    "application/x-compress",
    "application/java-archive",
    "application/x-java-archive",
    "application/x-war",
    "application/x-ear",
    "application/vnd.android.package-archive",
    "application/x-cabinet",
    "application/x-arj",
    "application/x-lha",
    "application/x-lhz",
    "application/x-ar",
    "application/x-cd-image",
    "application/x-ms-wim",
    "application/x-xar",
]

NAME, PATH, IS_DIR, SIZE, MODIFIED, TYPE = 1, 2, 3, 4, 5, 6
TARGET_XDS, TARGET_URI_LIST = 0, 1


# File types (this lets us sort files by generic type)
TYPES = {
    "application-x-executable": _("Program"),
    "audio-x-generic": _("Audio"),
    "font-x-generic": _("Font"),
    "image-x-generic": _("Image"),
    "package-x-generic": _("Archive"),
    "text-html": _("Markup"),
    "text-x-generic": _("Text"),
    "text-x-generic-template": _("Text"),
    "text-x-script": _("Program"),
    "video-x-generic": _("Video"),
    "x-office-address-book": _("Contacts"),
    "x-office-calendar": _("Calendar"),
    "x-office-document": _("Document"),
    "x-office-presentation": _("Presentation"),
    "x-office-spreadsheet": _("Spreadsheet"),
}


def get_type(entry):
    """Returns what the entry is in a word: Folder, Image, Text..."""
    if entry.is_dir:
        return _("Folder")
    content_type = Gio.content_type_guess(entry.name, None)[0]
    if Gio.content_type_is_unknown(content_type):
        return _("Binary")
    return TYPES.get(Gio.content_type_get_generic_icon_name(content_type)) or \
        Gio.content_type_get_description(content_type)


def header_button(icon, label, action):
    box = Gtk.Box(spacing=6)
    box.add(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
    box.add(Gtk.Label(label=label))
    button = Gtk.Button(action_name=action)
    button.add(box)
    return button


class UnfoldWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=_("Archive Manager"))
        self.set_default_size(800, 560)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_icon_name("unfold")
        self.archive = None
        self.folder = ""
        self.closing = False
        self.temp_dirs = []
        target = Gtk.TargetEntry.new("XdndDirectSave0", 0, TARGET_XDS) if self.supports_xds() \
            else Gtk.TargetEntry.new("text/uri-list", 0, TARGET_URI_LIST)
        self.drag_targets = Gtk.TargetList.new([target])
        self.drag_origin = None
        self.drag_pending_unselect = None
        self.drag_uris = None
        self.drag_dispatched = False
        self.drag_extracting = False
        self.drag_waiters = []
        self.drag_loop = None

        self.header = Gtk.HeaderBar(title=_("Archive Manager"), show_close_button=True)
        menu = Gtk.Menu()
        menu.append(Gtk.MenuItem(label=_("About"), action_name="app.about"))
        menu.append(Gtk.SeparatorMenuItem())
        menu.append(Gtk.MenuItem(label=_("Quit"), action_name="app.quit"))
        menu.show_all()
        menu_button = Gtk.MenuButton(popup=menu)
        menu_button.set_image(Gtk.Image.new_from_icon_name("xsi-open-menu-symbolic", Gtk.IconSize.BUTTON))
        self.header.pack_end(menu_button)
        self.extract_button = header_button("xsi-extract-archive-symbolic", _("Extract"), "win.extract")
        self.header.pack_end(self.extract_button)
        self.set_titlebar(self.header)
        self.header.show_all()
        self.extract_button.hide()   # nothing to extract on the welcome page

        self.stack = Gtk.Stack()
        self.stack.add_named(Gtk.Box(), "empty")
        self.stack.add_named(self.build_welcome(), "welcome")
        self.stack.add_named(self.build_browser(), "browser")
        self.add(self.stack)
        self.stack.show_all()

        self.actions = {}
        for name, handler in (("open", self.on_open), ("create", self.on_create),
                              ("extract", self.on_extract), ("up", self.on_up),
                              ("close", lambda *_args: self.close())):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)
            self.actions[name] = action
        self.update_actions()
        self.connect("destroy", self.on_destroy)

    # -- layout ------------------------------------------------------------

    def build_welcome(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, valign=Gtk.Align.CENTER,
                      halign=Gtk.Align.CENTER)
        scale = self.get_scale_factor()
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(os.path.join(DATA_DIR, "unfold.svg"), 96 * scale, 96 * scale)
        box.add(Gtk.Image.new_from_surface(Gdk.cairo_surface_create_from_pixbuf(pixbuf, scale, None)))
        label = Gtk.Label(label=_("Open an archive or create a new one"))
        label.get_style_context().add_class("dim-label")
        box.add(label)
        buttons = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        for text, action in ((_("Open…"), "win.open"), (_("Create…"), "win.create")):
            buttons.add(Gtk.Button(label=text, action_name=action))
        box.add(buttons)
        return box

    def build_browser(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, border_width=6)
        # The path as one button per folder, like the one of Nemo, with arrows to scroll it when it is long
        self.pathbar = Gtk.Box()
        self.pathbar.get_style_context().add_class("linked")
        self.path_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                                              vscrollbar_policy=Gtk.PolicyType.NEVER)
        self.path_scroll.add(self.pathbar)
        self.path_adjustment = self.path_scroll.get_hadjustment()
        self.path_to_end = True
        self.path_adjustment.connect("changed", self.on_path_resized)
        self.path_adjustment.connect("value-changed", self.update_path_arrows)
        self.path_left = Gtk.Button(tooltip_text=_("Scroll left"))
        self.path_left.add(Gtk.Image.new_from_icon_name("xsi-pan-start-symbolic", Gtk.IconSize.BUTTON))
        self.path_left.connect("clicked", self.scroll_path, -1)
        self.path_right = Gtk.Button(tooltip_text=_("Scroll right"))
        self.path_right.add(Gtk.Image.new_from_icon_name("xsi-pan-end-symbolic", Gtk.IconSize.BUTTON))
        self.path_right.connect("clicked", self.scroll_path, 1)
        bar = Gtk.Box(spacing=6)
        bar.pack_start(self.path_left, False, False, 0)
        bar.pack_start(self.path_scroll, True, True, 0)
        bar.pack_start(self.path_right, False, False, 0)
        box.pack_start(bar, False, False, 0)

        self.store = Gtk.ListStore(Gio.Icon, str, str, bool, GObject.TYPE_INT64, str, str)
        self.sorted = Gtk.TreeModelSort(model=self.store)
        for column in (NAME, SIZE, TYPE, MODIFIED):
            self.sorted.set_sort_func(column, self.compare, column)
        self.sorted.set_sort_column_id(NAME, Gtk.SortType.ASCENDING)
        self.view = Gtk.TreeView(model=self.sorted, enable_search=True, search_column=NAME)
        self.view.set_rubber_banding(True)
        self.selection = self.view.get_selection()
        self.selection.set_mode(Gtk.SelectionMode.MULTIPLE)
        self.selection.set_select_function(lambda *_args: self.drag_pending_unselect is None)
        self.selection.connect("changed", self.on_selection_changed)
        self.view.connect("row-activated", self.on_row_activated)
        self.view.connect("button-press-event", self.on_view_button_press)
        self.view.connect("motion-notify-event", self.on_view_motion)
        self.view.connect("button-release-event", self.on_view_button_release)
        self.view.connect("key-press-event", self.on_view_key_press)
        self.view.connect("grab-broken-event", lambda *_args: self.clear_drag_gesture() or False)
        self.view.connect("drag-begin", self.on_drag_begin)
        self.view.connect("drag-data-get", self.on_drag_data_get)
        self.view.connect("drag-end", self.on_drag_end)

        column = Gtk.TreeViewColumn(title=_("Name"))
        column.set_expand(True)
        column.set_resizable(True)
        icon = Gtk.CellRendererPixbuf()
        column.pack_start(icon, False)
        column.add_attribute(icon, "gicon", 0)
        text = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.MIDDLE)
        column.pack_start(text, True)
        column.add_attribute(text, "text", NAME)
        column.set_sort_column_id(NAME)
        self.view.append_column(column)

        size = Gtk.CellRendererText(xalign=1)
        column = Gtk.TreeViewColumn(_("Size"), size)
        column.set_cell_data_func(size, self.size_data)
        column.set_sort_column_id(SIZE)
        self.view.append_column(column)

        column = Gtk.TreeViewColumn(_("Type"), Gtk.CellRendererText(), text=TYPE)
        column.set_sort_column_id(TYPE)
        self.view.append_column(column)

        column = Gtk.TreeViewColumn(_("Modified"), Gtk.CellRendererText(), text=MODIFIED)
        column.set_sort_column_id(MODIFIED)
        self.view.append_column(column)

        scrolled = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
        scrolled.add(self.view)
        box.pack_start(scrolled, True, True, 0)
        self.status = Gtk.Label(xalign=0, margin_start=3)
        self.status_box = Gtk.EventBox()
        self.status_box.add(self.status)
        self.status_box.connect("button-press-event", self.on_blank_button_press)
        box.pack_start(self.status_box, False, False, 0)
        return box

    def size_data(self, _column, renderer, model, tree_iter, _data):
        renderer.set_property("text", "" if model[tree_iter][IS_DIR] else GLib.format_size(model[tree_iter][SIZE]))

    def compare(self, model, a, b, column):
        """The folders go first, whatever the order."""
        if model[a][IS_DIR] != model[b][IS_DIR]:
            descending = self.sorted.get_sort_column_id()[-1] == Gtk.SortType.DESCENDING
            return (-1 if model[a][IS_DIR] else 1) * (-1 if descending else 1)
        first, second = model[a][column], model[b][column]
        if column in (NAME, TYPE):
            first, second = first.casefold(), second.casefold()
        return (first > second) - (first < second)

    # -- state -------------------------------------------------------------

    def get_selected_paths(self):
        """Returns the paths of the entries that are selected."""
        model, paths = self.selection.get_selected_rows()
        return {model[path][PATH] for path in paths}

    def update_actions(self):
        self.actions["extract"].set_enabled(self.archive is not None)
        self.actions["up"].set_enabled(self.archive is not None and self.folder != "")

    def update_status(self):
        selected = len(self.get_selected_paths())
        if selected:
            text = ngettext("%d item selected", "%d items selected", selected) % selected
        else:
            count = len(self.store)
            text = ngettext("%d item", "%d items", count) % count
        self.status.set_text(text)

    def on_selection_changed(self, _selection):
        self.update_status()

    def show_folder(self, folder):
        self.folder = folder
        self.clear_drag_gesture()
        self.store.clear()
        for entry in self.archive.get_children(folder):
            self.store.append([get_icon(entry.name, entry.is_dir), entry.name, entry.path, entry.is_dir,
                               entry.size, entry.modified, get_type(entry)])
        self.update_pathbar()
        self.update_status()
        self.update_actions()

    def update_pathbar(self):
        for button in self.pathbar.get_children():
            button.destroy()
        parts = self.folder.split("/") if self.folder else []
        path = ""
        for index in range(len(parts) + 1):
            if index:
                path = parts[index - 1] if not path else path + "/" + parts[index - 1]
            current = index == len(parts)
            content = Gtk.Box(spacing=6)
            if index == 0:
                content.add(Gtk.Image.new_from_gicon(get_icon(os.path.basename(self.archive.path), False),
                                                     Gtk.IconSize.BUTTON))
            elif current:
                content.add(Gtk.Image.new_from_icon_name("xsi-folder-symbolic", Gtk.IconSize.BUTTON))
            content.add(Gtk.Label(label=os.path.basename(self.archive.path) if index == 0 else parts[index - 1]))
            button = Gtk.ToggleButton(active=current)
            button.add(content)
            # not while the button is handling the click: it is destroyed when the path is drawn again
            button.connect("clicked", lambda _button, target: GLib.idle_add(self.show_folder, target), path)
            self.pathbar.add(button)
        self.pathbar.show_all()
        self.path_to_end = True

    def on_path_resized(self, adjustment):
        """The bar has its size: show the end of the path, which is the folder that is open."""
        if self.path_to_end:
            adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        self.update_path_arrows()

    def scroll_path(self, _button, direction):
        self.path_to_end = False
        adjustment = self.path_adjustment
        adjustment.set_value(adjustment.get_value() + direction * adjustment.get_page_size() / 2)

    def update_path_arrows(self, *_args):
        adjustment = self.path_adjustment
        overflow = adjustment.get_upper() > adjustment.get_page_size() + 1
        self.path_left.set_visible(overflow)
        self.path_right.set_visible(overflow)
        self.path_left.set_sensitive(overflow and adjustment.get_value() > 0)
        self.path_right.set_sensitive(
            overflow and adjustment.get_value() < adjustment.get_upper() - adjustment.get_page_size() - 1)

    def set_archive(self, archive):
        if self.archive:
            self.archive.close()
        self.archive = archive
        self.header.set_title(os.path.basename(archive.path))
        self.header.set_subtitle(os.path.dirname(archive.path))
        self.stack.set_visible_child_name("browser")
        self.extract_button.show()
        self.show_folder("")
        self.view.grab_focus()

    def on_destroy(self, _window):
        self.closing = True
        if self.drag_loop and self.drag_loop.is_running():
            self.drag_loop.quit()
        for waiter in self.drag_waiters:
            if waiter.is_running():
                waiter.quit()
        if self.archive:
            self.archive.close()
        for folder in self.temp_dirs:
            shutil.rmtree(folder, ignore_errors=True)

    # -- opening -----------------------------------------------------------

    def open_archive(self, path, password=None):
        def finished(archive):
            if archive:
                self.set_archive(archive)
            elif self.archive is None:
                self.stack.set_visible_child_name("welcome")

        open_archive_task(self, path, finished, password, lambda: not self.closing)

    def on_open(self, *_args):
        chooser = Gtk.FileChooserDialog(title=_("Open Archive"), transient_for=self,
                                        action=Gtk.FileChooserAction.OPEN)
        chooser.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL, _("Open"), Gtk.ResponseType.OK)
        archives = Gtk.FileFilter()
        archives.set_name(_("Archives"))
        for mime in ARCHIVE_TYPES:
            archives.add_mime_type(mime)
        everything = Gtk.FileFilter()
        everything.set_name(_("All files"))
        everything.add_pattern("*")
        chooser.add_filter(archives)
        chooser.add_filter(everything)
        path = chooser.get_filename() if chooser.run() == Gtk.ResponseType.OK else None
        chooser.destroy()
        if path:
            self.open_archive(path)

    def on_row_activated(self, _view, tree_path, _column):
        row = self.sorted[tree_path]
        if row[IS_DIR]:
            self.show_folder(row[PATH])
        else:
            self.open_file(row[PATH])

    def on_up(self, *_args):
        self.show_folder(self.folder.rpartition("/")[0])

    # -- drag and drop -----------------------------------------------------

    def clear_drag_gesture(self):
        self.drag_origin = None
        self.drag_pending_unselect = None
        self.view.set_rubber_banding(True)

    def select_single_path(self, path):
        self.selection.unselect_all()
        self.selection.select_path(path)
        self.view.set_cursor(path, None, False)

    def on_view_button_press(self, _view, event):
        """Preserves multi-selection when pressing an already-selected row without blocking TreeView clicks."""
        if event.window != self.view.get_bin_window() or event.button != 1:
            return False
        if event.type != Gdk.EventType.BUTTON_PRESS:
            self.clear_drag_gesture()
            return False
        mods = event.state & Gtk.accelerator_get_default_mod_mask()
        if mods & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK):
            self.clear_drag_gesture()
            return False
        path_info = self.view.get_path_at_pos(int(event.x), int(event.y))
        if path_info is None:
            self.clear_drag_gesture()
            self.selection.unselect_all()
            return False
        path = path_info[0]
        # Suppress rubber-banding while dragging a row, but pass BUTTON_PRESS through so double-click works.
        self.view.set_rubber_banding(False)
        self.drag_pending_unselect = path if self.selection.path_is_selected(path) else None
        self.drag_origin = (int(event.x), int(event.y))
        return False

    def on_view_motion(self, _view, event):
        if self.drag_origin is None or event.window != self.view.get_bin_window():
            return False
        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            self.clear_drag_gesture()
            return False
        if not self.view.drag_check_threshold(self.drag_origin[0], self.drag_origin[1], int(event.x), int(event.y)):
            return False
        self.clear_drag_gesture()
        if self.archive is None or not self.get_selected_paths():
            return False
        self.view.drag_begin_with_coordinates(self.drag_targets, Gdk.DragAction.COPY, 1, event,
                                              int(event.x), int(event.y))
        return True

    def on_view_button_release(self, _view, event):
        if event.button != 1:
            return False
        pending = self.drag_pending_unselect
        self.clear_drag_gesture()
        if pending is not None:
            self.select_single_path(pending)
        return False

    def on_view_key_press(self, _view, event):
        mods = event.state & Gtk.accelerator_get_default_mod_mask()
        if event.keyval == Gdk.KEY_Escape and not mods:
            self.clear_drag_gesture()
            self.selection.unselect_all()
        return False

    def on_blank_button_press(self, _widget, event):
        mods = event.state & Gtk.accelerator_get_default_mod_mask()
        if event.button == 1 and not (mods & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)):
            self.clear_drag_gesture()
            self.selection.unselect_all()
        return False

    def supports_xds(self):
        return GdkX11 is not None and xlib_display is not None and isinstance(self.get_display(), GdkX11.X11Display)

    def _with_x11_window(self, gdk_window, callback):
        if not gdk_window or not self.supports_xds():
            return None
        dpy = xlib_display.Display()
        try:
            win = dpy.create_resource_object("window", GdkX11.X11Window.get_xid(gdk_window))
            prop = dpy.intern_atom("XdndDirectSave0")
            mime = dpy.intern_atom("text/plain")
            result = callback(win, prop, mime)
            dpy.sync()
            return result
        except Exception:
            return None
        finally:
            dpy.close()

    def set_xds_filename(self, gdk_window, name):
        self._with_x11_window(gdk_window, lambda win, prop, mime: win.change_property(prop, mime, 8, name.encode("utf-8")))

    def get_xds_destination(self, gdk_window):
        def read(win, prop, _mime):
            data = win.get_full_property(prop, X.AnyPropertyType)
            return bytes(data.value).decode("utf-8", errors="replace").rstrip("\x00") if data else None

        uri = self._with_x11_window(gdk_window, read)
        if not uri:
            return None
        path = Gio.File.new_for_uri(uri).get_path()
        return os.path.dirname(path) if path else None

    def on_drag_begin(self, _view, context):
        self.drag_uris = None
        self.drag_dispatched = False
        self.drag_extracting = False
        model, tree_paths = self.selection.get_selected_rows()
        if len(tree_paths) == 1:
            gicon = model[tree_paths[0]][0]
        else:
            gicon = Gio.ThemedIcon.new_from_names(["document-multiple", "text-x-generic"])
        Gtk.drag_set_icon_gicon(context, gicon, 0, 0)
        if self.supports_xds():
            paths = self.get_selected_paths()
            if paths:
                self.set_xds_filename(context.get_source_window(), os.path.basename(sorted(paths)[0]))

    def on_drag_data_get(self, _view, context, selection_data, info, _time):
        paths = self.get_selected_paths()
        if not paths or self.archive is None:
            return
        if info == TARGET_XDS:
            if self.drag_dispatched:
                selection_data.set(selection_data.get_target(), 8, b"S")
                return
            dest_dir = self.get_xds_destination(context.get_source_window())
            if not dest_dir or not os.path.isdir(dest_dir):
                selection_data.set(selection_data.get_target(), 8, b"E")
                return
            self.drag_dispatched = True
            selection_data.set(selection_data.get_target(), 8, b"S")
            GLib.idle_add(self.extract_for_drop, dest_dir, paths)
            return

        if self.drag_uris is None:
            if self.drag_extracting:
                # Nemo probes text/uri-list on motion events; wait on the active extraction instead of re-entering.
                waiter = GLib.MainLoop()
                self.drag_waiters.append(waiter)
                waiter.run()
            else:
                self.drag_extracting = True
                try:
                    result = self.extract_for_drag(paths)
                    if self.drag_uris is None:
                        self.drag_uris = result or []
                finally:
                    self.drag_extracting = False
                    for waiter in self.drag_waiters:
                        if waiter.is_running():
                            waiter.quit()
                    self.drag_waiters.clear()
        if self.drag_uris:
            selection_data.set_uris(self.drag_uris)

    def on_drag_end(self, _view, _context):
        self.drag_uris = None
        self.drag_dispatched = False
        self.clear_drag_gesture()

    def move_extracted(self, src, dst, overwrite):
        """Moves an extracted file or folder from staging into dst, honoring overwrite for conflicts."""
        if not os.path.lexists(dst):
            os.replace(src, dst)
            return
        if os.path.isdir(src) and not os.path.islink(src) and os.path.isdir(dst) and not os.path.islink(dst):
            for name in os.listdir(src):
                self.move_extracted(os.path.join(src, name), os.path.join(dst, name), overwrite)
            return
        if not overwrite:
            return
        if os.path.isdir(dst) and not os.path.islink(dst):
            shutil.rmtree(dst)
        else:
            os.unlink(dst)
        os.replace(src, dst)

    def extract_for_drop(self, dest_dir, paths):
        """Extracts dropped archive paths directly into dest_dir outside the drag grab."""
        if self.closing or self.archive is None:
            return False
        selection = None if set(self.archive.entries).issubset(paths) else paths
        if not self.unlock(selection):
            return False
        prefix = self.folder + "/" if self.folder else ""
        conflicts = [
            entry.path for entry in self.archive.get_covered(selection)
            if not entry.is_dir and os.path.lexists(os.path.join(dest_dir, entry.path[len(prefix):]))
        ]
        overwrite = True
        if conflicts:
            answer = ask_conflicts(self, len(conflicts))
            if answer is None:
                return False
            overwrite = answer == "replace"
        if not self.folder:
            self.extract_task(dest_dir, selection, overwrite, lambda: None)
            return False
        try:
            stage = tempfile.mkdtemp(prefix=".unfold-tmp-", dir=dest_dir)
        except OSError as error:
            message(self, _("Could not extract"), str(error))
            return False

        def on_done(ok):
            try:
                if ok and not self.closing:
                    for path in sorted(paths):
                        src = os.path.join(stage, path)
                        if os.path.lexists(src):
                            self.move_extracted(src, os.path.join(dest_dir, os.path.basename(path)), overwrite)
            except OSError as error:
                message(self, _("Could not extract"), str(error))
            finally:
                shutil.rmtree(stage, ignore_errors=True)

        extract_task(self, self.archive, stage, selection, True, on_done, lambda: not self.closing)
        return False

    def extract_for_drag(self, paths):
        """Extracts selected archive paths into a staging folder and returns their file:// URIs."""
        selection = None if set(self.archive.entries).issubset(paths) else paths
        if not self.unlock(selection):
            return None
        staging_dir = tempfile.mkdtemp(prefix="unfold-dnd-")
        self.temp_dirs.append(staging_dir)

        loop = GLib.MainLoop()
        self.drag_loop = loop
        done = False

        def finished(ok):
            nonlocal done
            done = True
            if not ok or self.closing:
                if staging_dir in self.temp_dirs:
                    self.temp_dirs.remove(staging_dir)
                shutil.rmtree(staging_dir, ignore_errors=True)
                self.drag_uris = []
            else:
                self.drag_uris = [
                    Gio.File.new_for_path(os.path.join(staging_dir, path)).get_uri()
                    for path in sorted(paths)
                    if os.path.lexists(os.path.join(staging_dir, path))
                ]
            self.drag_extracting = False
            if loop.is_running():
                loop.quit()
            for waiter in self.drag_waiters:
                if waiter.is_running():
                    waiter.quit()

        extract_task(self, self.archive, staging_dir, selection, True, finished, lambda: not self.closing)
        if not done and not self.closing:
            loop.run()
        self.drag_loop = None
        return self.drag_uris or None

    # -- extracting --------------------------------------------------------

    def unlock(self, selection):
        return unlock(self, self.archive, selection)

    def extract_task(self, dest, selection, overwrite, success):
        extract_task(self, self.archive, dest, selection, overwrite, lambda ok: ok and success(),
                     lambda: not self.closing)

    def show_uri(self, path, error_title):
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), None)
        except GLib.Error as error:
            message(self, error_title, "%s\n%s" % (os.path.basename(path), error.message))

    def open_file(self, path):
        if not self.unlock({path}):
            return
        folder = tempfile.mkdtemp(prefix="unfold-")
        self.temp_dirs.append(folder)
        self.extract_task(folder, {path}, True, lambda: self.show_uri(os.path.join(folder, path), _("Could not open the file")))

    def on_extract(self, *_args):
        selection = self.get_selected_paths() or None
        stem = sevenzip.get_archive_stem(self.archive.path)
        chooser = Gtk.FileChooserDialog(title=_("Extract to"), transient_for=self,
                                        action=Gtk.FileChooserAction.SELECT_FOLDER)
        chooser.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL, _("Extract"), Gtk.ResponseType.OK)
        chooser.set_current_folder(os.path.dirname(self.archive.path))
        wrap = None
        if selection is None:
            wrap = Gtk.CheckButton(label=_("Extract into a folder named “%s”") % stem)
            # an archive that has a single folder at its top already makes its own
            wrap.set_active(len(self.archive.get_children("")) != 1)
            wrap.show()
            chooser.set_extra_widget(wrap)
        accepted = chooser.run() == Gtk.ResponseType.OK
        dest = chooser.get_filename()
        wrapped = wrap is not None and wrap.get_active()
        chooser.destroy()
        if not accepted or not dest:
            return
        if wrapped:
            dest = os.path.join(dest, stem)
        if not self.unlock(selection):
            return
        overwrite = True
        existing = self.archive.get_conflicts(dest, selection)
        if existing:
            answer = ask_conflicts(self, len(existing))
            if answer is None:
                return
            overwrite = answer == "replace"
        self.extract_task(dest, selection, overwrite, lambda: self.show_uri(dest, _("Could not open the folder")))

    # -- creating ----------------------------------------------------------

    def create(self, paths=None):
        create_archive_task(self, paths or [], lambda out: out and self.open_archive(out),
                            lambda: not self.closing)

    def on_create(self, *_args):
        self.create()
