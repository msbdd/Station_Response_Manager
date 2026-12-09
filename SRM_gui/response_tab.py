from PyQt5.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QPushButton,
    QLabel,
    QTreeWidget,
    QTreeWidgetItem,
    QMessageBox,
    QSplitter,
    QDialog,
    QDialogButtonBox,
    QLineEdit,
    QInputDialog,
    QGroupBox,
    QRadioButton,
    QScrollArea,
    QHBoxLayout,
    QFormLayout,
    QFileDialog,
)
from copy import deepcopy
from PyQt5.QtGui import QColor, QBrush
from PyQt5.QtCore import Qt, QTimer
from SRM_core.utils import (
    combine_resp,
    wrap_text,
    natural_sort_key,
    validate_response,
    stage_gain_product,
)
import os
import copy
import configparser
import logging
from matplotlib.backends.backend_qt5agg import (
    FigureCanvasQTAgg as FigureCanvas,
)
from matplotlib.figure import Figure
import numpy as np
from obspy import read_inventory
from SRM_gui.explorer_tab import _identity_index, notify_inventory_changed
from SRM_gui.instrument_ui import expand_group, instrument_group
from SRM_core.instrumentation import (
    apply_pick,
    classify_pick,
    nrl_pick_equipment,
    stated_name,
)
from obspy.core.inventory.response import (
    ResponseStage,
    PolesZerosResponseStage,
    CoefficientsTypeResponseStage,
    ResponseListResponseStage,
    FIRResponseStage,
    PolynomialResponseStage,
    ResponseListElement,
    InstrumentSensitivity,
)
from obspy.clients.nrl import NRL


logger = logging.getLogger(__name__)

_BASELINE_ROLE = Qt.UserRole + 1

_UNIT_ATTRS = ("input_units", "output_units")

# Attribute types for fields whose current value is None: the type can't be
# inferred from the old value then, and falling through to str would store
# text in a numeric field (breaking evalresp and serialization).
_FLOAT_ATTRS = (
    "value",
    "frequency",
    "stage_gain",
    "stage_gain_frequency",
    "normalization_factor",
    "normalization_frequency",
    "decimation_input_sample_rate",
    "decimation_delay",
    "decimation_correction",
)
_INT_ATTRS = ("decimation_factor", "decimation_offset")
_REQUIRED_SENS_ATTRS = ("value", "frequency", "input_units", "output_units")
_REQUIRED_STAGE_ATTRS = ("stage_gain", "normalization_frequency")


def _required_field_reason(ref_object, attr):
    """Why ``attr`` on ``ref_object`` may not be cleared, or None."""
    if isinstance(ref_object, InstrumentSensitivity):
        required = attr in _REQUIRED_SENS_ATTRS
        owner = "instrument sensitivity"
    else:
        required = attr in _REQUIRED_STAGE_ATTRS
        owner = "response stage"
    if not required:
        return None
    return (
        f"\"{attr}\" is required by StationXML on a {owner}. Removing it "
        "would write an invalid file that other tools (evalresp, SeisComP) "
        "reject.\n\nEdit the value instead, or delete the whole "
        f"{owner.split()[-1]}."
    )


def _channel_edits(op):
    """The channel instrument edits a bulk_replace op carries (its
    optional 5th element), as ``[(obj, attr, old_value)]``."""
    return op[4] if len(op) > 4 else []


def _units_label(stage):
    """Compact 'in → out' unit-chain label for a stage header row."""
    in_u = getattr(stage, "input_units", None) or ""
    out_u = getattr(stage, "output_units", None) or ""
    return f"{in_u} → {out_u}" if (in_u or out_u) else ""


class MplCanvas(FigureCanvas):
    def __init__(self, parent=None):
        self.fig = Figure(figsize=(5, 4), dpi=100)
        self.ax_amp = self.fig.add_subplot(211)
        self.ax_phase = self.fig.add_subplot(212, sharex=self.ax_amp)
        self.fig.tight_layout()
        super().__init__(self.fig)
        self.apply_theme()

    def apply_theme(self):
        from SRM_core.utils import is_dark_theme
        dark = is_dark_theme()
        bg = "#1e1e1e" if dark else "#ffffff"
        fg = "#e0e0e0" if dark else "#000000"
        grid_c = "#444444" if dark else "#cccccc"
        self.fig.set_facecolor(bg)
        for ax in (self.ax_amp, self.ax_phase):
            ax.set_facecolor(bg)
            ax.tick_params(colors=fg, which="both")
            ax.xaxis.label.set_color(fg)
            ax.yaxis.label.set_color(fg)
            ax.title.set_color(fg)
            for spine in ax.spines.values():
                spine.set_edgecolor(fg)
            ax.grid(True, color=grid_c, alpha=0.5, linewidth=0.5)


