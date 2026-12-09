from PyQt5.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QTabWidget,
    QMessageBox,
    QSplitter,
    QHBoxLayout,
    QFileDialog,
)
from copy import deepcopy
from SRM_core import fleet
from SRM_core.instrumentation import ROLES
from SRM_core.utils import atomic_write_inventory, make_export_inventory
from PyQt5.QtWebEngineWidgets import QWebEngineView
from PyQt5.QtWebChannel import QWebChannel
from PyQt5.QtCore import (
    Qt, QTimer, QUrl, QObject, pyqtSignal, pyqtSlot,
)
from SRM_gui.explorer_tab import (
    _clear_hidden_current, _identity_index, notify_inventory_changed,
)
from SRM_gui.timeline import TimelineWidget
from SRM_gui.instrument_ui import instrument_rows
from SRM_gui.instruments_view import InstrumentsWidget
from SRM_gui.validation_ui import (
    build_issue_items, flag_issue, has_issue_flag,
)
import json
import colorsys
from obspy import Inventory
from obspy.core.inventory import Station, Channel
from obspy.core.inventory.response import Response
import os
from pathlib import Path


def _marker_key(filepath, net_idx, sta_idx):
    # Must match the key map_template.html builds for markersByKey.
    return "{}|{}|{}".format(filepath, net_idx, sta_idx)


class MapBridge(QObject):
    """QWebChannel endpoint the Leaflet page calls on marker clicks."""

    station_clicked = pyqtSignal(str, int, int)  # filepath, net_idx, sta_idx

    @pyqtSlot(str, int, int)
    def notify_station_clicked(self, filepath, net_idx, sta_idx):
        self.station_clicked.emit(filepath, net_idx, sta_idx)


