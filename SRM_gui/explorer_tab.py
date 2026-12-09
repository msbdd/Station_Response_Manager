from PyQt5.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QPushButton,
    QLabel,
    QTreeWidget,
    QTreeWidgetItem,
    QMessageBox,
    QLineEdit,
    QInputDialog,
    QHBoxLayout,
)
from PyQt5.QtGui import QColor, QBrush
from PyQt5.QtCore import Qt
from obspy import UTCDateTime
from obspy.core.inventory import Station, Channel
from obspy.core.inventory.response import Response
from obspy.core.inventory.util import Equipment
from SRM_core.instrumentation import (
    DETECTED,
    ROLES,
    apply_pick,
    classify_pick,
    detected_equipment,
    resolve_instruments,
    stated_name,
)
from SRM_gui.instrument_ui import (
    clear_entry_style, entry_tooltip, style_entry,
)
from SRM_gui.validation_ui import (
    build_issue_items, flag_issue, has_issue_flag,
)
import logging


logger = logging.getLogger(__name__)

_BASELINE_ROLE = Qt.UserRole + 1
_FIELDS_CACHE = {}


def _editable_attrs(obj):
    cls = type(obj)
    cached = _FIELDS_CACHE.get(cls)
    if cached is not None:
        return cached
    names = []
    for name in dir(obj):
        if name.startswith("_"):
            continue
        try:
            val = getattr(obj, name)
        except Exception:
            continue
        if callable(val):
            continue
        names.append(name)
    names.sort()
    _FIELDS_CACHE[cls] = names
    return names


def notify_inventory_changed(main_window, filepath=None, source=None):
    """Tell the host window an editor mutated the shared inventory.

    Every other view of ``filepath`` renders the same objects, so the
    Manager's tree/map/timeline/issue counts and any sibling Explorer go
    stale on each edit made here; ``filepath`` also marks the file dirty
    so Save All knows it has to write it. ``source`` is the view that
    made the edit, which needs no refresh of its own. Optional service:
    a host that doesn't provide it (a bare harness) simply gets no
    notification."""
    notify = getattr(main_window, "mark_inventory_changed", None)
    if not callable(notify):
        return
    try:
        notify(filepath=filepath, source=source)
    except Exception:
        logger.exception("Inventory-change notification failed")


def _identity_index(seq, obj):
    """Index of ``obj`` in ``seq`` by identity, or None.

    ObsPy inventory objects compare by attribute equality, so ``list.index``
    / ``remove`` can hit an equal twin — e.g. two epochs of the same channel
    code. Structural edits must always target the exact object."""
    for i, x in enumerate(seq):
        if x is obj:
            return i
    return None


def _is_hidden(item):
    """Whether ``item`` is invisible: it or one of its ancestors is hidden."""
    while item is not None:
        if item.isHidden():
            return True
        item = item.parent()
    return False


def _clear_hidden_current(tree):
    """Clear ``tree``'s current row if a filter has hidden it.

    Qt keeps a hidden row current, and the views' buttons act on
    currentItem(): Delete would remove a row the user cannot see.
    Returns whether anything was cleared."""
    if not _is_hidden(tree.currentItem()):
        return False
    tree.clearSelection()
    tree.setCurrentItem(None)
    return True