class ResponseTab(QWidget):
    def __init__(self, response_data, main_window, explorer_tab, nrl_root,
                 channel=None):
        super().__init__()
        self.response = response_data
        # The channel owning the response, for its stated instruments;
        # without one only detection can name them.
        self.channel = channel
        # Channel attribute -> copy of its instrument from before this tab
        # first changed it (Replace Response recording an NRL pick). The
        # response has a deepcopy baseline; these need their own, taken
        # lazily so earlier edits in the Explorer are not undone too.
        self._equipment_baseline = {}
        self.original_response = deepcopy(response_data)
        self.main_window = main_window
        self.explorer_tab = explorer_tab
        self.nrl_root = nrl_root
        self.undo_stack = []
        self.redo_stack = []
        self._suppress_edits = False
        self._field_index = {}
        self._pz_index = {}
        # The stage tree's "Instrumentation" group, if it has one: it shows
        # the channel's instruments, which other views edit (see
        # mark_stale).
        self._instrument_group = None
        self._stale = False
        self._rebuild_stage_baseline_map(self.response)
        self.response_layout = QVBoxLayout(self)
        self.load_response_editor(self.response)

        # Undo/redo are driven by the window-level Edit menu, which
        # dispatches to the current tab: a WidgetWithChildrenShortcut
        # here would be dead whenever focus sat outside this subtree and
        # would clash with the menu's shortcuts.

    def load_response_editor(self, response):
        self.selected_response = response

        for i in reversed(range(self.response_layout.count())):
            item = self.response_layout.itemAt(i)
            if item.widget():
                item.widget().setParent(None)

        splitter = QSplitter(Qt.Horizontal)

        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)

        self._sens_label = None
        if response.instrument_sensitivity:
            self._sens_label = QLabel(self._sens_label_text())
            left_layout.addWidget(self._sens_label)

        self.stage_tree = QTreeWidget()
        self.stage_tree.setHeaderLabels(["Field", "Value"])
        self.stage_tree.setColumnWidth(0, 200)
        self.stage_tree.itemChanged.connect(self.handle_response_edit)
        self.stage_tree.itemDoubleClicked.connect(self.edit_complex_value)

        self.populate_stage_tree(response)
        left_layout.addWidget(self.stage_tree)
        btn_layout = QHBoxLayout()
        add_stage = QPushButton("New")
        add_stage.clicked.connect(self.new)
        btn_layout.addWidget(add_stage)

        delete_stage = QPushButton("Delete")
        delete_stage.clicked.connect(self.delete)
        btn_layout.addWidget(delete_stage)

        replace_button = QPushButton("Replace Response")
        replace_button.clicked.connect(self.replace_response)
        btn_layout.addWidget(replace_button)

        recalc_btn = QPushButton("Recalculate Sensitivity")
        recalc_btn.clicked.connect(self.recalculate_sensitivity)
        btn_layout.addWidget(recalc_btn)

        save_btn = QPushButton("Revert Response")
        save_btn.clicked.connect(self.revert_response)
        btn_layout.addWidget(save_btn)
        left_layout.addLayout(btn_layout)
        splitter.addWidget(left_widget)

        self.canvas = MplCanvas(self)
        splitter.addWidget(self.canvas)

        self.response_layout.addWidget(splitter)
        self.plot_response(response)

    def apply_theme(self):
        self.canvas.apply_theme()

    def plot_response(self, response):
        self.canvas.ax_amp.clear()
        self.canvas.ax_phase.clear()
        self.canvas.apply_theme()
        from SRM_core.utils import is_dark_theme
        dark = is_dark_theme()
        fg = "#e0e0e0" if dark else "#000000"
        try:
            freq = np.logspace(-2, 2, 1000)
            h = response.get_evalresp_response_for_frequencies(
                freq, output="DEF"
            )

            amp = np.abs(h)
            phase = np.angle(h, deg=True)

            self.canvas.ax_amp.plot(
                freq, amp, color="royalblue", label="Amplitude"
            )
            self.canvas.ax_amp.set_title("Amplitude Response")
            self.canvas.ax_amp.set_ylabel("Amplitude")
            self.canvas.ax_amp.set_xscale("log")
            self.canvas.ax_amp.set_yscale("log")
            self.canvas.ax_amp.legend(
                facecolor="none", edgecolor="none", labelcolor=fg
            )

            self.canvas.ax_phase.plot(
                freq, phase, color="seagreen", label="Phase"
            )
            self.canvas.ax_phase.set_title("Phase Response")
            self.canvas.ax_phase.set_xlabel("Frequency [Hz]")
            self.canvas.ax_phase.set_ylabel("Phase [°]")
            self.canvas.ax_phase.set_xscale("log")
            self.canvas.ax_phase.legend(
                facecolor="none", edgecolor="none", labelcolor=fg
            )

        except Exception as e:
            self.canvas.ax_amp.text(
                0.5, 0.5, f"Error plotting: {e}", ha="center", color=fg
            )
            self.canvas.ax_phase.text(
                0.5, 0.5, f"Error plotting: {e}", ha="center", color=fg
            )
        self.canvas.draw()

    def revert_response(self):
        # The op must hold the LIVE stage/sensitivity objects, not copies:
        # older undo ops reference exactly these objects, so undoing the
        # bulk_replace has to put them back as-is or every earlier undo
        # would silently mutate orphans while the UI shows nothing.
        # Holding them is safe because the lines below *replace* the live
        # list/sensitivity rather than mutating them.
        channel_edits = [
            (self.channel, attr, getattr(self.channel, attr, None))
            for attr in self._equipment_baseline
        ]
        self._push_undo((
            "bulk_replace",
            self.response,
            list(self.response.response_stages),
            self.response.instrument_sensitivity,
            channel_edits,
        ))
        self.response.response_stages = deepcopy(
            self.original_response.response_stages
        )
        self.response.instrument_sensitivity = deepcopy(
            self.original_response.instrument_sensitivity
        )
        self._restore_equipment_baseline()
        self._rebuild_stage_baseline_map(self.response)
        self.load_response_editor(self.response)
        QMessageBox.information(
            self, "Reverted",
            "All changes in this tab have been reverted."
            )

    def commit_baseline(self):
        self.original_response = deepcopy(self.selected_response)
        self._equipment_baseline = {}
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._rebuild_stage_baseline_map(self.selected_response)
        # The old baselines are baked into every row's _BASELINE_ROLE, so
        # without a rebuild the just-saved edits would keep rendering as
        # unsaved until some unrelated action repopulated the tree.
        self.populate_stage_tree(self.selected_response)
        self._refresh_sens_label()

    def _sens_label_text(self):
        sens = self.selected_response.instrument_sensitivity
        return f"<b>Sensitivity:</b> {sens.value} @ {sens.frequency} Hz"

    def _refresh_sens_label(self):
        """The header label duplicates the sensitivity tree fields; keep it
        in step on inline edits and undo/redo, which skip the full editor
        rebuild."""
        if (self._sens_label is not None
                and self.selected_response.instrument_sensitivity
                is not None):
            self._sens_label.setText(self._sens_label_text())

    def _apply_modified_style(self, item, modified):
        modified = bool(modified)
        font = item.font(1)
        font.setBold(modified)
        item.setFont(1, font)
        if modified:
            item.setForeground(1, QBrush(QColor("royalblue")))
        else:
            item.setForeground(1, QBrush())

    def _set_editable_item(self, parent, label, value, ref, baseline_value):
        item = QTreeWidgetItem(parent, [label, str(value)])
        item.setFlags(item.flags() | Qt.ItemIsEditable)
        item.setData(0, Qt.UserRole, ref)
        item.setData(0, _BASELINE_ROLE, baseline_value)
        modified = self._values_differ(value, baseline_value)
        self._apply_modified_style(item, modified)
        if isinstance(ref, tuple) and len(ref) == 2:
            ref_object, attr = ref
            self._field_index[(id(ref_object), attr)] = item
        return item

    @staticmethod
    def _values_differ(current, baseline):
        try:
            # None and "" both render as an empty cell and both mean
            # "not set" (populate normalizes units with ``or ""`` while
            # the edit path stores None) — never flag that pair as a
            # modification.
            if current in (None, "") and baseline in (None, ""):
                return False
            return current != baseline
        except Exception:
            return True

    def _rebuild_stage_baseline_map(self, response):
        """Pair each live stage with its baseline twin by identity.

        Positional matching alone would mark every stage after a deleted
        one as modified (the survivors shift onto the wrong baselines).
        Callers rebuild this map exactly when live and baseline stages
        are known to align 1:1; stages absent from the map (newly added,
        or a wholesale replacement) have no baseline and render as
        modified, which is what an unsaved stage should do."""
        base = (
            self.original_response.response_stages
            if self.original_response is not None else []
        )
        self._stage_baseline_map = {
            id(s): b for s, b in zip(response.response_stages, base)
        }

    def populate_stage_tree(self, response):
        self._suppress_edits = True
        try:
            self._populate_stage_tree_inner(response)
        finally:
            # Always re-enable, or one exception above would leave the
            # editor frozen and silently dropping every future edit.
            self._suppress_edits = False

    def _populate_stage_tree_inner(self, response):
        self.stage_tree.clear()
        self._field_index = {}
        self._pz_index = {}
        # Cleared first: clear() above deleted the old group's item.
        self._instrument_group = None
        group = instrument_group(
            self.main_window.nrl_index, response, self.channel
        )
        if group is not None:
            self.stage_tree.addTopLevelItem(group)
            expand_group(group)
            self._instrument_group = group

        baseline_sens = (
            self.original_response.instrument_sensitivity
            if self.original_response is not None
            else None
        )
        if response.instrument_sensitivity:
            sens = response.instrument_sensitivity
            sens_item = QTreeWidgetItem(
                self.stage_tree, ["Instrument Sensitivity", ""]
            )
            base_val = (
                getattr(baseline_sens, "value", None)
                if baseline_sens is not None
                else None
            )
            base_freq = (
                getattr(baseline_sens, "frequency", None)
                if baseline_sens is not None
                else None
            )
            self._set_editable_item(
                sens_item, "Value", sens.value,
                (sens, "value"), base_val,
            )
            self._set_editable_item(
                sens_item, "Frequency", sens.frequency,
                (sens, "frequency"), base_freq,
            )
            self._set_editable_item(
                sens_item, "Input Units", sens.input_units or "",
                (sens, "input_units"),
                (getattr(baseline_sens, "input_units", None) or ""),
            )
            self._set_editable_item(
                sens_item, "Output Units", sens.output_units or "",
                (sens, "output_units"),
                (getattr(baseline_sens, "output_units", None) or ""),
            )

        for i, stage in enumerate(response.response_stages):
            baseline_stage = self._stage_baseline_map.get(id(stage))
            stage_item = QTreeWidgetItem(
                self.stage_tree,
                [f"Stage {i+1}: {type(stage).__name__}", _units_label(stage)],
            )
            stage_item.setData(0, Qt.UserRole, ("stage", i))
            if hasattr(stage, "stage_gain"):
                base_gain = getattr(baseline_stage, "stage_gain", None)
                self._set_editable_item(
                    stage_item, "Stage Gain", stage.stage_gain,
                    (stage, "stage_gain"), base_gain,
                )
            if hasattr(stage, "normalization_frequency"):
                base_nf = getattr(
                    baseline_stage, "normalization_frequency", None
                )
                self._set_editable_item(
                    stage_item, "Normalization Freq",
                    stage.normalization_frequency,
                    (stage, "normalization_frequency"), base_nf,
                )
            for label, attr in (("Input Units", "input_units"),
                                ("Output Units", "output_units")):
                if hasattr(stage, attr):
                    self._set_editable_item(
                        stage_item, label, getattr(stage, attr) or "",
                        (stage, attr),
                        (getattr(baseline_stage, attr, None) or ""),
                    )

            if hasattr(stage, "poles"):
                poles_item = QTreeWidgetItem(stage_item, ["Poles", ""])
                baseline_poles = getattr(baseline_stage, "poles", []) or []
                for j, pole in enumerate(stage.poles):
                    pole_item = QTreeWidgetItem(
                        poles_item,
                        [f"Pole {j}", f"{pole.real} + {pole.imag}j"],
                    )
                    pole_item.setData(0, Qt.UserRole, ("pole", stage, j))
                    base_pole = (
                        baseline_poles[j] if j < len(baseline_poles) else None
                    )
                    pole_item.setData(0, _BASELINE_ROLE, base_pole)
                    self._apply_modified_style(
                        pole_item, self._values_differ(pole, base_pole)
                    )
                    self._pz_index[(id(stage), "pole", j)] = pole_item

            if hasattr(stage, "zeros"):
                zeros_item = QTreeWidgetItem(stage_item, ["Zeros", ""])
                baseline_zeros = getattr(baseline_stage, "zeros", []) or []
                for j, zero in enumerate(stage.zeros):
                    zero_item = QTreeWidgetItem(
                        zeros_item,
                        [f"Zero {j}", f"{zero.real} + {zero.imag}j"],
                    )
                    zero_item.setData(0, Qt.UserRole, ("zero", stage, j))
                    base_zero = (
                        baseline_zeros[j] if j < len(baseline_zeros) else None
                    )
                    zero_item.setData(0, _BASELINE_ROLE, base_zero)
                    self._apply_modified_style(
                        zero_item, self._values_differ(zero, base_zero)
                    )
                    self._pz_index[(id(stage), "zero", j)] = zero_item

        self._add_validation_section(response)

    def mark_stale(self):
        """Another view edited the inventory: the channel's instruments
        may have changed (the Explorer writes and edits them), so the
        Instrumentation group is re-read when this tab is next shown.
        The response itself is only edited here."""
        self._stale = True
        if self.isVisible():
            self._refresh_if_stale()

    def _refresh_if_stale(self):
        if not self._stale:
            return
        self._stale = False
        self._refresh_instrument_group()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_if_stale()

    def _refresh_instrument_group(self):
        """Swap in a freshly built Instrumentation group, leaving the rest
        of the tree (and the stages the user expanded) as it is."""
        tree = self.stage_tree
        was = self._suppress_edits
        self._suppress_edits = True
        try:
            old, self._instrument_group = self._instrument_group, None
            if old is not None:
                index = tree.indexOfTopLevelItem(old)
                if index >= 0:
                    tree.takeTopLevelItem(index)
            group = instrument_group(
                self.main_window.nrl_index, self.selected_response,
                self.channel,
            )
            if group is not None:
                tree.insertTopLevelItem(0, group)
                expand_group(group)
                self._instrument_group = group
        except Exception:
            # This runs from showEvent, where an escaping exception would
            # abort the whole application under PyQt5.
            logger.exception("Refreshing the instrument rows failed")
        finally:
            self._suppress_edits = was

    def _add_validation_section(self, response):
        issues = validate_response(response)
        if not issues:
            return
        issues_item = QTreeWidgetItem(
            self.stage_tree, ["Validation Warnings", ""]
        )
        issues_item.setData(0, Qt.UserRole, ("validation_section",))
        issues_item.setForeground(0, QBrush(QColor("#e65100")))
        font = issues_item.font(0)
        font.setBold(True)
        issues_item.setFont(0, font)
        issues_item.setExpanded(True)
        for severity, msg in issues:
            issue_child = QTreeWidgetItem(
                issues_item,
                [severity.upper(), msg],
            )
            color = "#c62828" if severity == "error" else "#e65100"
            issue_child.setForeground(0, QBrush(QColor(color)))
            issue_child.setForeground(1, QBrush(QColor(color)))

    def _refresh_validation_section(self):
        """Rebuild the Validation Warnings block after a value change so a
        fixed (or newly introduced) issue is reflected immediately."""
        self._suppress_edits = True
        try:
            for i in reversed(range(self.stage_tree.topLevelItemCount())):
                it = self.stage_tree.topLevelItem(i)
                d = it.data(0, Qt.UserRole)
                if (isinstance(d, tuple) and d
                        and d[0] == "validation_section"):
                    self.stage_tree.takeTopLevelItem(i)
            self._add_validation_section(self.selected_response)
        finally:
            self._suppress_edits = False

    def _sync_units_display(self, ref_object, attr):
        """Keep the 'in → out' label on the stage header row in step with
        the stage's edited unit fields."""
        if attr not in _UNIT_ATTRS:
            return
        item = self._field_index.get((id(ref_object), attr))
        parent = item.parent() if item is not None else None
        if parent is None:
            return
        pref = parent.data(0, Qt.UserRole)
        if isinstance(pref, tuple) and pref and pref[0] == "stage":
            self._suppress_edits = True
            try:
                parent.setText(1, _units_label(ref_object))
            finally:
                self._suppress_edits = False

    def _find_stage_tree_item_by_data(self, ref):
        def walk(item):
            if item.data(0, Qt.UserRole) == ref:
                return item
            for i in range(item.childCount()):
                found = walk(item.child(i))
                if found is not None:
                    return found
            return None

        for i in range(self.stage_tree.topLevelItemCount()):
            found = walk(self.stage_tree.topLevelItem(i))
            if found is not None:
                return found
        return None

    def _focus_stage_tree_item(self, item):
        if item is None:
            return
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()
        self.stage_tree.setCurrentItem(item)
        self.stage_tree.scrollToItem(item)

    def handle_response_edit(self, item, column):
        if column != 1 or self._suppress_edits:
            return

        ref = item.data(0, Qt.UserRole)
        if not ref or not isinstance(ref, tuple):
            return

        if len(ref) != 2:
            return

        ref_object, attr = ref
        new_text = item.text(1)
        old_value = getattr(ref_object, attr)

        if not new_text.strip():
            reason = _required_field_reason(ref_object, attr)
            if reason:
                QMessageBox.warning(self, "Cannot Clear Field", reason)
                self._suppress_edits = True
                item.setText(
                    1, "" if old_value is None else str(old_value)
                )
                self._suppress_edits = False
                return

        try:
            if isinstance(old_value, float):
                new_value = float(new_text)
            elif isinstance(old_value, int):
                new_value = int(new_text)
            elif attr in _UNIT_ATTRS:
                # Unit fields are plain strings; blank means "not set".
                new_value = new_text.strip() or None
            elif old_value is None and attr in _FLOAT_ATTRS:
                new_value = float(new_text) if new_text.strip() else None
            elif old_value is None and attr in _INT_ATTRS:
                new_value = int(new_text) if new_text.strip() else None
            else:
                new_value = new_text

            setattr(ref_object, attr, new_value)
            self._push_undo(("edit", ref_object, attr, old_value))

        except Exception as e:
            QMessageBox.warning(
                self, "Edit Error", f"Failed to update {attr}: {e}"
            )
            self._suppress_edits = True
            item.setText(1, str(old_value))
            self._suppress_edits = False
            return

        baseline_value = item.data(0, _BASELINE_ROLE)
        self._suppress_edits = True
        try:
            self._apply_modified_style(
                item, self._values_differ(new_value, baseline_value)
            )
        finally:
            self._suppress_edits = False

        try:
            self._sync_units_display(ref_object, attr)
            self._refresh_sens_label()
            self._refresh_validation_section()
            self.plot_response(self.selected_response)
        except Exception:
            # The model already holds the new value and the undo op is
            # pushed — only an auxiliary refresh failed. Reverting the
            # row here (as the commit handler above does) would display
            # a value the model no longer has.
            logger.exception("Post-edit refresh failed for %s", attr)

    def edit_complex_value(self, item, column):
        if column != 1:
            return

        ref = item.data(0, Qt.UserRole)
        if not ref or not isinstance(ref, tuple):
            return

        if len(ref) != 3:
            return

        ref_type, stage, index = ref
        if ref_type not in ("pole", "zero"):
            return

        value = (
            stage.poles[index] if ref_type == "pole" else stage.zeros[index]
        )

        dialog = QDialog(self)
        dialog.setWindowTitle(f"Edit {ref_type.title()} {index}")
        layout = QVBoxLayout(dialog)

        real_edit = QLineEdit(str(value.real))
        imag_edit = QLineEdit(str(value.imag))

        layout.addWidget(QLabel("Real:"))
        layout.addWidget(real_edit)
        layout.addWidget(QLabel("Imag:"))
        layout.addWidget(imag_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        layout.addWidget(buttons)

        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)

        if dialog.exec_() == QDialog.Accepted:
            try:
                real = float(real_edit.text())
                imag = float(imag_edit.text())
                new_val = complex(real, imag)
                old_val = value
                if ref_type == "pole":
                    self._push_undo(
                        ("edit_pole", stage, index, old_val)
                    )
                    stage.poles[index] = new_val
                else:
                    self._push_undo(
                        ("edit_zero", stage, index, old_val)
                    )
                    stage.zeros[index] = new_val

                self._suppress_edits = True
                try:
                    item.setText(1, f"{new_val.real} + {new_val.imag}j")
                    baseline_value = item.data(0, _BASELINE_ROLE)
                    self._apply_modified_style(
                        item, self._values_differ(new_val, baseline_value)
                    )
                finally:
                    self._suppress_edits = False

                self.plot_response(self.selected_response)

            except ValueError:
                QMessageBox.warning(
                    self, "Invalid Input", "Please enter valid float numbers."
                )

    def replace_response(self):
        dlg = ResponseSelectionDialog(self.nrl_root, self)
        if dlg.exec_() != QDialog.Accepted:
            return
        new_resp, _, _ = dlg.get_response()
        if (
            new_resp
            and hasattr(self, "selected_response")
            and self.selected_response
        ):
            channel_edits, recorded = self._record_instrument_picks(
                dlg.get_equipment()
            )
            # Live objects, not copies — see the comment in
            # revert_response: older undo ops reference exactly these.
            # The instrument edits ride along, so one undo takes back the
            # whole replacement.
            self._push_undo((
                "bulk_replace",
                self.selected_response,
                list(self.selected_response.response_stages),
                self.selected_response.instrument_sensitivity,
                channel_edits,
            ))
            self.selected_response.response_stages = copy.deepcopy(
                new_resp.response_stages
            )
            self.selected_response.instrument_sensitivity = copy.deepcopy(
                new_resp.instrument_sensitivity
            )
            # Nothing in the replacement corresponds to the baseline:
            # every stage renders as modified until the next save.
            self._stage_baseline_map = {}

            self.load_response_editor(self.selected_response)
            self.plot_response(self.selected_response)
            QMessageBox.information(
                self, "Success", self._replace_message(recorded)
            )

    # (Channel attribute, label) of the instruments an NRL pick names.
    _PICK_ROLES = (("sensor", "Sensor"), ("data_logger", "Digitizer"))

    def _record_instrument_picks(self, picks):
        """Record a replacement's NRL picks as the channel's stated
        instruments: silently where it names none, and only after asking
        where it names a different one — a stated instrument is never
        overwritten unasked.

        Returns the reversible ``[(obj, attr, old)]`` edits and the
        Channel attributes recorded."""
        if self.channel is None:
            return [], []
        fills, replaces = [], []
        for (attr, label), picked in zip(self._PICK_ROLES, picks):
            kind = classify_pick(self.channel, attr, picked)
            if kind == "fill":
                fills.append((attr, label, picked))
            elif kind == "replace":
                replaces.append((attr, label, picked))
        if replaces and not self._confirm_replace_instruments(replaces):
            replaces = []
        edits, recorded = [], []
        for attr, label, picked in fills + replaces:
            if attr not in self._equipment_baseline:
                self._equipment_baseline[attr] = deepcopy(
                    getattr(self.channel, attr, None)
                )
            edits += apply_pick(self.channel, attr, picked)
            recorded.append(attr)
        return edits, recorded

    def _confirm_replace_instruments(self, replaces):
        changes = "\n".join(
            f"  {label}: {stated_name(getattr(self.channel, attr))} → "
            f"{stated_name(picked)}"
            for attr, label, picked in replaces
        )
        reply = QMessageBox.question(
            self, "Update Stated Instruments?",
            "The StationXML states a different instrument for this channel "
            f"than the one picked in the NRL:\n\n{changes}\n\n"
            "Update it to the NRL pick? Manufacturer, Model and Description "
            "are taken from the NRL; Type, Vendor and resourceId, which "
            "describe the old model, are cleared. The serial number and "
            "dates are kept: edit them in the Explorer if the physical unit "
            "changed.\n\n"
            "No keeps the stated instrument as it is.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        return reply == QMessageBox.Yes

    def _replace_message(self, recorded):
        msg = "Response updated."
        stated = [
            (attr, f"  {label}: {name}")
            for attr, label in self._PICK_ROLES
            for name in [stated_name(getattr(self.channel, attr, None))]
            if name
        ]
        done = [line for attr, line in stated if attr in recorded]
        kept = [line for attr, line in stated if attr not in recorded]
        if done:
            msg += "\n\nRecorded from the NRL selection:\n" + "\n".join(
                done)
        if kept:
            msg += ("\n\nStated instruments left unchanged (edit them in "
                    "the Explorer if the instrument changed):\n"
                    + "\n".join(kept))
        return msg

    def _restore_equipment_baseline(self):
        for attr, value in self._equipment_baseline.items():
            setattr(self.channel, attr, deepcopy(value))

    def recalculate_sensitivity(self):
        """Recompute the overall instrument sensitivity from the stage
        chain. Never triggered automatically: a stated sensitivity may come
        from a calibration sheet, so replacing it is the user's call."""
        response = getattr(self, "selected_response", None)
        sens = response.instrument_sensitivity if response else None
        if sens is None:
            QMessageBox.information(
                self, "Recalculate Sensitivity",
                "This response has no instrument sensitivity to "
                "recalculate."
            )
            return
        if not response.response_stages:
            # Without stages there is nothing to recalculate FROM — the
            # ValueError fallback below would otherwise replace a stated
            # calibration value with an empty-chain product.
            QMessageBox.information(
                self, "Recalculate Sensitivity",
                "This response has no stages to recalculate from; the "
                "stated sensitivity was left unchanged."
            )
            return
        old_value = sens.value
        old_frequency = sens.frequency
        notes = []
        try:
            if old_frequency is not None:
                response.recalculate_overall_sensitivity(
                    frequency=float(old_frequency)
                )
            else:
                response.recalculate_overall_sensitivity()
                notes.append(
                    "This response stated no sensitivity frequency, so the "
                    "reference frequency was chosen automatically as "
                    f"{sens.frequency} Hz — check that it suits this "
                    "instrument."
                )
            # ObsPy returns numpy scalars; keep builtin floats so Qt and
            # serialization never see numpy types.
            sens.value = float(sens.value)
            if sens.frequency is not None:
                sens.frequency = float(sens.frequency)
        except ValueError:
            # ObsPy only supports input units it can map to a ground-motion
            # quantity; fall back to the stage gain product for the rest.
            product = stage_gain_product(response.response_stages)
            if product is None:
                QMessageBox.warning(
                    self, "Recalculate Sensitivity",
                    "Cannot recalculate: the input units are not supported "
                    "by the exact method and some stage gains are missing "
                    "or zero."
                )
                return
            # Value only: the gain product is not evaluated at any single
            # frequency, so the stated reference stays as it is.
            sens.value = product
            notes.append(
                f"Input units '{sens.input_units}' are not supported by "
                "the exact recalculation; the stage gain product was used "
                "instead, and the stated frequency was left unchanged."
            )
        except Exception as e:
            QMessageBox.warning(
                self, "Recalculate Sensitivity",
                f"Failed to recalculate sensitivity: {e}"
            )
            return
        if sens.value == old_value and sens.frequency == old_frequency:
            QMessageBox.information(
                self, "Recalculate Sensitivity",
                "The sensitivity already matches the stage chain."
            )
            return
        self._push_undo(("edit_many", [
            (sens, "value", old_value),
            (sens, "frequency", old_frequency),
        ]))
        self.load_response_editor(response)
        summary = (
            f"Sensitivity: {old_value} @ {old_frequency} Hz\n"
            f"         →  {sens.value} @ {sens.frequency} Hz"
        )
        QMessageBox.information(
            self, "Recalculate Sensitivity",
            "\n\n".join([summary] + notes)
        )

    def new(self):
        item = self.stage_tree.currentItem()
        # An empty response has no stage rows to select at all (the tree
        # holds at most a validation section), so New must offer the
        # first stage regardless of selection — otherwise a new
        # channel's blank Response() could never be populated.
        no_stages = not self.selected_response.response_stages
        if not item and not no_stages:
            QMessageBox.warning(
                self,
                "No Selection",
                "Select an item to add a new field under.",
            )
            return

        ref = item.data(0, Qt.UserRole) if item else None

        if isinstance(ref, tuple):
            ref_type = ref[0]

            if ref_type == "zero":
                stage = ref[1]
                new_index = len(stage.zeros)
                stage.zeros.append(complex(0.0, 0.0))
                self._push_undo(("add_zero", stage))
                self.load_response_editor(self.selected_response)
                self._focus_stage_tree_item(
                    self._pz_index.get((id(stage), "zero", new_index))
                )
                return

            elif ref_type == "pole":
                stage = ref[1]
                new_index = len(stage.poles)
                stage.poles.append(complex(0.0, 0.0))
                self._push_undo(("add_pole", stage))
                self.load_response_editor(self.selected_response)
                self._focus_stage_tree_item(
                    self._pz_index.get((id(stage), "pole", new_index))
                )
                return

        #  New Stage — decided by the UserRole payload, not the label
        #  text: startswith("Stage") also matched the "Stage Gain" field
        #  row, and currentItem() never returns the invisible root.
        is_stage_node = (
            no_stages
            or (isinstance(ref, tuple) and ref and ref[0] == "stage")
        )

        if is_stage_node:

            possible_stages = (
                "Response Stage",
                "Poles Zeros Response Stage",
                "Coefficients Type Response Stage",
                "Response List Response Stage",
                "FIR Response Stage",
                "Polynomial Response Stage",
            )
            stage_type, ok = QInputDialog.getItem(
                self,
                "Select Stage Type",
                "Stage type:",
                possible_stages,
                0,
                False,
            )
            if not ok:
                return

            stage_builders = {
                "Response Stage":
                    self._build_response_stage,
                "Poles Zeros Response Stage":
                    self._build_poles_zeros_stage,
                "Coefficients Type Response Stage":
                    self._build_coefficients_type_stage,
                "Response List Response Stage":
                    self._build_response_list_stage,
                "FIR Response Stage":
                    self._build_fir_stage,
                "Polynomial Response Stage":
                    self._build_polynomial_stage,
            }

            builder_func = stage_builders.get(stage_type)
            if not builder_func:
                return

            new_stage = builder_func()
            if new_stage is None:
                # The user cancelled one of the builder's sub-dialogs;
                # falling through would show the bogus "Unsupported
                # Selection" warning.
                return

            if new_stage:
                new_index = len(self.selected_response.response_stages)
                self.selected_response.response_stages.append(new_stage)
                self._renumber_stages()
                self._push_undo(
                    ("add_stage", self.selected_response, new_stage)
                )
                self.load_response_editor(self.selected_response)
                self._focus_stage_tree_item(
                    self._find_stage_tree_item_by_data(("stage", new_index))
                )
                return

        QMessageBox.warning(
            self,
            "Unsupported Selection",
            "You can't create a new item under this element.",
        )

    def _get_common_stage_parameters(self):
        stage_gain, ok1 = QInputDialog.getDouble(
            self, "Stage Gain", "Enter stage gain:", value=1.0
        )
        if not ok1:
            return None

        stage_gain_freq, ok2 = QInputDialog.getDouble(
            self,
            "Stage Gain Frequency",
            "Enter gain frequency (Hz):",
            value=1.0,
        )
        if not ok2:
            return None

        input_units, ok3 = QInputDialog.getText(
            self, "Input Units", "Enter input units:", text="M/S"
        )
        if not ok3:
            return None

        output_units, ok4 = QInputDialog.getText(
            self, "Output Units", "Enter output units:", text="V"
        )
        if not ok4:
            return None

        return {
            "stage_gain": stage_gain,
            "stage_gain_frequency": stage_gain_freq,
            "input_units": input_units,
            "output_units": output_units,
        }

    def _build_response_stage(self):
        common_params = self._get_common_stage_parameters()
        if not common_params:
            return None

        return ResponseStage(
            stage_sequence_number=len(self.selected_response.response_stages)
            + 1,
            **common_params,
        )

    def _build_poles_zeros_stage(self):
        common_params = self._get_common_stage_parameters()
        if not common_params:
            return None

        possible_tf_types = (
            "LAPLACE (RADIANS/SECOND)",
            "LAPLACE (HERTZ)",
            "DIGITAL (Z-TRANSFORM)",
        )
        pz_type, ok1 = QInputDialog.getItem(
            self,
            "Transfer Function Type",
            "Select type:",
            possible_tf_types,
            0,
            False,
        )
        if not ok1:
            return None

        norm_freq, ok2 = QInputDialog.getDouble(
            self,
            "Normalization Frequency",
            "Enter normalization frequency (Hz):",
            value=1.0,
        )
        if not ok2:
            return None

        return PolesZerosResponseStage(
            stage_sequence_number=len(self.selected_response.response_stages)
            + 1,
            normalization_frequency=norm_freq,
            pz_transfer_function_type=pz_type,
            zeros=[0.0 + 0.0j],
            poles=[0.0 + 0.0j],
            **common_params,
        )

    def _build_coefficients_type_stage(self):
        common_params = self._get_common_stage_parameters()
        if not common_params:
            return None

        possible_tf_types = ("DIGITAL", "ANALOG")
        cf_type, ok = QInputDialog.getItem(
            self,
            "Transfer Function Type",
            "Select type:",
            possible_tf_types,
            0,
            False,
        )
        if not ok:
            return None

        return CoefficientsTypeResponseStage(
            stage_sequence_number=len(self.selected_response.response_stages)
            + 1,
            cf_transfer_function_type=cf_type,
            numerator=[1.0],
            denominator=[],
            **common_params,
        )

    def _build_response_list_stage(self):
        common_params = self._get_common_stage_parameters()
        if not common_params:
            return None

        default_element = ResponseListElement(
            frequency=1.0, amplitude=1.0, phase=0.0
        )

        return ResponseListResponseStage(
            stage_sequence_number=len(self.selected_response.response_stages)
            + 1,
            response_list_elements=[default_element],
            **common_params,
        )

    def _build_fir_stage(self):
        common_params = self._get_common_stage_parameters()
        if not common_params:
            return None

        symmetry_options = ("NONE", "ODD", "EVEN")
        symmetry, ok = QInputDialog.getItem(
            self,
            "Symmetry",
            "Select FIR symmetry:",
            symmetry_options,
            0,
            False,
        )
        if not ok:
            return None

        return FIRResponseStage(
            stage_sequence_number=len(self.selected_response.response_stages)
            + 1,
            symmetry=symmetry,
            coefficients=[1.0],
            **common_params,
        )

    def _build_polynomial_stage(self):
        common_params = self._get_common_stage_parameters()
        if not common_params:
            return None

        approx_types = ("MACLAURIN", "CHEBYSHEV")
        approx_type, ok1 = QInputDialog.getItem(
            self, "Approximation Type", "Select type:", approx_types, 0, False
        )
        if not ok1:
            return None

        freq_lower, ok2 = QInputDialog.getDouble(
            self,
            "Frequency Lower Bound",
            "Enter frequency lower bound (Hz):",
            value=0.0,
        )
        if not ok2:
            return None

        freq_upper, ok3 = QInputDialog.getDouble(
            self,
            "Frequency Upper Bound",
            "Enter frequency upper bound (Hz):",
            value=100.0,
        )
        if not ok3:
            return None

        approx_lower, ok4 = QInputDialog.getDouble(
            self,
            "Approximation Lower Bound",
            "Enter approximation lower bound:",
            value=0.0,
        )
        if not ok4:
            return None

        approx_upper, ok5 = QInputDialog.getDouble(
            self,
            "Approximation Upper Bound",
            "Enter approximation upper bound:",
            value=1.0,
        )
        if not ok5:
            return None

        max_error, ok6 = QInputDialog.getDouble(
            self, "Maximum Error", "Enter maximum error:", value=0.0
        )
        if not ok6:
            return None

        return PolynomialResponseStage(
            stage_sequence_number=len(self.selected_response.response_stages)
            + 1,
            approximation_type=approx_type,
            frequency_lower_bound=freq_lower,
            frequency_upper_bound=freq_upper,
            approximation_lower_bound=approx_lower,
            approximation_upper_bound=approx_upper,
            maximum_error=max_error,
            coefficients=[1.0],
            **common_params,
        )

    def _renumber_stages(self):
        for i, stage in enumerate(
            self.selected_response.response_stages
        ):
            stage.stage_sequence_number = i + 1

    def delete(self):
        item = self.stage_tree.currentItem()
        if not item:
            QMessageBox.warning(
                self, "No Selection", "Select a field to delete."
            )
            return

        ref = item.data(0, Qt.UserRole)
        if not ref or (isinstance(ref, tuple)
                       and ref[0] == "validation_section"):
            # The warnings section is not user data — deleting it is
            # meaningless, so don't offer a confirm that then does
            # nothing.
            return

        if (isinstance(ref, tuple) and len(ref) == 2
                and not isinstance(ref[0], str)):
            reason = _required_field_reason(ref[0], ref[1])
            if reason:
                QMessageBox.warning(self, "Cannot Remove Field", reason)
                return

        reply = QMessageBox.question(
            self,
            "Confirm Delete",
            "Are you sure you want to delete this field?",
            QMessageBox.Yes | QMessageBox.No,
        )

        if reply != QMessageBox.Yes:
            return

        if isinstance(ref, tuple):
            if len(ref) == 2 and ref[0] == "stage":
                stage_idx = ref[1]
                if 0 <= stage_idx < len(
                    self.selected_response.response_stages
                ):
                    removed = self.selected_response.response_stages[stage_idx]
                    del self.selected_response.response_stages[stage_idx]
                    self._renumber_stages()
                    self._push_undo(
                        ("delete_stage", self.selected_response,
                         removed, stage_idx)
                    )
                    self.load_response_editor(self.selected_response)
                    return

            elif len(ref) == 3:
                ref_type, stage, index = ref
                if ref_type == "pole":
                    removed = stage.poles[index]
                    del stage.poles[index]
                    self._push_undo(
                        ("delete_pole", stage, index, removed)
                    )
                    self.load_response_editor(self.selected_response)
                    return
                elif ref_type == "zero":
                    removed = stage.zeros[index]
                    del stage.zeros[index]
                    self._push_undo(
                        ("delete_zero", stage, index, removed)
                    )
                    self.load_response_editor(self.selected_response)
                    return

            elif len(ref) == 2:
                ref_object, attr = ref
                try:
                    old_value = getattr(ref_object, attr, None)
                    setattr(ref_object, attr, None)
                    self._push_undo(
                        ("delete_field", ref_object, attr, old_value)
                    )
                    self.load_response_editor(self.selected_response)
                    return
                except Exception as e:
                    QMessageBox.warning(
                        self, "Error", f"Could not delete attribute: {e}"
                    )
                    return

    _UNDO_LIMIT = 100

    def _notify_changed(self):
        """Mark this file dirty and every other view of it stale.

        Every path that mutates the response has to call this, undo and
        redo included: a redone edit that is not re-marked dirty is one
        Save All skips, i.e. silently discards."""
        notify_inventory_changed(
            self.main_window,
            filepath=getattr(self.explorer_tab, "filepath", None),
        )

    def _push_undo(self, op):
        # A new user edit invalidates anything that was undone.
        self.redo_stack.clear()
        self.undo_stack.append(op)
        if len(self.undo_stack) > self._UNDO_LIMIT:
            self.undo_stack = self.undo_stack[-self._UNDO_LIMIT:]
        self._notify_changed()

    def _stage_index(self, stages, stage):
        """Index of the exact stage, with a value-equality fallback as a
        last resort (bulk_replace ops now carry live objects, so identity
        normally holds; the fallback only matters for ops that somehow
        outlive their objects).

        Identity first: ObsPy stages compare by value, so two equal
        stages (duplicate/None sequence numbers) would make a plain
        index()/remove() hit the wrong one. Pole/zero ops need none of
        this — they are purely positional over value-type complex
        numbers, where equal values are interchangeable."""
        idx = _identity_index(stages, stage)
        if idx is not None:
            return idx
        try:
            return stages.index(stage)
        except ValueError:
            return None

    def _capture_forward(self, op):
        # Save what _apply_reverse is about to destroy so redo can restore
        # it (e.g. reversing add_pole pops and discards the pole).
        tag = op[0]
        if tag in ("edit", "delete_field"):
            return getattr(op[1], op[2], None)
        if tag == "edit_many":
            return [getattr(obj, attr, None) for obj, attr, _old in op[1]]
        if tag == "edit_pole":
            return op[1].poles[op[2]]
        if tag == "edit_zero":
            return op[1].zeros[op[2]]
        if tag == "add_pole":
            return op[1].poles[-1] if op[1].poles else None
        if tag == "add_zero":
            return op[1].zeros[-1] if op[1].zeros else None
        if tag == "add_stage":
            _, response, stage = op
            stages = response.response_stages
            idx = self._stage_index(stages, stage)
            return idx if idx is not None else len(stages)
        if tag == "bulk_replace":
            response = op[1]
            return (
                response.response_stages,
                response.instrument_sensitivity,
                [getattr(obj, attr, None)
                 for obj, attr, _old in _channel_edits(op)],
            )
        return None

    def _apply_forward(self, op, captured):
        tag = op[0]
        if tag == "edit":
            _, ref_object, attr, _old = op
            setattr(ref_object, attr, captured)
            return ("field", ref_object, attr, captured)
        if tag == "edit_many":
            for (obj, attr, _old), value in zip(op[1], captured):
                setattr(obj, attr, value)
            return ("structural",)
        if tag == "edit_pole":
            _, stage, index, _old = op
            stage.poles[index] = captured
            return ("pz", stage, "pole", index, captured)
        if tag == "edit_zero":
            _, stage, index, _old = op
            stage.zeros[index] = captured
            return ("pz", stage, "zero", index, captured)
        if tag == "add_pole":
            _, stage = op
            if captured is not None:
                stage.poles.append(captured)
            return ("structural",)
        if tag == "add_zero":
            _, stage = op
            if captured is not None:
                stage.zeros.append(captured)
            return ("structural",)
        if tag == "add_stage":
            _, response, stage = op
            # Identity-only guard: undo just removed this exact object,
            # so redo must insert it even when an equal twin remains.
            if _identity_index(response.response_stages, stage) is None:
                response.response_stages.insert(captured, stage)
                self._renumber_stages()
            return ("structural",)
        if tag == "delete_pole":
            _, stage, index, _removed = op
            del stage.poles[index]
            return ("structural",)
        if tag == "delete_zero":
            _, stage, index, _removed = op
            del stage.zeros[index]
            return ("structural",)
        if tag == "delete_stage":
            _, response, removed, _index = op
            idx = self._stage_index(response.response_stages, removed)
            if idx is not None:
                del response.response_stages[idx]
                self._renumber_stages()
            return ("structural",)
        if tag == "delete_field":
            _, ref_object, attr, _old = op
            setattr(ref_object, attr, None)
            return ("structural",)
        if tag == "bulk_replace":
            response = op[1]
            response.response_stages = captured[0]
            response.instrument_sensitivity = captured[1]
            for (obj, attr, _old), value in zip(_channel_edits(op),
                                                captured[2]):
                setattr(obj, attr, value)
            self._rebuild_stage_baseline_map(response)
            return ("structural",)
        return ("structural",)

    def _apply_reverse(self, op):
        tag = op[0]
        if tag == "edit":
            _, ref_object, attr, old_value = op
            setattr(ref_object, attr, old_value)
            return ("field", ref_object, attr, old_value)
        if tag == "edit_many":
            for obj, attr, old_value in op[1]:
                setattr(obj, attr, old_value)
            return ("structural",)
        if tag == "edit_pole":
            _, stage, index, old_val = op
            stage.poles[index] = old_val
            return ("pz", stage, "pole", index, old_val)
        if tag == "edit_zero":
            _, stage, index, old_val = op
            stage.zeros[index] = old_val
            return ("pz", stage, "zero", index, old_val)
        if tag == "add_pole":
            _, stage = op
            if stage.poles:
                stage.poles.pop()
            return ("structural",)
        if tag == "add_zero":
            _, stage = op
            if stage.zeros:
                stage.zeros.pop()
            return ("structural",)
        if tag == "add_stage":
            _, response, stage = op
            idx = self._stage_index(response.response_stages, stage)
            if idx is not None:
                del response.response_stages[idx]
                self._renumber_stages()
            return ("structural",)
        if tag == "delete_pole":
            _, stage, index, removed = op
            stage.poles.insert(index, removed)
            return ("structural",)
        if tag == "delete_zero":
            _, stage, index, removed = op
            stage.zeros.insert(index, removed)
            return ("structural",)
        if tag == "delete_stage":
            _, response, removed, index = op
            response.response_stages.insert(index, removed)
            self._renumber_stages()
            return ("structural",)
        if tag == "delete_field":
            _, ref_object, attr, old_value = op
            setattr(ref_object, attr, old_value)
            return ("field", ref_object, attr, old_value)
        if tag == "bulk_replace":
            _, response, stages_snapshot, sens_snapshot = op[:4]
            response.response_stages = stages_snapshot
            response.instrument_sensitivity = sens_snapshot
            for obj, attr, old_value in reversed(_channel_edits(op)):
                setattr(obj, attr, old_value)
            self._rebuild_stage_baseline_map(response)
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
            # The response is already mutated here, so notify before the
            # row refresh below: a failure there must not lose the mark.
            self._notify_changed()
            if result[0] == "field":
                _, ref_object, attr, value = result
                fast = self._fast_update_field(ref_object, attr, value)
            elif result[0] == "pz":
                _, stage, kind, index, value = result
                fast = self._fast_update_pz(stage, kind, index, value)
        except Exception as e:
            QMessageBox.warning(
                self, "Undo Error", f"Failed to undo: {e}"
            )
        if fast:
            if result[0] == "field":
                self._sync_units_display(result[1], result[2])
            self._refresh_validation_section()
            self.plot_response(self.selected_response)
        else:
            self.load_response_editor(self.selected_response)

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
                fast = self._fast_update_field(ref_object, attr, value)
            elif result[0] == "pz":
                _, stage, kind, index, value = result
                fast = self._fast_update_pz(stage, kind, index, value)
        except Exception as e:
            QMessageBox.warning(
                self, "Redo Error", f"Failed to redo: {e}"
            )
        if fast:
            if result[0] == "field":
                self._sync_units_display(result[1], result[2])
            self._refresh_validation_section()
            self.plot_response(self.selected_response)
        else:
            self.load_response_editor(self.selected_response)

    def _revert_all(self):
        # Restore from the deepcopy baseline instead of replaying the undo
        # stack: the stack is capped at _UNDO_LIMIT, so replaying it could
        # silently leave the earliest edits applied on discard.
        self.response.response_stages = deepcopy(
            self.original_response.response_stages
        )
        self.response.instrument_sensitivity = deepcopy(
            self.original_response.instrument_sensitivity
        )
        # Instrument edits must go too: close_tab drops the file's dirty
        # mark after a discard, so a kept one would sit in memory unsaved
        # and ride along unseen with the next save of the file.
        self._restore_equipment_baseline()
        self._equipment_baseline = {}
        self._rebuild_stage_baseline_map(self.response)
        self.undo_stack.clear()
        self.redo_stack.clear()

    def _fast_update_field(self, ref_object, attr, value):
        item = self._field_index.get((id(ref_object), attr))
        if item is None:
            return False
        self._suppress_edits = True
        try:
            item.setText(1, str(value) if value is not None else "")
            baseline_value = item.data(0, _BASELINE_ROLE)
            self._apply_modified_style(
                item, self._values_differ(value, baseline_value)
            )
        finally:
            self._suppress_edits = False
        self._refresh_sens_label()
        return True

    def _fast_update_pz(self, stage, kind, index, value):
        item = self._pz_index.get((id(stage), kind, index))
        if item is None:
            return False
        self._suppress_edits = True
        try:
            item.setText(1, f"{value.real} + {value.imag}j")
            baseline_value = item.data(0, _BASELINE_ROLE)
            self._apply_modified_style(
                item, self._values_differ(value, baseline_value)
            )
        finally:
            self._suppress_edits = False
        return True


class ResponseSelectionDialog(QDialog):

    def __init__(self, nrl_root, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Select Instrument Response")
        self.setMinimumWidth(600)

        self.nrl = NRL(root=nrl_root)
        self.nrl_root = nrl_root

        self.sensor_response = None
        self.digitizer_response = None
        self.sensor_info = "Not selected"
        self.digitizer_info = "Not selected"
        # The instruments picked in the NRL, to record as the channels'
        # <Sensor>/<DataLogger>; None for a response loaded from a file,
        # which names no instrument.
        self.sensor_pick = None
        self.digitizer_pick = None
        self.final_resp = None

        self._init_ui()
        self._update_ui()

    def _init_ui(self):

        main_layout = QVBoxLayout(self)

        sensor_group = QGroupBox("Sensor Response")
        sensor_layout = QFormLayout()
        self.sensor_status_label = QLabel(self.sensor_info)
        sensor_buttons_layout = QHBoxLayout()
        sensor_file_btn = QPushButton("Load from File...")
        sensor_nrl_btn = QPushButton("Select from NRL...")
        sensor_buttons_layout.addWidget(sensor_file_btn)
        sensor_buttons_layout.addWidget(sensor_nrl_btn)
        sensor_layout.addRow(self.sensor_status_label)
        sensor_layout.addRow(sensor_buttons_layout)
        sensor_group.setLayout(sensor_layout)

        datalogger_group = QGroupBox("Datalogger (Digitizer) Response")
        datalogger_layout = QFormLayout()
        self.datalogger_status_label = QLabel(self.digitizer_info)
        datalogger_buttons_layout = QHBoxLayout()
        datalogger_file_btn = QPushButton("Load from File...")
        datalogger_nrl_btn = QPushButton("Select from NRL...")
        datalogger_buttons_layout.addWidget(datalogger_file_btn)
        datalogger_buttons_layout.addWidget(datalogger_nrl_btn)
        datalogger_layout.addRow(self.datalogger_status_label)
        datalogger_layout.addRow(datalogger_buttons_layout)
        datalogger_group.setLayout(datalogger_layout)

        main_layout.addWidget(sensor_group)
        main_layout.addWidget(datalogger_group)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        main_layout.addWidget(self.button_box)

        sensor_file_btn.clicked.connect(self.select_sensor_from_file)
        sensor_nrl_btn.clicked.connect(self.launch_sensor_wizard)
        datalogger_file_btn.clicked.connect(self.select_digitizer_from_file)
        datalogger_nrl_btn.clicked.connect(self.launch_digitizer_wizard)

        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)

    def launch_sensor_wizard(self):
        wizard = NRLWizard(self.nrl_root, "sensor", self)
        if wizard.exec_() == QDialog.Accepted:
            keys, desc = wizard.get_result()
            if keys:
                try:
                    self.sensor_response = self.nrl.get_sensor_response(keys)
                    self.sensor_info = f"From NRL: {desc}"
                    self.sensor_pick = nrl_pick_equipment(
                        keys, wizard.final_nrl_description
                    )
                except Exception as e:
                    QMessageBox.critical(
                        self,
                        "NRL Error",
                        f"Failed to get sensor response:\n{e}",
                    )
                    self.sensor_response = None
                    self.sensor_pick = None
            self._update_ui()

    def launch_digitizer_wizard(self):
        wizard = NRLWizard(self.nrl_root, "datalogger", self)
        if wizard.exec_() == QDialog.Accepted:
            keys, desc = wizard.get_result()
            if keys:
                try:
                    self.digitizer_response = self.nrl.get_datalogger_response(
                        keys
                    )
                    self.digitizer_info = f"From NRL: {desc}"
                    self.digitizer_pick = nrl_pick_equipment(
                        keys, wizard.final_nrl_description
                    )
                except Exception as e:
                    QMessageBox.critical(
                        self,
                        "NRL Error",
                        f"Failed to get datalogger response:\n{e}",
                    )
                    self.digitizer_response = None
                    self.digitizer_pick = None
            self._update_ui()

    def select_sensor_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Sensor Response File",
            "",
            "StationXML (*.xml);;RESP (*.resp);;All Files (*)",
        )
        if path:
            self.sensor_pick = None
            try:
                inv = read_inventory(path)
                self.sensor_response = inv[0][0][0].response
                self.sensor_info = f"From file: {os.path.basename(path)}"
            except Exception as e:
                QMessageBox.warning(
                    self, "Error", f"Failed to read file:\n{e}"
                )
                self.sensor_response = None
            self._update_ui()

    def select_digitizer_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Digitizer Response File",
            "",
            "StationXML (*.xml);;RESP (*.resp);;All Files (*)",
        )
        if path:
            self.digitizer_pick = None
            try:
                inv = read_inventory(path)
                self.digitizer_response = inv[0][0][0].response
                self.digitizer_info = f"From file: {os.path.basename(path)}"
            except Exception as e:
                QMessageBox.warning(
                    self, "Error", f"Failed to read file:\n{e}"
                )
                self.digitizer_response = None
            self._update_ui()

    def _update_ui(self):
        self.sensor_status_label.setText(wrap_text(self.sensor_info))
        self.datalogger_status_label.setText(wrap_text(self.digitizer_info))

        ok_button = self.button_box.button(QDialogButtonBox.Ok)
        ok_button.setEnabled(
            self.sensor_response is not None
            and self.digitizer_response is not None
        )

    def accept(self):
        try:
            final_response = combine_resp(
                self.sensor_response,
                self.digitizer_response,
            )
            issues = validate_response(final_response)
            if issues:
                msg = "The combined response has validation issues:\n\n"
                for severity, text in issues:
                    msg += f"  [{severity.upper()}] {text}\n"
                msg += "\nAccept anyway?"
                reply = QMessageBox.warning(
                    self,
                    "Response Validation",
                    msg,
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes,
                )
                if reply != QMessageBox.Yes:
                    return
            self.final_resp = final_response
            super().accept()
        except Exception as e:
            QMessageBox.critical(
                self,
                "Response Combination Error",
                f"Could not combine responses:\n{e}",
            )
            self.final_resp = None

    def get_response(self):
        return self.final_resp, self.sensor_info, self.digitizer_info

    def get_equipment(self):
        """``(sensor, datalogger)`` Equipment picked in the NRL, each None
        when that half came from a file."""
        return self.sensor_pick, self.digitizer_pick


