"""Shared rendering of a channel's instruments in tree views.

The Manager tree shows the entries built by SRM_core.instrumentation:
what the StationXML states, else what the NRL index detects from the
response. Detected rows are italic and say so; stated rows are upright.
The Response tab shows both sides of each instrument, to compare them.
The rows carry no edit role data, so the editors' inline editing and
deletion machinery ignore them.
"""
from PyQt5.QtWidgets import QTreeWidgetItem
from PyQt5.QtGui import QColor, QBrush
from PyQt5.QtCore import Qt

from SRM_core.instrumentation import (
    DETECTED,
    NOT_STATED,
    STATED,
    UNNAMED,
    candidates_tooltip,
    equipment_fields,
    instrument_sides,
    is_placeholder_serial,
    resolve_instruments,
    stated_name,
)

SENSOR_COLOR = "#2e7d32"
DIGITIZER_COLOR = "#1565c0"
# Placeholder serials and elements that name no model: visibly incomplete.
MUTED_COLOR = "#8a8a8a"

_ROLE_COLOR = {
    "sensor": SENSOR_COLOR,
    "datalogger": DIGITIZER_COLOR,
    "preamplifier": DIGITIZER_COLOR,
}
# Manager rows read "sensor: …" / "digitizer: …", as they always have.
_ROLE_WORD = {
    "sensor": "sensor", "datalogger": "digitizer",
    "preamplifier": "preamp",
}
ROLE_LABEL = {
    "sensor": "Sensor", "datalogger": "Digitizer",
    "preamplifier": "Pre-amplifier",
}
_ELEMENT = {
    "sensor": "<Sensor>", "datalogger": "<DataLogger>",
    "preamplifier": "<PreAmplifier>",
}


def entry_tooltip(entry):
    element = _ELEMENT[entry.role]
    lines = []
    if entry.source == STATED:
        lines.append(f"Stated in the StationXML {element}:")
        lines += [f"  {label}: {text}"
                  for label, text in equipment_fields(entry.equipment)]
        if entry.nrl_match:
            lines.append("")
            lines.append(f"NRL match for this response: {entry.nrl_match}")
        return "\n".join(lines)

    if entry.source == DETECTED:
        lines.append("Detected from the response (NRL); not stated in the "
                     "file.")
    fields = equipment_fields(entry.equipment)
    if fields:
        lines.append(f"The StationXML {element} names no model, only:")
        lines += [f"  {label}: {text}" for label, text in fields]
    if entry.source == UNNAMED:
        lines.append("No instrument was detected from the response either.")
    if entry.source == DETECTED:
        candidates = candidates_tooltip(entry.role, entry.detection)
        if candidates:
            lines.append("")
            lines.append(candidates.rstrip("\n"))
    return "\n".join(lines)


def style_entry(item, entry, columns):
    color = MUTED_COLOR if entry.source == UNNAMED else _ROLE_COLOR[
        entry.role]
    for col in columns:
        item.setForeground(col, QBrush(QColor(color)))
        if entry.source == DETECTED:
            font = item.font(col)
            font.setItalic(True)
            item.setFont(col, font)


def clear_entry_style(item, columns):
    """Undo ``style_entry``: the default colour, upright."""
    for col in columns:
        item.setForeground(col, QBrush())
        font = item.font(col)
        font.setItalic(False)
        item.setFont(col, font)


def instrument_rows(nrl_index, response, channel=None):
    """One-column rows for the Manager tree, one per known instrument.

    A placeholder serial is left out of the row text (it would read as a
    real one at a glance) and shown, marked, in the tooltip."""
    rows = []
    for entry in resolve_instruments(nrl_index, response, channel):
        word = _ROLE_WORD[entry.role]
        if entry.source == DETECTED:
            text = f"{word} (detected): {entry.name}"
        else:
            text = f"{word}: {entry.name or NOT_STATED}"
        if entry.serial and not entry.serial_placeholder:
            text += f" · S/N {entry.serial}"
        item = QTreeWidgetItem([text])
        item.setData(0, Qt.UserRole, ("instrument", entry))
        style_entry(item, entry, (0,))
        item.setFlags(item.flags() & ~Qt.ItemIsSelectable)
        item.setToolTip(0, entry_tooltip(entry))
        rows.append(item)
    return rows


_PLACEHOLDER_TIP = ("A placeholder, not a real serial number")


def _row(parent, label, value, color=None, italic=False, tooltip=None):
    row = QTreeWidgetItem(parent, [label, value])
    for col in (0, 1):
        if color:
            row.setForeground(col, QBrush(QColor(color)))
        if italic:
            font = row.font(col)
            font.setItalic(True)
            row.setFont(col, font)
        if tooltip:
            row.setToolTip(col, tooltip)
    return row


def _file_row(parent, side):
    element = _ELEMENT[side.role]
    if side.equipment is None:
        _row(parent, "In the file", "none", MUTED_COLOR,
             tooltip=f"The channel has no {element}.")
        return
    name = stated_name(side.equipment)
    row = _row(parent, "In the file", name or NOT_STATED,
               _ROLE_COLOR[side.role] if name else MUTED_COLOR,
               tooltip=f"Stated in the StationXML {element}.")
    placeholder = is_placeholder_serial(side.equipment.serial_number)
    for label, text in equipment_fields(side.equipment):
        if label == "Serial number" and placeholder:
            _row(row, label, text, MUTED_COLOR, tooltip=_PLACEHOLDER_TIP)
        else:
            _row(row, label, text)


def _detection_row(parent, side, nrl_index):
    if side.detected:
        _row(parent, "NRL detection", f"{side.detected} (detected)",
             _ROLE_COLOR[side.role], italic=True,
             tooltip=candidates_tooltip(side.role, side.detection))
    elif side.role == "preamplifier":
        _row(parent, "NRL detection", "not detected", MUTED_COLOR,
             tooltip="The NRL index folds pre-amplifiers into the "
                     "digitizer.")
    elif nrl_index is None or not getattr(nrl_index, "is_loaded", True):
        _row(parent, "NRL detection", "NRL not loaded", MUTED_COLOR)
    else:
        _row(parent, "NRL detection", "no match", MUTED_COLOR,
             tooltip="The response matches no NRL entry.")


def instrument_group(nrl_index, response, channel=None):
    """The Response tab's "Instrumentation" group: for each instrument,
    what the file states and what the NRL detects; None when nothing is
    known. Add it to the tree, then call ``expand_group``: Qt ignores
    expansion of an item not yet in a view."""
    sides = instrument_sides(nrl_index, response, channel)
    if not sides:
        return None
    group = QTreeWidgetItem(["Instrumentation", ""])
    group.setForeground(0, QBrush(QColor(SENSOR_COLOR)))
    font = group.font(0)
    font.setBold(True)
    group.setFont(0, font)
    for side in sides:
        role_row = QTreeWidgetItem(group, [ROLE_LABEL[side.role], ""])
        role_row.setForeground(0, QBrush(QColor(_ROLE_COLOR[side.role])))
        # Without a channel there is no file side to show.
        if channel is not None:
            _file_row(role_row, side)
        _detection_row(role_row, side, nrl_index)
    return group


def expand_group(group):
    group.setExpanded(True)
    for i in range(group.childCount()):
        expand_group(group.child(i))
