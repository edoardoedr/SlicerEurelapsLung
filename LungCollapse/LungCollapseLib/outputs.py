"""Outputs of a run into the scene (SLICER_EXTENSION.md, section 6.6): the collapse sequence, the final
model, the collapsed lung, the hilum and its rings, the tumour (when one was given: its frames and centroid in
the same sequence browser, its path), the airways and vessels (when followed: their frames in the same browser),
the results table. Everything is loaded into memory
(nothing stays linked to the files), so the work folder can be deleted afterwards."""

import json
import os
import time
from pathlib import Path

import qt
import vtk

import slicer

from .inputs import read_surface_file

ATTRIBUTE = "LungCollapse.Output"          # role of an output node of the current run
RUN = "LungCollapse.Run"                   # the run it belongs to (also on the run's folder)
AUTO_NAME = "LungCollapse.AutoName"        # the folder's name as the module made it
KEPT = "LungCollapse.Kept"                 # a run kept by the user (its folder renamed)
COLORS = "vtkMRMLColorTableNodeFileColdToHotRainbow.txt"
COLOR_ARRAYS = {"displacement": "Disp_mag_mm", "error": "Error_mm"}
_STATE = {"run": None, "removing": False}


def _sh():
    return slicer.vtkMRMLSubjectHierarchyNode.GetSubjectHierarchyNode(slicer.mrmlScene)


def _frame(node, role):
    """The run's tags on a frame of a sequence: the browser copies the frame's attributes into the proxy at every
    frame change (Slicer 5.13), so a proxy tagged alone lost its run (left out of the run's folder and of
    Remove results)."""
    node.SetAttribute(ATTRIBUTE, role)
    if _STATE["run"]:
        node.SetAttribute(RUN, _STATE["run"])
    return node


def _tag(node, role):
    node.SetAttribute(ATTRIBUTE, role)
    if _STATE["run"]:
        node.SetAttribute(RUN, _STATE["run"])
    # not linked to the files of the (maybe temporary) work folder
    sn = node.GetStorageNode() if hasattr(node, "GetStorageNode") else None
    if sn is not None:
        node.SetAndObserveStorageNodeID(None)
        slicer.mrmlScene.RemoveNode(sn)
    return node


def output_nodes(role=None, run=None):
    out = []
    scene = slicer.mrmlScene
    for i in range(scene.GetNumberOfNodes()):
        n = scene.GetNthNode(i)
        r = n.GetAttribute(ATTRIBUTE) if n is not None else None
        if r and (role is None or r == role) and (run is None or n.GetAttribute(RUN) == run):
            out.append(n)
    return out


def run_folders():
    """[(folder item, run id)] of the runs the module manages (not the kept ones)."""
    sh = _sh()
    ids = vtk.vtkIdList()
    sh.GetItemChildren(sh.GetSceneItemID(), ids, True)
    out = []
    for i in range(ids.GetNumberOfIds()):
        item = ids.GetId(i)
        if sh.GetItemAttribute(item, ATTRIBUTE) == "folder":
            out.append((item, sh.GetItemAttribute(item, RUN)))
    return out


def _nodes_of_run(run, folder=None):
    """The data nodes of a run: tagged with it, and anything under its folder."""
    nodes = {n.GetID(): n for n in output_nodes(run=run)} if run else {}
    if folder is not None:
        sh = _sh()
        ids = vtk.vtkIdList()
        sh.GetItemChildren(folder, ids, True)
        for i in range(ids.GetNumberOfIds()):
            n = sh.GetItemDataNode(ids.GetId(i))
            if n is not None:
                nodes[n.GetID()] = n
    return list(nodes.values())


def _proxies(browser):
    """The proxy nodes of a sequence browser (GetAllProxyNodes fills a vtkCollection)."""
    coll = vtk.vtkCollection()
    browser.GetAllProxyNodes(coll)
    return [coll.GetItemAsObject(i) for i in range(coll.GetNumberOfItems()) if coll.GetItemAsObject(i) is not None]