class ManagerTab(QWidget):
    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window

        layout = QHBoxLayout(self)
        self.clipboard_item = None
        self.undo_stack = []
        self.redo_stack = []
        self._stale = False
        # Window-wide View > Show Only Stations with Metadata Issues.
        self._issues_only = False
        # The Instruments tab's selection, applied to the tree, map and
        # timeline too: role -> category keys, over current deployments
        # or all epochs. The station sets are recomputed on every rebuild.
        self._instrument_selection = {}
        self._instrument_current = True
        self._instrument_label = ""
        self._instrument_blocks = None
        self._instrument_groups = None
        splitter = QSplitter(Qt.Horizontal)
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.all_stations = []
        self.network_colors = {}
        self.file_tree = QTreeWidget()
        self.file_tree.setHeaderLabels(["Loaded Inventories"])
        self.file_tree.itemDoubleClicked.connect(self.handle_item_double_click)
        left_layout.addWidget(self.file_tree)
        self.file_tree.itemSelectionChanged.connect(
            self.handle_selection_changed
        )
        btn_layout = QHBoxLayout()
        new_btn = QPushButton("New")
        new_btn.clicked.connect(self.new_item)
        btn_layout.addWidget(new_btn)

        copy_btn = QPushButton("Copy")
        copy_btn.clicked.connect(self.copy_selected_item)
        btn_layout.addWidget(copy_btn)

        paste_btn = QPushButton("Paste")
        paste_btn.clicked.connect(self.paste_to_selected_item)
        btn_layout.addWidget(paste_btn)

        delete_btn = QPushButton("Delete")
        delete_btn.clicked.connect(self.delete_selected_item)
        btn_layout.addWidget(delete_btn)

        export_btn = QPushButton("Export…")
        export_btn.clicked.connect(self.export_selected_item)
        btn_layout.addWidget(export_btn)

        new_view_btn = QPushButton("New View")
        new_view_btn.clicked.connect(self.new_explorer_view)
        btn_layout.addWidget(new_view_btn)

        left_layout.addLayout(btn_layout)

        # Visible undo/redo: the keyboard shortcuts alone left this
        # history unreachable whenever focus was outside the tree.
        history_layout = QHBoxLayout()
        self.undo_btn = QPushButton("Undo")
        self.undo_btn.clicked.connect(self.undo)
        history_layout.addWidget(self.undo_btn)
        self.redo_btn = QPushButton("Redo")
        self.redo_btn.clicked.connect(self.redo)
        history_layout.addWidget(self.redo_btn)
        history_layout.addStretch()
        left_layout.addLayout(history_layout)
        splitter.addWidget(left_widget)
        self.right_tabs = QTabWidget()
        self.map_view = QWebEngineView()
        # The channel must be installed before setHtml so the page script
        # finds qt.webChannelTransport on load; keep bridge and channel on
        # self or they get garbage-collected and clicks silently die.
        self._syncing_from_map = False
        self._map_bridge = MapBridge(self)
        self._map_bridge.station_clicked.connect(
            self._on_map_station_clicked
        )
        self._web_channel = QWebChannel(self.map_view.page())
        self._web_channel.registerObject("bridge", self._map_bridge)
        self.map_view.page().setWebChannel(self._web_channel)
        current_dir = Path(__file__)
        map_template_path = current_dir.parent / "map_template.html"
        with map_template_path.open("r", encoding="utf-8") as f:
            html_template = f.read()
        base_url = QUrl.fromLocalFile(str(map_template_path.parent) + "/")
        self.map_view.setHtml(html_template, base_url)
        self.right_tabs.addTab(self.map_view, "Map")

        self.timeline_widget = TimelineWidget()
        self.timeline_widget.item_activated.connect(
            self.open_from_timeline
        )
        self.right_tabs.addTab(self.timeline_widget, "Timeline")

        self.instruments_widget = InstrumentsWidget()
        self.instruments_widget.filter_changed.connect(
            self.set_instrument_filter
        )
        self.right_tabs.addTab(self.instruments_widget, "Instruments")
        self.right_tabs.currentChanged.connect(
            self.on_right_tab_changed
        )
        splitter.addWidget(self.right_tabs)
        splitter.setSizes([300, 600])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter)

        # Undo/redo are driven by the window-level Edit menu (and the
        # buttons above), which dispatch to the current tab: a
        # WidgetWithChildrenShortcut here was dead whenever focus sat
        # outside this subtree — notably while the map web view had it.
        self._sync_history_buttons()

    def get_color_for_network(self, network_name):
        if network_name not in self.network_colors:
            existing = len(self.network_colors)
            hue = (existing * 0.618033988749895) % 1
            r, g, b = colorsys.hsv_to_rgb(hue, 0.65, 0.95)
            hex_color = "#{:02x}{:02x}{:02x}".format(
                int(r * 255), int(g * 255), int(b * 255)
            )
            self.network_colors[network_name] = hex_color
        return self.network_colors[network_name]

    def add_file_to_tree(self, abs_filepath, inventory,
                         defer_side_views=False):
        file_item = QTreeWidgetItem(
            [os.path.basename(abs_filepath)]
        )
        file_item.setData(0, Qt.UserRole, ("file", abs_filepath))
        file_item.setExpanded(True)
        file_item.setFlags(
            file_item.flags() | Qt.ItemIsSelectable | Qt.ItemIsEnabled
        )
        self.file_tree.addTopLevelItem(file_item)

        file_has_issues = False
        for net in inventory.networks:
            net_item = QTreeWidgetItem([f"Network: {net.code}"])
            net_item.setData(0, Qt.UserRole, ("network", net))
            file_item.addChild(net_item)
            net_has_issues = False

            for sta in net.stations:
                sta_item = QTreeWidgetItem([f"Station: {sta.code}"])
                sta_item.setData(0, Qt.UserRole, ("station", sta))
                net_item.addChild(sta_item)
                sta_has_issues = False

                for chan in sta.channels:
                    chan_item = QTreeWidgetItem([f"Channel: {chan.code}"])
                    chan_item.setData(0, Qt.UserRole, ("channel", chan))
                    sta_item.addChild(chan_item)
                    self._add_instrumentation(chan_item, chan)
                    if self._add_validation_warnings(chan_item, chan):
                        sta_has_issues = True

                if sta_has_issues:
                    self._tint_warning(sta_item)
                    net_has_issues = True

                file_item.setExpanded(True)

            if net_has_issues:
                self._tint_warning(net_item)
                file_has_issues = True

        if file_has_issues:
            self._tint_warning(file_item)

        self.all_stations.extend(
            self._station_markers_for_file(abs_filepath, inventory)
        )
        if not defer_side_views:
            self._recompute_instrument_filter()
            self._apply_issue_filter()
            self._push_markers()
            self.update_timeline()
            self.update_instruments()

    def _station_markers_for_file(self, filepath, inventory):
        # net_idx/sta_idx key the marker back to the tree by position —
        # station codes may repeat across epochs, so codes are ambiguous.
        markers = []
        for net_idx, net in enumerate(inventory.networks):
            color = self.get_color_for_network(net.code)
            for sta_idx, sta in enumerate(net.stations):
                markers.append(
                    {
                        "name": f"{net.code}.{sta.code}",
                        "lat": sta.latitude,
                        "lon": sta.longitude,
                        "network": net.code,
                        "color": color,
                        "file": filepath,
                        "net_idx": net_idx,
                        "sta_idx": sta_idx,
                    }
                )
        return markers

    def _push_markers(self):
        stations = self.all_stations
        if self._issues_only:
            keys = {
                _marker_key(fp, ni, si)
                for fp, ni, si, _net, _sta in self._flagged_stations()
            }
            stations = [
                m for m in stations
                if _marker_key(m["file"], m["net_idx"], m["sta_idx"]) in keys
            ]
        if self._instrument_blocks is not None:
            stations = [
                m for m in stations
                if id(self._marker_station(m)) in self._instrument_blocks
            ]
        js_code = f"addStations({json.dumps(stations)});"
        self.map_view.page().runJavaScript(js_code)

    def _marker_station(self, marker):
        """The <Station> a map marker stands for, by its tree position."""
        inventory = self.main_window.loaded_files.get(marker["file"])
        try:
            net = inventory.networks[marker["net_idx"]]
            return net.stations[marker["sta_idx"]]
        except (AttributeError, IndexError):
            return None

    def _flagged_stations(self):
        """Yield ``(filepath, net_idx, sta_idx, network, station)`` for each
        station row carrying the issue flag — the rows the issues-only tree
        shows. Indices are tree positions, which mirror inventory indices,
        so they are the map's marker keys too."""
        for fi in range(self.file_tree.topLevelItemCount()):
            file_item = self.file_tree.topLevelItem(fi)
            file_data = file_item.data(0, Qt.UserRole)
            if not file_data or file_data[0] != "file":
                continue
            for ni in range(file_item.childCount()):
                net_item = file_item.child(ni)
                net = net_item.data(0, Qt.UserRole)[1]
                for si in range(net_item.childCount()):
                    sta_item = net_item.child(si)
                    if has_issue_flag(sta_item):
                        sta = sta_item.data(0, Qt.UserRole)[1]
                        yield file_data[1], ni, si, net, sta

    def _apply_issue_filter(self):
        """Show only the stations flagged with issues and the network/file
        rows holding them, or everything when the filter is off — and of
        those, only stations with the instruments the Instruments tab
        selects, when it selects any.

        The flag is set together with the amber tint, so the filtered tree
        is exactly the amber part of the full one. Runs on rebuilds and on
        toggling only: re-filtering after New would hide the clean station
        the user just created."""
        issues = self._issues_only
        blocks = self._instrument_blocks
        on = issues or blocks is not None
        for fi in range(self.file_tree.topLevelItemCount()):
            file_item = self.file_tree.topLevelItem(fi)
            file_shown = False
            for ni in range(file_item.childCount()):
                net_item = file_item.child(ni)
                net_shown = False
                for si in range(net_item.childCount()):
                    sta_item = net_item.child(si)
                    sta = sta_item.data(0, Qt.UserRole)[1]
                    shown = ((not issues or has_issue_flag(sta_item))
                             and (blocks is None or id(sta) in blocks))
                    sta_item.setHidden(not shown)
                    net_shown = net_shown or shown
                net_item.setHidden(on and not net_shown)
                if on and net_shown:
                    net_item.setExpanded(True)
                file_shown = file_shown or net_shown
            file_item.setHidden(on and not file_shown)
            if on and file_shown:
                file_item.setExpanded(True)
        _clear_hidden_current(self.file_tree)

    def set_issues_only(self, on):
        """Show only stations with metadata issues in the tree, map and
        timeline, or all of them.

        Driven by the window-wide View menu toggle. With no on-screen
        checkbox, the tree header says when the filter is on."""
        on = bool(on)
        if on == self._issues_only:
            return
        self._issues_only = on
        self._update_tree_header()
        self._apply_issue_filter()
        self._push_markers()
        self.update_timeline()
        self.update_instruments()

    def _update_tree_header(self):
        filters = []
        if self._issues_only:
            filters.append("issues only")
        if self._instrument_blocks is not None and self._instrument_label:
            filters.append(self._instrument_label)
        self.file_tree.headerItem().setText(
            0, "Loaded Inventories"
            + (f" ({' · '.join(filters)})" if filters else "")
        )

    def set_instrument_filter(self, selection, current_only, label):
        """Show only stations with the instruments the Instruments tab
        selects, in the tree, map and timeline alike; an empty selection
        shows all again. Combines with issues-only."""
        self._instrument_selection = dict(selection or {})
        self._instrument_current = bool(current_only)
        self._instrument_label = label
        self._recompute_instrument_filter()
        self._update_tree_header()
        self._apply_issue_filter()
        self._push_markers()
        self.update_timeline()

    def _recompute_instrument_filter(self):
        """Re-derive the selected stations from the current inventories:
        an edit can move a station in or out of the selection."""
        if not any(self._instrument_selection.values()):
            self._instrument_blocks = self._instrument_groups = None
            return
        deps = fleet.selected(
            fleet.deployments(self.main_window.loaded_files,
                              self.main_window.nrl_index,
                              current_only=self._instrument_current),
            self._instrument_selection)
        self._instrument_blocks = fleet.station_blocks(deps)
        self._instrument_groups = fleet.timeline_groups(deps)

    def _add_instrumentation(self, chan_item, channel):
        # Stated instruments need no response, so a channel without one
        # still gets its rows.
        for row in instrument_rows(
            self.main_window.nrl_index, channel.response, channel
        ):
            chan_item.addChild(row)

    def _add_validation_warnings(self, chan_item, channel):
        """Attach a warning node with one row per metadata issue for this
        channel's response. Returns True if any issue was found."""
        summary = build_issue_items(channel)
        if summary is None:
            return False
        chan_item.addChild(summary)
        self._tint_warning(chan_item)
        return True

    def _tint_warning(self, item):
        # Also flags the row, which the issues-only filter reads.
        flag_issue(item)

    def new_explorer_view(self):
        item = self.file_tree.currentItem()
        if not item:
            QMessageBox.warning(
                self, "No Selection",
                "Select a file (or any item under it) to open a new view."
            )
            return
        file_item = item
        while file_item is not None:
            data = file_item.data(0, Qt.UserRole)
            if data and data[0] == "file":
                break
            file_item = file_item.parent()
        if file_item is None:
            QMessageBox.warning(
                self, "Invalid Selection",
                "Selected item is not under a loaded file."
            )
            return
        filepath = file_item.data(0, Qt.UserRole)[1]
        inventory = self.main_window.loaded_files.get(filepath)
        # `is not None`: an Inventory's truth value is its network count,
        # so a loaded-but-empty one (a freshly created file) must still
        # count as found.
        if inventory is not None:
            self.main_window.open_explorer_tab(
                filepath=filepath, inventory=inventory, force_new=True
            )

    def export_selected_item(self):
        item = self.file_tree.currentItem()
        data = item.data(0, Qt.UserRole) if item else None
        if not data or data[0] not in (
            "file", "network", "station", "channel"
        ):
            QMessageBox.warning(
                self, "No Selection",
                "Select a file, network, station, or channel to export."
            )
            return

        type_, obj = data
        network = station = inventory = None
        if type_ == "file":
            inventory = self.main_window.loaded_files.get(obj)
            if inventory is None:
                QMessageBox.warning(
                    self, "Export Error", "File is not loaded."
                )
                return
        elif type_ == "station":
            net_data = item.parent().data(0, Qt.UserRole)
            network = net_data[1]
        elif type_ == "channel":
            sta_item = item.parent()
            station = sta_item.data(0, Qt.UserRole)[1]
            network = sta_item.parent().data(0, Qt.UserRole)[1]

        try:
            export_inv, default_name = make_export_inventory(
                type_, obj, network=network, station=station,
                inventory=inventory,
            )
        except Exception as e:
            QMessageBox.warning(
                self, "Export Error", f"Cannot export this item:\n{e}"
            )
            return

        target, _ = QFileDialog.getSaveFileName(
            self, "Export StationXML", default_name,
            "StationXML Files (*.xml);;All Files (*)",
        )
        if not target:
            return

        try:
            resolved = str(Path(target).resolve())
        except Exception:
            resolved = target
        if resolved in self.main_window.loaded_files:
            reply = QMessageBox.question(
                self, "Overwrite Loaded File",
                "This file is currently loaded; Save All will overwrite "
                "the exported copy again. Continue?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        try:
            atomic_write_inventory(export_inv, target, fmt="STATIONXML")
        except Exception as e:
            QMessageBox.warning(
                self, "Export Error", f"Failed to export:\n{e}"
            )
            return
        QMessageBox.information(
            self, "Export Complete", f"Exported to:\n{target}"
        )

    def handle_item_double_click(self, item, column):
        data = item.data(0, Qt.UserRole)
        if data and data[0] == "file":
            filepath = data[1]
            inventory = self.main_window.loaded_files.get(filepath)
            if inventory is not None:
                self.main_window.open_explorer_tab(
                    filepath=filepath, inventory=inventory
                )
            return
        self._reveal_in_explorer(item)

    def _reveal_in_explorer(self, item):
        """Open the Explorer of the file holding ``item`` with its station
        or channel selected. An instrument row lands on that instrument's
        row in the channel, where a detected one can be written into the
        file; other rows under a channel (⚠ issues) resolve to the
        channel. A network row keeps its default double-click,
        expand/collapse."""
        ref = None
        instrument = None
        node = item
        while node is not None:
            data = node.data(0, Qt.UserRole)
            if data and data[0] == "instrument":
                instrument = data[1]
            if data and data[0] in ("station", "channel"):
                ref = (data[0], data[1])
                break
            if data and data[0] in ("network", "file"):
                return
            node = node.parent()
        while node is not None:
            data = node.data(0, Qt.UserRole)
            if data and data[0] == "file":
                break
            node = node.parent()
        if ref is None or node is None:
            return
        filepath = node.data(0, Qt.UserRole)[1]
        inventory = self.main_window.loaded_files.get(filepath)
        if inventory is None:
            return
        explorer = self.main_window.open_explorer_tab(filepath, inventory)
        if explorer is None:
            return
        if instrument is not None and ref[0] == "channel":
            attr = dict(ROLES)[instrument.role]
            if any(explorer.reveal((tag, ref[1], attr))
                   for tag in ("detected", "equipment")):
                return
        explorer.reveal(ref)

    def copy_selected_item(self):
        item = self.file_tree.currentItem()
        if item:
            self.clipboard_item = item.data(0, Qt.UserRole)
            QMessageBox.information(self, "Copied", f"Copied: {item.text(0)}")
        else:
            QMessageBox.warning(
                self, "No Selection", "Please select an item to copy."
            )

    def paste_to_selected_item(self):
        if not self.clipboard_item:
            QMessageBox.warning(self, "Clipboard Empty", "Copy an item first.")
            return

        target_item = self.file_tree.currentItem()
        if not target_item:
            QMessageBox.warning(
                self, "No Selection", "Select a parent item to paste into."
            )
            return

        target_data = target_item.data(0, Qt.UserRole)
        if not target_data:
            QMessageBox.warning(self, "Invalid Target", "Cannot paste here.")
            return

        type_, obj = self.clipboard_item
        pasted_item = None

        if type_ == "station" and target_data[0] == "network":
            station_copy = deepcopy(obj)
            target_data[1].stations.append(station_copy)
            self._push_undo(("add_station", target_data[1], station_copy))
            pasted_item = self._add_station_to_tree(target_item, station_copy)

        elif type_ == "channel" and target_data[0] == "station":
            chan_copy = deepcopy(obj)
            target_data[1].channels.append(chan_copy)
            self._push_undo(("add_channel", target_data[1], chan_copy))
            pasted_item = self._add_channel_to_tree(target_item, chan_copy)

        elif type_ == "network" and target_data[0] == "file":
            net_copy = deepcopy(obj)
            inv = self.main_window.loaded_files.get(target_data[1])
            if inv is not None:
                inv.networks.append(net_copy)
                self._push_undo(("add_network", inv, net_copy))
                pasted_item = self._add_network_to_tree(target_item, net_copy)

        else:
            QMessageBox.warning(
                self, "Invalid Paste", "Cannot paste this item here."
            )

        if pasted_item:
            target_item.setExpanded(True)
            self._focus_tree_item(pasted_item)
            self._mark_changed()

    def delete_selected_item(self):
        item = self.file_tree.currentItem()
        if not item:
            QMessageBox.warning(
                self, "No Selection", "Select an item to delete."
            )
            return

        parent = item.parent()
        data = item.data(0, Qt.UserRole)
        if not data:
            QMessageBox.warning(
                self, "Invalid Selection", "Cannot delete this item."
            )
            return

        type_, obj = data

        if type_ not in ("station", "channel") or not parent:
            QMessageBox.warning(
                self, "Invalid Delete", "Cannot delete this type of item."
            )
            return

        reply = QMessageBox.question(
            self, "Confirm Delete",
            f"Delete {item.text(0)}?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        # Delete by identity, not list.remove(): ObsPy objects compare by
        # value, so remove() could hit an equal twin (e.g. two epochs of
        # the same station code).
        if type_ == "station":
            net_data = parent.data(0, Qt.UserRole)
            if net_data and net_data[0] == "network":
                idx = _identity_index(net_data[1].stations, obj)
                if idx is not None:
                    del net_data[1].stations[idx]
                    self._push_undo(
                        ("delete_station", net_data[1], obj, idx)
                    )
                    parent.removeChild(item)
                    self._mark_changed()
                else:
                    self._handle_stale_item()
        elif type_ == "channel":
            sta_data = parent.data(0, Qt.UserRole)
            if sta_data and sta_data[0] == "station":
                idx = _identity_index(sta_data[1].channels, obj)
                if idx is not None:
                    del sta_data[1].channels[idx]
                    self._push_undo(
                        ("delete_channel", sta_data[1], obj, idx)
                    )
                    parent.removeChild(item)
                    self._mark_changed()
                else:
                    self._handle_stale_item()

    def _handle_stale_item(self):
        # The row points at an object no longer in the inventory — another
        # tab deleted or replaced it. Rebuild instead of silently doing
        # nothing on a dead button.
        QMessageBox.information(
            self, "Item Out of Date",
            "This item no longer exists in the inventory (it was changed "
            "in another tab). The view has been refreshed."
        )
        self.refresh()
        self.main_window.update_status_bar()

    def _add_network_to_tree(self, file_item, net):
        net_item = QTreeWidgetItem([f"Network: {net.code}"])
        net_item.setData(0, Qt.UserRole, ("network", net))
        file_item.addChild(net_item)

        for sta in net.stations:
            self._add_station_to_tree(net_item, sta)

        return net_item

    def _add_station_to_tree(self, net_item, sta):
        sta_item = QTreeWidgetItem([f"Station: {sta.code}"])
        sta_item.setData(0, Qt.UserRole, ("station", sta))
        net_item.addChild(sta_item)

        for chan in sta.channels:
            self._add_channel_to_tree(sta_item, chan)

        return sta_item

    def _add_channel_to_tree(self, sta_item, chan):
        chan_item = QTreeWidgetItem([f"Channel: {chan.code}"])
        chan_item.setData(0, Qt.UserRole, ("channel", chan))
        sta_item.addChild(chan_item)
        self._add_instrumentation(chan_item, chan)
        # Same validation adornment as the load path: without it new and
        # pasted nodes render clean, disagree with the status-bar issue
        # count, and sprout warnings only on the next full refresh.
        if self._add_validation_warnings(chan_item, chan):
            parent = sta_item
            while parent is not None:
                self._tint_warning(parent)
                parent = parent.parent()

        return chan_item

    def _focus_tree_item(self, item):
        if item is None:
            return
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()
        self.file_tree.setCurrentItem(item)
        self.file_tree.scrollToItem(item)

    def new_item(self):
        selected_item = self.file_tree.currentItem()

        if not selected_item:
            QMessageBox.warning(
                self, "No Selection", "Select a parent to add a new item."
            )
            return

        data = selected_item.data(0, Qt.UserRole)
        if not data:
            return

        type_, obj = data
        if type_ == "file":
            filepath = obj
            inventory = self.main_window.loaded_files.get(filepath)
            if inventory is None:
                # Only when the file really isn't loaded. Testing
                # falsiness here replaced a loaded-but-empty inventory
                # with a fresh object, orphaning any explorer tab
                # already editing the original.
                inventory = Inventory(
                    networks=[], source="Station Response Manager"
                )
                self.main_window.loaded_files[filepath] = inventory

            from obspy.core.inventory import Network
            net = Network(code="XX")
            inventory.networks.append(net)
            self._push_undo(("add_network", inventory, net))
            new_item = self._add_network_to_tree(selected_item, net)
            selected_item.setExpanded(True)
            self._focus_tree_item(new_item)
            self._mark_changed()

        elif type_ == "network":
            net = obj
            sta = Station(
                code="STA", latitude=0.0, longitude=0.0, elevation=0.0
            )
            net.stations.append(sta)
            self._push_undo(("add_station", net, sta))
            new_item = self._add_station_to_tree(selected_item, sta)
            selected_item.setExpanded(True)
            self._focus_tree_item(new_item)
            self._mark_changed()

        elif type_ == "station":
            sta = obj
            chan = Channel(
                code="BHZ",
                location_code="",
                latitude=sta.latitude,
                longitude=sta.longitude,
                depth=0.0,
                elevation=sta.elevation,
                azimuth=0.0,
                dip=-90.0,
                sample_rate=100.0,
            )

            chan.response = Response()

            sta.channels.append(chan)
            self._push_undo(("add_channel", sta, chan))
            new_item = self._add_channel_to_tree(selected_item, chan)
            selected_item.setExpanded(True)
            self._focus_tree_item(new_item)
            self._mark_changed()

        else:
            QMessageBox.warning(
                self,
                "Invalid Target",
                "You can only add new items under File, "
                "Network, or Station.",
            )

    def _on_map_station_clicked(self, filepath, net_idx, sta_idx):
        for i in range(self.file_tree.topLevelItemCount()):
            file_item = self.file_tree.topLevelItem(i)
            data = file_item.data(0, Qt.UserRole)
            if not (data and data[0] == "file" and data[1] == filepath):
                continue
            if net_idx < file_item.childCount():
                net_item = file_item.child(net_idx)
                if sta_idx < net_item.childCount():
                    # Leaflet already opened the popup on the click; the
                    # guard keeps handle_selection_changed from re-centering
                    # the map for this map-originated selection.
                    self._syncing_from_map = True
                    try:
                        self._focus_tree_item(net_item.child(sta_idx))
                    finally:
                        self._syncing_from_map = False
            return

    def _marker_key_for_item(self, sta_item):
        net_item = sta_item.parent()
        file_item = net_item.parent() if net_item else None
        data = file_item.data(0, Qt.UserRole) if file_item else None
        if not data or data[0] != "file":
            return None
        return _marker_key(
            data[1],
            file_item.indexOfChild(net_item),
            net_item.indexOfChild(sta_item),
        )

    def handle_selection_changed(self):
        if self._syncing_from_map:
            return
        selected_items = self.file_tree.selectedItems()
        if not selected_items:
            return

        item = selected_items[0]
        data = item.data(0, Qt.UserRole)
        if data and data[0] == "station":
            sta = data[1]
            try:
                key = self._marker_key_for_item(item)
                if key is not None:
                    js = f"highlightStation({json.dumps(key)});"
                else:
                    js = f"focusOnStation({sta.latitude}, {sta.longitude});"
                self.map_view.page().runJavaScript(js)
            except Exception:
                pass

    def on_right_tab_changed(self, index):
        widget = self.right_tabs.widget(index)
        if widget is self.timeline_widget:
            if self.timeline_widget._needs_initial_fit:
                QTimer.singleShot(
                    50, self.timeline_widget._initial_fit
                )

    def update_timeline(self):
        # Set before every rebuild — loads, refresh, edits, theme and font
        # changes all come through here — so the filter survives them.
        # Same group key as TimelineWidget.group_stations.
        groups = {
            (f"{net.code}.{sta.code}", fp)
            for fp, _ni, _si, net, sta in self._flagged_stations()
        } if self._issues_only else None
        if self._instrument_groups is not None:
            groups = (self._instrument_groups if groups is None
                      else groups & self._instrument_groups)
        self.timeline_widget.issue_groups = groups
        self.timeline_widget.update_timeline(
            self.main_window.loaded_files
        )

    def update_instruments(self):
        # Same issues-only filter as the map and timeline: the stations the
        # filtered tree shows, by identity.
        issue_stations = {
            id(sta) for _fp, _ni, _si, _net, sta in self._flagged_stations()
        } if self._issues_only else None
        self.instruments_widget.set_data(
            self.main_window.loaded_files, self.main_window.nrl_index,
            issue_stations,
        )

    def open_from_timeline(
        self, filepath, net_code, sta_code, chan_code,
        loc_code="", start_ts=0.0,
    ):
        inventory = self.main_window.loaded_files.get(filepath)
        if inventory is None:
            return
        explorer = self.main_window.open_explorer_tab(
            filepath, inventory, force_new=True
        )
        if explorer:
            explorer.navigate_to(
                net_code, sta_code, chan_code,
                loc_code=loc_code, start_ts=start_ts,
            )

    def refresh_theme(self):
        self.timeline_widget.refresh_theme()
        self.instruments_widget.refresh_theme()
        self.update_timeline()

    def refresh(self):
        self._stale = False
        self._recompute_instrument_filter()
        self.file_tree.clear()
        self.all_stations.clear()
        self.network_colors.clear()
        for filepath, inventory in self.main_window.loaded_files.items():
            # Markers and timeline are pushed once below; per-file pushes
            # would rebuild them len(loaded_files) times per refresh.
            self.add_file_to_tree(filepath, inventory,
                                  defer_side_views=True)
        self._apply_issue_filter()
        self._push_markers()
        self.update_timeline()
        self.update_instruments()

    def mark_stale(self):
        """Another tab edited the inventory this tree renders.

        Without this the tree keeps showing deleted stations: selecting
        one and pressing Delete matched nothing and silently did nothing,
        and copying one could resurrect it into the next save."""
        self._stale = True
        if self.isVisible():
            self._refresh_if_stale()

    def _refresh_if_stale(self):
        if not self._stale:
            return
        self._stale = False
        self.refresh()
        self.main_window.update_status_bar()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_if_stale()

    def _refresh_side_views(self):
        # Rebuild map markers, timeline and status bar after a structural
        # edit in the file tree (new / paste / delete), which otherwise leave
        # these views stale.
        self.all_stations = []
        for filepath, inventory in self.main_window.loaded_files.items():
            self.all_stations.extend(
                self._station_markers_for_file(filepath, inventory)
            )
        self._recompute_instrument_filter()
        self._push_markers()
        self.update_timeline()
        self.update_instruments()
        self.main_window.update_status_bar()

    def _filepath_for_object(self, obj):
        """Which loaded file owns ``obj`` (an Inventory, Network or
        Station) — the parent an undo op mutates.

        Identity, not equality: two loaded files can hold equal networks.
        Undo is LIFO, so an op's parent is always still attached when that
        op is applied or reversed (a parent's own removal is undone
        first), which is why this can be resolved lazily instead of being
        baked into the op tuple."""
        for fp, inv in self.main_window.loaded_files.items():
            if inv is obj:
                return fp
            for net in inv.networks:
                if net is obj:
                    return fp
                for sta in net.stations:
                    if sta is obj:
                        return fp
        return None

    def _notify_changed(self, op):
        """Mark the edited file dirty and every other view of it stale."""
        notify_inventory_changed(
            self.main_window,
            filepath=self._filepath_for_object(op[1]),
            source=self,
        )

    def _push_undo(self, op):
        self.redo_stack.clear()
        self.undo_stack.append(op)
        self._notify_changed(op)
        self._sync_history_buttons()

    def _op_list(self, op):
        # Ops are (tag, parent, obj[, idx]); the tag suffix names which
        # child list of parent was mutated.
        kind = op[0].split("_", 1)[1]
        return getattr(op[1], kind + "s")

    def _apply_reverse(self, op):
        seq, obj = self._op_list(op), op[2]
        if op[0].startswith("add_"):
            idx = _identity_index(seq, obj)
            if idx is not None:
                del seq[idx]
        else:
            # delete_* — re-insert where it was so tree positions keep
            # matching inventory indices (map markers key by position).
            seq.insert(op[3], obj)

    def _apply_forward(self, op):
        seq, obj = self._op_list(op), op[2]
        if op[0].startswith("add_"):
            if _identity_index(seq, obj) is None:
                seq.append(obj)
        else:
            idx = _identity_index(seq, obj)
            if idx is not None:
                del seq[idx]

    def undo(self):
        if not self.undo_stack:
            return
        # Peek, apply, then move: popping before the apply would lose the
        # op from both stacks on failure — the mutation would stay while
        # has_unsaved_changes() could go False.
        op = self.undo_stack[-1]
        try:
            self._apply_reverse(op)
            self.undo_stack.pop()
            self.redo_stack.append(op)
            self._notify_changed(op)
        except Exception as e:
            QMessageBox.warning(
                self, "Undo Error", f"Failed to undo: {e}"
            )
        self._after_history_change()

    def redo(self):
        if not self.redo_stack:
            return
        op = self.redo_stack[-1]
        try:
            self._apply_forward(op)
            self.redo_stack.pop()
            # Append directly: _push_undo would clear the redo stack.
            self.undo_stack.append(op)
            self._notify_changed(op)
        except Exception as e:
            QMessageBox.warning(
                self, "Redo Error", f"Failed to redo: {e}"
            )
        self._after_history_change()

    def _sync_history_buttons(self):
        self.undo_btn.setEnabled(bool(self.undo_stack))
        self.redo_btn.setEnabled(bool(self.redo_stack))

    def clear_history(self):
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._sync_history_buttons()

    def _after_history_change(self):
        # refresh() rebuilds the tree, map markers and timeline, but not
        # the status bar.
        self.refresh()
        self.main_window.update_status_bar()
        self._sync_history_buttons()

    def _mark_changed(self):
        # Refresh dependent views after a structural edit; unsaved state
        # is tracked by the undo stack (see has_unsaved_changes).
        self._refresh_side_views()
