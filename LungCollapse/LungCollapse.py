"""Lung Collapse: predicts the collapsed lung of a patient loaded in 3D Slicer and shows the collapse as a
sequence (eurelaps_lung.predict, run in a separate process). Design: SLICER_EXTENSION.md."""

import enum
import importlib.util
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Annotated

import ctk
import qt
import vtk

import slicer
from slicer.i18n import tr as _
from slicer.parameterNodeWrapper import WithinRange, parameterNodeWrapper
from slicer.ScriptedLoadableModule import (ScriptedLoadableModule, ScriptedLoadableModuleLogic,
                                           ScriptedLoadableModuleTest, ScriptedLoadableModuleWidget)
from slicer.util import VTKObservationMixin

from slicer import vtkMRMLScalarVolumeNode, vtkMRMLSegmentationNode

from LungCollapseLib import dependencies as lcdeps
from LungCollapseLib import inputs as lcinputs
from LungCollapseLib import outputs as lcoutputs
from LungCollapseLib import process as lcprocess
from LungCollapseLib import workfolder as lcwork

PACKAGE = "eurelaps_lung"
PACKAGE_VERSION = lcdeps.PACKAGE_VERSION        # the eurelaps_lung version the extension pins
# E [Pa] when the collapse is driven by the pressure, model fast (= eurelaps_lung.predict.PRESSURE_E_PA): at 12 mmHg
# the limit of compression sets the volume, E moves the shape by a few mm (lung_collapse analysis/results.md 7i);
# each model has its own (pressure_E())
PRESSURE_E_PA = 1200.0
# nodes of the lung surface after the remesh (package geometry.target_nodes): the model's resolution. The cohort
# fits, and so the E rule, used 480; geometry.max_faces is scaled with it (same ratio as the package default)
SURFACE_NODES, SURFACE_NODES_MIN, SURFACE_NODES_MAX = 480, 200, 3000
STRUCTURES = lcinputs.STRUCTURES
LUNGS = ("lungLeft", "lungRight")
LUNG_SIDE = {"lungLeft": "left", "lungRight": "right"}
# the notes of each section, shown by its (i) button (hidden by default); a note in the warning colour (#d07000)
# stays visible, except the model's (its warning is the combo's own text)
INFO_NOTES = {"inputsInfoButton": ("sideNoteLabel", "tumourNoteLabel", "compareNoteLabel"),
              "collapseInfoButton": ("collapseRangeLabel",),
              "forcesInfoButton": ("estimateLabel",),
              "tissueInfoButton": ("tissueNoteLabel",),
              "modelInfoButton": ("modelNoteLabel",),
              "sequenceInfoButton": ("positionNoteLabel", "framesNoteLabel")}
INFO_NEVER_WARN = ("modelNoteLabel",)
SEG_INPUTS = LUNGS + STRUCTURES + ("collapsed", "tumour")   # segmentation inputs (scene: segments; file: files)
OPTIONAL_INPUTS = ("tumour",)                           # used when given, never required
MULTI_INPUTS = LUNGS + ("collapsed",)                   # several segments / files, merged
INPUT_LABELS = {"ct": "CT", "lungLeft": "left lung", "lungRight": "right lung", "airways": "airways",
                "arteries": "arteries", "veins": "veins", "collapsed": "collapsed lung", "tumour": "tumour"}
INPUT_COLORS = {"lungLeft": (0.85, 0.55, 0.45), "lungRight": (0.85, 0.55, 0.45), "airways": (0.9, 0.9, 0.9),
                "arteries": (0.8, 0.2, 0.2), "veins": (0.2, 0.3, 0.85), "collapsed": (0.5, 0.5, 0.5),
                "tumour": (0.1, 0.8, 0.2)}
LUNG_CLOSING_MM = 1.5   # closing after merging several segments of a lung (fills the fissure gaps)
GEOMETRY_STEPS = ("geometry", "hilum", "fem_setup")
# The structures inside the lung the package carries through the collapse (eurelaps_lung >= 0.5.0, inputs.<structure>):
# the tumour when given, the airways and vessels when followed (the same surfaces as for the hilum: the package cuts
# them to the lung).
INSIDE = ("tumour",) + STRUCTURES
# The models (eurelaps_lung >= 0.6.0, predict.MODEL_PRESETS): each with its own mesh, rule file and E with p0. The
# combo's "accurate" is the package's "fraction": the airways and vessels stiffen the lung (100x, as a volume
# fraction of the 3.5 mm mesh), and the tumour, when given, too (TUMOUR_STIFFNESS). The package's "conforming"
# (research) is not offered.
PACKAGE_MODEL = {"fast": "fast", "accurate": "fraction"}
# The tumour's Young's modulus over the lung tissue's in the accurate model (volume fraction, like the trees; the
# fast model has no mesh fine enough: the tumour moves with the lung tissue there). Default 2: resected human lung
# tumours, median 12.73 kPa vs 6.12 kPa for the adjacent lung by indentation (Loshusan et al. 2024, J Oncol Res Ther
# 9:10198, doi:10.29011/2574-710X.10198); 1.4x-4.8x in a mouse lung from 3 to 18 cmH2O (LeBourdais et al. 2024,
# Front Netw Physiol, doi:10.3389/fnetp.2024.1396593). Up to 30: the stiffest tumour of Loshusan (199 kPa) over the
# median lung, below the trees' 100x that the model runs with. 1 = the lung tissue's (passive).
TUMOUR_STIFFNESS, TUMOUR_STIFFNESS_MIN, TUMOUR_STIFFNESS_MAX = 2.0, 1.0, 30.0
FALLBACK_PRESETS = {"fast": {"pressure_E_Pa": 1200.0, "mesh_size_mm": None, "representation": None, "tree_material": None},
                    "fraction": {"pressure_E_Pa": 650.0, "mesh_size_mm": 3.5, "representation": "fraction",
                                 "tree_material": {"name": "neo_hookean", "E_ratio": 100.0, "nu": 0.3}}}


# The rules (E from the collapse %, q0 = p0 / E from the collapse %) come from the package: predict.rules(), the
# file eurelaps_lung/data/rules.json (or $EURELAPS_RULES), rewritten by main_calibrate.py --make-default after new
# fits. The values below are only the fallback without the package (the fake backend of the tests).
FALLBACK_RULES = {"fast": {"rule": "E", "a": 3.5183, "b": -0.013229, "n": 13, "residual_sd": 0.180,
                           "collapse_range": [23.1, 86.3], "positions": ["supine", "supine"], "source": "built-in fallback",
                           "q0": {"a": -0.9676, "b": 0.011076, "residual_sd": 0.077, "r": 0.947, "n": 13}},   # 0.3.0
                  "fraction": {"rule": "E", "a": 3.4073, "b": -0.017900, "n": 13, "residual_sd": 0.291,
                               "collapse_range": [23.1, 86.3], "positions": ["supine", "supine"],
                               "source": "built-in fallback", "model": "fraction",
                               "q0": {"a": -0.6897, "b": 0.008721, "residual_sd": 0.096, "r": 0.882, "n": 13}}}  # 0.6.0
_RULES_CACHE = {}
_MODEL = {"model": "fast"}                      # the model of the GUI (set_model): the rule helpers' default


def set_model(model):
    """The model the rule helpers use by default: the combo's value (fast / accurate) or the package's name."""
    _MODEL["model"] = PACKAGE_MODEL.get(model, model)


def model_preset(model=None):
    """The package's preset of a model (predict.MODEL_PRESETS), the fallback without the package."""
    model = PACKAGE_MODEL.get(model, model) or _MODEL["model"]
    try:
        if importlib.util.find_spec(PACKAGE) is not None:
            from eurelaps_lung import predict
            if hasattr(predict, "MODEL_PRESETS"):         # eurelaps_lung >= 0.6.0
                return predict.MODEL_PRESETS[model]
    except Exception as e:
        logging.warning("Lung Collapse: model presets of %s not read (%s): built-in fallback", PACKAGE, e)
    return FALLBACK_PRESETS[model]


def pressure_E(model=None):
    """E [Pa] of a run driven by the pressure, for a model."""
    return float(model_preset(model)["pressure_E_Pa"])


def rules(model=None):
    """The prediction rules of a model (default: the GUI's; cached; reload_rules() after changing the package or
    $EURELAPS_RULES)."""
    model = PACKAGE_MODEL.get(model, model) or _MODEL["model"]
    if model not in _RULES_CACHE:
        r = None
        try:
            if importlib.util.find_spec(PACKAGE) is not None:
                from eurelaps_lung import predict
                if hasattr(predict, "model_rules_path"):   # eurelaps_lung >= 0.6.0: one rule file per model
                    r = predict.rules(predict.model_rules_path(model))
                elif hasattr(predict, "rules") and model == "fast":   # eurelaps_lung >= 0.1.1
                    r = predict.rules()
        except Exception as e:
            logging.warning("Lung Collapse: rules of %s not read (%s): built-in fallback", PACKAGE, e)
        if r is None or r.get("rule") != "E" or not r.get("q0"):
            r = FALLBACK_RULES[model]
        _RULES_CACHE[model] = r
    return _RULES_CACHE[model]


def reload_rules():
    _RULES_CACHE.clear()
    return rules()


def E_from_collapse(percent, model=None):
    r = rules(model)
    return 10.0 ** (r["a"] + r["b"] * percent)


def collapse_from_E(E, model=None):
    r = rules(model)
    return (math.log10(max(E, 1e-9)) - r["a"]) / r["b"]


def q0_from_collapse(percent, model=None):
    q = rules(model)["q0"]
    return 10.0 ** (q["a"] + q["b"] * percent)


def collapse_from_q0(q0, model=None):
    q = rules(model)["q0"]
    return (math.log10(max(q0, 1e-9)) - q["a"]) / q["b"]


def rule_info(model=None):
    r = rules(model)
    return dict(patients=r.get("n"), collapse_percent_range=tuple(r.get("collapse_range", (23.0, 86.0))),
                residual_sd_log10=r.get("residual_sd"), positions=tuple(r.get("positions", ("supine", "supine"))),
                source=r.get("source"))


#
# LungCollapse
#


class LungCollapse(ScriptedLoadableModule):
    def __init__(self, parent):
        ScriptedLoadableModule.__init__(self, parent)
        self.parent.title = _("Lung Collapse")
        self.parent.categories = [_("Chest")]
        self.parent.dependencies = ["Segmentations", "Sequences", "Markups", "Models", "Tables"]
        self.parent.contributors = ["Edoardo De Rose (University of Calabria)"]
        self.parent.helpText = _("""
Predicts the collapsed lung (pneumothorax) of the patient in the scene with the finite element model of
<i>eurelaps_lung</i>, and shows the collapse as a sequence over the CT.<br>
Inputs: a segmentation of the lung (or its lobes), the airways, and the pulmonary arteries and veins.
Optionally, the real collapsed lung, to measure the prediction error, and a tumour inside the lung,
tracked through the collapse (its centroid, its depth below the pleura and the closest pleural point).
""")
        self.parent.acknowledgementText = _("""
EURELAPS project. The prediction model and its calibration: eurelaps_lung.
""")


#
# Parameter node
#


class Position(enum.Enum):
    SUPINE = "supine"
    LATERAL = "lateral"
    PRONE = "prone"

    def label(self):
        return {"supine": _("Supine (as in the CT)"), "lateral": _("Lateral decubitus, healthy side down"),
                "prone": _("Prone")}[self.value]


class CtPosition(enum.Enum):
    SUPINE = "supine"
    PRONE = "prone"
    LEFT_LATERAL = "left_lateral"
    RIGHT_LATERAL = "right_lateral"

    def label(self):
        return {"supine": _("Supine"), "prone": _("Prone"), "left_lateral": _("Left lateral"),
                "right_lateral": _("Right lateral")}[self.value]


class Model(enum.Enum):
    FAST = "fast"
    ACCURATE = "accurate"

    def label(self):
        return {"fast": _("Fast: calibrated lung mechanics"),
                "accurate": _("Accurate: stiffer airways, vessels and tumour (calibrated, slower)")}[self.value]


class Device(enum.Enum):
    # the order is the combo's. The default is CPU: in Slicer on an M3 Pro (2026-12-10) Metal gave no gain on the fast
    # model (~4 s either way) and made the accurate one 3x slower (float32: the first solve failed to converge)
    AUTO = "auto"
    CPU = "cpu"
    CUDA = "cuda"
    MPS = "mps"

    def label(self):
        return {"auto": _("Auto: the fastest available (Metal on a Mac, CUDA with an NVIDIA GPU, otherwise CPU)"),
                "cpu": _("CPU (float64: identical results on every run)"),
                "cuda": _("CUDA (NVIDIA GPU)"),
                "mps": _("Metal (Apple GPU, float32)")}[self.value]