class NRLWizard(QDialog):

    def __init__(self, nrl_root, stage, parent=None):

        super().__init__(parent)
        self.setWindowTitle(f"NRL {stage.capitalize()} Wizard")
        self.setMinimumWidth(500)
        self.setModal(True)

        self.nrl_root = nrl_root
        self.stage = stage

        initial_dir = os.path.normpath(os.path.join(self.nrl_root, self.stage))
        self.path_stack = [(initial_dir, None)]

        self.selected_keys = []
        self.selected_option = None
        self._final_xml_config = None
        self.final_description = ""
        # The chosen leaf's description as the NRL states it ("Streckeisen;
        # STS-2.5; Long-Period_Corner 120 s; …"), unwrapped and unprefixed.
        self.final_nrl_description = ""
        self._option_descriptions = {}

        self.auto_step_timer = QTimer(self)
        self.auto_step_timer.setSingleShot(True)
        self.auto_step_timer.timeout.connect(self.next_step)

        self.back_bool_flag = False
        self._init_ui()
        self.load_step()

    def _init_ui(self):
        self.layout = QVBoxLayout(self)
        self.question_label = QLabel("Loading...")
        self.layout.addWidget(self.question_label)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll_content = QWidget()
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll.setWidget(self.scroll_content)
        self.layout.addWidget(self.scroll)

        button_layout = QHBoxLayout()
        button_layout.addStretch()
        self.back_btn = QPushButton("Back")
        self.next_btn = QPushButton("Next")
        self.cancel_btn = QPushButton("Cancel")
        button_layout.addWidget(self.back_btn)
        button_layout.addWidget(self.next_btn)
        button_layout.addWidget(self.cancel_btn)
        self.layout.addLayout(button_layout)

        self.back_btn.clicked.connect(self.go_back)
        self.next_btn.clicked.connect(self.next_step)
        self.cancel_btn.clicked.connect(self.reject)

        self.option_buttons = {}

    def load_step(self):

        if self.auto_step_timer.isActive():
            self.auto_step_timer.stop()

        self.clear_layout(self.scroll_layout)
        self.selected_option = None
        self._final_xml_config = None
        self.next_btn.setText("Next")

        current_dir, txt_file = self.path_stack[-1]
        config_filename = txt_file if txt_file else "index.txt"
        config_path = os.path.join(current_dir, config_filename)

        if not os.path.isfile(config_path):
            QMessageBox.warning(
                self, "Error", f"Missing configuration file:\n{config_path}"
            )
            self.go_back()
            return

        config = self._read_config(config_path)
        if not config:
            QMessageBox.critical(
                self,
                "Read Error",
                f"Could not read or parse the config file:\n{config_path}",
            )
            self.go_back()
            return

        self.question_label.setText(
            config.get("Main", "question", fallback="Make a selection")
        )

        self.option_buttons = {}
        base_dir = current_dir

        sections = sorted(
            [s for s in config.sections() if s != "Main"], key=natural_sort_key
        )
        for section in sections:
            raw_path = (
                config.get(section, "path", fallback="").strip().strip('"')
            )
            btn = QRadioButton(wrap_text(section))
            btn.toggled.connect(
                lambda checked, s=section: self.set_selection(s)
            )
            self.scroll_layout.addWidget(btn)

            resolved_path = os.path.normpath(os.path.join(base_dir, raw_path))
            self.option_buttons[section] = (btn, resolved_path)
        if not self.back_bool_flag:
            if len(self.option_buttons) == 1:
                only_section = next(iter(self.option_buttons))
                self.option_buttons[only_section][0].setChecked(True)
                self.auto_step_timer.start(100)

        self.back_btn.setEnabled(len(self.path_stack) > 1)

    def load_final_xml_choices(self, config):

        self._final_xml_config = config
        self.selected_option = None
        self.clear_layout(self.scroll_layout)
        self.next_btn.setText("Finish")

        question = config.get(
            "Main", "question", fallback="Select configuration"
        )
        self.question_label.setText(question)

        self.option_buttons = {}
        self._option_descriptions = {}
        for section in sorted(
            [s for s in config.sections() if s != "Main"], key=natural_sort_key
                ):
            desc = (
                config.get(section, "description", fallback="")
                .strip()
                .strip('"')
            )
            xml = config.get(section, "xml", fallback="").strip().strip('"')

            label = f"{section}: {desc}"
            btn = QRadioButton(wrap_text(label))
            btn.toggled.connect(
                lambda checked, s=section: self.set_selection(s)
            )
            self.scroll_layout.addWidget(btn)
            self.option_buttons[section] = (btn, xml)
            self._option_descriptions[section] = desc

    def next_step(self):

        self.back_bool_flag = False
        if not self.selected_option:
            QMessageBox.warning(
                self, "Selection Required", "Please select an option."
            )
            return

        if self._final_xml_config:
            self.selected_keys.append(self.selected_option)
            self.final_description = self.option_buttons[self.selected_option][
                0
            ].text()
            self.final_nrl_description = self._option_descriptions.get(
                self.selected_option, ""
            )
            self.accept()
            return

        _, next_path = self.option_buttons[self.selected_option]

        if os.path.isdir(next_path):
            self.selected_keys.append(self.selected_option)
            self.path_stack.append((next_path, None))
            self.load_step()
        elif os.path.isfile(next_path) and next_path.endswith(".txt"):
            config = self._read_config(next_path)
            if "Main" in config:
                sections = [s for s in config.sections() if s != "Main"]

                is_final = all(config.has_option(s, "xml") for s in sections)
                is_intermediate = all(
                    config.has_option(s, "path") for s in sections
                )

                self.selected_keys.append(self.selected_option)
                self.path_stack.append(
                    (os.path.dirname(next_path), os.path.basename(next_path))
                )

                if is_final:
                    self.load_final_xml_choices(config)
                elif is_intermediate:
                    self.load_step()
                else:
                    QMessageBox.warning(
                        self,
                        "NRL Error",
                        f"Invalid config file format:\n{next_path}",
                    )
                    self.go_back()
            else:
                QMessageBox.warning(
                    self,
                    "NRL Error",
                    f"Invalid config file format:\n{next_path}",
                )
                self.go_back()
        else:
            QMessageBox.warning(
                self,
                "NRL Error",
                f"Unrecognized or invalid path:\n{next_path}",
            )

    def go_back(self):
        self.back_bool_flag = True
        if len(self.path_stack) > 1:
            self.path_stack.pop()
            if self.selected_keys:
                self.selected_keys.pop()
            self.load_step()

    def set_selection(self, section):

        if (
            section in self.option_buttons
            and self.option_buttons[section][0].isChecked()
        ):
            self.selected_option = section

    def get_result(self):

        if self.result() == QDialog.Accepted:
            return self.selected_keys, self.final_description
        return None, None

    def _read_config(self, path):

        config = configparser.ConfigParser()
        config.optionxform = str
        try:
            config.read(path, encoding="utf-8-sig")
            return config
        except Exception:
            return None

    def clear_layout(self, layout):

        while layout.count():
            child = layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