def _remove_nodes(nodes):
    """Remove nodes in an order that leaves nothing behind: the sequence browsers first (a browser re-creates
    the proxies removed before it), then the sequences, then the rest."""
    scene = slicer.mrmlScene
    nodes = list(nodes)
    for b in [n for n in nodes if n.IsA("vtkMRMLSequenceBrowserNode") and scene.IsNodePresent(n)]:
        nodes.extend(_proxies(b))                                       # its proxies, whatever their tags
    rank = lambda n: 0 if n.IsA("vtkMRMLSequenceBrowserNode") else 1 if n.IsA("vtkMRMLSequenceNode") else 2
    for n in sorted(nodes, key=rank):
        if not scene.IsNodePresent(n):
            continue
        if n.IsA("vtkMRMLSequenceBrowserNode"):
            n.SetPlaybackActive(False)
        scene.RemoveNode(n)


def _keep(folder, run):
    """A run whose folder the user renamed: left in the scene, no longer managed (never replaced or removed)."""
    sh = _sh()
    for n in _nodes_of_run(run, folder):
        n.RemoveAttribute(ATTRIBUTE)
        n.RemoveAttribute(RUN)
        n.SetAttribute(KEPT, run or "1")
        if n.IsA("vtkMRMLSequenceBrowserNode"):
            n.SetPlaybackActive(False)
    sh.RemoveItemAttribute(folder, ATTRIBUTE)
    sh.RemoveItemAttribute(folder, RUN)
    sh.SetItemAttribute(folder, KEPT, run or "1")


def remove_run(run, folder=None):
    """Remove a run: its nodes (browser first) and its folder."""
    if _STATE["removing"]:
        return
    _STATE["removing"] = True
    try:
        sh = _sh()
        if folder is None:
            folder = next((f for f, r in run_folders() if r == run), None)
        _remove_nodes(_nodes_of_run(run, folder))
        if folder is not None and folder != sh.GetInvalidItemID() and sh.GetItemName(folder):
            sh.RemoveItem(folder, False, False)
    finally:
        _STATE["removing"] = False


def remove_outputs():
    """*Remove results*: every run the module made, folder and nodes. A folder the user renamed is kept (and
    no longer managed). Also removes output nodes left without a folder (older versions)."""
    sh = _sh()
    for folder, run in run_folders():
        if sh.GetItemName(folder) != sh.GetItemAttribute(folder, AUTO_NAME):
            _keep(folder, run)
        else:
            remove_run(run, folder)
    _remove_nodes(output_nodes())


def hide_run(run, folder=None):
    """Hide a run (all its display nodes, colour legend included) and stop its playback; nothing is removed:
    the eye of its folder in the Data module shows it again."""
    for n in _nodes_of_run(run, folder):
        if n.IsA("vtkMRMLSequenceBrowserNode"):
            n.SetPlaybackActive(False)
            for px in _proxies(n):
                hide_node(px)
        else:
            hide_node(n)


def hide_node(n):
    if hasattr(n, "GetNumberOfDisplayNodes"):
        for i in range(n.GetNumberOfDisplayNodes()):
            d = n.GetNthDisplayNode(i)
            if d is not None:
                d.SetVisibility(False)


def begin_run(title):
    """Start loading a run: the earlier runs stay, each in its folder, hidden; a new folder for this one; the
    nodes made until end_run go into it. Returns the folder item."""
    for folder, run in run_folders():
        hide_run(run, folder)
    _remove_nodes([n for n in output_nodes() if not n.GetAttribute(RUN)])     # left without a run (older versions)
    run = "run_%d" % int(time.time() * 1000)
    _STATE["run"] = run
    sh = _sh()
    folder = sh.CreateFolderItem(sh.GetSceneItemID(), title)
    sh.SetItemAttribute(folder, ATTRIBUTE, "folder")
    sh.SetItemAttribute(folder, RUN, run)
    sh.SetItemAttribute(folder, AUTO_NAME, title)
    sh.SetItemExpanded(folder, False)
    return folder