@parameterNodeWrapper
class LungCollapseParameterNode:
    # inputs: per input a source ("scene" | "file"), the scene node (+ segment IDs, comma separated) and the
    # file path(s) (";" separated). Kept by the widget's own code (radios, segment selectors, path edits).
    ctSource: str = "scene"
    ctVolume: vtkMRMLScalarVolumeNode
    ctPath: str = ""
    lungLeftSource: str = "scene"
    lungLeftSegmentation: vtkMRMLSegmentationNode
    lungLeftSegmentIds: str = ""
    lungLeftPath: str = ""
    lungRightSource: str = "scene"
    lungRightSegmentation: vtkMRMLSegmentationNode
    lungRightSegmentIds: str = ""
    lungRightPath: str = ""
    airwaysSource: str = "scene"
    airwaysSegmentation: vtkMRMLSegmentationNode
    airwaysSegmentIds: str = ""
    airwaysPath: str = ""
    arteriesSource: str = "scene"
    arteriesSegmentation: vtkMRMLSegmentationNode
    arteriesSegmentIds: str = ""
    arteriesPath: str = ""
    veinsSource: str = "scene"
    veinsSegmentation: vtkMRMLSegmentationNode
    veinsSegmentIds: str = ""
    veinsPath: str = ""
    compareCollapsed: bool = False
    collapsedSource: str = "scene"
    collapsedSegmentation: vtkMRMLSegmentationNode
    collapsedSegmentIds: str = ""
    collapsedPath: str = ""
    tumourSource: str = "scene"            # optional: a tumour followed through the collapse
    tumourSegmentation: vtkMRMLSegmentationNode
    tumourSegmentIds: str = ""
    tumourPath: str = ""
    side: str = "left"
    # collapse
    collapsePercent: Annotated[float, WithinRange(0.0, 95.0)] = 50.0
    useTargetCollapse: bool = False
    driveBy: str = "percent"               # "percent": collapse % given, p0 estimated; "pressure": the reverse
    linkE: bool = True                     # E follows the collapse % (and back) through the calibrated rule
    p0Value: Annotated[float, WithinRange(1.0, 50000.0)] = 330.0
    eValue: Annotated[float, WithinRange(10.0, 100000.0)] = 1004.0
    position: Position = Position.SUPINE
    # lung tissue: emphysema yes / no is the user's reading of the CT ("" = not answered yet); the limit of
    # compression (part of the calibrated model since eurelaps_lung 0.3.0, always on) uses the CT's density
    # and emphysema volume, measured in the run
    emphysema: str = ""
    frames: Annotated[int, WithinRange(0, 60)] = 30
    # model: fast (the lung's mechanics, as calibrated) or accurate (the package's model "fraction": the airways and
    # vessels stiffen the lung, its own calibration); followTrees: the airways and vessels carried through the
    # collapse and shown (always in accurate)
    model: Model = Model.FAST
    followTrees: bool = True
    # advanced
    nu: Annotated[float, WithinRange(0.0, 0.49)] = 0.30
    ctPosition: CtPosition = CtPosition.SUPINE
    wallMargin: Annotated[float, WithinRange(0.0, 30.0)] = 5.0
    surfaceNodes: Annotated[int, WithinRange(SURFACE_NODES_MIN, SURFACE_NODES_MAX)] = SURFACE_NODES
    # the tumour's Young's modulus over the lung tissue's (accurate model with a tumour; TUMOUR_STIFFNESS)
    tumourStiffness: Annotated[float, WithinRange(TUMOUR_STIFFNESS_MIN, TUMOUR_STIFFNESS_MAX)] = TUMOUR_STIFFNESS
    device: Device = Device.CPU                          # CPU float64: fastest for these sizes (Metal: results 2026-12-10)
    rebuildGeometry: bool = False
    # run
    outputDir: str = ""


#
# Widget
#


def _set_row_visible(widget, visible):
    """Show / hide a QFormLayout field together with its label."""
    widget.setVisible(visible)
    parent = widget.parentWidget()
    layout = parent.layout() if parent is not None else None
    if isinstance(layout, qt.QFormLayout):
        label = layout.labelForField(widget)
        if label is not None:
            label.setVisible(visible)