class ExplorerTab(QWidget):
    def __init__(self, filepath, main_window):
        super().__init__()
        self.filepath = filepath
        self.main_window = main_window
        self.current_inventory = None
        self.undo_stack = []
        self.redo_stack = []
        self._suppress_edits = False
        self._item_index = {}
        self._baseline_snapshot = {}
        self._stale = False
        # Window-wide View > Show Only Stations with Metadata Issues.
        self._issues_only = False

        layout = QVBoxLayout(self)

        top_layout = QHBoxLayout()
        self.object_label = QLabel("No item selected")
        self.new_button = QPushButton("New")
        self.new_button.setEnabled(True)
        self.new_button.clicked.connect(self.create_new_field)
        top_layout.addWidget(self.object_label)
        self.delete_button = QPushButton("Delete")
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self.delete_selected)
        top_layout.addStretch()
        top_layout.addWidget(self.new_button)
        top_layout.addWidget(self.delete_button)
        layout.addLayout(top_layout)
        # Filters
        search_layout = QHBoxLayout()
        self.station_filter = QLineEdit()
        self.station_filter.setPlaceholderText(
            "Filter by network or station..."
        )
        self.station_filter.setClearButtonEnabled(True)
        self.station_filter.textChanged.connect(self.filter_tree)
        search_layout.addWidget(self.station_filter, 1)
        search_layout.addSpacing(4)
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Property filter...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self.filter_tree)
        search_layout.addWidget(self.search_bar, 1)
        layout.addLayout(search_layout)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Field", "Value"])
        self.tree.itemChanged.connect(self.handle_tree_edit)
        self.tree.itemDoubleClicked.connect(self.handle_tree_double_click)
        layout.addWidget(self.tree)
        self.tree.setColumnWidth(0, 300)
        self.tree.setColumnWidth(1, 150)
        self.tree.itemSelectionChanged.connect(self.on_tree_selection_changed)
        self.info_label = QLabel(f"Loaded file: {filepath}")
        layout.addWidget(self.info_label)

        # Undo/redo are driven by the window-level Edit menu, which
        # dispatches to the current tab: a WidgetWithChildrenShortcut
        # here would be dead whenever focus sat outside this subtree and
        # would clash with the menu's shortcuts.

    def navigate_to(
        self, net_code, sta_code, chan_code,
        loc_code="", start_ts=0.0,
    ):
        # Find and select/expand a specific network/station/channel.
        from SRM_core.utils import utc_to_ts

        for ni in range(self.tree.topLevelItemCount()):
            net_item = self.tree.topLevelItem(ni)
            if net_item.text(0) != f"Network: {net_code}":
                continue
            net_item.setExpanded(True)
            if not sta_code:
                self._select_shown(net_item)
                return

            # A station code may appear multiple times under the same
            # network when StationXML has separate <Station> blocks for
            # different operational periods. Search across all of them.
            sta_items = [
                net_item.child(si)
                for si in range(net_item.childCount())
                if net_item.child(si).text(0) == f"Station: {sta_code}"
            ]
            if not sta_items:
                return
            # When filtering hides some of the blocks, land on a shown one.
            first_sta = next(
                (s for s in sta_items if not _is_hidden(s)), sta_items[0]
            )

            for s in sta_items:
                s.setExpanded(True)

            if not chan_code:
                self._select_shown(first_sta)
                return

            best_item = None
            best_diff = None
            for sta_item in sta_items:
                for ci in range(sta_item.childCount()):
                    chan_item = sta_item.child(ci)
                    ref = chan_item.data(0, Qt.UserRole)
                    if not (
                        ref and isinstance(ref, tuple)
                        and ref[0] == "channel"
                    ):
                        continue
                    ch = ref[1]
                    if ch.code != chan_code:
                        continue
                    # Match timeline.py's "--" sentinel for empty loc.
                    cur_loc = ch.location_code or "--"
                    if loc_code and cur_loc != loc_code:
                        continue
                    if start_ts and ch.start_date:
                        ts = utc_to_ts(ch.start_date) or 0
                        diff = abs(ts - start_ts)
                        if best_diff is None or diff < best_diff:
                            best_diff = diff
                            best_item = chan_item
                    elif best_item is None:
                        best_item = chan_item

            if best_item:
                best_item.setExpanded(True)
                self._select_shown(best_item)
                return

            # Channel not found in any matching station — fall back.
            self._select_shown(first_sta)
            return

    def reveal(self, ref):
        """Select and scroll to the row of ``ref``, a ("station", sta) or
        ("channel", chan) tuple taken from another view of this inventory,
        or an instrument's ("equipment"|"detected", chan, attr) row.

        Matched by identity rather than by code (as navigate_to does), so
        the right block is found even when epochs share a code. A row the
        filters hide is shown anyway (see _show_despite_filters). Returns
        whether the row was found."""
        self._refresh_if_stale()
        item = self._find_tree_item_by_data(ref)
        if item is None:
            return False
        self._show_despite_filters(item)
        self._focus_tree_item(item)
        return True

    def _select_shown(self, item):
        self._show_despite_filters(item)
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)

    def _show_despite_filters(self, item):
        """Unhide ``item``, with its whole station, if the filters hide it.

        A row the user navigated to from another view must not end up
        selected but invisible. Clearing the filters instead would throw
        away typed filter text, and the issues-only filter is window-wide
        (View menu); the next filter pass simply re-applies them."""
        if not _is_hidden(item):
            return
        node = item
        while node is not None:
            data = node.data(0, Qt.UserRole)
            if (isinstance(data, tuple) and data
                    and isinstance(data[0], str) and data[0] == "station"):
                self._filter_prop(node, "")  # unhides the whole subtree
                break
            node = node.parent()
        node = item
        while node is not None:
            node.setHidden(False)
            node = node.parent()

    # Editable fields per type — from ObsPy's actual attributes
    # This needs to be changed if moved to a different ObsPy version...
    _NETWORK_FIELDS = [
        "alternate_code", "description", "end_date", "historical_code",
        "restricted_status", "source_id", "start_date",
        "total_number_of_stations",
    ]
    _STATION_FIELDS = [
        "alternate_code", "creation_date", "description", "end_date",
        "geology", "historical_code", "restricted_status", "source_id",
        "start_date", "termination_date", "vault", "water_level",
    ]
    _CHANNEL_FIELDS = [
        "alternate_code", "calibration_units",
        "calibration_units_description",
        "clock_drift_in_seconds_per_sample", "description", "end_date",
        "historical_code", "restricted_status", "source_id", "start_date",
        "water_level",
    ]
    # Typed fields, keyed by attribute NAME: their current value can be
    # None or a seeded placeholder, so branching on the value's type would
    # miss them — and several have validating ObsPy setters that raise on
    # a raw string (an unhandled exception in a Qt slot aborts the whole
    # process under PyQt5).
    # ObsPy's Equipment has no setters for its dates, so without parsing
    # here an edit of those would store the raw text.
    _DATE_FIELDS = {
        "start_date", "end_date", "creation_date", "termination_date",
        "installation_date", "removal_date",
    }
    _FLOAT_FIELDS = {"water_level", "clock_drift_in_seconds_per_sample"}
    _INT_FIELDS = {"total_number_of_stations"}
    _ENUM_FIELDS = {
        "restricted_status": ("open", "closed", "partial"),
    }
    # StationXML types these as anyURI. ObsPy only warns on a bad value and
    # then writes it anyway, so an unchecked one ships an invalid file — and
    # the "—" placeholder every other swallowed-"" field gets is itself not
    # a URI. Seeded with a valid, obviously-placeholder local identifier.
    _URI_FIELDS = ("source_id",)
    _URI_PLACEHOLDER = "smi:local/unset"
    # A channel's stated instruments, shown as sub-nodes named after their
    # StationXML elements: (Channel attribute, label).
    _EQUIPMENT_NODES = (
        ("sensor", "Sensor"),
        ("data_logger", "DataLogger"),
        ("pre_amplifier", "PreAmplifier"),
    )
    _EQUIPMENT_FIELDS = [
        "description", "installation_date", "manufacturer", "model",
        "removal_date", "resource_id", "serial_number", "type", "vendor",
    ]

    @staticmethod
    def _equipment_ref(item):
        """``(channel, attr)`` for an instrument node, else None. Field rows
        hold ``(obj, field)``, so only the str tag marks a node."""
        ref = item.data(0, Qt.UserRole) if item is not None else None
        if (isinstance(ref, tuple) and len(ref) == 3
                and isinstance(ref[0], str) and ref[0] == "equipment"):
            return ref[1], ref[2]
        return None

    def _detected_entries(self, chan):
        """``{Channel attribute: entry}`` for each instrument the NRL
        detects on ``chan`` where its StationXML names none. A host
        without an NRL index (a bare harness) detects nothing."""
        nrl_index = getattr(self.main_window, "nrl_index", None)
        if nrl_index is None:
            return {}
        try:
            entries = resolve_instruments(nrl_index, chan.response, chan)
        except Exception:
            # Detection only adds hints: a failure in it must not cost
            # the user the tree they edit in.
            logger.exception("Instrument detection failed for %s",
                             getattr(chan, "code", "?"))
            return {}
        attrs = dict(ROLES)
        return {attrs[entry.role]: entry for entry in entries
                if entry.source == DETECTED}

    def _add_equipment_nodes(self, chan_item, chan):
        detected = self._detected_entries(chan)
        for attr, label in self._EQUIPMENT_NODES:
            equipment = getattr(chan, attr, None)
            if equipment is None:
                entry = detected.get(attr)
                if entry is not None:
                    # In the element's place: what the NRL detects, for a
                    # double-click to write into the file.
                    row = QTreeWidgetItem(chan_item, [label, ""])
                    row.setData(0, Qt.UserRole, ("detected", chan, attr))
                    self._show_detected(row, entry, attr)
                continue
            node = QTreeWidgetItem(chan_item, [label, ""])
            node.setData(0, Qt.UserRole, ("equipment", chan, attr))
            self._show_equipment_summary(node, chan, attr, detected)
            self.add_object_fields(node, equipment)

    def _show_detected(self, row, entry, attr):
        """Show ``entry``, a detected instrument, on ``row``: italic in its
        role colour like every view's detections, with what the detection
        rests on and what a double-click does."""
        element = dict(self._EQUIPMENT_NODES)[attr]
        row.setText(1, f"{entry.name} (detected)")
        style_entry(row, entry, (0, 1))
        if detected_equipment(entry.role, entry.detection) is not None:
            hint = (f"Double-click to write it into the StationXML as "
                    f"<{element}> and edit its model.")
        else:
            hint = ("Only the NRL's GenericUnity entries match: unity "
                    "placeholders, which name no instrument to write.")
        tooltip = f"{entry_tooltip(entry)}\n\n{hint}"
        for col in (0, 1):
            row.setToolTip(col, tooltip)

    def _show_equipment_summary(self, node, chan, attr, detected=None):
        """An instrument node shows the name its element states; one that
        names none (a serial number or dates only) shows what the NRL
        detects instead, if anything. ``detected`` is the channel's
        ``_detected_entries`` when the caller already has them."""
        name = stated_name(getattr(chan, attr, None))
        entry = None
        if name is None:
            if detected is None:
                detected = self._detected_entries(chan)
            entry = detected.get(attr)
        if entry is not None:
            self._show_detected(node, entry, attr)
            return
        node.setText(1, name or "")
        clear_entry_style(node, (0, 1))
        for col in (0, 1):
            node.setToolTip(col, "")

    def _refresh_equipment_summary(self, node):
        """Re-read an instrument node's summary after one of its element's
        fields changed."""
        equipment_ref = self._equipment_ref(node)
        if equipment_ref is None:
            return
        chan, attr = equipment_ref
        # The node has no (obj, field) ref: an itemChanged reaching
        # handle_tree_edit for it must be suppressed.
        was = self._suppress_edits
        self._suppress_edits = True
        try:
            self._show_equipment_summary(node, chan, attr)
        finally:
            self._suppress_edits = was

    def _detected_target(self, item):
        """``(channel, attr)`` when ``item`` shows a detected instrument a
        double-click writes: a detected row, or the node of an element
        that names no model. Else None."""
        ref = item.data(0, Qt.UserRole) if item is not None else None
        if not (isinstance(ref, tuple) and len(ref) == 3
                and isinstance(ref[0], str)):
            return None
        tag, chan, attr = ref
        if tag == "detected":
            return chan, attr
        if (tag == "equipment"
                and stated_name(getattr(chan, attr, None)) is None
                and attr in self._detected_entries(chan)):
            return chan, attr
        return None

    def write_detected_instrument(self, chan, attr):
        """Write what the NRL detects as ``chan``'s ``attr`` instrument into
        the StationXML, then open its model line for editing: a detection
        is a starting point, often a family to narrow down to one model.

        Only an instrument the file leaves unnamed is written. An absent
        element is created; a nameless one (serial number or dates only)
        is named in place and keeps everything it states. Escape leaves
        the detected text written, and one undo takes the write back."""
        entry = self._detected_entries(chan).get(attr)
        picked = (detected_equipment(entry.role, entry.detection)
                  if entry is not None else None)
        if entry is not None and picked is None:
            element = dict(self._EQUIPMENT_NODES)[attr]
            QMessageBox.information(
                self, "Nothing to Write",
                "The response matches only the NRL's GenericUnity "
                "entries: unity placeholders used when the real instrument "
                "is unknown. They name no instrument, so nothing was "
                f"written.\n\nAdd the <{element}> with New on the channel "
                "if you know the instrument."
            )
            return
        if picked is None or classify_pick(chan, attr, picked) != "fill":
            # A stale row: the channel names this instrument by now. A
            # stated instrument is never replaced from a detection.
            self.populate_tree(self.current_inventory)
            return
        edits = apply_pick(chan, attr, picked)
        if not edits:
            return
        self._push_undo(("edit_many", edits))
        self.populate_tree(self.current_inventory)
        element = getattr(chan, attr, None)
        row = self._item_index.get((id(element), "model"))
        if row is None:
            return
        self._show_despite_filters(row)
        self._focus_tree_item(row)
        # Opened from inside the double-click: the rebuild above has
        # destroyed the clicked row, so Qt's own double-click handling
        # stops at its invalidated index and leaves this editor open.
        self.tree.editItem(row, 1)

    def _find_header_item(self, item):
        # Walk up to the nearest Network/Station/Channel/instrument header
        while item:
            if self._equipment_ref(item) is not None:
                return item
            label = item.text(0)
            for prefix in ("Network: ", "Station: ", "Channel: "):
                if label.startswith(prefix):
                    return item
            item = item.parent()
        return None

    def _get_obj_for_header(self, header_item):
        # Get the ObsPy object for a Network/Station/Channel header
        equipment_ref = self._equipment_ref(header_item)
        if equipment_ref is not None:
            chan, attr = equipment_ref
            return getattr(chan, attr, None)
        label = header_item.text(0)
        inv = self.current_inventory
        if label.startswith("Network: "):
            # Resolve via the stored object ref so an inline code edit (which
            # leaves the header label stale) doesn't break resolution.
            ref = header_item.data(0, Qt.UserRole)
            if ref and isinstance(ref, tuple) and ref[0] == "network":
                return ref[1]
            code = label.replace("Network: ", "").strip()
            return next(
                (n for n in inv.networks if n.code == code), None
            )
        elif label.startswith("Station: "):
            ref = header_item.data(0, Qt.UserRole)
            if ref and isinstance(ref, tuple) and ref[0] == "station":
                return ref[1]
        elif label.startswith("Channel: "):
            ref = header_item.data(0, Qt.UserRole)
            if ref and isinstance(ref, tuple) and ref[0] == "channel":
                return ref[1]
            # Fallback for items without a ref: match by code. Ambiguous
            # when epochs share a code — the stored ref above avoids that.
            sta_header = header_item.parent()
            if sta_header:
                sta_ref = sta_header.data(0, Qt.UserRole)
                if sta_ref and sta_ref[0] == "station":
                    chan_code = label.replace("Channel: ", "").strip()
                    for ch in sta_ref[1].channels:
                        if ch.code == chan_code:
                            return ch
        return None

    def _missing_fields(self, obj, whitelist):
        # Return whitelist fields that are currently None or empty
        return [
            a for a in whitelist
            if getattr(obj, a, None) in (None, "")
        ]

    @classmethod
    def _set_field(cls, obj, field):
        """Seed a missing field so an editable row appears for it.

        Typed fields get a typed placeholder: ObsPy's validating setters
        reject "" outright (date/int/float fields), and a str seed would
        make handle_tree_edit store untyped text that serializes as
        garbage and silently vanishes on reload."""
        if field in cls._DATE_FIELDS:
            setattr(obj, field, UTCDateTime())
            return
        if field in cls._FLOAT_FIELDS:
            setattr(obj, field, 0.0)
            return
        if field in cls._INT_FIELDS:
            setattr(obj, field, 0)
            return
        if field in cls._URI_FIELDS:
            setattr(obj, field, cls._URI_PLACEHOLDER)
            return
        # Try empty string first
        setattr(obj, field, "")
        if getattr(obj, field, None) is not None:
            return
        # ObsPy swallowed it — use a non-empty placeholder
        setattr(obj, field, "—")

    def create_new_field(self):
        item = self.tree.currentItem()
        if not item:
            QMessageBox.warning(self, "No Selection", "Please select an item.")
            return

        header = self._find_header_item(item)
        if not header:
            QMessageBox.warning(
                self, "Invalid Selection",
                "Select a Network, Station, Channel, or one of their fields."
            )
            return

        label = header.text(0)
        obj = self._get_obj_for_header(header)
        # `is None`, not falsiness: ObsPy defines __len__ on Network and
        # Station as their child count, so a freshly created (still
        # childless) one is falsy and would be reported as unresolved.
        if obj is None:
            QMessageBox.warning(self, "Error", "Could not resolve object.")
            return

        # "New <Sensor>"-style choices: an instrument element the channel
        # does not state yet, mapped to its Channel attribute.
        new_equipment = {}
        if self._equipment_ref(header) is not None:
            field_choices = self._missing_fields(
                obj, self._EQUIPMENT_FIELDS
            )
            new_item_label = None
        elif label.startswith("Network: "):
            field_choices = self._missing_fields(obj, self._NETWORK_FIELDS)
            new_item_label = "New Station"
        elif label.startswith("Station: "):
            field_choices = self._missing_fields(obj, self._STATION_FIELDS)
            new_item_label = "New Channel"
        elif label.startswith("Channel: "):
            field_choices = self._missing_fields(obj, self._CHANNEL_FIELDS)
            new_item_label = None
            new_equipment = {
                f"New {node_label}": attr
                for attr, node_label in self._EQUIPMENT_NODES
                if getattr(obj, attr, None) is None
            }
        else:
            return

        choices = []
        if new_item_label:
            choices.append(new_item_label)
        choices.extend(new_equipment)
        choices.extend(field_choices)

        if not choices:
            QMessageBox.information(
                self, "Info", "No missing editable fields."
            )
            return

        choice, ok = QInputDialog.getItem(
            self, "New", "Select what to add:", choices, editable=False,
        )
        if not ok:
            return

        new_ref = None
        if choice == "New Station":
            sta = Station(
                code="STA", latitude=0.0, longitude=0.0, elevation=0.0
            )
            obj.stations.append(sta)
            self._push_undo(("add_station", obj, sta))
            new_ref = ("station", sta)
        elif choice == "New Channel":
            chan = Channel(
                code="BHZ", location_code="",
                latitude=obj.latitude, longitude=obj.longitude,
                depth=0.0, elevation=obj.elevation,
                azimuth=0.0, dip=-90.0, sample_rate=100.0,
            )
            chan.response = Response()
            obj.channels.append(chan)
            self._push_undo(("add_channel", obj, chan))
            new_ref = ("channel", chan)
        elif choice in new_equipment:
            # An empty element (<Sensor/> is valid StationXML); its fields
            # are added with New on the instrument node.
            attr = new_equipment[choice]
            setattr(obj, attr, Equipment())
            self._push_undo(("add_field", obj, attr, None))
            new_ref = ("equipment", obj, attr)
        else:
            prev_value = getattr(obj, choice, None)
            try:
                self._set_field(obj, choice)
            except Exception as e:
                # Backstop: letting a setter error escape this clicked
                # slot would abort the process under PyQt5.
                QMessageBox.warning(
                    self, "New Field",
                    f"Could not create field \"{choice}\": {e}"
                )
                return
            self._push_undo(("add_field", obj, choice, prev_value))
        self.populate_tree(self.current_inventory)
        if new_ref is not None:
            self._focus_tree_item(
                self._find_tree_item_by_data(new_ref)
            )
        else:
            self._focus_tree_item(
                self._item_index.get((id(obj), choice))
            )

    def add_object_fields(self, parent_item, obj):
        for field in _editable_attrs(obj):
            value = getattr(obj, field)
            if isinstance(value, UTCDateTime):
                item = QTreeWidgetItem(
                    parent_item, [field, str(value)]
                )
                item.setFlags(item.flags() | Qt.ItemIsEditable)
                item.setData(0, Qt.UserRole, (obj, field))
            elif isinstance(value, (str, float, int)):
                item = QTreeWidgetItem(
                    parent_item, [field, str(value)]
                )
                item.setFlags(item.flags() | Qt.ItemIsEditable)
                item.setData(0, Qt.UserRole, (obj, field))
            else:
                continue
            key = (id(obj), field)
            if key not in self._baseline_snapshot:
                self._baseline_snapshot[key] = value
            baseline_value = self._baseline_snapshot[key]
            item.setData(0, _BASELINE_ROLE, baseline_value)
            if self._values_differ(value, baseline_value):
                self._apply_modified_style(item, True)
            self._item_index[key] = item

    @staticmethod
    def _values_differ(current, baseline):
        if isinstance(current, UTCDateTime) or isinstance(
            baseline, UTCDateTime
        ):
            return str(current) != str(baseline)
        return current != baseline

    def _apply_modified_style(self, item, modified):
        modified = bool(modified)
        font = item.font(1)
        font.setBold(modified)
        item.setFont(1, font)
        if modified:
            item.setForeground(1, QBrush(QColor("royalblue")))
            item.setData(1, Qt.UserRole, "modified")
        else:
            item.setForeground(1, QBrush())
            item.setData(1, Qt.UserRole, None)

    @staticmethod
    def _find_match(items, target, keys):
        for it in items:
            if all(
                getattr(it, k, None) == getattr(target, k, None) for k in keys
            ):
                return it
        return None

    def _save_tree_state(self):
        # Save expanded paths and selected item path.
        # Fixes new item creation
        expanded = set()
        selected_path = None
        sel = self.tree.currentItem()

        def walk(item, path=""):
            p = f"{path}/{item.text(0)}" if path else item.text(0)
            if item.isExpanded():
                expanded.add(p)
            if item is sel:
                nonlocal selected_path
                selected_path = p
            for i in range(item.childCount()):
                walk(item.child(i), p)

        for i in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(i))
        return expanded, selected_path

    def _restore_tree_state(self, expanded, selected_path):
        """Restore expanded paths and selection."""
        def walk(item, path=""):
            p = f"{path}/{item.text(0)}" if path else item.text(0)
            if p in expanded:
                item.setExpanded(True)
            if p == selected_path:
                self.tree.setCurrentItem(item)
            for i in range(item.childCount()):
                walk(item.child(i), p)

        for i in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(i))

    def _find_tree_item_by_data(self, ref):
        def matches(data):
            # Payload objects must match by identity: ObsPy objects
            # compare by value, so `==` would land on the first equal
            # twin (e.g. the second identical new station would focus —
            # and then edit — the first one).
            if not (isinstance(data, tuple) and isinstance(ref, tuple)
                    and len(data) == len(ref)):
                return data is ref
            return all(
                a is b or (isinstance(a, str) and a == b)
                for a, b in zip(data, ref)
            )

        def walk(item):
            if matches(item.data(0, Qt.UserRole)):
                return item
            for i in range(item.childCount()):
                found = walk(item.child(i))
                if found is not None:
                    return found
            return None

        for i in range(self.tree.topLevelItemCount()):
            found = walk(self.tree.topLevelItem(i))
            if found is not None:
                return found
        return None

    def _focus_tree_item(self, item):
        if item is None:
            return
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)

    def mark_stale(self):
        """Another view edited the inventory this tree renders.

        Without this the tree keeps showing stations the Manager (or a
        sibling Explorer view of the same file) already deleted: editing
        one writes to an object that is no longer in the inventory, so
        the session reports unsaved changes and the save silently drops
        them. Rebuilding on every keystroke would be far too expensive on
        a large inventory, so flag it and rebuild when next shown — the
        same deferral ManagerTab uses."""
        self._stale = True
        if self.isVisible():
            self._refresh_if_stale()

    def _refresh_if_stale(self):
        if not self._stale:
            return
        self._stale = False
        if self.current_inventory is not None:
            self.populate_tree(self.current_inventory)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_if_stale()

    def populate_tree(self, inv):
        expanded, selected_path = self._save_tree_state()
        self._stale = False
        self._suppress_edits = True
        self.tree.setUpdatesEnabled(False)
        self.tree.blockSignals(True)
        self.tree.clear()
        self._item_index = {}
        self.current_inventory = inv
        try:
            for net in inv.networks:
                net_item = QTreeWidgetItem([f"Network: {net.code}", ""])
                net_item.setData(0, Qt.UserRole, ("network", net))
                self.tree.addTopLevelItem(net_item)
                self.add_object_fields(net_item, net)
                net_has_issues = False

                for sta in net.stations:
                    sta_item = QTreeWidgetItem([f"Station: {sta.code}", ""])
                    sta_item.setData(0, Qt.UserRole, ("station", sta))
                    net_item.addChild(sta_item)
                    self.add_object_fields(sta_item, sta)
                    sta_has_issues = False

                    for chan in sta.channels:
                        chan_item = QTreeWidgetItem(
                            [f"Channel: {chan.code}", ""]
                        )
                        chan_item.setData(
                            0, Qt.UserRole, ("channel", chan)
                        )
                        sta_item.addChild(chan_item)
                        self.add_object_fields(chan_item, chan)
                        self._add_equipment_nodes(chan_item, chan)
                        resp = chan.response
                        if resp:
                            resp_item = QTreeWidgetItem(["Response", ""])
                            chan_item.addChild(resp_item)
                            resp_item.setData(
                                0, Qt.UserRole, ("response", chan.response)
                            )
                            resp_item.setFlags(
                                resp_item.flags()
                                | Qt.ItemIsSelectable
                                | Qt.ItemIsEnabled
                            )
                            if resp.instrument_sensitivity:
                                QTreeWidgetItem(
                                    resp_item,
                                    [
                                        "Sensitivity Value",
                                        str(resp.instrument_sensitivity.value),
                                    ],
                                )
                                QTreeWidgetItem(
                                    resp_item,
                                    [
                                        "Sensitivity Frequency",
                                        str(
                                            resp.instrument_sensitivity.
                                            frequency
                                        ),
                                    ],
                                )

                            for i, stage in enumerate(resp.response_stages):
                                stage_item = QTreeWidgetItem(
                                    [f"Stage {i+1}", type(stage).__name__]
                                )
                                resp_item.addChild(stage_item)

                                if hasattr(stage, "stage_gain"):
                                    QTreeWidgetItem(
                                        stage_item,
                                        ["Stage Gain", str(stage.stage_gain)],
                                    )

                                if hasattr(stage, "normalization_frequency"):
                                    QTreeWidgetItem(
                                        stage_item,
                                        [
                                            "Norm. Frequency",
                                            str(stage.normalization_frequency),
                                        ],
                                    )

                                if hasattr(stage, "poles"):
                                    poles_item = QTreeWidgetItem(
                                        stage_item, ["Poles", ""]
                                    )
                                    for j, p in enumerate(stage.poles):
                                        QTreeWidgetItem(
                                            poles_item,
                                            [
                                                f"Pole {j}",
                                                f"{p.real} + {p.imag}j",
                                            ],
                                        )

                                if hasattr(stage, "zeros"):
                                    zeros_item = QTreeWidgetItem(
                                        stage_item, ["Zeros", ""]
                                    )
                                    for j, z in enumerate(stage.zeros):
                                        QTreeWidgetItem(
                                            zeros_item,
                                            [
                                                f"Zero {j}",
                                                f"{z.real} + {z.imag}j",
                                            ],
                                        )

                        warn_item = build_issue_items(chan, two_columns=True)
                        if warn_item is not None:
                            chan_item.insertChild(0, warn_item)
                            flag_issue(chan_item)
                            sta_has_issues = True

                    if sta_has_issues:
                        flag_issue(sta_item)
                        net_has_issues = True

                if net_has_issues:
                    flag_issue(net_item)
        except Exception as e:
            QTreeWidgetItem(self.tree, ["Error", str(e)])
        try:
            if expanded or selected_path:
                self._restore_tree_state(expanded, selected_path)
            if (self.station_filter.text().strip()
                    or self.search_bar.text().strip()
                    or self._issues_only):
                self.filter_tree()
        finally:
            # Always re-enable, or one exception above would leave the
            # tree frozen and silently dropping every future edit.
            self.tree.blockSignals(False)
            self.tree.setUpdatesEnabled(True)
            self._suppress_edits = False

    def on_tree_selection_changed(self):
        item = self.tree.currentItem()
        if not item:
            self.new_button.setEnabled(False)
            self.delete_button.setEnabled(False)
            return

        label = item.text(0)
        in_response = label.startswith("Response") or label.startswith("Stage")

        if in_response:
            self.new_button.setEnabled(False)
            self.delete_button.setEnabled(False)
        else:
            self.new_button.setEnabled(
                self._find_header_item(item) is not None
            )
            # Deletable: Station, Channel, or an optional property field
            can_delete = (
                label.startswith("Station: ")
                or label.startswith("Channel: ")
                or self._equipment_ref(item) is not None
                or self._is_optional_field(item)
            )
            self.delete_button.setEnabled(can_delete)

    def _is_optional_field(self, item):
        """Check if item is a deletable (optional) property field."""
        ref = item.data(0, Qt.UserRole)
        if not ref or not isinstance(ref, tuple) or len(ref) != 2:
            return False
        _obj, field = ref
        if not isinstance(field, str):
            return False
        # Don't allow deleting core required fields
        required = {
            "code", "latitude", "longitude", "elevation",
            "depth", "azimuth", "dip", "sample_rate", "location_code",
        }
        return field not in required

    def delete_selected(self):
        item = self.tree.currentItem()
        if not item:
            return
        label = item.text(0)

        # Delete a Station
        if label.startswith("Station: "):
            ref = item.data(0, Qt.UserRole)
            if not ref or ref[0] != "station":
                return
            sta = ref[1]
            net_item = item.parent()
            if not net_item:
                return
            net_label = net_item.text(0)
            reply = QMessageBox.question(
                self, "Delete Station",
                f"Delete {label} from {net_label}?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            net_ref = net_item.data(0, Qt.UserRole)
            if net_ref and net_ref[0] == "network":
                net = net_ref[1]
                idx = _identity_index(net.stations, sta)
                if idx is not None:
                    del net.stations[idx]
                    self._push_undo(
                        ("delete_station", net, sta, idx)
                    )
            self.populate_tree(self.current_inventory)
            return

        # Delete a Channel
        if label.startswith("Channel: "):
            ref = item.data(0, Qt.UserRole)
            if not ref or ref[0] != "channel":
                return
            chan = ref[1]
            sta_item = item.parent()
            if not sta_item:
                return
            sta_ref = sta_item.data(0, Qt.UserRole)
            if not sta_ref or sta_ref[0] != "station":
                return
            sta = sta_ref[1]
            idx = _identity_index(sta.channels, chan)
            if idx is None:
                return
            reply = QMessageBox.question(
                self, "Delete Channel",
                f"Delete {label} from Station: {sta.code}?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            del sta.channels[idx]
            self._push_undo(("delete_channel", sta, chan, idx))
            self.populate_tree(self.current_inventory)
            return

        # Delete a stated instrument: the whole element
        equipment_ref = self._equipment_ref(item)
        if equipment_ref is not None:
            chan, attr = equipment_ref
            reply = QMessageBox.question(
                self, "Delete Instrument",
                f"Remove the channel's <{label}> and all its fields?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            old_value = getattr(chan, attr, None)
            setattr(chan, attr, None)
            self._push_undo(("delete_field", chan, attr, old_value))
            self.populate_tree(self.current_inventory)
            return

        # Delete an optional property field
        if self._is_optional_field(item):
            obj, field = item.data(0, Qt.UserRole)
            reply = QMessageBox.question(
                self, "Delete Field",
                f"Remove field \"{field}\"?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            old_value = getattr(obj, field, None)
            setattr(obj, field, None)
            self._push_undo(("delete_field", obj, field, old_value))
            self.populate_tree(self.current_inventory)

    def handle_tree_edit(self, item, column):
        if column != 1 or self._suppress_edits:
            return

        ref = item.data(0, Qt.UserRole)
        if not (isinstance(ref, tuple) and len(ref) == 2):
            return

        ref_object, attr = ref
        new_value = item.text(1)

        old_value = getattr(ref_object, attr, None)
        try:
            # Name-based branches first: the current value may be None or
            # a placeholder, so its type says nothing about the field's.
            if attr in self._DATE_FIELDS:
                new_value = (
                    UTCDateTime(new_value) if new_value.strip() else None
                )
            elif attr in self._INT_FIELDS:
                new_value = int(new_value) if new_value.strip() else None
            elif attr in self._FLOAT_FIELDS:
                new_value = float(new_value) if new_value.strip() else None
            elif isinstance(old_value, UTCDateTime):
                new_value = UTCDateTime(new_value)
            elif isinstance(old_value, float):
                new_value = float(new_value)
            elif isinstance(old_value, int):
                new_value = int(new_value)

            if attr in self._URI_FIELDS and str(new_value).strip():
                # ObsPy's own rule: "scheme:path", both parts non-blank.
                candidate = str(new_value).strip()
                scheme, _, path = candidate.partition(":")
                if not (scheme.strip() and path.strip()):
                    raise ValueError(
                        "must be a URI, e.g. "
                        f"{self._URI_PLACEHOLDER} or https://example.org"
                    )
                new_value = candidate

            allowed = self._ENUM_FIELDS.get(attr)
            if allowed is not None and str(new_value).strip():
                candidate = str(new_value).strip().lower()
                if candidate not in allowed:
                    raise ValueError(
                        "must be one of " + ", ".join(allowed)
                    )
                new_value = candidate

            setattr(ref_object, attr, new_value)
            self._push_undo(("edit", ref_object, attr, old_value))

            baseline_value = item.data(0, _BASELINE_ROLE)
            self._suppress_edits = True
            try:
                self._apply_modified_style(
                    item, self._values_differ(new_value, baseline_value)
                )
            finally:
                self._suppress_edits = False
            self._refresh_equipment_summary(item.parent())

        except Exception as e:
            QMessageBox.warning(
                self, "Edit Error", f"Failed to update {attr}: {e}"
            )
            self._suppress_edits = True
            item.setText(1, str(old_value))
            self._suppress_edits = False

    def handle_tree_double_click(self, item, column):
        target = self._detected_target(item)
        if target is not None:
            self.write_detected_instrument(*target)
            return
        data = item.data(0, Qt.UserRole)
        if data and isinstance(data, tuple) and data[0] == "response":
            response = data[1]

            chan_item = item.parent() if item.parent() else None
            sta_item = (
                chan_item.parent()
                if chan_item and chan_item.parent()
                else None
            )
            net_item = (
                sta_item.parent() if sta_item and sta_item.parent() else None
            )

            if not (chan_item and sta_item and net_item):
                QMessageBox.warning(
                    self, "Error", "Could not identify response hierarchy."
                )
                return

            chan_code = chan_item.text(0).replace("Channel: ", "").strip()
            sta_code = sta_item.text(0).replace("Station: ", "").strip()
            net_code = net_item.text(0).replace("Network: ", "").strip()

            # Include the location code so channels that share a code but
            # differ by location (e.g. 00.BHZ / 10.BHZ) get distinct ids.
            chan_ref = chan_item.data(0, Qt.UserRole)
            loc_code = ""
            channel = None
            if (chan_ref and isinstance(chan_ref, tuple)
                    and chan_ref[0] == "channel"):
                channel = chan_ref[1]
                loc_code = channel.location_code or ""
            unique_id = f"{net_code}.{sta_code}.{loc_code}.{chan_code}"

            self.main_window.open_response_tab(
                response_id=unique_id,
                response_data=response,
                explorer_tab=self,
                channel=channel,
            )

    def set_issues_only(self, on):
        """Show only stations with metadata issues, or all of them.

        Driven by the window-wide View menu toggle. With no on-screen
        checkbox, the tree header says when the filter is on."""
        on = bool(on)
        if on == self._issues_only:
            return
        self._issues_only = on
        self.tree.headerItem().setText(
            0, "Field (issues only)" if on else "Field"
        )
        self.filter_tree()

    def filter_tree(self):
        sta_text = self.station_filter.text().strip().upper()
        prop_text = self.search_bar.text().lower()
        issues_only = self._issues_only

        for ni in range(self.tree.topLevelItemCount()):
            net_item = self.tree.topLevelItem(ni)
            net_code = net_item.text(0).replace("Network: ", "").strip()
            net_matches = not sta_text or sta_text in net_code.upper()

            any_sta_visible = False
            for si in range(net_item.childCount()):
                sta_item = net_item.child(si)
                label = sta_item.text(0)
                if not label.startswith("Station: "):
                    # property field under network — handle with prop filter
                    self._filter_prop(sta_item, prop_text)
                    continue
                sta_code = label.replace("Station: ", "").strip()
                sta_visible = net_matches or sta_text in sta_code.upper()
                if issues_only and not has_issue_flag(sta_item):
                    sta_visible = False

                if sta_visible:
                    # Station matched — apply property filter inside
                    self._filter_prop(sta_item, prop_text)
                    any_sta_visible = True
                else:
                    sta_item.setHidden(True)

            # A matching network code alone keeps the network shown, which
            # would leave all-clean networks up when only issues are wanted.
            net_visible = any_sta_visible or (net_matches and not issues_only)
            net_item.setHidden(not net_visible)
            if net_visible and (sta_text or issues_only):
                net_item.setExpanded(True)

        if _clear_hidden_current(self.tree):
            # Re-sync New/Delete directly: inside populate_tree the tree's
            # signals are blocked, so itemSelectionChanged never fires.
            self.on_tree_selection_changed()

    def _filter_prop(self, item, prop_text):
        # Apply property text filter recursively. Show all if empty."""
        if not prop_text:
            item.setHidden(False)
            for i in range(item.childCount()):
                self._filter_prop(item.child(i), prop_text)
            return True

        child_match = False
        for i in range(item.childCount()):
            if self._filter_prop(item.child(i), prop_text):
                child_match = True

        item_text = (item.text(0) + item.text(1)).lower()
        visible = prop_text in item_text or child_match
        item.setHidden(not visible)
        if visible and prop_text:
            item.setExpanded(True)
        return visible

    def _notify_changed(self):
        """Mark this file dirty and every other view of it stale.

        Every path that mutates the inventory has to call this, undo and
        redo included: a redone edit that is not re-marked dirty is one
        Save All skips, i.e. silently discards."""
        notify_inventory_changed(
            self.main_window, filepath=self.filepath, source=self
        )

    def _push_undo(self, op):
        self.redo_stack.clear()
        self.undo_stack.append(op)
        self._notify_changed()

    def _apply_reverse(self, op):
        tag = op[0]
        if tag == "edit":
            _, ref_object, attr, old_value = op
            setattr(ref_object, attr, old_value)
            return ("field", ref_object, attr, old_value)
        if tag == "add_station":
            _, network, station = op
            idx = _identity_index(network.stations, station)
            if idx is not None:
                del network.stations[idx]
            return ("structural",)
        if tag == "add_channel":
            _, station, channel = op
            idx = _identity_index(station.channels, channel)
            if idx is not None:
                del station.channels[idx]
            return ("structural",)
        if tag == "add_field":
            _, obj, attr, prev_value = op
            setattr(obj, attr, prev_value)
            return ("structural",)
        if tag == "delete_station":
            _, network, station, index = op
            network.stations.insert(index, station)
            return ("structural",)
        if tag == "delete_channel":
            _, station, channel, index = op
            station.channels.insert(index, channel)
            return ("structural",)
        if tag == "delete_field":
            _, obj, attr, old_value = op
            setattr(obj, attr, old_value)
            return ("field", obj, attr, old_value)
        if tag == "edit_many":
            for obj, attr, old_value in reversed(op[1]):
                setattr(obj, attr, old_value)
            return ("structural",)
        return ("structural",)

    def _capture_forward(self, op):
        # Save what _apply_reverse is about to destroy so redo can restore
        # it. Structural ops already carry the object and index.
        if op[0] in ("edit", "add_field", "delete_field"):
            return getattr(op[1], op[2], None)
        if op[0] == "edit_many":
            return [getattr(obj, attr, None) for obj, attr, _old in op[1]]
        return None

    def _apply_forward(self, op, captured):
        tag = op[0]
        if tag == "edit":
            _, ref_object, attr, _old = op
            setattr(ref_object, attr, captured)
            return ("field", ref_object, attr, captured)
        if tag == "add_station":
            _, network, station = op
            if _identity_index(network.stations, station) is None:
                network.stations.append(station)
            return ("structural",)
        if tag == "add_channel":
            _, station, channel = op
            if _identity_index(station.channels, channel) is None:
                station.channels.append(channel)
            return ("structural",)
        if tag == "add_field":
            # Structural: the field row has to (re)appear in the tree.
            _, obj, attr, _prev = op
            setattr(obj, attr, captured)
            return ("structural",)
        if tag == "delete_station":
            _, network, station, _index = op
            idx = _identity_index(network.stations, station)
            if idx is not None:
                del network.stations[idx]
            return ("structural",)
        if tag == "delete_channel":
            _, station, channel, _index = op
            idx = _identity_index(station.channels, channel)
            if idx is not None:
                del station.channels[idx]
            return ("structural",)
        if tag == "delete_field":
            _, obj, attr, _old = op
            setattr(obj, attr, None)
            return ("structural",)
        if tag == "edit_many":
            # Redo puts back the very objects undo took away (a created
            # element included), so later edits on them stay live.
            for (obj, attr, _old), value in zip(op[1], captured):
                setattr(obj, attr, value)
            return ("structural",)
        return ("structural",)

    def undo(self):
        if not self.undo_stack:
            return
        # Peek, apply, then move: popping before the apply would lose the
        # op from both stacks on failure — the mutation would stay while
        # has_unsaved_changes() could go False.
        op = self.undo_stack[-1]
        fast = False
        try:
            captured = self._capture_forward(op)
            result = self._apply_reverse(op)
            self.undo_stack.pop()
            self.redo_stack.append((op, captured))
            # The inventory is already mutated here, so notify before the
            # row refresh below: a failure there must not lose the mark.
            self._notify_changed()
            if result[0] == "field":
                _, ref_object, attr, value = result
                fast = self._fast_update_item(ref_object, attr, value)
        except Exception as e:
            QMessageBox.warning(
                self, "Undo Error", f"Failed to undo: {e}"
            )
        if not fast:
            self.populate_tree(self.current_inventory)

    def redo(self):
        if not self.redo_stack:
            return
        op, captured = self.redo_stack[-1]
        fast = False
        try:
            result = self._apply_forward(op, captured)
            self.redo_stack.pop()
            # Append directly: _push_undo would clear the redo stack.
            self.undo_stack.append(op)
            self._notify_changed()
            if result[0] == "field":
                _, ref_object, attr, value = result
                fast = self._fast_update_item(ref_object, attr, value)
        except Exception as e:
            QMessageBox.warning(
                self, "Redo Error", f"Failed to redo: {e}"
            )
        if not fast:
            self.populate_tree(self.current_inventory)

    def _revert_all(self):
        while self.undo_stack:
            op = self.undo_stack.pop()
            try:
                self._apply_reverse(op)
            except Exception:
                pass
        self.redo_stack.clear()

    def _fast_update_item(self, ref_object, attr, value):
        item = self._item_index.get((id(ref_object), attr))
        if item is None:
            return False
        self._suppress_edits = True
        try:
            item.setText(1, str(value) if value is not None else "")
            baseline_value = item.data(0, _BASELINE_ROLE)
            self._apply_modified_style(
                item, self._values_differ(value, baseline_value)
            )
            self._refresh_equipment_summary(item.parent())
            if attr == "code":
                # filter_tree and navigate_to match on the header text,
                # so a rename must update it or filtering/navigation
                # keeps working against the old code.
                header = item.parent()
                if header is not None:
                    text = header.text(0)
                    for prefix in (
                        "Network: ", "Station: ", "Channel: ",
                    ):
                        if text.startswith(prefix):
                            header.setText(0, prefix + str(value))
                            break
        finally:
            self._suppress_edits = False
        return True