def end_run(folder):
    """Every node of the current run under its folder; the run is complete."""
    sh = _sh()
    run = _STATE["run"]
    for n in output_nodes(run=run):
        item = sh.GetItemByDataNode(n)
        if item:
            sh.SetItemParent(item, folder)
    _STATE["run"] = None
    return run


def on_node_removed(node):
    """Scene observer: the browser or a sequence of a managed run removed by the user (e.g. deleting the run's
    folder in the Data module) removes the whole run, so that nothing of it is left or re-created. Removing a
    single model (a path, the table) removes only that."""
    if _STATE["removing"] or node is None:
        return
    run = node.GetAttribute(RUN)
    if run and node.GetAttribute(ATTRIBUTE) in ("browser", "sequence", "tumour_sequence", "tree_sequence"):
        qt.QTimer.singleShot(0, lambda run=run: remove_run(run))


def _load_model(path, name, role):
    node = slicer.util.loadModel(str(path))     # SPACE=LPS in the file: Slicer converts to RAS
    node.SetName(name)
    return _tag(node, role)


def add_polydata_model(polydata, name, role, color=(0.9, 0.9, 0.9), opacity=1.0, visible=True):
    node = slicer.modules.models.logic().AddModel(polydata)
    node.SetName(name)
    d = node.GetDisplayNode()
    d.SetColor(*color)
    d.SetOpacity(opacity)
    d.SetVisibility(visible)
    d.SetVisibility2D(True)
    return _tag(node, role)


def _color_by(displayNode, array, vmax):
    displayNode.SetActiveScalarName(array)
    displayNode.SetAndObserveColorNodeID(COLORS)
    displayNode.SetScalarRangeFlag(slicer.vtkMRMLDisplayNode.UseManualScalarRange)
    displayNode.SetScalarRange(0.0, max(vmax, 1e-3))
    displayNode.SetScalarVisibility(True)


def _array_max(polydata, name):
    a = polydata.GetPointData().GetArray(name)
    return a.GetRange()[1] if a is not None else 0.0