class LungCollapseWidget(ScriptedLoadableModuleWidget, VTKObservationMixin):
    def __init__(self, parent=None) -> None:
        ScriptedLoadableModuleWidget.__init__(self, parent)
        VTKObservationMixin.__init__(self)
        self.logic = None
        self._parameterNode = None
        self._parameterNodeGuiTag = None
        self._updating = False
        self._guess = None
        self._inflatedMl = None
        self._collapsedMl = None
        self._targetPercent = None
        self._lastPercent = None
        self._lastE = None
        self._results = None
        self._lastConfig = None
        self._volumeTimer = None
        self._deviceChecked = False

    # ------------------------------------------------------------------ setup
    def setup(self) -> None:
        ScriptedLoadableModuleWidget.setup(self)
        uiWidget = slicer.util.loadUI(self.resourcePath("UI/LungCollapse.ui"))
        self.layout.addWidget(uiWidget)
        self.ui = slicer.util.childWidgetVariables(uiWidget)
        uiWidget.setMRMLScene(slicer.mrmlScene)
        self.logic = LungCollapseLogic()
        ui = self.ui

        # inputs: one row per input, Scene / File
        imageFilters = ["Images (*.nrrd *.nii *.nii.gz *.mha *.mhd *.nhdr)", "All files (*)"]
        ui.ctPathEdit.nameFilters = imageFilters
        for n in STRUCTURES + OPTIONAL_INPUTS:
            getattr(ui, n + "PathEdit").nameFilters = [lcinputs.SEGMENTATION_FILE_FILTER, "All files (*)"]
        for n in ("ctPathEdit", "airwaysPathEdit", "arteriesPathEdit", "veinsPathEdit", "tumourPathEdit",
                  "outputDirPathLineEdit"):
            getattr(ui, n).settingKey = "LungCollapse/" + n
        for n in SEG_INPUTS:
            sel = getattr(ui, n + "SegmentSelector")
            sel.setMRMLScene(slicer.mrmlScene)
            sel.segmentationNodeSelectorVisible = True
            sel.multiSelection = n in MULTI_INPUTS
            sel.noneEnabled = True

        # sequence browser: play and seek widgets
        self.playWidget = slicer.qMRMLSequenceBrowserPlayWidget()
        self.seekWidget = slicer.qMRMLSequenceBrowserSeekWidget()
        ui.sequencePlaceholder.layout().addWidget(self.seekWidget)
        ui.sequencePlaceholder.layout().addWidget(self.playWidget)
        ui.sequenceWidget.setVisible(False)
        ui.resultsTableView.setVisible(False)
        ui.progressBar.setVisible(False)
        ui.resultsTableView.setMRMLScene(slicer.mrmlScene)
        ui.tumourTableView.setMRMLScene(slicer.mrmlScene)
        ui.tumourTableView.setVisible(False)

        # connections
        self.addObserver(slicer.mrmlScene, slicer.mrmlScene.StartCloseEvent, self.onSceneStartClose)
        self.addObserver(slicer.mrmlScene, slicer.mrmlScene.EndCloseEvent, self.onSceneEndClose)
        for n in ("ct",) + SEG_INPUTS:
            getattr(ui, n + "FileRadio").toggled.connect(lambda isFile, n=n: self.onSourceToggled(n, isFile))
        ui.ctNodeSelector.currentNodeChanged.connect(self.onCtNodeChanged)
        ui.ctPathEdit.currentPathChanged.connect(lambda path: self.onPathChanged("ct", path))
        for n in SEG_INPUTS:
            sel = getattr(ui, n + "SegmentSelector")
            sel.connect("currentNodeChanged(vtkMRMLNode*)", lambda node, n=n: self.onSegmentationNodeChanged(n, node))
            if n in MULTI_INPUTS:
                sel.connect("segmentSelectionChanged(QStringList)", lambda ids, n=n: self.onSegmentsChanged(n))
                getattr(ui, n + "PathsEdit").editingFinished.connect(lambda n=n: self.onPathsEdited(n))
                getattr(ui, n + "BrowseButton").clicked.connect(lambda checked=False, n=n: self.onBrowse(n))
            else:
                sel.connect("currentSegmentChanged(QString)", lambda sid, n=n: self.onSegmentsChanged(n))
                getattr(ui, n + "PathEdit").currentPathChanged.connect(lambda path, n=n: self.onPathChanged(n, path))
        ui.sideLeftRadio.toggled.connect(self.onSideChanged)
        ui.compareCheckBox.toggled.connect(lambda *args: self.inputsChanged())
        ui.drivePressureRadio.toggled.connect(self.onDriveChanged)
        ui.emphysemaYesRadio.toggled.connect(lambda on: self.onEmphysemaChanged("yes", on))
        ui.emphysemaNoRadio.toggled.connect(lambda on: self.onEmphysemaChanged("no", on))
        ui.sideRightRadio.toggled.connect(self.onSideChanged)
        for b in INFO_NOTES:
            getattr(ui, b).toggled.connect(lambda *args: self.updateNotes())
        ui.collapseVolumeSpinBox.valueChanged.connect(self.onCollapseVolumeChanged)
        ui.outputDirPathLineEdit.currentPathChanged.connect(self.onOutputDirChanged)
        ui.advancedCollapsibleButton.contentsCollapsed.connect(self.onAdvancedToggled)
        ui.applyButton.clicked.connect(self.onApply)
        ui.cancelButton.clicked.connect(self.onCancel)
        ui.saveOutputsButton.clicked.connect(self.onSaveOutputs)
        ui.removeResultsButton.clicked.connect(self.onRemoveResults)
        ui.showConfigButton.clicked.connect(self.onShowConfig)
        ui.colorByComboBox.currentIndexChanged.connect(self.onColorBy)
        for cb in (ui.showCtCheckBox, ui.showInflatedCheckBox, ui.showPredictionCheckBox, ui.showTargetCheckBox,
                   ui.showHilumCheckBox, ui.showTumourCheckBox, ui.showTreesCheckBox):
            cb.toggled.connect(self.updateVisibility)

        self._volumeTimer = qt.QTimer()
        self._volumeTimer.setSingleShot(True)
        self._volumeTimer.setInterval(400)
        self._volumeTimer.timeout.connect(self.updateInflatedVolume)

        self.initializeParameterNode()

    def cleanup(self) -> None:
        self.removeObservers()
        if self.logic:
            self.logic.cancel()
            self.logic.workFolders.discard()

    def enter(self) -> None:
        self.initializeParameterNode()

    def exit(self) -> None:
        if self._parameterNode:
            self._parameterNode.disconnectGui(self._parameterNodeGuiTag)
            self._parameterNodeGuiTag = None
            self.removeObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self.updateGui)

    def onSceneStartClose(self, caller, event) -> None:
        self.setParameterNode(None)

    def onSceneEndClose(self, caller, event) -> None:
        self._results = None
        self._guess = None
        self._inflatedMl = None
        self.ui.sequenceWidget.setVisible(False)
        self.ui.resultsTableView.setVisible(False)
        self.ui.lungParametersLabel.setVisible(False)
        self.showTumourTables(None)
        self.ui.saveOutputsButton.enabled = False
        if self.parent.isEntered:
            self.initializeParameterNode()

    # ------------------------------------------------------------------ parameter node
    def initializeParameterNode(self) -> None:
        self.setParameterNode(self.logic.getParameterNode())
        p = self._parameterNode
        if p.ctSource == "scene" and p.ctVolume is None:
            first = slicer.mrmlScene.GetFirstNodeByClass("vtkMRMLScalarVolumeNode")
            if first is not None and first.GetClassName() == "vtkMRMLScalarVolumeNode":
                p.ctVolume = first
        self.restoreFromParameterNode()
        if not any(getattr(p, n + "Segmentation") for n in SEG_INPUTS):
            first = slicer.mrmlScene.GetFirstNodeByClass("vtkMRMLSegmentationNode")
            if first is not None and not first.GetAttribute("LungCollapse.Input"):
                self.autofill(first)

    def setParameterNode(self, parameterNode) -> None:
        if self._parameterNode:
            self._parameterNode.disconnectGui(self._parameterNodeGuiTag)
            self.removeObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self.updateGui)
        self._parameterNode = parameterNode
        if self._parameterNode:
            self._parameterNodeGuiTag = self._parameterNode.connectGui(self.ui)
            self.addObserver(self._parameterNode, vtk.vtkCommand.ModifiedEvent, self.updateGui)
            self.updateGui()

    def restoreFromParameterNode(self):
        """The widgets that the parameter node does not connect by itself."""
        p, ui = self._parameterNode, self.ui
        if p is None:
            return
        self._updating = True
        try:
            ui.ctNodeSelector.setCurrentNode(p.ctVolume)
            ui.ctPathEdit.currentPath = p.ctPath
            for n in ("ct",) + SEG_INPUTS:
                isFile = getattr(p, n + "Source") == "file"
                getattr(ui, n + ("FileRadio" if isFile else "SceneRadio")).checked = True
                self._showStackPage(n, isFile)
            for n in SEG_INPUTS:
                self._setSelector(n, getattr(p, n + "Segmentation"), self._ids(n))
                if n in MULTI_INPUTS:
                    getattr(ui, n + "PathsEdit").text = getattr(p, n + "Path")
                else:
                    getattr(ui, n + "PathEdit").currentPath = getattr(p, n + "Path")
            (ui.sideLeftRadio if p.side == "left" else ui.sideRightRadio).checked = True
            (ui.drivePressureRadio if p.driveBy == "pressure" else ui.drivePercentRadio).checked = True
            for radio, value in ((ui.emphysemaYesRadio, "yes"), (ui.emphysemaNoRadio, "no")):
                radio.autoExclusive = False                   # none checked until the user answers
                radio.checked = p.emphysema == value
                radio.autoExclusive = True
            ui.outputDirPathLineEdit.currentPath = p.outputDir
        finally:
            self._updating = False
        self._volumeTimer.start()
        self.updateGui()

    # ------------------------------------------------------------------ inputs
    def _ids(self, n):
        return [i for i in getattr(self._parameterNode, n + "SegmentIds").split(",") if i]

    def _setSelector(self, n, node, ids):
        sel = getattr(self.ui, n + "SegmentSelector")
        sel.setCurrentNode(node)
        if n in MULTI_INPUTS:
            sel.setSelectedSegmentIDs(ids)
        else:
            sel.setCurrentSegmentID(ids[0] if ids else "")

    def _showStackPage(self, n, isFile):
        stack = getattr(self.ui, n + "Stack")
        stack.currentIndex = 1 if isFile else 0
        for i in range(stack.count):                      # size the stack to the visible page only
            policy = qt.QSizePolicy.Preferred if i == stack.currentIndex else qt.QSizePolicy.Ignored
            stack.widget(i).setSizePolicy(qt.QSizePolicy.Preferred, policy)

    def source(self, n):
        return getattr(self._parameterNode, n + "Source") if self._parameterNode else "scene"

    def onSourceToggled(self, n, isFile):
        self._showStackPage(n, isFile)
        if self._updating or self._parameterNode is None:
            return
        setattr(self._parameterNode, n + "Source", "file" if isFile else "scene")
        if isFile:
            self.loadFileInput(n)
        self.inputsChanged()

    def onCtNodeChanged(self, node):
        if self._updating or self._parameterNode is None:
            return
        self._parameterNode.ctVolume = node
        if node is not None and self.source("ct") == "scene":
            slicer.util.setSliceViewerLayers(background=node, fit=True)

    def onSegmentationNodeChanged(self, n, node):
        """A segmentation chosen in one row: its segments are pre-selected by name in that row, and in the
        rows still empty (same segmentation)."""
        if self._updating or self._parameterNode is None:
            return
        if node is not None:
            self.autofill(node, row=n)
        else:
            self.onSegmentsChanged(n)

    def autofill(self, node, row=None):
        """Pre-selection from the segment names (or centroids): the lungs of both sides, the three trees, the
        collapsed lung and the side to collapse. `row` gets it in any case; the other scene rows only when empty."""
        p = self._parameterNode
        g = lcinputs.guess(node)
        wanted = {"lungLeft": g["lungs"]["left"], "lungRight": g["lungs"]["right"], "collapsed":
                  [g["collapsed"]] if g["collapsed"] else [], "tumour": [g["tumour"]] if g.get("tumour") else []}
        wanted.update({s: [g[s]] if g[s] else [] for s in STRUCTURES})
        self._updating = True
        try:
            for n in SEG_INPUTS:
                if self.source(n) != "scene":
                    continue
                if n == row or (getattr(p, n + "Segmentation") is None and wanted[n]):
                    self._setSelector(n, node, wanted[n])
                    if n == row and not wanted[n] and n not in MULTI_INPUTS and node.GetSegmentation().GetNumberOfSegments():
                        getattr(self.ui, n + "SegmentSelector").setCurrentSegmentID(
                            node.GetSegmentation().GetNthSegmentID(0))
            if g["collapsed"] and self.source("collapsed") == "scene" and (
                    row is None or row != "collapsed") and not p.compareCollapsed:
                p.compareCollapsed = True
        finally:
            self._updating = False
        for n in SEG_INPUTS:
            self._syncFromSelector(n)
        # the side: the collapsed lung's name wins; else the lung row the user just chose; else the guess
        if g["side_from"] == "collapsed":
            self._setSide(g["side"], _("(from the collapsed lung's name)"))
        elif row in LUNGS and self.logic.inputAvailable(p, row):
            self._setSide(LUNG_SIDE[row], _("(the last lung selected)"))
        elif g["side"] and not self.logic.inputAvailable(p, "lung" + p.side.capitalize()):
            # a guess only while the chosen side has no lung yet (the side is the user's choice first)
            self._setSide(g["side"], _("(the only lung provided)") if g["side_from"] == "only" else
                          _("(from the segment names)"))
        self.inputsChanged()

    def _syncFromSelector(self, n):
        p = self._parameterNode
        sel = getattr(self.ui, n + "SegmentSelector")
        ids = list(sel.selectedSegmentIDs()) if n in MULTI_INPUTS else (
            [sel.currentSegmentID()] if sel.currentSegmentID() else [])
        node = sel.currentNode()
        if getattr(p, n + "Segmentation") is not node:
            setattr(p, n + "Segmentation", node)
        text = ",".join(ids)
        if getattr(p, n + "SegmentIds") != text:
            setattr(p, n + "SegmentIds", text)

    def onSegmentsChanged(self, n):
        if self._updating or self._parameterNode is None:
            return
        self._syncFromSelector(n)
        if n in LUNGS and self.logic.inputAvailable(self._parameterNode, n):
            self._setSide(LUNG_SIDE[n], _("(the last lung selected)"))
        self.inputsChanged()

    def onPathChanged(self, n, path):
        """CT and trees from a file: loaded and shown as soon as the path points to a file."""
        if self._updating or self._parameterNode is None:
            return
        setattr(self._parameterNode, n + "Path", path or "")
        if self.source(n) == "file":
            self.loadFileInput(n)
        self.inputsChanged()

    def onPathsEdited(self, n):
        if self._updating or self._parameterNode is None:
            return
        text = getattr(self.ui, n + "PathsEdit").text.strip()
        if text != getattr(self._parameterNode, n + "Path"):
            setattr(self._parameterNode, n + "Path", text)
            self.loadFileInput(n)
            self.inputsChanged()

    def onBrowse(self, n):
        paths = qt.QFileDialog.getOpenFileNames(
            slicer.util.mainWindow(), _("{what}: one or more files (merged)").format(what=INPUT_LABELS[n].capitalize()),
            "", lcinputs.SEGMENTATION_FILE_FILTER + ";;All files (*)")
        if paths:
            getattr(self.ui, n + "PathsEdit").text = "; ".join(paths)
            self.onPathsEdited(n)

    def _paths(self, n):
        return [x.strip() for x in getattr(self._parameterNode, n + "Path").split(";") if x.strip()]

    def loadFileInput(self, n):
        """Load the file(s) of an input into the scene (once per path; a new path replaces the old node)."""
        paths = self._paths(n)
        if not paths or not all(os.path.isfile(x) for x in paths):
            return None
        with slicer.util.tryWithErrorDisplay(_("Failed to load the {what}.").format(what=INPUT_LABELS[n]),
                                             waitCursor=True):
            node = self.logic.loadFileInput(n, paths)
            lm = slicer.app.layoutManager()
            if n != "ct" and lm is not None and lm.threeDWidget(0) is not None:
                lm.threeDWidget(0).threeDView().resetFocalPoint()
            if n == "ct":
                slicer.util.setSliceViewerLayers(background=node, fit=True)
            elif n in LUNGS and self._parameterNode is not None:
                side = lcinputs.name_side(" ".join(os.path.basename(x) for x in self._paths("collapsed")))
                if side and self._parameterNode.compareCollapsed:
                    self._setSide(side, _("(from the collapsed lung's name)"))
                else:
                    self._setSide(LUNG_SIDE[n], _("(the last lung selected)"))
            elif n == "collapsed":
                side = lcinputs.name_side(" ".join(os.path.basename(x) for x in paths))
                if side and self.logic.inputAvailable(self._parameterNode, "lung" + side.capitalize()):
                    self._setSide(side, _("(from the collapsed lung's name)"))
            return node
        return None

    def _setSide(self, side, why=""):
        """Set the side to collapse from the inputs (`why` is shown next to the radio buttons)."""
        self._parameterNode.side = side
        self.ui.sideNoteLabel.text = why
        was, self._updating = self._updating, True
        try:
            (self.ui.sideLeftRadio if side == "left" else self.ui.sideRightRadio).checked = True
        finally:
            self._updating = was

    def onSideChanged(self, *args):
        if self._updating or self._parameterNode is None:
            return
        side = "left" if self.ui.sideLeftRadio.checked else "right"
        if side != self._parameterNode.side:
            self._parameterNode.side = side
            self.ui.sideNoteLabel.text = _("(your choice)")
            self.inputsChanged()

    def inputsChanged(self):
        self._inflatedMl = None
        self._volumeTimer.start()
        self.updateGui()

    def updateInflatedVolume(self):
        """Volumes of the lung to collapse and of the collapsed lung (sum of their segments' closed surfaces):
        the mL <-> % link, and the collapse % of the collapsed lung (the default when it is given)."""
        p = self._parameterNode
        self._inflatedMl = self._collapsedMl = None
        hadTarget = self._targetPercent is not None
        self._targetPercent = None

        def volume(name):
            resolved = self.logic.resolveInput(p, name, load=False)
            if resolved is None:
                return None
            node, ids = resolved
            return sum(lcinputs.volume_ml(lcinputs.segment_surface(node, sid)) for sid in ids)

        try:
            if p is not None:
                with slicer.util.WaitCursor():
                    self._inflatedMl = volume("lung" + p.side.capitalize())
                    if p.compareCollapsed:
                        self._collapsedMl = volume("collapsed")
        except Exception as e:
            logging.warning("Lung Collapse: volumes not computed: %s", e)
        if self._inflatedMl and self._collapsedMl:
            self._targetPercent = min(max(100.0 * (1.0 - self._collapsedMl / self._inflatedMl), 0.0), 95.0)
            if not hadTarget and not p.useTargetCollapse:
                p.useTargetCollapse = True               # a collapsed lung given: its collapse % is the default
        self.updateGui()

    def onDriveChanged(self, pressure):
        if self._updating or self._parameterNode is None:
            return
        p = self._parameterNode
        p.driveBy = "pressure" if pressure else "percent"
        if pressure:
            p.eValue = pressure_E(p.model.value)          # E fixed in this mode (editable), the model's
        else:
            self._lastE = None                            # back to the collapse %: E from the rule again
            self.syncCollapseAndE()

    def onEmphysemaChanged(self, value, on):
        if self._updating or self._parameterNode is None or not on:
            return
        self._parameterNode.emphysema = value

    def syncCollapseAndE(self):
        """Collapse % <-> E through the calibrated rule (when linked); the collapsed lung's % when used."""
        p = self._parameterNode
        if p.driveBy == "pressure":
            # p0 and E given: the collapse % shown is the estimate from q0 = p0 / E
            pct = round(min(max(collapse_from_q0(p.p0Value / max(p.eValue, 1e-9)), 0.0), 95.0), 1)
            if abs(p.collapsePercent - pct) > 0.05:
                p.collapsePercent = pct
            self._lastPercent, self._lastE, self._lastLink = p.collapsePercent, p.eValue, p.linkE
            return
        if p.useTargetCollapse and self._targetPercent is not None and abs(p.collapsePercent - self._targetPercent) > 0.05:
            p.collapsePercent = round(self._targetPercent, 1)
        relinked = p.linkE and not getattr(self, "_lastLink", True)
        self._lastLink = p.linkE
        if p.linkE:
            if relinked or self._lastPercent is None or abs(p.collapsePercent - self._lastPercent) > 1e-6 or self._lastE is None:
                E = round(E_from_collapse(p.collapsePercent))
                self._lastPercent, self._lastE = p.collapsePercent, E
                if abs(p.eValue - E) > 0.5:
                    p.eValue = E
            elif abs(p.eValue - self._lastE) > 0.5:          # E edited: the collapse % follows
                pct = round(min(max(collapse_from_E(p.eValue), 0.0), 95.0), 1)
                self._lastE = p.eValue
                self._lastPercent = pct
                p.collapsePercent = pct
        else:
            self._lastPercent, self._lastE = p.collapsePercent, p.eValue
        p0 = round(q0_from_collapse(p.collapsePercent) * p.eValue)    # the suggested p0
        if abs(p.p0Value - p0) > 0.5:
            p.p0Value = p0

    def onCollapseVolumeChanged(self, value):
        if self._updating or not self._inflatedMl or self._parameterNode is None:
            return
        pct = 100.0 * (1.0 - value / self._inflatedMl)
        self._parameterNode.collapsePercent = min(max(pct, 0.0), 95.0)

    def onAdvancedToggled(self, collapsed):
        if collapsed or self._deviceChecked:
            return
        self._deviceChecked = True
        have = {Device.AUTO: True, Device.CPU: True, Device.CUDA: False, Device.MPS: False}
        try:
            if importlib.util.find_spec("torch") is not None:
                import torch
                have[Device.CUDA] = bool(torch.cuda.is_available())
                mps = getattr(torch.backends, "mps", None)
                have[Device.MPS] = bool(mps is not None and mps.is_available())
        except Exception:
            pass
        model = self.ui.deviceComboBox.model()
        for i, dev in enumerate(Device):
            item = model.item(i) if hasattr(model, "item") else None
            if item is not None:
                item.setEnabled(have[dev])
        if self._parameterNode is not None and not have[self._parameterNode.device]:
            self._parameterNode.device = Device.CPU

    def onOutputDirChanged(self, path):
        if self._parameterNode is not None and not self._updating:
            self._parameterNode.outputDir = path

    # ------------------------------------------------------------------ state of the GUI
    @staticmethod
    def _setInput(spin, editable, estimate=False):
        """A spin box as an input (editable) or as a value that follows the others (read-only, no arrows)."""
        spin.readOnly = not editable
        spin.buttonSymbols = qt.QAbstractSpinBox.UpDownArrows if editable else qt.QAbstractSpinBox.NoButtons
        spin.prefix = "≈ " if estimate else ""
        spin.styleSheet = "" if editable else "QAbstractSpinBox { background: transparent; border: none; font-weight: bold; }"
        spin.focusPolicy = qt.Qt.StrongFocus if editable else qt.Qt.NoFocus

    def updateCollapseSection(self):
        """Collapse: what is given (editable) and what follows from it (read-only), for the two ways of driving
        the collapse: by the collapse % (E from the rule, p0 estimated) or by the pressure p0 (and E)."""
        p, ui = self._parameterNode, self.ui
        pressure = p.driveBy == "pressure"
        info = rule_info()
        lo, hi = info["collapse_percent_range"]

        # order of the groups: what is given first
        lay = ui.collapseGroupBox.parentWidget().layout()
        first, second = (ui.forcesGroupBox, ui.collapseGroupBox) if pressure else (ui.collapseGroupBox, ui.forcesGroupBox)
        if lay.indexOf(first) > lay.indexOf(second):
            lay.removeWidget(first)
            lay.insertWidget(lay.indexOf(second), first)
        ui.collapseGroupBox.title = _("Expected collapse (result of the run)") if pressure else _("Collapse")
        ui.forcesGroupBox.title = _("Pressure and stiffness") if pressure else _("Stiffness and pressure")

        # collapse group: the slider and the volume when the % is given; the estimate when p0 is given
        ui.percentRowsWidget.setVisible(not pressure)
        ui.estimateRowsWidget.setVisible(pressure)
        if self._targetPercent is not None:
            ui.useTargetCollapseCheckBox.text = _("Use the collapse % of the real collapsed lung ({v:.1f} %)").format(
                v=self._targetPercent)
        else:
            ui.useTargetCollapseCheckBox.text = _("Use the collapse % of the real collapsed lung")
        ui.collapsePercentSlider.enabled = not p.useTargetCollapse
        self._updating = True
        try:
            if self._inflatedMl:
                ui.collapseVolumeSpinBox.enabled = not p.useTargetCollapse
                ui.collapseVolumeSpinBox.maximum = self._inflatedMl
                ui.collapseVolumeSpinBox.value = (1.0 - p.collapsePercent / 100.0) * self._inflatedMl
                ui.inflatedOfLabel.text = _("of {v:.0f} mL (inflated)").format(v=self._inflatedMl)
            else:
                ui.collapseVolumeSpinBox.enabled = False
                ui.inflatedOfLabel.text = ""
        finally:
            self._updating = False
        lastPct = (self._results or {}).get("collapse_percent")
        if pressure:
            vol = (_(" (≈ {v:.0f} mL)").format(v=(1 - p.collapsePercent / 100) * self._inflatedMl)
                   if self._inflatedMl else "")
            last = _("last run: {v:.1f} %").format(v=lastPct) if lastPct is not None else ""
            ui.collapseEstimateLabel.text = ("<b>≈ %.1f %%</b>%s<br><span style='color:gray'>%s%s</span>" % (
                p.collapsePercent, vol, _("estimated from q0 = p0 / E; the run computes the actual value"),
                ("<br>" + last) if last else ""))
        if p.useTargetCollapse and not pressure:
            ui.collapseRangeLabel.text = _("The collapse % of the real collapsed lung.")
            ui.collapseRangeLabel.styleSheet = "color: gray"
        elif lo <= p.collapsePercent <= hi:
            ui.collapseRangeLabel.text = _("The rules were calibrated on collapses of {lo:.0f}-{hi:.0f} % ({n} patients).").format(
                lo=lo, hi=hi, n=info.get("patients", "?"))
            ui.collapseRangeLabel.styleSheet = "color: gray"
        else:
            ui.collapseRangeLabel.text = _("Extrapolation: the rules were calibrated on {lo:.0f}-{hi:.0f} % only.").format(
                lo=lo, hi=hi)
            ui.collapseRangeLabel.styleSheet = "color: #d07000; font-weight: bold"
        ui.collapseGroupBox.layout().activate()

        # stiffness and pressure: inputs or values that follow
        eEditable = pressure or not p.linkE
        self._setInput(ui.eSpinBox, eEditable)
        self._setInput(ui.p0SpinBox, pressure, estimate=not pressure)
        ui.linkECheckBox.setVisible(not pressure)
        lo_E, hi_E = E_from_collapse(95.0), E_from_collapse(0.0)
        ui.eSpinBox.minimum = math.floor(lo_E) if (p.linkE and not pressure) else 10.0
        ui.eSpinBox.maximum = math.ceil(hi_E) if (p.linkE and not pressure) else 100000.0
        ui.p0CmLabel.text = "= %.2f cmH₂O" % (p.p0Value / 98.0665)
        last = (self._results or {}).get("p0_Pa")
        if pressure:
            ui.estimateLabel.text = _("In this mode E is fixed at {E:.0f} Pa (the rule needs the collapse %): at "
                                      "surgical pressures the compression limit determines the volume, and E changes "
                                      "the shape by only a few mm. The collapse % shown is a rough estimate.").format(E=pressure_E(p.model.value))
        else:
            ui.estimateLabel.text = (
                (_("E is derived from the collapse % by the rule.") if p.linkE else _("E set manually (not from the rule)."))
                + " " + _("p0 is estimated from the cohort fits; the run finds the exact value{last}.").format(
                    last=_(" (last run: {v:.0f} Pa)").format(v=last) if last else ""))
        ui.estimateLabel.styleSheet = "color: gray"

        # lung tissue: the limit of compression is part of the calibrated model (always on)
        note = (_("Compression limit: the lung cannot lose more volume than the air that can escape (the tissue and "
                  "the air trapped by emphysema remain). The lung density and emphysema volume are measured on the "
                  "CT (during the run, once per CT)")
                + (_("; emphysema 'No': its volume is not used.") if p.emphysema == "no" else "."))
        style = "color: gray"
        last = (self._results or {}).get("compression")
        if last and last.get("phi") is not None:
            note += "<br>" + _("Last run: minimum volume {phi:.0f} % of the inflated lung (maximum collapse "
                               "{mx:.0f} %).").format(phi=100 * last["phi"], mx=100 * (1 - last["phi"]))
        ui.tissueNoteLabel.text = note
        ui.tissueNoteLabel.styleSheet = style

        # position and sequence
        if p.position == Position.SUPINE:
            ui.positionNoteLabel.text = _("Calibrated on supine CTs.")
            ui.positionNoteLabel.styleSheet = "color: gray"
        else:
            healthy = "right" if p.side == "left" else "left"
            extra = (_(" ({healthy} side down)").format(healthy=healthy) if p.position == Position.LATERAL else "")
            ui.positionNoteLabel.text = _("Calibrated on supine CTs: the rules are not validated in this "
                                          "position{extra}.").format(extra=extra)
            ui.positionNoteLabel.styleSheet = "color: #d07000"
        ui.framesNoteLabel.styleSheet = "color: gray"

    def missingInputs(self):
        """What is missing before Apply (empty list = ready)."""
        p = self._parameterNode
        if p is None:
            return [_("parameter node")]
        missing = []
        lungs = [n for n in LUNGS if self.logic.inputAvailable(p, n)]
        if not lungs:
            missing.append(_("a lung (left or right)"))
        elif "lung" + p.side.capitalize() not in lungs:
            missing.append(_("the {side} lung (the side to collapse)").format(side=p.side))
        for n in STRUCTURES:
            if not self.logic.inputAvailable(p, n):
                missing.append(_(INPUT_LABELS[n]))
        if p.compareCollapsed and not self.logic.inputAvailable(p, "collapsed"):
            missing.append(_("collapsed lung"))
        if p.emphysema not in ("yes", "no"):
            missing.append(_("emphysema yes / no (Collapse section)"))
        if self.logic.use_package() and not self.logic.inputAvailable(p, "ct"):
            missing.append(_("the CT (for the compression limit)"))
        return missing

    def updateGui(self, caller=None, event=None):
        p, ui = self._parameterNode, self.ui
        if p is None:
            return
        running = self.logic.running()
        if PACKAGE_MODEL[p.model.value] != _MODEL["model"]:      # another model: its own rule and E with p0
            set_model(p.model.value)
            self._lastE = None
            if p.driveBy == "pressure":
                p.eValue = pressure_E(p.model.value)

        # side: the user's choice (guessed from the inputs' names); only that lung's row, the other one only to
        # compare (its emphysema is measured on a pneumothorax CT)
        for n, side in LUNG_SIDE.items():
            mine = p.side == side
            getattr(ui, n + "Row").setVisible(mine or p.compareCollapsed)
            label = getattr(ui, n + "Label")
            label.setVisible(mine or p.compareCollapsed)
            label.text = (_("Lung ({side}):") if mine else _("Other lung ({side}, optional):")).format(
                side=_("left") if side == "left" else _("right"))
        ui.collapsedRow.setVisible(p.compareCollapsed)
        ui.collapsedLabel.setVisible(p.compareCollapsed)
        anyFile = any(self.source(n) == "file" for n in ("ct",) + SEG_INPUTS)
        ui.removeLoadedCheckBox.setVisible(anyFile)
        compare = p.compareCollapsed and self.logic.inputAvailable(p, "collapsed")
        ui.useTargetCollapseCheckBox.enabled = compare
        if not compare and p.useTargetCollapse:
            p.useTargetCollapse = False

        # collapse % <-> E (rule) and the collapsed lung's %
        if not self._updating:
            self._updating = True
            try:
                self.syncCollapseAndE()
            finally:
                self._updating = False
        self.updateCollapseSection()
        self.orientViewForPosition()

        # advanced: the model's resolution
        calibrated = p.surfaceNodes == SURFACE_NODES
        ui.surfaceNodesNoteLabel.text = (
            _("Same as the calibration (the E rule was fitted with {n} nodes).").format(n=SURFACE_NODES) if calibrated
            else _("Differs from the calibration ({n}): the E rule is not validated at this resolution; more nodes = "
                   "finer but slower. The geometry will be rebuilt.").format(n=SURFACE_NODES))
        ui.surfaceNodesNoteLabel.styleSheet = "color: gray" if calibrated else "color: #d07000"

        # advanced: the tumour's stiffness, only in the accurate model with a tumour
        has_tumour = self.logic.inputAvailable(p, "tumour")
        stiff_on = p.model == Model.ACCURATE and has_tumour
        ui.tumourStiffnessSpinBox.enabled = stiff_on
        ui.tumourStiffnessNoteLabel.text = (
            (_("Default {d:g}x: resected lung tumours vs the adjacent lung (median 12.7 vs 6.1 kPa, Loshusan 2024). "
               "Range: 1x (lung tissue) to {m:g}x (the stiffest tumours measured).")
             if p.tumourStiffness == TUMOUR_STIFFNESS else
             _("Not the default ({d:g}x, Loshusan 2024). 1x = lung tissue, {m:g}x = the stiffest tumours "
               "measured.")).format(d=TUMOUR_STIFFNESS, m=TUMOUR_STIFFNESS_MAX)
            if stiff_on else
            _("Accurate model with a tumour only (in the fast model the tumour moves with the lung tissue).") if has_tumour
            else _("No tumour given."))
        ui.tumourStiffnessNoteLabel.styleSheet = "color: gray"

        # model: accurate always follows the airways and vessels (they are in its mechanics)
        accurate = p.model == Model.ACCURATE
        ui.followTreesCheckBox.enabled = not accurate             # the choice is kept for fast
        ui.modelNoteLabel.text = (
            _("The airways and vessels stiffen the lung (100x the lung tissue, weighted by the volume they occupy in "
              "each element), on a finer mesh (3.5 mm: about 10-100x more elements, minutes per solve on a CPU), "
              "with its own calibration (E rule, and E = {E:.0f} Pa when driven by the pressure). The tumour, if "
              "provided, is {R:g}x stiffer than the lung tissue (Advanced).").format(E=pressure_E(p.model.value), R=float(p.tumourStiffness))
            if accurate else
            _("Calibrated lung mechanics. The tumour and, if shown, the airways and vessels move with the lung "
              "tissue (same stiffness)."))
        ui.modelNoteLabel.styleSheet = "color: gray"

        # run
        missing = self.missingInputs()
        ui.inputStatusLabel.text = (_("Missing: ") + ", ".join(missing)) if missing else ""
        ui.inputStatusLabel.styleSheet = "color: #b03030" if missing else ""
        ui.applyButton.enabled = not missing and not running
        ui.applyButton.toolTip = (_("Missing: ") + ", ".join(missing)) if missing else _("Run the prediction")
        ui.cancelButton.enabled = running
        ui.saveOutputsButton.enabled = (not running and self.logic.workFolders.temp is not None
                                        and self._results is not None and self._results.get("is_temp", False))
        ui.showConfigButton.enabled = self._lastConfig is not None and os.path.isfile(self._lastConfig)
        ui.removeResultsButton.enabled = not running and bool(lcoutputs.run_folders() or lcoutputs.output_nodes())
        for w in (ui.inputsCollapsibleButton, ui.collapseCollapsibleButton,
                  ui.advancedCollapsibleButton, ui.outputDirPathLineEdit):
            w.enabled = not running
        self.updateNotes()

    def updateNotes(self):
        """Each note: shown when its section's (i) is on, or when it is a warning; never when empty (or, the
        comparison's, without a collapsed lung)."""
        ui, p = self.ui, self._parameterNode
        for b, labels in INFO_NOTES.items():
            on = getattr(ui, b).checked
            for name in labels:
                label = getattr(ui, name)
                warn = "d07000" in (label.styleSheet or "") and name not in INFO_NEVER_WARN
                show = bool(label.text) and (on or warn)
                if name == "compareNoteLabel":
                    show = show and p is not None and p.compareCollapsed
                label.setVisible(show)

    # ------------------------------------------------------------------ run
    def collectParams(self):
        """The UI values (named as the config keys) + surfaces + output_dir: what LungCollapseLogic.run gets."""
        p = self._parameterNode
        params = {
            "side": p.side,
            "collapse_percent": (None if p.driveBy == "pressure" else
                                 "target" if p.useTargetCollapse else float(p.collapsePercent)),
            "physics.collapse.p0_Pa": float(p.p0Value) if p.driveBy == "pressure" else None,
            "physics.gravity.collapse": self.logic.gravity_collapse(p.position.value, p.side),
            "physics.gravity.reference": p.ctPosition.value,
            "collapse.sequence_frames": int(p.frames),
            "physics.E_Pa": ({"rule": "collapse"} if p.linkE and p.driveBy != "pressure" else float(p.eValue)),
            "physics.materials.parenchyma.nu": float(p.nu),
            "fem_setup.wall.tol_mm": float(p.wallMargin),
            "geometry.target_nodes": int(p.surfaceNodes),
            "solver.device": p.device.value,
            "rebuild_geometry": bool(p.rebuildGeometry),
            "physics.emphysema": p.emphysema == "yes",
            "output_dir": p.outputDir or None,
            "model": PACKAGE_MODEL[p.model.value],
            "follow_trees": bool(p.followTrees) or p.model == Model.ACCURATE,
            "tumour_E_ratio": float(p.tumourStiffness),
        }
        roles = {"inflated": "lung" + p.side.capitalize(), "airways": "airways", "arteries": "arteries",
                 "veins": "veins"}
        if p.compareCollapsed:
            roles["collapsed"] = "collapsed"
            other = "lungRight" if p.side == "left" else "lungLeft"
            if self.logic.inputAvailable(p, other):
                roles["contralateral"] = other                # emphysema measured there (pneumothorax CT)
        if self.logic.inputAvailable(p, "tumour"):
            roles["tumour"] = "tumour"                        # followed through the collapse
        params["inputs"] = {}
        for role, n in roles.items():
            resolved = self.logic.resolveInput(p, n, load=True)
            if resolved is None:
                raise ValueError(_("Missing input: {what}").format(what=INPUT_LABELS[n]))
            params["inputs"][role] = resolved
        params["reference_volume"] = self.logic.resolveCT(p)
        params["ct_key"] = params["reference_volume"].GetID() if params["reference_volume"] is not None else None
        params["name"] = lcinputs.safe_name(self.logic.inputName(p, roles["inflated"]))
        params["inputs_key"] = "|".join(                  # the tumour is not a model input: same work folder
            [p.side] + ["%s:%s:%s" % (r, node.GetID(), ",".join(ids)) for r, (node, ids) in params["inputs"].items()
                        if r not in OPTIONAL_INPUTS])
        return params

    def onApply(self):
        ui = self.ui
        if self.logic.use_package():
            with slicer.util.tryWithErrorDisplay(_("Failed to install the dependencies.")):
                if not lcdeps.ensure(ask=True):
                    return
                reload_rules()
        with slicer.util.tryWithErrorDisplay(_("Failed to start the prediction."), waitCursor=True):
            params = self.collectParams()
            ui.logTextEdit.clear()
            ui.stageLabel.text = _("Converting the segments to surfaces...")
            slicer.app.processEvents()
            params["surfaces"] = self.logic.exportSurfaces(params)
            self._warnings = []
            ui.progressBar.setVisible(True)
            ui.progressBar.value = 0
            self.logic.run(params, self.onProgress, self.onDone)
        self.updateGui()

    def onCancel(self):
        self.logic.cancel()
        self.ui.stageLabel.text = _("Cancelling...")

    def onProgress(self, info):
        ui = self.ui
        line = info.get("line")
        if line is not None:
            ui.logTextEdit.appendPlainText(line)
        if info.get("warning"):                               # the line is in the log; counted for Done
            self._warnings.append(info["warning"])
        if info.get("percent") is not None:
            ui.progressBar.value = int(info["percent"])
        if info.get("stage"):
            ui.stageLabel.text = info["stage"]

    def onDone(self, result):
        ui = self.ui
        ui.progressBar.setVisible(False)
        self._lastConfig = result.get("config")
        if not result.get("ok"):
            ui.stageLabel.text = result.get("message", _("Failed."))
            ui.stageLabel.styleSheet = "color: #b03030"
            if not result.get("cancelled"):
                ui.logGroupBox.collapsed = False
                slicer.util.errorDisplay(result.get("message", _("The prediction failed.")),
                                         detailedText="\n".join(result.get("tail", [])))
            self.updateGui()
            return
        ui.stageLabel.styleSheet = ""
        with slicer.util.tryWithErrorDisplay(_("Failed to load the results."), waitCursor=True):
            self._results = self.logic.loadResults(result, colorBy=self.colorBy())
            self._results["is_temp"] = result.get("is_temp", False)
            self._results["p0_Pa"] = result.get("summary", {}).get("physics", {}).get("p0_Pa")
            self._results["collapse_percent"] = result.get("summary", {}).get("collapse_percent")
            self._results["compression"] = result.get("summary", {}).get("compression")
            self._results["tumour"] = result.get("summary", {}).get("tumour")
            n_warn = len(getattr(self, "_warnings", []))
            ui.stageLabel.text = _("Done in {t:.0f} s.").format(t=result.get("seconds", 0)) + (
                " " + _("{n} warning(s): see the log.").format(n=n_warn) if n_warn else "")
            self.showResults()
            p = self._parameterNode
            for n in SEG_INPUTS:                          # the 3D view shows the results; 2D keeps the inputs
                resolved = self.logic.resolveInput(p, n, load=False)
                if resolved is not None and resolved[0].GetDisplayNode() is not None:
                    resolved[0].GetDisplayNode().SetVisibility3D(False)
            if self.ui.removeLoadedCheckBox.checked:
                self.logic.removeLoadedInputs(keep=("ct",))
        self.updateGui()

    def colorBy(self):
        return "error" if self.ui.colorByComboBox.currentIndex == 1 else "displacement"

    def showResults(self):
        ui, r = self.ui, self._results
        if r is None:
            return
        table = r.get("table")
        ui.resultsTableView.setMRMLTableNode(table)
        ui.resultsTableView.setVisible(table is not None)
        ui.lungParametersLabel.setVisible(table is not None)
        if table is not None:
            ui.resultsTableView.resizeColumnsToContents()
            rows = table.GetNumberOfRows()
            ui.resultsTableView.setMinimumHeight(min(28 + 24 * rows, 420))
        self.showTumourTables(r.get("tumour_table"))
        browser = r.get("browser")
        self.playWidget.setMRMLSequenceBrowserNode(browser)
        self.seekWidget.setMRMLSequenceBrowserNode(browser)
        ui.sequenceWidget.setVisible(browser is not None)
        has_error = r.get("_maxima", {}).get("error", 0) > 0
        model = ui.colorByComboBox.model()
        if hasattr(model, "item") and model.item(1) is not None:
            model.item(1).setEnabled(has_error)
        if browser is not None:
            slicer.modules.sequences.setToolBarActiveBrowserNode(browser)
        self.updateVisibility()
        self.orientViewForPosition(force=True)

    def orientViewForPosition(self, force=False):
        """The first 3D view shows the patient lying as in the chosen position (Collapse, Position). Supine / prone:
        seen from the feet (the diaphragm side, as an axial CT), anterior / posterior up. Lateral decubitus (healthy
        side down): seen from the side of the lung to collapse, the patient horizontal, anterior up. Done when the
        position or the side changes, and when the results are shown (force); not when the module opens."""
        p = self._parameterNode
        if p is None:
            return
        key = (p.position.value, p.side)
        if not force and getattr(self, "_viewPosition", None) in (None, key):
            self._viewPosition = key                      # first call (module opened) or no change: keep the view
            return
        self._viewPosition = key
        lm = slicer.app.layoutManager()
        if lm is None or lm.threeDWidget(0) is None:
            return
        axes = ctk.ctkAxesWidget
        if p.position == Position.LATERAL:
            # lateral decubitus: seen from the side of the lung to collapse (the one facing the ceiling), the
            # patient horizontal, anterior up (left lung: head on the right, feet on the left)
            frm, up = (axes.Left if p.side == "left" else axes.Right), (0.0, 1.0, 0.0)
        else:
            # supine / prone: from the feet, the side facing the ceiling up (RAS)
            frm, up = axes.Inferior, ((0.0, 1.0, 0.0) if p.position == Position.SUPINE else (0.0, -1.0, 0.0))
        view = lm.threeDWidget(0).threeDView()
        view.lookFromViewAxis(frm)
        camNode = slicer.modules.cameras.logic().GetViewActiveCameraNode(view.mrmlViewNode())
        cam = camNode.GetCamera() if camNode is not None else \
            view.renderWindow().GetRenderers().GetFirstRenderer().GetActiveCamera()
        cam.SetViewUp(*up)
        cam.OrthogonalizeViewUp()
        view.resetFocalPoint()
        view.forceRender()

    def showTumourTables(self, table):
        """The tumour's table, under the lung parameters (None = hidden)."""
        view = self.ui.tumourTableView
        view.setMRMLTableNode(table)
        view.setVisible(table is not None)
        self.ui.tumourResultsLabel.setVisible(table is not None)
        if table is not None:
            view.resizeColumnsToContents()
            view.setMinimumHeight(28 + 26 * table.GetNumberOfRows())
            view.setMaximumHeight(32 + 26 * table.GetNumberOfRows())

    def onColorBy(self, index):
        r = self._results
        if r is not None:
            lcoutputs.set_color_by(r.get("proxy"), self.colorBy(), r.get("_maxima", {}))

    def updateVisibility(self, *args):
        ui, p = self.ui, self._parameterNode
        if p is not None and p.ctVolume is not None and slicer.app.layoutManager() is not None:
            slicer.util.setSliceViewerLayers(background=p.ctVolume if ui.showCtCheckBox.checked else None)
        r = self._results or {}

        def show(node, on):
            if node is not None and slicer.mrmlScene.IsNodePresent(node) and node.GetDisplayNode() is not None:
                node.GetDisplayNode().SetVisibility(on)

        show(r.get("inflated"), ui.showInflatedCheckBox.checked)
        show(r.get("proxy"), ui.showPredictionCheckBox.checked)
        show(r.get("target"), ui.showTargetCheckBox.checked)
        show(r.get("rings"), ui.showHilumCheckBox.checked)
        for key in ("tumour_proxy", "tumour_centroid_proxy", "tumour_path", "tumour_reference"):
            show(r.get(key), ui.showTumourCheckBox.checked)
        for tree in lcoutputs.TREES:
            show(r.get(tree + "_proxy"), ui.showTreesCheckBox.checked)
        for mk in r.get("hilum", []):
            show(mk, ui.showHilumCheckBox.checked)

    def onRemoveResults(self):
        """Remove the results of all the runs (folders and nodes); renamed (kept) runs stay."""
        with slicer.util.tryWithErrorDisplay(_("Failed to remove the results."), waitCursor=True):
            self.playWidget.setMRMLSequenceBrowserNode(None)
            self.seekWidget.setMRMLSequenceBrowserNode(None)
            lcoutputs.remove_outputs()
            self._results = None
            self.ui.sequenceWidget.setVisible(False)
            self.ui.resultsTableView.setMRMLTableNode(None)
            self.ui.resultsTableView.setVisible(False)
            self.ui.lungParametersLabel.setVisible(False)
            self.showTumourTables(None)
        self.updateGui()

    def onSaveOutputs(self):
        dest = qt.QFileDialog.getExistingDirectory(slicer.util.mainWindow(), _("Save the outputs to"))
        if not dest:
            return
        with slicer.util.tryWithErrorDisplay(_("Failed to save the outputs."), waitCursor=True):
            name = (self._results or {}).get("name", "LungCollapse")
            copy = self.logic.workFolders.save(dest, name)
            slicer.util.infoDisplay(_("Outputs saved in {p}").format(p=copy))

    def onShowConfig(self):
        if not self._lastConfig or not os.path.isfile(self._lastConfig):
            return
        used = Path(self._lastConfig).parent / "out" / "logs" / "config_used_predict.json"
        path = used if used.is_file() else Path(self._lastConfig)
        d = qt.QDialog(slicer.util.mainWindow())
        d.setWindowTitle(str(path))
        d.resize(700, 700)
        lay = qt.QVBoxLayout(d)
        t = qt.QPlainTextEdit()
        t.setReadOnly(True)
        t.setPlainText(path.read_text())
        lay.addWidget(t)
        d.exec_() if hasattr(d, "exec_") else d.exec()


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


