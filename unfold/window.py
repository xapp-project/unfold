import os
import shutil
import tempfile
import threading
import time
from gettext import ngettext

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from unfold import _, dnd, sevenzip
from unfold.config import DATA_DIR
from unfold.dialogs import (ask_conflicts, create_archive_task, extract_task, get_icon,
                            make_password_dialog, message, open_archive_task, run_task,
                            unlock_archive_task)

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


def _quit_loops(loops, clear=False):
    for waiter in list(loops):
        if waiter.is_running():
            waiter.quit()
    if clear:
        loops.clear()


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
        self.xds = dnd.XdsHelper(self.get_display())
        self.ark_dnd = dnd.ArkDndService(self.on_ark_drop)
        self.ark_dnd.register()
        self.drag_targets = dnd.build_drag_targets(self.xds.supported, self.ark_dnd.active)
        self.drag_origin = None
        self.drag_pending_unselect = None
        self.drag_paths = None
        self.drag_folder = ""
        self.pending_ark_drag = None
        self.drag_ark_queried = False
        self.uri_drag_cache = {}
        self.uri_drag_cache_sizes = {}
        self.drag_uris = None
        self.drag_dispatched = False
        self.drag_extracting = False
        self.drag_waiters = []
        self.drag_loop = None
        self.drag_cancel = None
        self.drag_unlocking = False
        self.drag_unlock_ok = False
        self.drag_unlock_dialog = None
        self.drag_unlock_waiters = []
        self.xds_loop = None
        self.xds_waiters = []
        self.xds_result = None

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

    def is_locked(self):
        return self.archive is not None and self.archive.encrypted and self.archive.password is None

    def update_lock_bar(self):
        self.lock_bar.set_visible(self.is_locked())

    def build_browser(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, border_width=6)
        self.lock_bar = Gtk.InfoBar(message_type=Gtk.MessageType.INFO, no_show_all=True)
        lock_label = Gtk.Label(label=_("This archive is protected by a password."), xalign=0)
        lock_label.show()
        self.lock_bar.get_content_area().add(lock_label)
        unlock_btn = self.lock_bar.add_button(_("Unlock"), Gtk.ResponseType.OK)
        unlock_btn.show()
        self.lock_bar.connect("response", lambda *_args: self.request_unlock())
        box.pack_start(self.lock_bar, False, False, 0)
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
        self.view.connect("drag-failed", self.on_drag_failed)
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
        self.pending_ark_drag = None
        self.cancel_drag_extraction()
        self.clear_uri_drag_cache()
        self.archive = archive
        self.header.set_title(os.path.basename(archive.path))
        self.header.set_subtitle(os.path.dirname(archive.path))
        self.stack.set_visible_child_name("browser")
        self.extract_button.show()
        self.update_lock_bar()
        self.show_folder("")
        self.view.grab_focus()

    def on_destroy(self, _window):
        self.closing = True
        self.pending_ark_drag = None
        self.ark_dnd.unregister()
        self.xds.close()
        self.cancel_drag_extraction()
        self.clear_uri_drag_cache()
        if self.drag_unlock_dialog is not None:
            dialog = self.drag_unlock_dialog
            self.drag_unlock_dialog = None
            dialog.destroy()
        _quit_loops(self.drag_unlock_waiters)
        if self.xds_loop and self.xds_loop.is_running():
            self.xds_loop.quit()
        _quit_loops(self.xds_waiters)
        if self.archive:
            self.archive.close()
        for folder in self.temp_dirs:
            shutil.rmtree(folder, ignore_errors=True)

    # -- opening -----------------------------------------------------------

    def open_archive(self, path, password=None):
        def opened(archive):
            if not archive:
                if self.archive is None:
                    self.lock_bar.set_visible(False)
                    self.stack.set_visible_child_name("welcome")
                return
            if self.closing:
                archive.close()
                return
            # Header-encrypted archives already have password set; content-encrypted archives open
            # in read-only browse mode with the Unlock banner and dragging disabled.
            self.set_archive(archive)

        open_archive_task(self, path, opened, password, lambda: not self.closing)

    def request_unlock(self, on_unlocked=None):
        """Prompts via the modal password dialog, verifies with 7z t, and unlocks the browser."""
        if self.archive is None or not self.is_locked():
            if on_unlocked is not None:
                on_unlocked()
            return
        archive = self.archive

        def done(ok):
            if self.closing or self.archive is not archive:
                return
            self.update_lock_bar()
            if ok and on_unlocked is not None:
                on_unlocked()

        unlock_archive_task(self, archive, done, lambda: not self.closing and self.archive is archive)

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
        if self.archive is None or self.is_locked() or not self.get_selected_paths():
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
        return self.xds.supported

    def on_drag_begin(self, _view, context):
        self.cancel_drag_extraction()
        self.drag_cancel = None
        self.drag_uris = None
        self.drag_dispatched = False
        self.drag_extracting = False
        self.drag_ark_queried = False
        self.xds_result = None
        paths = self.get_selected_paths()
        self.drag_paths = paths
        self.drag_folder = self.folder
        self.pending_ark_drag = (self.archive, paths, self.folder) if (self.archive and paths) else None
        dnd.dnd_log("drag_begin", count=len(paths), folder=self.folder,
                    xds=self.xds.supported, ark=self.ark_dnd.active)
        model, tree_paths = self.selection.get_selected_rows()
        if len(tree_paths) == 1:
            gicon = model[tree_paths[0]][0]
        else:
            gicon = Gio.ThemedIcon.new_from_names(["document-multiple", "text-x-generic"])
        Gtk.drag_set_icon_gicon(context, gicon, 0, 0)
        if self.xds.supported and paths:
            self.xds.set_filename(context.get_source_window(), os.path.basename(sorted(paths)[0]))

    def on_drag_data_get(self, _view, context, selection_data, info, _time):
        paths = self.drag_paths if self.drag_paths is not None else self.get_selected_paths()
        folder = self.drag_folder if self.drag_paths is not None else self.folder
        if not paths or self.archive is None:
            return
        if info == dnd.TARGET_ARK_SERVICE:
            if self.ark_dnd.active:
                self.drag_ark_queried = True
                dnd.dnd_log("data_get", target="ark_service")
                selection_data.set(selection_data.get_target(), 8, self.ark_dnd.service_name.encode("utf-8"))
            return
        if info == dnd.TARGET_ARK_PATH:
            if self.ark_dnd.active:
                self.drag_ark_queried = True
                dnd.dnd_log("data_get", target="ark_path")
                selection_data.set(selection_data.get_target(), 8, self.ark_dnd.object_path.encode("utf-8"))
            return
        if info == dnd.TARGET_XDS:
            if self.drag_dispatched:
                if self.xds_loop is not None:
                    waiter = GLib.MainLoop()
                    self.xds_waiters.append(waiter)
                    waiter.run()
                reply = self.xds_result if self.xds_result is not None else b"E"
                selection_data.set(selection_data.get_target(), 8, reply)
                return
            dest_dir = self.xds.get_destination_dir(context.get_source_window())
            dnd.dnd_log("data_get", target="xds", dest_dir=dest_dir)
            if not dest_dir or not os.path.isdir(dest_dir):
                self.xds_result = b"E"
                dnd.dnd_log("xds_reply", result="E", reason="invalid_dest")
                selection_data.set(selection_data.get_target(), 8, b"E")
                return
            self.drag_dispatched = True
            self.pending_ark_drag = None
            reply = self.run_xds_drop(dest_dir, paths, folder, self.archive)
            selection_data.set(selection_data.get_target(), 8, reply)
            return

        if self.drag_dispatched:
            dnd.dnd_log("data_get", target="uri_list", skipped="dispatched")
            return
        if self.drag_ark_queried and self.pending_ark_drag is not None:
            dnd.dnd_log("data_get", target="uri_list", skipped="ark_queried")
            return
        dnd.dnd_log("data_get", target="uri_list", cached=self.drag_uris is not None)
        if self.drag_uris is None:
            if self.drag_unlocking:
                dnd.dnd_log("data_get", target="uri_list", skipped="unlocking")
                return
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
                    _quit_loops(self.drag_waiters, clear=True)
        if self.drag_uris:
            selection_data.set_uris(self.drag_uris)

    def on_ark_drop(self, dest_dir):
        """Handles org.kde.ark.DndExtract.extractSelectedFilesTo callbacks outside the drag grab."""
        if self.closing or self.drag_dispatched or not self.pending_ark_drag:
            dnd.dnd_log("ark_drop", skipped=True, dispatched=self.drag_dispatched,
                        has_pending=self.pending_ark_drag is not None)
            return False
        archive, paths, folder = self.pending_ark_drag
        self.pending_ark_drag = None
        if archive is not self.archive:
            return False
        self.drag_dispatched = True
        dnd.dnd_log("ark_drop", dest_dir=dest_dir, count=len(paths), folder=folder)
        self.extract_for_drop(dest_dir, paths, folder, archive)
        return False

    def clear_uri_drag_cache(self):
        """Deletes all cached drag staging directories and clears uri_drag_cache."""
        dirs = {staging_dir for staging_dir, _uris in self.uri_drag_cache.values()}
        self.uri_drag_cache.clear()
        self.uri_drag_cache_sizes.clear()
        for staging_dir in dirs:
            if staging_dir in self.temp_dirs:
                self.temp_dirs.remove(staging_dir)
            shutil.rmtree(staging_dir, ignore_errors=True)

    def evict_drag_cache(self, keep_key=None):
        """Evicts least-recently-used drag cache entries to stay within entry and byte limits."""
        for key, (staging_dir, _uris) in self.uri_drag_cache.items():
            if key not in self.uri_drag_cache_sizes:
                self.uri_drag_cache_sizes[key] = dnd.get_staged_size(staging_dir)
        total_bytes = sum(self.uri_drag_cache_sizes.get(key, 0) for key in self.uri_drag_cache)
        for key in list(self.uri_drag_cache):
            if len(self.uri_drag_cache) <= dnd.MAX_DRAG_CACHE_ENTRIES and total_bytes <= dnd.MAX_DRAG_CACHE_BYTES:
                break
            if key == keep_key:
                continue
            staging_dir, _uris = self.uri_drag_cache.pop(key)
            total_bytes -= self.uri_drag_cache_sizes.pop(key, 0)
            if staging_dir in self.temp_dirs:
                self.temp_dirs.remove(staging_dir)
            shutil.rmtree(staging_dir, ignore_errors=True)
            dnd.dnd_log("drag_cache_evict", remaining=len(self.uri_drag_cache), bytes=total_bytes)

    def get_cached_drag(self, archive, paths):
        cache_key = (archive, frozenset(paths))
        cached = self.uri_drag_cache.get(cache_key)
        if cached is None:
            return None
        staging_dir, uris = cached
        if all(os.path.lexists(os.path.join(staging_dir, path)) for path in paths):
            self.uri_drag_cache[cache_key] = self.uri_drag_cache.pop(cache_key)
            return staging_dir, uris
        self.uri_drag_cache.pop(cache_key, None)
        self.uri_drag_cache_sizes.pop(cache_key, None)
        return None

    def cancel_drag_extraction(self):
        """Signals any in-progress hover URI extraction to abort and wakes its wait loops."""
        cancel = self.drag_cancel
        if cancel is not None and not cancel.is_set():
            dnd.dnd_log("extract_for_drag_cancel")
            cancel.set()
        if self.drag_loop and self.drag_loop.is_running():
            self.drag_loop.quit()
        _quit_loops(self.drag_waiters)

    def on_drag_failed(self, _view, _context, result):
        dnd.dnd_log("drag_failed", result=int(result), extracting=self.drag_extracting)
        self.cancel_drag_extraction()
        return False

    def on_drag_end(self, _view, _context):
        dnd.dnd_log("drag_end", dispatched=self.drag_dispatched, ark_queried=self.drag_ark_queried)
        self.cancel_drag_extraction()
        self.drag_cancel = None
        self.drag_uris = None
        self.drag_paths = None
        self.drag_folder = ""
        self.drag_dispatched = False
        self.drag_ark_queried = False
        self.xds_result = None
        self.clear_drag_gesture()

    def unlock_for_dnd(self, archive, selection, context, count):
        """Serializes password prompts across concurrent hover uri_list and drop XDS/Ark paths.
        Uses show() + response instead of dialog.run() so nested waiters wake without deadlocking."""
        if not archive.needs_password(selection):
            return True
        if self.drag_unlocking:
            dnd.dnd_log("unlock_wait", context=context, count=count)
            waiter = GLib.MainLoop()
            self.drag_unlock_waiters.append(waiter)
            waiter.run()
            return self.drag_unlock_ok and not self.closing and not archive.needs_password(selection)
        self.drag_unlocking = True
        self.drag_unlock_ok = False
        dnd.dnd_log("unlock_start", context=context, count=count)
        dialog, entry = make_password_dialog(self)
        self.drag_unlock_dialog = dialog
        loop = GLib.MainLoop()
        self.drag_unlock_waiters.append(loop)
        responded = False

        def on_response(_dialog, response):
            nonlocal responded
            if responded:
                return
            responded = True
            ok = response == Gtk.ResponseType.OK
            if ok:
                archive.password = entry.get_text()
            self.drag_unlock_ok = ok
            if self.drag_unlock_dialog is dialog:
                self.drag_unlock_dialog = None
            dialog.destroy()
            dnd.dnd_log("unlock_done", context=context, ok=ok)
            _quit_loops(self.drag_unlock_waiters)

        dialog.connect("response", on_response)
        dialog.show()
        try:
            if not responded and not self.closing:
                loop.run()
            return self.drag_unlock_ok and not self.closing
        finally:
            if self.drag_unlock_dialog is dialog:
                self.drag_unlock_dialog = None
                dialog.destroy()
            self.drag_unlocking = False
            _quit_loops(self.drag_unlock_waiters, clear=True)

    def run_xds_drop(self, dest_dir, paths, folder, archive):
        """Runs extract_for_drop and waits in a nested loop, returning b'S' or b'E'."""
        started = time.monotonic()
        done = False
        result = b"E"
        deferred_errors = []
        loop = GLib.MainLoop()
        self.xds_loop = loop

        def queue_error(text, secondary):
            deferred_errors.append((text, secondary))

        def finished(ok):
            nonlocal done, result
            if done:
                return
            done = True
            result = b"S" if ok and not self.closing else b"E"
            self.xds_result = result
            if loop.is_running():
                loop.quit()
            _quit_loops(self.xds_waiters)

        def show_deferred(errors):
            if not self.closing:
                for text, secondary in errors:
                    message(self, text, secondary)
            return False

        try:
            self.extract_for_drop(dest_dir, paths, folder, archive,
                                  on_finished=finished, on_error=queue_error)
            if not done and not self.closing:
                loop.run()
        finally:
            self.xds_loop = None
            self.xds_result = result if done else b"E"
            _quit_loops(self.xds_waiters, clear=True)
            if deferred_errors and not self.closing:
                GLib.idle_add(show_deferred, deferred_errors)
        dnd.dnd_log("xds_reply", result=self.xds_result.decode("ascii"),
                    elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
        return self.xds_result

    def extract_for_drop(self, dest_dir, paths, folder, archive, on_finished=None, on_error=None):
        """Extracts dropped archive paths directly into dest_dir."""
        called = False

        def finish(ok):
            nonlocal called
            if called:
                return False
            called = True
            if on_finished is not None:
                on_finished(bool(ok))
            return False

        def report(text, secondary):
            if on_error is not None:
                on_error(text, secondary)
            elif not self.closing:
                message(self, text, secondary)

        if self.closing or archive is None or self.archive is not archive:
            return finish(False)
        started = time.monotonic()
        dnd.dnd_log("extract_for_drop_start", dest_dir=dest_dir, count=len(paths), folder=folder)
        selection = dnd.get_drag_selection(archive.entries, paths)
        cached = self.get_cached_drag(archive, paths)
        if cached is None and not self.unlock_for_dnd(archive, selection, "drop", len(paths)):
            return finish(False)
        conflicts = dnd.get_drop_conflicts(archive, selection, dest_dir, folder)
        overwrite = True
        if conflicts:
            answer = ask_conflicts(self, len(conflicts))
            if answer is None:
                return finish(False)
            overwrite = answer == "replace"
        if cached is not None:
            staging_dir, _uris = cached
            dnd.dnd_log("extract_for_drop_cache_hit", dest_dir=dest_dir, count=len(paths), folder=folder)

            def copy_work(cancelled, _progress):
                errors = []
                for path in sorted(paths):
                    if cancelled():
                        raise sevenzip.Cancelled()
                    src = os.path.join(staging_dir, path)
                    if os.path.lexists(src):
                        try:
                            dnd.copy_extracted(src, os.path.join(dest_dir, os.path.basename(path)),
                                               overwrite, errors, cancelled)
                        except OSError as err:
                            errors.append(str(err))
                return errors

            def on_copy_done(errors, error):
                if self.closing or isinstance(error, sevenzip.Cancelled):
                    dnd.dnd_log("extract_for_drop_done", ok=False, cached=True, cancelled=True,
                                elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
                    finish(False)
                    return
                if error:
                    dnd.dnd_log("extract_for_drop_done", ok=False, cached=True, errors=1,
                                elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
                    report(_("Could not extract"), str(error))
                    finish(False)
                    return
                errors = errors or []
                dnd.dnd_log("extract_for_drop_done", ok=not errors, cached=True, errors=len(errors),
                            elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
                if errors:
                    report(_("Could not extract"), dnd.format_move_errors(errors))
                    finish(False)
                    return
                finish(True)

            run_task(self, _("Extracting"), copy_work, on_copy_done)
            return False
        if not folder:
            def on_root_done(ok):
                dnd.dnd_log("extract_for_drop_done", ok=ok,
                            elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
                finish(ok)

            extract_task(self, archive, dest_dir, selection, overwrite, on_root_done,
                         lambda: not self.closing, on_error=on_error)
            return False
        try:
            stage = tempfile.mkdtemp(prefix=".unfold-tmp-", dir=dest_dir)
        except OSError as error:
            report(_("Could not extract"), str(error))
            return finish(False)

        def on_done(ok):
            errors = []
            try:
                if ok and not self.closing:
                    for path in sorted(paths):
                        src = os.path.join(stage, path)
                        if os.path.lexists(src):
                            dnd.move_extracted(src, os.path.join(dest_dir, os.path.basename(path)), overwrite, errors)
            except OSError as error:
                errors.append(str(error))
            finally:
                shutil.rmtree(stage, ignore_errors=True)
            dnd.dnd_log("extract_for_drop_done", ok=ok, staged=True, errors=len(errors),
                        elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
            if errors and not self.closing:
                report(_("Could not extract"), dnd.format_move_errors(errors))
            finish(ok and not errors)

        extract_task(self, archive, stage, selection, True, on_done, lambda: not self.closing,
                     on_error=on_error)
        return False

    def extract_for_drag(self, paths):
        """Extracts selected archive paths into a staging folder and returns their file:// URIs."""
        cache_key = (self.archive, frozenset(paths))
        cached = self.get_cached_drag(self.archive, paths)
        if cached is not None:
            _staging_dir, uris = cached
            dnd.dnd_log("extract_for_drag_cache_hit", count=len(uris))
            self.drag_uris = uris
            return uris

        selection = dnd.get_drag_selection(self.archive.entries, paths)
        cancel = threading.Event()
        self.drag_cancel = cancel
        if not self.unlock_for_dnd(self.archive, selection, "drag", len(paths)):
            if self.drag_cancel is cancel:
                self.drag_cancel = None
            return None
        if self.closing or cancel.is_set() or self.drag_dispatched:
            reason = "dispatched" if self.drag_dispatched else "cancelled_during_unlock"
            dnd.dnd_log("extract_for_drag_skipped", reason=reason)
            if self.drag_cancel is cancel:
                self.drag_cancel = None
            return None
        started = time.monotonic()
        dnd.dnd_log("extract_for_drag_start", count=len(paths))
        staging_dir = tempfile.mkdtemp(prefix="unfold-dnd-")
        self.temp_dirs.append(staging_dir)

        loop = GLib.MainLoop()
        self.drag_loop = loop
        done = False

        def finished(ok):
            nonlocal done
            done = True
            is_current = self.drag_cancel is cancel
            cancelled = cancel.is_set()
            uris = []
            if not ok or self.closing or cancelled:
                if staging_dir in self.temp_dirs:
                    self.temp_dirs.remove(staging_dir)
                shutil.rmtree(staging_dir, ignore_errors=True)
            else:
                uris = dnd.paths_to_uris(staging_dir, paths)
                if uris:
                    self.uri_drag_cache.pop(cache_key, None)
                    self.uri_drag_cache[cache_key] = (staging_dir, uris)
                    self.uri_drag_cache_sizes[cache_key] = dnd.get_staged_size(staging_dir)
                    self.evict_drag_cache(keep_key=cache_key)
            if is_current:
                self.drag_uris = uris
                self.drag_extracting = False
                self.drag_cancel = None
                self.drag_loop = None
                _quit_loops(self.drag_waiters)
            dnd.dnd_log("extract_for_drag_done", ok=ok, cancelled=cancelled, uris=len(uris),
                        elapsed_ms=round((time.monotonic() - started) * 1000.0, 1))
            if loop.is_running():
                loop.quit()

        extract_task(self, self.archive, staging_dir, selection, True, finished,
                     lambda: not self.closing and not cancel.is_set(), cancel=cancel)
        if not done and not self.closing and not cancel.is_set():
            loop.run()
        if self.drag_loop is loop:
            self.drag_loop = None
        if cancel.is_set():
            return None
        return self.drag_uris or None

    # -- extracting --------------------------------------------------------

    def extract_task(self, dest, selection, overwrite, success):
        def done(ok):
            self.update_lock_bar()
            if ok:
                success()

        extract_task(self, self.archive, dest, selection, overwrite, done, lambda: not self.closing)

    def show_uri(self, path, error_title):
        try:
            Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), None)
        except GLib.Error as error:
            message(self, error_title, "%s\n%s" % (os.path.basename(path), error.message))

    def open_file(self, path):
        if self.archive.needs_password({path}):
            self.request_unlock(lambda: self.open_file(path))
            return
        folder = tempfile.mkdtemp(prefix="unfold-")
        self.temp_dirs.append(folder)
        self.extract_task(folder, {path}, True, lambda: self.show_uri(os.path.join(folder, path), _("Could not open the file")))

    def on_extract(self, *_args):
        selection = self.get_selected_paths() or None
        if self.archive.needs_password(selection):
            self.request_unlock(lambda: self.on_extract())
            return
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