def load_run(out_dir, run_name, prefix="LungCollapse", color_by="displacement"):
    """Load out_dir/runs/<run_name>/ into the scene. Returns {role: node}."""
    run_dir = Path(out_dir) / "runs" / run_name
    seq_dir = run_dir / "sequence"
    nodes = {}
    frames = sorted(seq_dir.glob("frame_*.vtp"))

    # sequence of the frames (index = load %)
    if frames:
        seq = _tag(slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSequenceNode", prefix + "_sequence"), "sequence")
        seq.SetIndexName("load")
        seq.SetIndexUnit("%")
        seq.SetIndexType(slicer.vtkMRMLSequenceNode.NumericIndex)
        maxima = {"displacement": 0.0, "error": 0.0}
        n = len(frames)
        for i, f in enumerate(frames):
            pd, _space = read_surface_file(str(f), "auto", clean=False)   # SPACE=LPS in the file -> RAS
            maxima["displacement"] = max(maxima["displacement"], _array_max(pd, "Disp_mag_mm"))
            maxima["error"] = max(maxima["error"], _array_max(pd, "Error_mm"))
            node = _frame(slicer.vtkMRMLModelNode(), "proxy")
            node.SetAndObservePolyData(pd)
            seq.SetDataNodeAtValue(node, "%.1f" % (100.0 * i / max(n - 1, 1)))
        browser = _tag(slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSequenceBrowserNode", prefix + "_browser"),
                       "browser")
        browser.AddSynchronizedSequenceNode(seq)
        browser.SetIndexDisplayFormat("%.0f")
        browser.SetSelectedItemNumber(n - 1)
        slicer.modules.sequences.logic().UpdateProxyNodesFromSequences(browser)
        proxy = browser.GetProxyNode(seq)
        proxy.SetName(prefix + "_collapse")
        _tag(proxy, "proxy")
        proxy.CreateDefaultDisplayNodes()
        d = proxy.GetDisplayNode()
        d.SetColor(0.9, 0.5, 0.4)
        d.SetVisibility2D(True)
        array = COLOR_ARRAYS.get(color_by, "Disp_mag_mm")
        if color_by == "error" and maxima["error"] <= 0:
            color_by, array = "displacement", "Disp_mag_mm"
        _color_by(d, array, maxima[color_by])
        nodes["legend"] = color_legend(proxy, color_by)
        browser.SetPlaybackRateFps(8.0)
        browser.SetPlaybackItemSkippingEnabled(False)
        browser.SetPlaybackLooped(False)
        nodes.update(sequence=seq, browser=browser, proxy=proxy)
        nodes["_maxima"] = maxima
        nodes.update(_load_tumour_frames(seq_dir, browser, prefix, n))
        for tree in TREES:
            nodes.update(_load_tree_frames(seq_dir, browser, prefix, tree))
        if nodes.get("tumour_proxy") is not None or any(nodes.get(t + "_proxy") for t in TREES):
            d.SetOpacity(0.4)                             # see the tumour, the airways and vessels through the lung

    # the tumour: where it started (ghost) and, without a sequence, where it ends
    if (run_dir / "tumour_reference.vtp").is_file():
        r = _load_model(run_dir / "tumour_reference.vtp", prefix + "_tumour_inflated", "tumour_reference")
        r.GetDisplayNode().SetColor(*TUMOUR_COLOR)
        r.GetDisplayNode().SetOpacity(0.25)
        r.GetDisplayNode().SetVisibility2D(True)
        nodes["tumour_reference"] = r
    if not frames and (run_dir / "tumour.vtp").is_file():
        m = _load_model(run_dir / "tumour.vtp", prefix + "_tumour", "tumour")
        m.GetDisplayNode().SetColor(*TUMOUR_COLOR)
        m.GetDisplayNode().SetVisibility2D(True)
        nodes["tumour_proxy"] = m

    # the airways and vessels without a sequence: where they end
    for tree in TREES:
        if not frames and (run_dir / (tree + ".vtp")).is_file():
            m = _load_model(run_dir / (tree + ".vtp"), "%s_%s" % (prefix, tree), "tree")
            m.GetDisplayNode().SetColor(*TREE_COLORS[tree])
            m.GetDisplayNode().SetScalarVisibility(False)
            m.GetDisplayNode().SetVisibility2D(True)
            nodes[tree + "_proxy"] = m

    # final collapsed model
    if (run_dir / "surface.vtp").is_file():
        m = _load_model(run_dir / "surface.vtp", prefix + "_predicted", "predicted")
        m.GetDisplayNode().SetColor(0.85, 0.35, 0.3)
        m.GetDisplayNode().SetVisibility(False)          # the sequence shows it; the final model is for saving
        nodes["predicted"] = m

    # the real collapsed lung (validation)
    if (seq_dir / "target.vtp").is_file():
        t = _load_model(seq_dir / "target.vtp", prefix + "_collapsed_real", "target")
        t.GetDisplayNode().SetRepresentation(slicer.vtkMRMLDisplayNode.WireframeRepresentation)
        t.GetDisplayNode().SetColor(0.6, 0.6, 0.6)
        t.GetDisplayNode().SetVisibility2D(True)
        nodes["target"] = t

    # hilum and rings
    hil = seq_dir / "hilum_anchor.mrk.json"
    if not hil.is_file():
        hil = Path(out_dir) / "hilum_anchor.mrk.json"
    if hil.is_file():
        before = {n.GetID() for n in slicer.util.getNodesByClass("vtkMRMLMarkupsNode")}
        slicer.util.loadMarkups(str(hil))
        marks = [n for n in slicer.util.getNodesByClass("vtkMRMLMarkupsNode") if n.GetID() not in before]
        for mk in marks:
            mk.SetName(prefix + "_" + mk.GetName())
            mk.SetLocked(True)
            _tag(mk, "hilum")
        nodes["hilum"] = marks
    rings = Path(out_dir) / "hilum" / "rings.vtp"
    if rings.is_file():
        r = _load_model(rings, prefix + "_hilum_rings", "rings")
        r.GetDisplayNode().SetColor(1.0, 0.85, 0.1)
        r.GetDisplayNode().SetLineWidth(3)
        r.GetDisplayNode().SetVisibility2D(True)
        nodes["rings"] = r
    return nodes


TUMOUR_COLOR = (0.1, 0.8, 0.2)
CENTROID_COLOR = (1.0, 0.9, 0.0)
TREES = ("airways", "arteries", "veins")
TREE_COLORS = {"airways": (0.9, 0.9, 0.9), "arteries": (0.8, 0.2, 0.2), "veins": (0.2, 0.3, 0.85)}
TREE_LABELS = {"airways": "Airways", "arteries": "Arteries", "veins": "Veins"}


def _load_tree_frames(seq_dir, browser, prefix, tree):
    """A tree's frames (<tree>_###.vtp: cut to the lung by the package) as a sequence synchronised with the
    lung's. {} without them."""
    files = sorted(seq_dir.glob(tree + "_[0-9]*.vtp"))
    if not files:
        return {}
    seq = _tag(slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSequenceNode", "%s_%s_sequence" % (prefix, tree)),
               "tree_sequence")
    seq.SetIndexName("load")
    seq.SetIndexUnit("%")
    seq.SetIndexType(slicer.vtkMRMLSequenceNode.NumericIndex)
    n = len(files)
    for i, f in enumerate(files):
        pd, _space = read_surface_file(str(f), "auto", clean=False)   # SPACE=LPS in the file -> RAS
        node = _frame(slicer.vtkMRMLModelNode(), "tree")
        node.SetAndObservePolyData(pd)
        seq.SetDataNodeAtValue(node, "%.1f" % (100.0 * i / max(n - 1, 1)))
    browser.AddSynchronizedSequenceNode(seq)
    slicer.modules.sequences.logic().UpdateProxyNodesFromSequences(browser)
    proxy = browser.GetProxyNode(seq)
    proxy.SetName("%s_%s" % (prefix, tree))
    _tag(proxy, "tree")
    proxy.CreateDefaultDisplayNodes()
    proxy.GetDisplayNode().SetColor(*TREE_COLORS[tree])
    proxy.GetDisplayNode().SetScalarVisibility(False)
    proxy.GetDisplayNode().SetVisibility2D(True)
    return {tree + "_sequence": seq, tree + "_proxy": proxy}


def _read_track(path):
    """tumour_track.csv -> [dict] (one per frame)."""
    if not path.is_file():
        return []
    lines = path.read_text().splitlines()
    head = lines[0].split(",") if lines else []
    return [dict(zip(head, map(float, line.split(",")))) for line in lines[1:] if line.strip()]


def _load_tumour_frames(seq_dir, browser, prefix, n_frames):
    """The tumour frames (tumour_###.vtp) and its centroid (tumour_track.csv, LPS) as sequences synchronised
    with the lung's, and the centroid path (tumour_path.vtp). {} without a tumour."""
    files = sorted(seq_dir.glob("tumour_[0-9]*.vtp"))
    if not files:
        return {}
    out = {}
    tseq = _tag(slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSequenceNode", prefix + "_tumour_sequence"),
                "tumour_sequence")
    tseq.SetIndexName("load")
    tseq.SetIndexUnit("%")
    tseq.SetIndexType(slicer.vtkMRMLSequenceNode.NumericIndex)
    track = _read_track(seq_dir / "tumour_track.csv")
    cseq = None
    if len(track) == len(files):
        cseq = _tag(slicer.mrmlScene.AddNewNodeByClass("vtkMRMLSequenceNode", prefix + "_tumour_centroid_sequence"),
                    "tumour_sequence")
        cseq.SetIndexName("load")
        cseq.SetIndexUnit("%")
        cseq.SetIndexType(slicer.vtkMRMLSequenceNode.NumericIndex)
    n = len(files)
    for i, f in enumerate(files):
        key = "%.1f" % (100.0 * i / max(n - 1, 1))
        pd, _space = read_surface_file(str(f), "auto", clean=False)   # SPACE=LPS in the file -> RAS
        node = _frame(slicer.vtkMRMLModelNode(), "tumour_proxy")
        node.SetAndObservePolyData(pd)
        tseq.SetDataNodeAtValue(node, key)
        if cseq is not None:
            r = track[i]
            m = _frame(slicer.vtkMRMLMarkupsFiducialNode(), "tumour_proxy")
            m.AddControlPoint([-r["centroid_L"], -r["centroid_P"], r["centroid_S"]])   # LPS -> RAS
            m.SetNthControlPointLabel(0, "tumour %.0f mm" % r["disp_mm"])
            cseq.SetDataNodeAtValue(m, key)
    browser.AddSynchronizedSequenceNode(tseq)
    if cseq is not None:
        browser.AddSynchronizedSequenceNode(cseq)
    slicer.modules.sequences.logic().UpdateProxyNodesFromSequences(browser)
    tp = browser.GetProxyNode(tseq)
    tp.SetName(prefix + "_tumour")
    _tag(tp, "tumour_proxy")
    tp.CreateDefaultDisplayNodes()
    tp.GetDisplayNode().SetColor(*TUMOUR_COLOR)
    tp.GetDisplayNode().SetScalarVisibility(False)
    tp.GetDisplayNode().SetVisibility2D(True)
    out.update(tumour_sequence=tseq, tumour_proxy=tp, tumour_track=track)
    if cseq is not None:
        cp = browser.GetProxyNode(cseq)
        cp.SetName(prefix + "_tumour_centroid")
        _tag(cp, "tumour_proxy")
        cp.CreateDefaultDisplayNodes()
        cd = cp.GetDisplayNode()
        cd.SetSelectedColor(*CENTROID_COLOR)
        cd.SetColor(*CENTROID_COLOR)
        cd.SetGlyphScale(3.0)
        cp.SetLocked(True)
        out["tumour_centroid_proxy"] = cp
    if (seq_dir / "tumour_path.vtp").is_file():
        path = _load_model(seq_dir / "tumour_path.vtp", prefix + "_tumour_path", "tumour")
        path.GetDisplayNode().SetColor(*TUMOUR_COLOR)
        path.GetDisplayNode().SetLineWidth(3)
        path.GetDisplayNode().SetVisibility2D(True)
        out["tumour_path"] = path
    return out


LEGEND_TITLES = {"displacement": "Displacement (mm)", "error": "Error vs real collapsed lung (mm)"}


def color_legend(proxy, color_by):
    """The colour bar of the lung's colouring (Slicer's colour legend on the proxy model), titled with what the
    colours show. None if the Colors module offers no legends."""
    try:
        logic = slicer.modules.colors.logic()
        legend = slicer.modules.colors.logic().GetColorLegendDisplayNode(proxy) or \
            logic.AddDefaultColorLegendDisplayNode(proxy)
    except Exception:
        return None
    if legend is None:
        return None
    legend.SetTitleText(LEGEND_TITLES.get(color_by, ""))
    legend.SetLabelFormat("%.0f")
    legend.SetNumberOfLabels(5)
    _legend_style(legend)
    legend.SetVisibility(True)
    return legend


LEGEND_SIZE = (0.07, 0.28)       # width, height as fractions of the view (Slicer's default 0.15 x 0.5)
LEGEND_FONT = (11, 10)           # title, labels (points)


def _legend_style(legend):
    """The legend in the 3D views only (not over the slices), small."""
    views = slicer.mrmlScene.GetNodesByClass("vtkMRMLViewNode")
    legend.RemoveAllViewNodeIDs()
    for i in range(views.GetNumberOfItems()):
        legend.AddViewNodeID(views.GetItemAsObject(i).GetID())
    try:
        legend.SetSize(*LEGEND_SIZE)
        legend.GetTitleTextProperty().SetFontSize(LEGEND_FONT[0])
        legend.GetLabelTextProperty().SetFontSize(LEGEND_FONT[1])
    except AttributeError:      # older Slicer: default size
        pass


def set_color_by(proxy, color_by, maxima):
    if proxy is None or proxy.GetDisplayNode() is None:
        return
    array = COLOR_ARRAYS[color_by]
    _color_by(proxy.GetDisplayNode(), array, maxima.get(color_by, 0.0))
    color_legend(proxy, color_by)


# --------------------------------------------------------------------------------------------------
# results table

CMH2O_PA = 98.0665


def summary_rows(summary, inflated_ml=None, asked=None):
    """[(quantity, value, unit)] for the results table (section 7)."""
    ph = summary.get("physics", {})
    rows = []
    ratio = summary.get("volume_ratio")
    if inflated_ml:
        rows.append(("Inflated volume", "%.0f" % inflated_ml, "mL"))
        if ratio is not None:
            rows.append(("Collapsed volume", "%.0f" % (ratio * inflated_ml), "mL"))
    if asked is not None:
        if isinstance(asked, str):
            rows.append(("Requested collapse", asked, ""))
        else:
            rows.append(("Requested collapse", "%.1f" % asked, "%"))
    if summary.get("collapse_percent") is not None:
        rows.append(("Achieved collapse", "%.1f" % summary["collapse_percent"], "%"))
    est = (summary.get("prediction") or {}).get("estimate")
    if est:
        if est.get("from") == "p0":
            rows.append(("Collapse estimated before the run (calibration rule)", "%.1f" % est["collapse_percent"], "%"))
        else:
            rows.append(("p0 estimated before the run (rules)", "%.0f" % est["p0_Pa"], "Pa"))
    if ph.get("E_Pa") is not None:
        rows.append(("Stiffness E", "%.0f" % ph["E_Pa"], "Pa"))
    if ph.get("p0_Pa") is not None:
        rows.append(("Pressure p0", "%.0f" % ph["p0_Pa"], "Pa"))
        rows.append(("Pressure p0", "%.2f" % (ph["p0_Pa"] / CMH2O_PA), "cmH2O"))
    if ph.get("q0") is not None:
        rows.append(("q0 = p0 / E", "%.3f" % ph["q0"], "-"))
    if ph.get("emphysema") is not None:
        rows.append(("Emphysema (user assessment of the CT)", "yes" if ph["emphysema"] else "no", ""))
    if ph.get("ct_density_kg_m3") is not None:
        rows.append(("Lung density (CT)", "%.0f" % ph["ct_density_kg_m3"], "kg/m3"))
    if ph.get("ct_emphysema_percent") is not None:
        rows.append(("Emphysema volume (CT, LAA%-950)", "%.1f" % ph["ct_emphysema_percent"],
                     "%" if ph.get("emphysema") else "% (not used)"))
    comp = summary.get("compression") or {}
    if comp.get("phi") is not None:
        rows.append(("Minimum volume (compression limit)", "%.1f" % (100 * comp["phi"]), "% of inflated volume"))
        rows.append(("Lung volume at the compression limit", "%.0f" % (100 * comp.get("volume_fraction_active", 0.0)), "% of the lung"))
    if comp.get("density_mean_kg_m3") is not None:
        rows.append(("Mean density (collapsed lung)", "%.0f" % comp["density_mean_kg_m3"], "kg/m3"))
    rows += structure_rows(summary)
    if summary.get("solves") is not None:
        rows.append(("Number of solves", "%d" % summary["solves"], "-"))
    if summary.get("elapsed_min") is not None:
        rows.append(("Solver time", "%.0f" % (60.0 * summary["elapsed_min"]), "s"))
    if summary.get("wall_max_penetration_mm") is not None:
        rows.append(("Chest wall penetration (max)", "%.2f" % summary["wall_max_penetration_mm"], "mm"))
    errs = (("ASSD vs real collapsed lung", "assd_mm"), ("Mean error", "mean_err_mm"), ("Median error", "median_err_mm"),
            ("95th percentile error", "p95_err_mm"), ("Max error", "max_err_mm"))
    for label, key in errs:
        if summary.get(key) is not None:
            rows.append((label, "%.2f" % summary[key], "mm"))
    if summary.get("target_volume_ratio") is not None:
        rows.append(("Collapse of the real collapsed lung (measured)", "%.1f" % (100 * (1 - summary["target_volume_ratio"])), "%"))
    if summary.get("fake"):
        rows.append(("Note", "FAKE run (no FEM): Part 1 interface test", ""))
    return rows


def structure_rows(summary):
    """The model (fast / accurate), the materials of the structures with one of their own, and how far the
    airways and vessels moved: [(quantity, value, unit)]."""
    rows = []
    if summary.get("model"):
        rows.append(("Model", "accurate (airways and vessels stiffen the lung)" if summary["model"] == "accurate" else
                     "fast (calibrated lung mechanics)", ""))
    for name in ("tumour",) + TREES:
        st = summary.get(name) or {}
        m = st.get("material")
        if isinstance(m, dict) and m.get("E_Pa") is not None:
            rows.append(("%s: stiffness E" % (TREE_LABELS.get(name) or "Tumour"), "%.0f" % m["E_Pa"], "Pa"))
        elif isinstance(m, dict) and m.get("E_ratio") is not None:      # times the lung's E (eurelaps_lung >= 0.6.0)
            rows.append(("%s: stiffness" % (TREE_LABELS.get(name) or "Tumour"), "%g x lung tissue" % m["E_ratio"], ""))
    for tree in TREES:
        c = (summary.get(tree) or {}).get("collapsed") or {}
        if c.get("displacement_mean_mm") is not None:
            rows.append(("%s moved (mean / max)" % TREE_LABELS[tree],
                         "%.1f / %.1f" % (c["displacement_mean_mm"], c["displacement_max_mm"]), "mm"))
    return rows


TUMOUR_HEADERS = ("Tumour", "Inflated", "Collapsed", "Change")


def tumour_rows(summary):
    """The tumour's essentials, inflated next to collapsed: [(quantity, inflated, collapsed, change)];
    [] without a tumour. Distance to the pleura = from the tumour's edge (its closest point)."""
    tu = summary.get("tumour") or {}
    c, i = tu.get("collapsed"), tu.get("inflated") or {}
    if not c:
        return []
    v0, v1 = tu.get("volume_mL"), c.get("volume_mL")
    change = c.get("volume_change_percent")
    if change is None and v0:
        change = 100.0 * (v1 / v0 - 1.0)
    rows = [("Volume [mL]", "%.2f" % v0, "%.2f" % v1, "%+.1f %%" % change if change is not None else "")]
    e0, e1 = i.get("edge_to_pleura_mm"), c.get("edge_to_pleura_mm")
    rows.append(("Distance to the pleura [mm]", "%.1f" % e0 if e0 is not None else "-", "%.1f" % e1,
                 "%+.1f mm" % (e1 - e0) if e0 is not None else ""))
    if tu.get("path_length_mm") is not None:
        rows.append(("Path length [mm]", "", "%.1f" % tu["path_length_mm"], ""))
    else:                                                   # no sequence: only start -> end is known
        rows.append(("Displacement [mm]", "", "%.1f" % c["displacement_norm_mm"], ""))
    return rows


def results_table(rows, name="LungCollapse_results", headers=("Quantity", "Value", "Unit"), role="table"):
    table = slicer.mrmlScene.AddNewNodeByClass("vtkMRMLTableNode", name)
    _tag(table, role)
    cols = []
    for title in headers:
        c = vtk.vtkStringArray()
        c.SetName(title)
        cols.append(c)
    for row in rows:
        for c, v in zip(cols, tuple(row) + ("",) * (len(headers) - len(row))):
            c.InsertNextValue(v)
    for c in cols:
        table.AddColumn(c)
    table.SetUseColumnTitleAsColumnHeader(True)
    table.SetLocked(True)
    return table


def read_summary(out_dir, run_name):
    p = Path(out_dir) / "runs" / run_name / "summary.json"
    return json.loads(p.read_text()) if p.is_file() else {}