#
# Logic
#


class LungCollapseLogic(ScriptedLoadableModuleLogic):
    """Can be used without the GUI:

        logic = LungCollapseLogic()
        params = {...}                     # see LungCollapseWidget.collectParams
        params["surfaces"] = logic.exportSurfaces(params)
        logic.run(params, progress_callback, done_callback)   # asynchronous (a separate process)
        nodes = logic.loadResults(result)                     # in done_callback
    """

    def __init__(self) -> None:
        ScriptedLoadableModuleLogic.__init__(self)
        self.workFolders = lcwork.WorkFolders(Path(slicer.app.temporaryPath) / "LungCollapse")
        self.workFolders.remove_stale()
        self._inputs = {}         # input name -> (paths, node) of the inputs loaded from files
        self.runner = None
        self.backend = os.environ.get("LUNGCOLLAPSE_BACKEND", "auto")   # auto | fake | package
        self._closeObserver = slicer.mrmlScene.AddObserver(slicer.mrmlScene.EndCloseEvent, self._onSceneClosed)
        self._removeObserver = slicer.mrmlScene.AddObserver(slicer.vtkMRMLScene.NodeRemovedEvent, self._onNodeRemoved)
        slicer.app.connect("aboutToQuit()", self._onQuit)

    def getParameterNode(self):
        return LungCollapseParameterNode(super().getParameterNode())

    def _onSceneClosed(self, caller=None, event=None):
        self.cancel()
        self.workFolders.discard()
        self._inputs = {}

    @vtk.calldata_type(vtk.VTK_OBJECT)
    def _onNodeRemoved(self, caller, event, node):
        """The user deleted a run's folder, browser or sequence: the rest of the run goes too (outputs.py)."""
        lcoutputs.on_node_removed(node)

    def _onQuit(self):
        self.cancel()
        self.workFolders.discard()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def gravity_collapse(position, side):
        """UI position -> physics.gravity.collapse: lateral decubitus on the healthy side."""
        if position == "lateral":
            return "right_lateral" if side == "left" else "left_lateral"
        return position

    def running(self):
        return self.runner is not None and self.runner.running()

    def cancel(self):
        if self.runner is not None:
            self.runner.cancel()

    def use_package(self):
        """The real prediction, unless LUNGCOLLAPSE_BACKEND=fake (the Part 1 stand-in, for tests)."""
        return self.backend != "fake"

    # ------------------------------------------------------------------ inputs
    def loadFileInput(self, name, paths):
        """Node of an input given as file(s): loaded once, replaced when the paths change. Several files of a
        segmentation input are merged into one segmentation (all their segments are used)."""
        paths = tuple(str(x) for x in paths)
        old = self._inputs.get(name)
        if old is not None and slicer.mrmlScene.IsNodePresent(old[1]):
            if old[0] == paths:
                return old[1]
            slicer.mrmlScene.RemoveNode(old[1])
        if name == "ct":
            node = slicer.util.loadVolume(paths[0])
        else:
            node = self._loadSegmentations(name, paths)
            color = INPUT_COLORS.get(name)
            seg = node.GetSegmentation()
            for i in range(seg.GetNumberOfSegments()):
                if color:
                    seg.GetNthSegment(i).SetColor(*color)
            node.CreateClosedSurfaceRepresentation()
        node.SetAttribute("LungCollapse.Input", name)
        self._inputs[name] = (paths, node)
        return node

    @staticmethod
    def _loadSegmentations(name, paths):
        nodeName = "%s (%s)" % (INPUT_LABELS[name], ", ".join(os.path.basename(x).split(".")[0] for x in paths))
        loaded = []
        try:
            for path in paths:
                seg, added = lcinputs.load_segmentation_file(path)
                for n in added:                          # labelmaps / models used for the import
                    if n is not seg:
                        slicer.mrmlScene.RemoveNode(n)
                loaded.append((path, seg))
            if len(loaded) == 1:
                loaded[0][1].SetName(nodeName)
                return loaded[0][1]
            merged = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSegmentationNode", nodeName)
            merged.CreateDefaultDisplayNodes()
            for path, seg in loaded:
                segs = seg.GetSegmentation()
                if segs.GetNumberOfSegments() == 1:
                    segs.GetNthSegment(0).SetName(os.path.basename(path).split(".")[0])
                for i in range(segs.GetNumberOfSegments()):
                    merged.GetSegmentation().CopySegmentFromSegmentation(segs, segs.GetNthSegmentID(i))
            return merged
        finally:
            if len(loaded) > 1:
                for _path, seg in loaded:
                    slicer.mrmlScene.RemoveNode(seg)

    def _fileNode(self, name, paths):
        old = self._inputs.get(name)
        if old is not None and old[0] == tuple(paths) and slicer.mrmlScene.IsNodePresent(old[1]):
            return old[1]
        return None

    @staticmethod
    def _paths(p, name):
        return [x.strip() for x in getattr(p, name + "Path").split(";") if x.strip()]

    def inputAvailable(self, p, name):
        """True when the input is set: scene node (+ segments), or existing file(s)."""
        if getattr(p, name + "Source") == "file":
            paths = self._paths(p, name)
            return bool(paths) and all(os.path.isfile(x) for x in paths)
        if name == "ct":
            return p.ctVolume is not None
        node = getattr(p, name + "Segmentation")
        ids = [i for i in getattr(p, name + "SegmentIds").split(",") if i]
        return node is not None and bool(ids) and all(node.GetSegmentation().GetSegment(i) for i in ids)

    def resolveInput(self, p, name, load=True):
        """(segmentation node, [segment IDs]) of a segmentation input, or None when not set. From files: all
        the segments of the loaded file(s); load=False does not load files that are not loaded yet."""
        if not self.inputAvailable(p, name):
            return None
        if getattr(p, name + "Source") == "file":
            paths = self._paths(p, name)
            node = self._fileNode(name, paths) or (self.loadFileInput(name, paths) if load else None)
            if node is None:
                return None
            seg = node.GetSegmentation()
            return node, [seg.GetNthSegmentID(i) for i in range(seg.GetNumberOfSegments())]
        return getattr(p, name + "Segmentation"), [i for i in getattr(p, name + "SegmentIds").split(",") if i]

    def resolveCT(self, p):
        if not self.inputAvailable(p, "ct"):
            return None
        if p.ctSource == "file":
            paths = self._paths(p, "ct")
            return self._fileNode("ct", paths) or self.loadFileInput("ct", paths)
        return p.ctVolume

    def inputName(self, p, name):
        """A name for the work folder: the segmentation's, or the first file's."""
        if getattr(p, name + "Source") == "file":
            paths = self._paths(p, name)
            return os.path.basename(paths[0]).split(".")[0] if paths else "lung"
        node = getattr(p, name + "Segmentation")
        return node.GetName() if node is not None else "lung"

    def removeLoadedInputs(self, keep=()):
        """Remove from the scene the inputs loaded from files (except the names in keep)."""
        for name, (paths, node) in list(self._inputs.items()):
            if name in keep:
                continue
            if slicer.mrmlScene.IsNodePresent(node):
                slicer.mrmlScene.RemoveNode(node)
            del self._inputs[name]

    # ------------------------------------------------------------------ surfaces
    def exportSurfaces(self, params):
        """{role: vtkPolyData in RAS (world)} from params["inputs"] = {role: (segmentation node, [segment IDs])}
        (section 3): several segments are merged (a lung with a closing, to fill the fissure gaps)."""
        out = {"collapsed": None}
        ref = params.get("reference_volume")
        for role, (node, ids) in params["inputs"].items():
            closing = LUNG_CLOSING_MM if role in ("inflated", "collapsed", "contralateral") else 0.0
            out[role] = lcinputs.merged_surface(node, ids, closing, ref)
        return out

    # ------------------------------------------------------------------ config
    def baseConfig(self):
        """The package defaults (predict.default_config()); without the package a minimal stand-in."""
        if self.use_package():
            from eurelaps_lung import predict
            return predict.default_config()
        return {"_note": "eurelaps_lung not installed: minimal config for the fake run (Part 1)",
                "patient": "patient", "data_dir": ".", "output_dir": "out", "run_name": "predict",
                "inputs": {}, "geometry": {}, "hilum": {"lung": "inflated"},
                "fem_setup": {"wall": {"tol_mm": 5.0}},
                "physics": {"materials": {"parenchyma": {"name": "neo_hookean", "nu": 0.3}}, "E_Pa": {"rule": "collapse"},
                            "gravity": {"reference": "supine", "collapse": "supine"},
                            "collapse": {"volume_ratio": 0.5}},
                "solver": {"device": "cpu", "linear_solver": "scipy"}, "collapse": {"sequence_frames": 30}}

    def buildConfig(self, params, names):
        cfg = self.baseConfig()
        cfg["patient"] = "%s_%s" % (params["name"], params["side"])
        cfg["data_dir"] = "inputs"
        cfg["output_dir"] = "out"
        cfg["inputs"] = {"inflated": names["inflated"], "collapsed": names.get("collapsed"),
                         "structures": {s: names[s] for s in STRUCTURES}}
        if names.get("ct"):
            cfg["inputs"]["ct"] = names["ct"]
        if names.get("contralateral"):
            cfg["inputs"]["contralateral"] = [names["contralateral"]]
        if names.get("tumour"):
            cfg["inputs"]["tumour"] = names["tumour"]
        ph = cfg.setdefault("physics", {})
        model = PACKAGE_MODEL.get(params.get("model") or "fast", params.get("model"))
        preset = model_preset(model)
        if params.get("follow_trees") or preset["representation"]:   # the same surfaces as for the hilum (cut to the lung)
            for s in STRUCTURES:
                cfg["inputs"][s] = names[s]
        if preset["representation"]:      # the model's keys in the config: every process that loads it sees the model
            for s in STRUCTURES:
                ph.setdefault("materials", {})[s] = dict(preset["tree_material"])
            fs = cfg.setdefault("fem_setup", {})
            fs.setdefault("structures", {})["representation"] = preset["representation"]
            fs["mesh_size_mm"] = preset["mesh_size_mm"]
        pct = params["collapse_percent"]
        if params.get("physics.collapse.p0_Pa") is not None:          # p0 given: the collapse % is the result
            ph["collapse"] = {"p0_Pa": float(params["physics.collapse.p0_Pa"])}
        elif pct != "target":
            ph["collapse"] = {"volume_ratio": round(1.0 - float(pct) / 100.0, 6)}
        ph["gravity"] = {"reference": params["physics.gravity.reference"],
                         "collapse": params["physics.gravity.collapse"]}
        ph["E_Pa"] = params["physics.E_Pa"]
        ph.setdefault("materials", {}).setdefault("parenchyma", {})["nu"] = params["physics.materials.parenchyma.nu"]
        ratio = params.get("tumour_E_ratio")
        if preset["representation"] and names.get("tumour") and ratio is not None and ratio > 1.0:
            # a stiffer tumour (volume fraction as the trees): name, params and nu are the lung tissue's (the
            # package refuses others with representation "fraction")
            par = ph["materials"]["parenchyma"]
            ph["materials"]["tumour"] = {"name": par.get("name", "neo_hookean"), "E_ratio": float(ratio),
                                         "nu": float(par["nu"])}
            if par.get("params"):
                ph["materials"]["tumour"]["params"] = dict(par["params"])
        ph["emphysema"] = bool(params.get("physics.emphysema", False))
        # physics.barrier: the package default (the calibrated model, eurelaps_lung >= 0.3.0), not changed here
        cfg.setdefault("fem_setup", {}).setdefault("wall", {})["tol_mm"] = params["fem_setup.wall.tol_mm"]
        n = params.get("geometry.target_nodes")
        if n is not None:                                  # the default stays the package's config, unchanged
            geo = cfg.setdefault("geometry", {})
            base_n, base_faces = geo.get("target_nodes", SURFACE_NODES), geo.get("max_faces", 1000)
            geo["target_nodes"] = int(n)
            geo["max_faces"] = int(round(base_faces * int(n) / base_n))
        solver = cfg.setdefault("solver", {})
        device = params["solver.device"]
        # auto = the package's standard (eurelaps_lung fem/solvers/device.py: cuda > mps (float32) > cpu, and the
        # linear solver of that machine); an explicit device keeps its standard linear solver too
        solver["device"] = None if device == "auto" else device
        solver["linear_solver"] = None
        cfg.setdefault("collapse", {})["sequence_frames"] = params["collapse.sequence_frames"]
        return cfg

    @staticmethod
    def geometryKeys(cfg):
        # the structures inside the lung are not the geometry's: the package rebuilds the mesh of a model with them
        # itself when they change, or at another mesh size (fem_setup only: predict.mesh_mismatch)
        inputs = {k: v for k, v in (cfg.get("inputs") or {}).items() if k not in ("ct", "contralateral") + INSIDE}
        keys = {k: cfg.get(k) for k in ("geometry", "hilum", "fem_setup")}
        if isinstance(keys["fem_setup"], dict):           # the model's mesh: not a reason to redo geometry and hilum
            keys["fem_setup"] = {k: v for k, v in keys["fem_setup"].items() if k not in ("mesh_size_mm", "structures")}
        return json.dumps(dict(keys, inputs=inputs), sort_keys=True)

    @staticmethod
    def slicerRecord(params):
        rec = {"side": params.get("side"), "lung_closing_mm": LUNG_CLOSING_MM,
               "conversion_parameters": lcinputs.CONVERSION_PARAMETERS,
               "slicer_version": slicer.app.applicationVersion, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
               "inputs": {}}
        for role, (node, ids) in params.get("inputs", {}).items():
            seg = node.GetSegmentation()
            rec["inputs"][role] = {"segmentation": node.GetName(),
                                   "segments": [seg.GetSegment(i).GetName() for i in ids if seg.GetSegment(i)]}
            try:
                rec["conversion_parameters"] = {k: seg.GetConversionParameter(k) for k in lcinputs.CONVERSION_PARAMETERS}
            except Exception:
                pass
        return rec

    # ------------------------------------------------------------------ run
    def command(self, work, params, run_name, steps):
        """(program, args, env) of the prediction process."""
        py = lcprocess.python_slicer()
        pct = params["collapse_percent"]
        args = ["--config", str(Path(work) / "config.json")]
        if pct is not None:
            args += ["--collapse", "target" if pct == "target" else "%.4f" % float(pct)]
        elif params.get("physics.collapse.p0_Pa") is not None:      # driven by the pressure: p0 and E given
            args += ["--p0", "%.6g" % params["physics.collapse.p0_Pa"], "--E", "%.6g" % float(params["physics.E_Pa"])]
        args += ["--frames", str(params["collapse.sequence_frames"]), "--run", run_name]
        if params.get("model", "fast") != "fast":
            args += ["--model", params["model"]]                     # its rule file (eurelaps_lung >= 0.6.0)
        if steps:
            args += ["--steps"] + list(steps)
        env = {"EURELAPS_PYTHON": py}
        if self.use_package():
            launcher = Path(__file__).parent / "LungCollapseLib" / "run_predict.py"
            return py, [str(launcher)] + args, env
        script = Path(__file__).parent / "LungCollapseLib" / "fake_predict.py"
        if params.get("fake_fail"):
            args.append("--fail")
        return py, [str(script)] + args, env

    def run(self, params, progress_callback=None, done_callback=None):
        """Start the prediction (asynchronous). params: the UI values named as the config keys, plus
        `surfaces` ({inflated, airways, arteries, veins, collapsed, tumour}: vtkPolyData in RAS or a file path) and
        `output_dir` (None = temporary). progress_callback(dict(line, percent, stage, warning));
        done_callback(dict(ok, work, out_dir, run_name, summary, ...))."""
        if self.running():
            raise RuntimeError(_("A prediction is already running."))
        progress_callback = progress_callback or (lambda info: None)
        done_callback = done_callback or (lambda result: None)
        t0 = time.time()
        surfaces = dict(params["surfaces"])
        for k, v in list(surfaces.items()):
            if isinstance(v, (str, Path)) and v:
                surfaces[k], _found = lcinputs.read_surface_file(str(v), "auto")
        if params["collapse_percent"] == "target" and surfaces.get("collapsed") is None:
            raise ValueError(_("'Use the collapse % of the real collapsed lung' needs the collapsed lung."))
        surfaces.setdefault("contralateral", None)
        surfaces.setdefault("tumour", None)
        for k in ("inflated",) + STRUCTURES:
            if surfaces.get(k) is None:
                raise ValueError(_("Missing surface: {k}").format(k=k))

        # work folder and inputs/*.vtk
        work, is_temp = self.workFolders.get(params.get("output_dir"), params["name"], params["side"],
                                             params.get("inputs_key"))
        names = {"inflated": "lung_inflated.vtk", "airways": "airways.vtk", "arteries": "arteries.vtk",
                 "veins": "veins.vtk"}
        if surfaces.get("collapsed") is not None:
            names["collapsed"] = "lung_collapsed.vtk"
            if surfaces.get("contralateral") is not None:
                names["contralateral"] = "lung_contralateral.vtk"
        if surfaces.get("tumour") is not None:
            names["tumour"] = "tumour.vtk"
        for k, n in names.items():
            lcinputs.write_vtk_ras(surfaces[k], str(Path(work) / "inputs" / n))
        warnings = lcinputs.check_surfaces({k: surfaces.get(k) for k in names if k != "contralateral"})
        if params.get("reference_volume") is not None:
            names["ct"] = self.exportCT(work, params, progress_callback)     # density and emphysema volume
        elif self.use_package():
            raise ValueError(_("The prediction needs the CT (Inputs): the compression limit, part of the "
                               "calibrated model, uses its density and emphysema volume."))
        for w in warnings:
            progress_callback({"line": "WARNING input check: " + w, "warning": w})

        # config
        cfg = self.buildConfig(params, names)
        cfg["_slicer"] = self.slicerRecord(params)
        config_path = Path(work) / "config.json"
        config_path.write_text(json.dumps(cfg, indent=2))

        # geometry: rebuilt when the inputs or the geometry keys changed, or when asked
        ghash = lcinputs.surfaces_hash({k: surfaces[k] for k in names if k not in ("ct", "contralateral", "tumour")},
                                       self.geometryKeys(cfg))
        steps = []
        if params.get("rebuild_geometry") or lcwork.stored_hash(work) != ghash or not lcwork.has_geometry(work):
            steps = list(GEOMETRY_STEPS)
        pct = params["collapse_percent"]
        if pct is None:
            run_name = "pred_p0_%d" % round(params["physics.collapse.p0_Pa"])
        else:
            run_name = "pred_target" if pct == "target" else ("pred_%g" % round(float(pct), 1)).replace(".", "p")
        position = params.get("physics.gravity.collapse") or "supine"
        if position != "supine":                              # another position: its own run folder on disk
            run_name += "_" + ("lateral" if position.endswith("lateral") else position)
        if params.get("model", "fast") != "fast":            # and each model its own too
            run_name += "_" + params["model"]
        program, args, env = self.command(work, params, run_name, steps)
        progress = lcprocess.Progress()
        inflated_ml = lcinputs.volume_ml(surfaces["inflated"])
        logging.info("Lung Collapse: %s %s", program, " ".join(args))
        progress_callback({"line": "$ %s %s" % (os.path.basename(program), " ".join(args)),
                           "stage": _("Starting") + (" (" + _("rebuilding the geometry") + ")" if steps else
                                                     " (" + _("reusing the geometry") + ")"), "percent": 0})
        result = {"work": str(work), "out_dir": str(Path(work) / "out"), "run_name": run_name, "is_temp": is_temp,
                  "config": str(config_path), "inflated_ml": inflated_ml, "asked": pct,
                  "p0_given": params.get("physics.collapse.p0_Pa"), "name": params["name"],
                  "side": params["side"], "warnings": list(warnings), "inflated_surface": surfaces["inflated"],
                  "position": params.get("physics.gravity.collapse"), "model": params.get("model", "fast"),
                  "steps": steps, "fake": not self.use_package()}

        def on_line(line):
            info = {"line": line}
            if progress.feed(line):
                info.update(percent=progress.percent, stage=progress.text())
            if "WARNING" in line:
                msg = line.split("WARNING", 1)[1].strip(" :")
                msg = msg.split(": ", 1)[1] if msg.startswith("eurelaps_lung") and ": " in msg else msg
                info["warning"] = msg
                result["warnings"].append(msg)
            progress_callback(info)

        def on_finished(code, cancelled):
            result["seconds"] = time.time() - t0
            result["tail"] = self.runner.lines[-40:] if self.runner else []
            self.runner = None
            if cancelled:
                result.update(ok=False, cancelled=True, message=_("Cancelled."))
            elif code != 0:
                result.update(ok=False, message=_("The prediction failed (exit code {c}).").format(c=code))
            elif not (Path(result["out_dir"]) / "runs" / run_name / "summary.json").is_file():
                result.update(ok=False, message=_("The prediction ended without a summary.json."))
            else:
                if steps:
                    lcwork.store_hash(work, ghash)
                result.update(ok=True, summary=lcoutputs.read_summary(result["out_dir"], run_name))
            done_callback(result)

        self.runner = lcprocess.ProcessRunner(program, args, cwd=str(work), env=env, on_line=on_line,
                                              on_finished=on_finished)
        self.runner.start()
        return result

    def exportCT(self, work, params, progress_callback=lambda info: None):
        """The CT into work/inputs/ct.nrrd for the `ct` step of the package (density, emphysema volume), once
        per CT: a new CT (or new lung surfaces) drops the measured values out/ct/ct_values.json."""
        vol = params.get("reference_volume")
        if vol is None:
            raise ValueError(_("The compression limit needs the CT (Inputs)."))
        inputs = Path(work) / "inputs"
        path, keyfile = inputs / "ct.nrrd", inputs / "ct_key.txt"
        key = "%s|%s" % (params.get("ct_key"), params.get("inputs_key"))
        values = Path(work) / "out" / "ct" / "ct_values.json"
        if path.is_file() and keyfile.is_file() and keyfile.read_text() == key:
            return path.name
        progress_callback({"line": "exporting the CT for the density / emphysema measure", "stage": _("Exporting the CT...")})
        inputs.mkdir(parents=True, exist_ok=True)
        export = getattr(slicer.util, "exportNode", None)
        if export is not None:
            export(vol, str(path))
        else:
            slicer.util.saveNode(vol, str(path))
        keyfile.write_text(key)
        if values.is_file():
            values.unlink()
        return path.name

    def runSync(self, params, timeout_s=3600, progress_callback=None):
        """run() and wait (for tests and scripts). Returns the result dict."""
        box = {}
        self.run(params, progress_callback, lambda r: box.setdefault("r", r))
        t0 = time.time()
        while "r" not in box:
            slicer.app.processEvents()
            time.sleep(0.02)
            if time.time() - t0 > timeout_s:
                self.cancel()
                t1 = time.time()
                while "r" not in box and time.time() - t1 < 10:
                    slicer.app.processEvents()
                    time.sleep(0.02)
                break
        return box.get("r", {"ok": False, "message": "timeout"})

    # ------------------------------------------------------------------ outputs
    def loadResults(self, result, colorBy="displacement"):
        """Outputs of a finished run into the scene; returns {role: node}."""
        prefix = "LungCollapse_%s_%s" % (result.get("name", "lung"), result.get("side", ""))
        title = self.runTitle(result)
        folder = lcoutputs.begin_run(title)                   # the earlier runs stay in their folders, hidden
        try:
            nodes = self._loadResults(result, prefix, colorBy)
            if nodes.get("browser") is not None:
                nodes["browser"].SetName(title)              # the Sequences toolbar shows the run's name
        finally:
            nodes_run = lcoutputs.end_run(folder)
        nodes["folder"], nodes["run"] = folder, nodes_run
        return nodes

    @staticmethod
    def runTitle(result):
        """The run's name (folder and sequence browser), short: `karl08 L · lateral 50% · 16:31:05`."""
        pos = {"supine": "supine", "prone": "prone", "left_lateral": "lateral", "right_lateral": "lateral"}.get(
            result.get("position") or "", result.get("position") or "")
        asked = result.get("asked")
        if asked == "target":
            what = "real %"
        elif asked is not None:
            what = "%g%%" % round(float(asked), 1)
        elif result.get("p0_given") is not None:
            what = "p0 %.0f Pa" % result["p0_given"]
        else:
            what = ""
        side = {"left": "L", "right": "R"}.get(result.get("side"), result.get("side") or "")
        parts = [" ".join(x for x in (result.get("name", "lung"), side) if x), " ".join(x for x in (pos, what) if x),
                 "accurate" if result.get("model", "fast") != "fast" else "", time.strftime("%H:%M:%S")]
        return " · ".join(x for x in parts if x)

    def _loadResults(self, result, prefix, colorBy):
        nodes = lcoutputs.load_run(result["out_dir"], result["run_name"], prefix=prefix, color_by=colorBy)
        if result.get("inflated_surface") is not None:
            nodes["inflated"] = lcoutputs.add_polydata_model(result["inflated_surface"], prefix + "_inflated",
                                                             "inflated", color=(0.55, 0.75, 0.95), opacity=0.25)
        asked = result.get("asked")
        if asked is None and result.get("p0_given") is not None:
            asked = "p0 given: %.0f Pa" % result["p0_given"]
        rows = lcoutputs.summary_rows(result.get("summary", {}), result.get("inflated_ml"), asked)
        nodes["table"] = lcoutputs.results_table(rows, prefix + "_results")
        trows = lcoutputs.tumour_rows(result.get("summary", {}))
        if trows:
            nodes["tumour_table"] = lcoutputs.results_table(trows, prefix + "_tumour_results",
                                                            headers=lcoutputs.TUMOUR_HEADERS, role="tumour_table")
        nodes["name"] = "%s_%s" % (result.get("name"), result.get("side"))
        # the segmentation stays in 2D, the 3D view shows the results
        return nodes


#
# Test
#


def _sphere_polydata(center, radii, res=48):
    s = vtk.vtkSphereSource()
    s.SetThetaResolution(res)
    s.SetPhiResolution(res)
    s.SetRadius(1.0)
    t = vtk.vtkTransform()
    t.Translate(*center)
    t.Scale(*radii)
    f = vtk.vtkTransformPolyDataFilter()
    f.SetTransform(t)
    f.SetInputConnection(s.GetOutputPort())
    f.Update()
    return f.GetOutput()


def _tube_polydata(p0, p1, radius):
    line = vtk.vtkLineSource()
    line.SetPoint1(*p0)
    line.SetPoint2(*p1)
    tube = vtk.vtkTubeFilter()
    tube.SetInputConnection(line.GetOutputPort())
    tube.SetRadius(radius)
    tube.SetNumberOfSides(24)
    tube.CappingOn()
    tri = vtk.vtkTriangleFilter()
    tri.SetInputConnection(tube.GetOutputPort())
    tri.Update()
    return tri.GetOutput()


def make_synthetic_segmentation(name="LungCollapseTest"):
    """A synthetic chest: left lung (one segment), right lung as two lobes, the three trees crossing the
    left lung surface medially, a collapsed left lung and a tumour in the left lung. RAS: x > 0 is the
    patient's right."""
    seg = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSegmentationNode", name)
    seg.CreateDefaultDisplayNodes()
    pieces = [
        ("lung_left", _sphere_polydata((-80, 0, 0), (45, 60, 100)), (0.8, 0.6, 0.5)),
        ("lung_upper_lobe_right", _sphere_polydata((80, 0, 45), (45, 60, 52)), (0.5, 0.7, 0.5)),
        ("lung_lower_lobe_right", _sphere_polydata((80, 0, -45), (45, 60, 52)), (0.5, 0.5, 0.8)),
        ("airways", _tube_polydata((0, 0, 60), (-60, 0, 0), 9), (0.9, 0.9, 0.9)),
        ("arteries", _tube_polydata((0, 15, 40), (-60, 15, 0), 7), (0.8, 0.2, 0.2)),
        ("veins", _tube_polydata((0, -15, 30), (-60, -15, -5), 7), (0.2, 0.2, 0.8)),
        ("lung_left_collapsed", _sphere_polydata((-65, 5, 5), (30, 42, 70)), (0.6, 0.6, 0.6)),
        ("tumour", _sphere_polydata((-95, 0, -40), (8, 8, 8)), (0.1, 0.8, 0.2)),
    ]
    for n, pd, color in pieces:
        seg.AddSegmentFromClosedSurfaceRepresentation(pd, n, color)
    return seg


class LungCollapseTest(ScriptedLoadableModuleTest):
    def setUp(self):
        slicer.mrmlScene.Clear()

    def runTest(self):
        self.setUp()
        self.test_guess()
        self.setUp()
        self.test_fake_run()
        self.setUp()
        self.test_widget_inputs()

    def test_guess(self):
        seg = make_synthetic_segmentation()
        g = lcinputs.guess(seg)
        name = lambda sid: seg.GetSegmentation().GetSegment(sid).GetName()
        self.assertEqual(g["side"], "left")
        self.assertEqual([name(s) for s in g["lungs"]["left"]], ["lung_left"])
        self.assertEqual(sorted(name(s) for s in g["lungs"]["right"]),
                         ["lung_lower_lobe_right", "lung_upper_lobe_right"])
        self.assertEqual(name(g["airways"]), "airways")
        self.assertEqual(name(g["collapsed"]), "lung_left_collapsed")
        self.assertEqual(name(g["tumour"]), "tumour")
        self.assertNotIn(g["tumour"], g["lungs"]["left"])
        self.assertEqual(lcinputs.name_side("lung_lower_lobe_left"), "left")
        self.assertEqual(lcinputs.name_side("Polmone dx"), "right")
        self.assertIsNone(lcinputs.name_side("lung"))
        # merged lobes: one closed component, volume ~ the two lobes
        merged = lcinputs.merged_surface(seg, g["lungs"]["right"], 1.5)
        self.assertEqual(lcinputs.n_components(merged), 1)
        v_lobes = sum(lcinputs.volume_ml(lcinputs.segment_surface(seg, s)) for s in g["lungs"]["right"])
        self.assertAlmostEqual(lcinputs.volume_ml(merged) / v_lobes, 1.0, delta=0.15)
        self.delayDisplay("guess and merge: ok")

    def test_fake_run(self):
        import numpy as np
        from vtk.util.numpy_support import vtk_to_numpy
        seg = make_synthetic_segmentation()
        logic = LungCollapseLogic()
        logic.backend = "fake"
        g = lcinputs.guess(seg)
        params = {"side": "left", "collapse_percent": 40.0,
                  "physics.gravity.collapse": "supine", "physics.gravity.reference": "supine",
                  "collapse.sequence_frames": 6, "physics.E_Pa": {"rule": "collapse"}, "physics.materials.parenchyma.nu": 0.3,
                  "fem_setup.wall.tol_mm": 5.0, "geometry.target_nodes": SURFACE_NODES, "solver.device": "cpu",
                  "rebuild_geometry": False,
                  "output_dir": None, "reference_volume": None, "name": "test", "inputs_key": "test",
                  "inputs": {"inflated": (seg, g["lungs"]["left"]), "collapsed": (seg, [g["collapsed"]])}}
        params["inputs"].update({s: (seg, [g[s]]) for s in STRUCTURES})
        os.environ["LUNGCOLLAPSE_FAKE_DELAY"] = "0.01"
        params["surfaces"] = logic.exportSurfaces(params)
        result = logic.runSync(params, timeout_s=120)
        self.assertTrue(result.get("ok"), result.get("message", "") + "\n" + "\n".join(result.get("tail", [])))
        self.assertEqual(result["steps"], list(GEOMETRY_STEPS))
        work = Path(result["work"])
        self.assertTrue(work.is_dir() and result["is_temp"])
        nodes = logic.loadResults(result)
        self.assertEqual(nodes["sequence"].GetNumberOfDataNodes(), 7)
        # frame 0 lies on the inflated lung (coordinates LPS -> RAS right)
        nodes["browser"].SetSelectedItemNumber(0)
        X0 = vtk_to_numpy(nodes["proxy"].GetPolyData().GetPoints().GetData())
        Xi = vtk_to_numpy(params["surfaces"]["inflated"].GetPoints().GetData())
        self.assertLess(np.abs(X0.mean(0) - Xi.mean(0)).max(), 1.0)
        self.assertGreater(nodes["table"].GetNumberOfRows(), 5)
        self.assertNotIn("tumour", json.loads(Path(result["config"]).read_text())["inputs"])
        # a tumour: same work folder and geometry (not a model input), its frames, centroid and rows
        tparams = dict(params, inputs=dict(params["inputs"], tumour=(seg, [g["tumour"]])))
        tparams["surfaces"] = logic.exportSurfaces(tparams)
        rt = logic.runSync(tparams, timeout_s=120)
        self.assertTrue(rt.get("ok"), rt.get("message"))
        self.assertEqual(rt["steps"], [])
        self.assertEqual(rt["work"], result["work"])
        self.assertEqual(json.loads(Path(rt["config"]).read_text())["inputs"]["tumour"], "tumour.vtk")
        tnodes = logic.loadResults(rt)
        self.assertEqual(tnodes["tumour_sequence"].GetNumberOfDataNodes(), 7)
        self.assertIsNotNone(tnodes.get("tumour_centroid_proxy"))
        tnodes["browser"].SetSelectedItemNumber(0)
        T0 = vtk_to_numpy(tnodes["tumour_proxy"].GetPolyData().GetPoints().GetData())
        self.assertLess(np.abs(T0.mean(0) - np.array([-95.0, 0.0, -40.0])).max(), 1.0)   # frame 0: where it was, RAS
        rows = [tnodes["tumour_table"].GetCellText(i, 0) for i in range(tnodes["tumour_table"].GetNumberOfRows())]
        self.assertEqual(rows, ["Volume [mL]", "Distance to the pleura [mm]", "Path length [mm]"])
        self.assertEqual(tnodes["tumour_table"].GetNumberOfColumns(), 4)
        self.assertIsNotNone(tnodes.get("legend"))
        self.assertTrue(all(slicer.mrmlScene.GetNodeByID(v).IsA("vtkMRMLViewNode")
                            for v in tnodes["legend"].GetViewNodeIDs()))    # 3D views only
        main_rows = [tnodes["table"].GetCellText(i, 0) for i in range(tnodes["table"].GetNumberOfRows())]
        self.assertFalse(any("umour" in r for r in main_rows))       # the tumour has its own section
        # one folder per run, the earlier runs kept (hidden); a renamed folder is kept by Remove results; removing a
        # run leaves nothing. Two runs loaded so far (the lung alone, then with the tumour)
        sh = slicer.vtkMRMLSubjectHierarchyNode.GetSubjectHierarchyNode(slicer.mrmlScene)
        self.assertEqual(len(lcoutputs.run_folders()), 2)
        folder = tnodes["folder"]
        kids = vtk.vtkIdList()
        sh.GetItemChildren(folder, kids, True)
        inside = {sh.GetItemDataNode(kids.GetId(i)).GetID() for i in range(kids.GetNumberOfIds())
                  if sh.GetItemDataNode(kids.GetId(i)) is not None}
        for key in ("proxy", "table", "inflated", "tumour_proxy", "predicted", "tumour_table"):
            self.assertIn(tnodes[key].GetID(), inside, key)
        self.assertEqual(tnodes["browser"].GetName(), sh.GetItemName(folder))   # browser named as the run
        again = logic.loadResults(rt)                                          # a new run: the first one stays
        self.assertEqual(len(lcoutputs.run_folders()), 3)
        self.assertTrue(slicer.mrmlScene.IsNodePresent(tnodes["browser"]))
        self.assertFalse(tnodes["proxy"].GetDisplayNode().GetVisibility())    # ... hidden
        self.assertTrue(again["proxy"].GetDisplayNode().GetVisibility())
        sh.SetItemName(again["folder"], "kept by the user")
        third = logic.loadResults(rt)
        self.assertEqual(len(lcoutputs.run_folders()), 4)
        n_before = slicer.mrmlScene.GetNumberOfNodes()
        lcoutputs.remove_outputs()                                             # Remove results
        self.assertEqual(lcoutputs.output_nodes(), [])
        self.assertFalse(slicer.mrmlScene.IsNodePresent(third["browser"]))
        self.assertFalse(slicer.mrmlScene.IsNodePresent(tnodes["browser"]))
        self.assertTrue(slicer.mrmlScene.IsNodePresent(again["browser"]))      # the renamed run stays
        self.assertLess(slicer.mrmlScene.GetNumberOfNodes(), n_before)
        # deleting the browser of a run (as deleting its folder in the Data module does) removes the rest
        fourth = logic.loadResults(rt)
        slicer.mrmlScene.RemoveNode(fourth["browser"])
        slicer.app.processEvents()
        self.assertEqual(lcoutputs.output_nodes(), [])
        self.assertEqual(lcoutputs.run_folders(), [])
        # p0 given (and E): the collapse % is the result
        p0params = dict(params, collapse_percent=None, **{"physics.collapse.p0_Pa": 330.0, "physics.E_Pa": 800.0})
        r0 = logic.runSync(p0params, timeout_s=120)
        self.assertTrue(r0.get("ok"), r0.get("message"))
        self.assertEqual(r0["run_name"], "pred_p0_330")
        cfg = json.loads(Path(r0["config"]).read_text())
        self.assertEqual(cfg["physics"]["collapse"], {"p0_Pa": 330.0})
        self.assertAlmostEqual(r0["summary"]["collapse_percent"], collapse_from_q0(330.0 / 800.0), delta=0.1)
        # the airways and vessels followed (fast): in the config as structures, same geometry, their frames and rows
        fparams = dict(params, follow_trees=True, model="fast")
        rf = logic.runSync(fparams, timeout_s=120)
        self.assertTrue(rf.get("ok"), rf.get("message"))
        self.assertEqual(rf["steps"], [])                                      # not a geometry input
        fcfg = json.loads(Path(rf["config"]).read_text())
        self.assertEqual({s: fcfg["inputs"][s] for s in STRUCTURES}, {s: s + ".vtk" for s in STRUCTURES})
        self.assertFalse(any(isinstance(fcfg["physics"]["materials"].get(s), dict) for s in INSIDE))
        fnodes = logic.loadResults(rf)
        for s in STRUCTURES:
            self.assertEqual(fnodes[s + "_sequence"].GetNumberOfDataNodes(), 7, s)
            self.assertIsNotNone(fnodes.get(s + "_proxy"), s)
        frows = [fnodes["table"].GetCellText(i, 0) for i in range(fnodes["table"].GetNumberOfRows())]
        self.assertIn("Arteries moved (mean / max)", frows)
        # model accurate (the package's fraction): the trees 100x, its mesh size in the config, --model passed, a run
        # folder of its own, the geometry and hilum reused
        ra = logic.runSync(dict(params, follow_trees=False, model="fraction"), timeout_s=120)
        self.assertTrue(ra.get("ok"), ra.get("message"))
        acfg = json.loads(Path(ra["config"]).read_text())
        self.assertTrue(ra["run_name"].endswith("_fraction"))
        self.assertEqual(ra["steps"], [])
        self.assertEqual({s: acfg["physics"]["materials"][s]["E_ratio"] for s in STRUCTURES},
                         {s: 100.0 for s in STRUCTURES})
        self.assertNotIsInstance(acfg["physics"]["materials"].get("tumour"), dict)
        self.assertEqual((acfg["fem_setup"]["structures"]["representation"], acfg["fem_setup"]["mesh_size_mm"]),
                         ("fraction", 3.5))
        self.assertIn("--model", logic.command(ra["work"], dict(params, model="fraction"), "x", [])[1])
        self.assertEqual(pressure_E("accurate"), model_preset("fraction")["pressure_E_Pa"])
        self.assertLess(E_from_collapse(40.0, "accurate"), E_from_collapse(40.0, "fast"))
        self.assertEqual(ra["summary"]["model"], "accurate")
        self.assertIn("accurate", logic.runTitle(ra))
        # a second run with another collapse %: geometry reused, same temporary folder
        params["collapse_percent"] = 60.0
        result2 = logic.runSync(params, timeout_s=120)
        self.assertTrue(result2.get("ok"))
        self.assertEqual(result2["steps"], [])
        self.assertEqual(result2["work"], result["work"])
        self.assertEqual(json.loads(Path(result2["config"]).read_text())["geometry"]["target_nodes"], SURFACE_NODES)
        # more surface nodes: max_faces scaled with them, the geometry rebuilt
        r960 = logic.runSync(dict(params, **{"geometry.target_nodes": 960}), timeout_s=120)
        self.assertTrue(r960.get("ok"), r960.get("message"))
        geo = json.loads(Path(r960["config"]).read_text())["geometry"]
        self.assertEqual((geo["target_nodes"], geo["max_faces"]), (960, 2000))
        self.assertEqual(r960["steps"], list(GEOMETRY_STEPS))
        # the temporary folder is deleted when the scene is closed
        slicer.mrmlScene.Clear()
        self.assertFalse(work.exists())
        self.delayDisplay("fake run: ok")

    @staticmethod
    def ctMissing(w):
        """The CT is missing (it is required with the package: the limit of compression)."""
        p = w._parameterNode
        if w.logic.use_package() and not w.logic.inputAvailable(p, "ct"):
            return [_("the CT (for the compression limit)")]
        return []

    def test_widget_inputs(self):
        """The Inputs rows: scene pre-selection, a lung from several files (merged), the checks before Apply."""
        import tempfile
        seg = make_synthetic_segmentation()
        slicer.util.selectModule("LungCollapse")
        w = slicer.modules.LungCollapseWidget
        logic, ui = w.logic, w.ui
        w.ui.lungLeftSegmentSelector.setCurrentNode(None)
        p = w._parameterNode
        for n in SEG_INPUTS:
            setattr(p, n + "Segmentation", None)
            setattr(p, n + "SegmentIds", "")
        w.restoreFromParameterNode()
        # scene: choosing the segmentation in one row fills the others from the segment names
        ui.airwaysSegmentSelector.setCurrentNode(seg)
        name = lambda n: [seg.GetSegmentation().GetSegment(i).GetName() for i in w._ids(n)]
        self.assertEqual(name("lungLeft"), ["lung_left"])
        self.assertEqual(sorted(name("lungRight")), ["lung_lower_lobe_right", "lung_upper_lobe_right"])
        self.assertEqual(name("veins"), ["veins"])
        self.assertEqual(name("collapsed"), ["lung_left_collapsed"])
        self.assertTrue(p.compareCollapsed)
        self.assertEqual(p.side, "left")
        p.emphysema = ""
        self.assertIn(_("emphysema yes / no (Collapse section)"), w.missingInputs())
        ui.emphysemaNoRadio.checked = True                   # the user's answer
        self.assertEqual(p.emphysema, "no")
        self.assertEqual(w.missingInputs(), self.ctMissing(w))
        # right lung from two files (its lobes): merged into one segmentation, all segments used
        tmp = tempfile.mkdtemp(prefix="LungCollapseTest_", dir=slicer.app.temporaryPath)
        paths = []
        for sid in w._ids("lungRight"):
            pd = lcinputs.segment_surface(seg, sid)
            path = os.path.join(tmp, seg.GetSegmentation().GetSegment(sid).GetName() + ".vtk")
            model = slicer.modules.models.logic().AddModel(pd)
            slicer.util.saveNode(model, path)
            slicer.mrmlScene.RemoveNode(model)
            paths.append(path)
        ui.lungRightFileRadio.checked = True
        ui.lungRightPathsEdit.text = "; ".join(paths)
        w.onPathsEdited("lungRight")
        node, ids = logic.resolveInput(p, "lungRight")
        self.assertEqual(len(ids), 2)
        self.assertEqual(node.GetAttribute("LungCollapse.Input"), "lungRight")
        self.assertEqual(p.side, "right")                    # the lung chosen last
        ui.sideRightRadio.checked = True
        self.assertEqual(p.side, "right")
        # collapse % <-> E through the rule; the collapsed lung's % as the default
        w.updateInflatedVolume()
        self.assertIsNotNone(w._targetPercent)
        self.assertTrue(p.useTargetCollapse)
        self.assertAlmostEqual(p.collapsePercent, round(w._targetPercent, 1), delta=0.06)
        p.useTargetCollapse = False
        p.collapsePercent = 40.0
        self.assertAlmostEqual(p.eValue, round(E_from_collapse(40.0)), delta=0.6)
        p.eValue = 1500.0
        self.assertAlmostEqual(p.collapsePercent, round(collapse_from_E(1500.0), 1), delta=0.06)
        p.linkE = False
        p.eValue = 3000.0
        self.assertAlmostEqual(p.collapsePercent, round(collapse_from_E(1500.0), 1), delta=0.06)
        p.linkE = True
        self.assertAlmostEqual(p.eValue, round(E_from_collapse(p.collapsePercent)), delta=0.6)
        self.assertAlmostEqual(p.p0Value, round(q0_from_collapse(p.collapsePercent) * p.eValue), delta=0.6)
        # driven by p0: the collapse % is the estimate from q0 = p0 / E
        ui.drivePressureRadio.checked = True
        self.assertEqual(p.eValue, PRESSURE_E_PA)                 # E fixed when driven by the pressure
        p.p0Value = 400.0
        p.eValue = 900.0
        self.assertAlmostEqual(p.collapsePercent, round(collapse_from_q0(400.0 / 900.0), 1), delta=0.06)
        self.assertTrue(ui.percentRowsWidget.isHidden())
        self.assertFalse(ui.p0SpinBox.readOnly)
        self.assertEqual(w.missingInputs(), self.ctMissing(w))   # the limit of compression: always the CT
        ui.drivePercentRadio.checked = True
        self.assertAlmostEqual(p.eValue, round(E_from_collapse(p.collapsePercent)), delta=0.6)   # the rule again
        self.assertEqual(w.missingInputs(), self.ctMissing(w))
        merged = lcinputs.merged_surface(node, ids, LUNG_CLOSING_MM)
        self.assertEqual(lcinputs.n_components(merged), 1)
        # no left lung: the right one is enough; no lung at all: missing
        ui.lungLeftSegmentSelector.setCurrentNode(None)
        self.assertEqual(w.missingInputs(), self.ctMissing(w))
        ui.lungRightPathsEdit.text = ""
        w.onPathsEdited("lungRight")
        self.assertIn(_("a lung (left or right)"), w.missingInputs())
        logic.removeLoadedInputs()
        self.delayDisplay("inputs: ok")
