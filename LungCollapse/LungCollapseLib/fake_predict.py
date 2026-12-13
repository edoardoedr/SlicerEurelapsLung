"""Fake prediction (Part 1): the same command line, log lines and output layout as
`python -m eurelaps_lung.predict`, without the package. The inflated lung is shrunk uniformly towards its
hilum until the volume matches the collapse %, so that the sequence, the slider, the table and the
coordinates (frame 0 must lie on the inflated lung) can be tried in Slicer.

    PythonSlicer fake_predict.py --config <work>/config.json --collapse 40 --frames 30 --run pred_40
"""

import argparse
import json
import logging
import math
import os
import sys
import time

import numpy as np
import vtk
from vtk.util.numpy_support import numpy_to_vtk, vtk_to_numpy

log = logging.getLogger("eurelaps_lung")


def read_lps(path):
    """Read a legacy .vtk / .vtp surface and return it in LPS (the package works in LPS)."""
    r = vtk.vtkXMLPolyDataReader() if str(path).endswith(".vtp") else vtk.vtkPolyDataReader()
    r.SetFileName(str(path))
    r.Update()
    pd = vtk.vtkPolyData()
    pd.DeepCopy(r.GetOutput())
    space = "LPS"
    arr = pd.GetFieldData().GetAbstractArray("SPACE") if pd.GetFieldData() else None
    if arr is not None:
        space = str(arr.GetVariantValue(0).ToString()).upper()
    elif str(path).endswith(".vtk"):
        with open(path, "rb") as f:
            if b"SPACE=RAS" in f.read(512).upper():
                space = "RAS"
    if space == "RAS":
        pts = vtk_to_numpy(pd.GetPoints().GetData()).copy()
        pts[:, :2] *= -1
        pd.GetPoints().SetData(numpy_to_vtk(pts, deep=True))
    return pd


def volume(pd):
    m = vtk.vtkMassProperties()
    m.SetInputData(pd)
    m.Update()
    return m.GetVolume()


def write_lps(pd, path):
    out = vtk.vtkPolyData()
    out.DeepCopy(pd)
    s = vtk.vtkStringArray()
    s.SetName("SPACE")
    s.InsertNextValue("LPS")
    out.GetFieldData().AddArray(s)
    w = vtk.vtkXMLPolyDataWriter()
    w.SetFileName(str(path))
    w.SetInputData(out)
    w.Write()


def point_array(pd, name, values):
    a = numpy_to_vtk(np.ascontiguousarray(values, dtype=np.float64), deep=True)
    a.SetName(name)
    pd.GetPointData().AddArray(a)


def distances(implicit, X):
    """|signed distance| of the points X to the implicit surface (vectorised)."""
    pts = vtk.vtkPoints()
    pts.SetData(numpy_to_vtk(np.ascontiguousarray(X, dtype=np.float64), deep=True))
    out = vtk.vtkDoubleArray()
    implicit.FunctionValue(pts.GetData(), out)
    return np.abs(vtk_to_numpy(out))


def vtk_lung_distance(pd):
    d = vtk.vtkImplicitPolyDataDistance()
    d.SetInput(pd)
    return d


def ring(center, normal, radius, n=48):
    normal = np.asarray(normal, float) / np.linalg.norm(normal)
    a = np.cross(normal, [1.0, 0.0, 0.0])
    if np.linalg.norm(a) < 1e-3:
        a = np.cross(normal, [0.0, 1.0, 0.0])
    a /= np.linalg.norm(a)
    b = np.cross(normal, a)
    t = np.linspace(0, 2 * np.pi, n, endpoint=False)
    return center + radius * (np.outer(np.cos(t), a) + np.outer(np.sin(t), b))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--collapse")
    ap.add_argument("--run", default="predict")
    ap.add_argument("--frames", type=int)
    ap.add_argument("--steps", nargs="+")
    ap.add_argument("--set", nargs="+", default=[])
    ap.add_argument("--p0", type=float)          # the pressure is also in the config (physics.collapse p0_Pa)
    ap.add_argument("--E", type=float)
    ap.add_argument("--model", default="fast")    # the package's model (eurelaps_lung >= 0.6.0): the config has its keys
    ap.add_argument("--delay", type=float, default=float(os.environ.get("LUNGCOLLAPSE_FAKE_DELAY", "0.15")))
    ap.add_argument("--fail", action="store_true", help="exit with an error after the hilum (to test)")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    t_start = time.time()
    config_path = os.path.abspath(args.config)
    cfg = json.loads(open(config_path).read())
    base = os.path.dirname(config_path)
    data_dir = os.path.join(base, cfg.get("data_dir", "."))
    out = os.path.join(base, cfg.get("output_dir", "out"))
    run_dir = os.path.join(out, "runs", args.run)
    seq_dir = os.path.join(run_dir, "sequence")
    for d in (os.path.join(out, "logs"), seq_dir, os.path.join(out, "hilum"), os.path.join(out, "fem", "setup")):
        os.makedirs(d, exist_ok=True)
    frames = args.frames if args.frames is not None else cfg.get("collapse", {}).get("sequence_frames", 30)
    (open(os.path.join(out, "logs", "config_used_predict.json"), "w")
     .write(json.dumps(dict(cfg, run_name=args.run, _fake=True, _overrides=args.set), indent=2)))
    log.info("patient %s, config %s (FAKE prediction: no FEM)", cfg.get("patient"), config_path)

    inputs = cfg["inputs"]
    lung = read_lps(os.path.join(data_dir, inputs["inflated"]))
    collapsed = read_lps(os.path.join(data_dir, inputs["collapsed"])) if inputs.get("collapsed") else None
    airways = read_lps(os.path.join(data_dir, inputs["structures"]["airways"]))
    tumour = read_lps(os.path.join(data_dir, inputs["tumour"])) if inputs.get("tumour") else None
    T0 = vtk_to_numpy(tumour.GetPoints().GetData()).astype(float) if tumour is not None else None
    trees = {t: read_lps(os.path.join(data_dir, inputs[t])) for t in ("airways", "arteries", "veins") if inputs.get(t)}
    tree_X0 = {t: vtk_to_numpy(pd.GetPoints().GetData()).astype(float) for t, pd in trees.items()}
    materials = (cfg.get("physics") or {}).get("materials") or {}
    own = [k for k in ("tumour",) + tuple(trees) if isinstance(materials.get(k), dict) and inputs.get(k)]
    X0 = vtk_to_numpy(lung.GetPoints().GetData()).astype(float)
    V0 = volume(lung)

    problem = os.path.join(out, "fem", "setup", "problem.npz")
    need = list(args.steps or ([] if os.path.isfile(problem) else ["geometry", "hilum", "fem_setup"]))
    # hilum: the lung point nearest to the airways' centroid
    A = vtk_to_numpy(airways.GetPoints().GetData()).astype(float)
    loc = vtk.vtkPointLocator()
    loc.SetDataSet(lung)
    loc.BuildLocator()
    H = X0[loc.FindClosestPoint(A.mean(0))]
    if need:
        log.info("building the model geometry: %s", " -> ".join(need))
    for step in need:
        log.info("=== %s ===", step)
        time.sleep(4 * args.delay)
        if step == "hilum":
            if args.fail:
                log.error("=== hilum FAILED === (fake failure asked with --fail)")
                sys.exit(1)
            normal = A.mean(0) - X0.mean(0)
            names = ("airways", "arteries", "veins")
            pts, lines, cell_struct = [], [], []
            for k, name in enumerate(names):
                c = H + 8.0 * (k - 1) * np.array([0.0, 0.0, 1.0])
                r = ring(c, normal, 6.0 + 2 * k)
                start = len(pts)
                pts.extend(r)
                for i in range(len(r)):
                    lines.append((start + i, start + (i + 1) % len(r)))
                    cell_struct.append(k)
                log.info("%s: 1 ring(s), centre LPS [%.1f, %.1f, %.1f]", name, *c)
            pd = vtk.vtkPolyData()
            p = vtk.vtkPoints()
            p.SetData(numpy_to_vtk(np.asarray(pts), deep=True))
            pd.SetPoints(p)
            ca = vtk.vtkCellArray()
            for a, b in lines:
                ca.InsertNextCell(2)
                ca.InsertCellPoint(a)
                ca.InsertCellPoint(b)
            pd.SetLines(ca)
            sa = numpy_to_vtk(np.asarray(cell_struct, dtype=np.int32), deep=True)
            sa.SetName("Structure")
            pd.GetCellData().AddArray(sa)
            write_lps(pd, os.path.join(out, "hilum", "rings.vtp"))
            mk = {"@schema": "https://raw.githubusercontent.com/slicer/slicer/master/Modules/Loadable/Markups/"
                             "Resources/Schema/markups-schema-v1.0.3.json#",
                  "markups": [{"type": "Fiducial", "name": "hilum", "coordinateSystem": "LPS",
                               "coordinateUnits": "mm", "locked": True,
                               "controlPoints": [{"id": "1", "label": "hilum", "position": [float(v) for v in H],
                                                  "positionStatus": "defined", "locked": True,
                                                  "visibility": True}],
                               "display": {"glyphType": "Sphere3D", "useGlyphScale": False, "glyphSize": 20.0,
                                           "opacity": 0.6, "color": [1.0, 0.8, 0.0],
                                           "selectedColor": [1.0, 0.8, 0.0]}}]}
            open(os.path.join(out, "hilum_anchor.mrk.json"), "w").write(json.dumps(mk, indent=2))
            log.warning("a ring centre is > 50 mm from the hilum: check the rings in hilum/rings.vtp (FAKE warning)")
        if step == "fem_setup":
            np.savez(problem, fake=np.array([1]))
        log.info("=== %s done in %.1f s ===", step, 4 * args.delay)

    if args.collapse == "target":
        if collapsed is None:
            sys.exit("collapse 'target' needs inputs.collapsed (the collapsed lung)")
        pct = 100.0 * (1.0 - volume(collapsed) / V0)
        log.info("collapse %% of the collapsed lung (inputs.collapsed): %.2f %%", pct)
    else:
        coll = cfg.get("physics", {}).get("collapse", {})
        E_cfg = cfg.get("physics", {}).get("E_Pa")
        if args.collapse is not None:
            pct = float(args.collapse)
        elif "p0_Pa" in coll and isinstance(E_cfg, (int, float)):     # p0 given: the module's q0 estimate
            pct = min(max((math.log10(coll["p0_Pa"] / E_cfg) + 0.9676) / 0.011076, 0.0), 95.0)
        else:
            pct = 100.0 * (1.0 - coll.get("volume_ratio", 0.5))
    ratio = 1.0 - pct / 100.0
    log.info("=== collapse ===")
    E = 10.0 ** (3.5183 - 0.013229 * pct)
    for i, q0 in enumerate((0.40, 0.48, 0.45)):
        time.sleep(3 * args.delay)
        log.info("solve %d: q0 %.4f -> volume ratio %.4f (target %.4f)", i + 1, q0, ratio * (1 + 0.02 * (2 - i)), ratio)

    log.info("sequence: %d frames", frames + 1)
    target_dist = None
    if collapsed is not None:
        target_dist = vtk.vtkImplicitPolyDataDistance()
        target_dist.SetInput(collapsed)
    for d in os.listdir(seq_dir):
        if d.startswith(("frame_", "tumour_", "airways_", "arteries_", "veins_")):
            os.remove(os.path.join(seq_dir, d))
    dmax = 0.0
    last = None
    tree_summary = {}
    track, path = [], []
    for i in range(frames + 1):
        lam = i / max(frames, 1)
        s = (1.0 - lam * (1.0 - ratio)) ** (1.0 / 3.0)
        X = H + (X0 - H) * s
        U = X - X0
        pd = vtk.vtkPolyData()
        pd.DeepCopy(lung)
        pd.GetPoints().SetData(numpy_to_vtk(X, deep=True))
        mag = np.linalg.norm(U, axis=1)
        dmax = max(dmax, float(mag.max()))
        point_array(pd, "Displacement_mm", U)
        point_array(pd, "Disp_mag_mm", mag)
        if target_dist is not None:
            point_array(pd, "Error_mm", distances(target_dist, X))
        pa = numpy_to_vtk(np.full(pd.GetNumberOfCells(), 1000.0 * lam * E / 1000.0), deep=True)
        pa.SetName("Pressure_Pa")
        pd.GetCellData().AddArray(pa)
        write_lps(pd, os.path.join(seq_dir, "frame_%03d.vtp" % i))
        last = pd
        if tumour is not None:                            # the tumour shrinks towards the hilum with the lung
            Tt = H + (T0 - H) * s
            tp = vtk.vtkPolyData()
            tp.DeepCopy(tumour)
            tp.GetPoints().SetData(numpy_to_vtk(Tt, deep=True))
            point_array(tp, "Displacement_mm", Tt - T0)
            write_lps(tp, os.path.join(seq_dir, "tumour_%03d.vtp" % i))
            c, c0 = Tt.mean(0), T0.mean(0)
            travelled = (track[-1][16] + float(np.linalg.norm(c - path[-1]))) if path else 0.0
            path.append(c)
            d = float(distances(vtk_lung_distance(pd), c[None])[0])
            v_t = volume(tp) / 1000
            track.append([i, 100 * lam, 100 * s ** 3, 100 * (1 - s ** 3), *c, *(c - c0),
                          float(np.linalg.norm(c - c0)), d, d, *c, travelled, v_t, 100 * (s ** 3 - 1)])
            last_tumour = tp
        for t, pd0 in trees.items():                      # the trees shrink with the lung (not cut: fake)
            Xt = H + (tree_X0[t] - H) * s
            tp = vtk.vtkPolyData()
            tp.DeepCopy(pd0)
            tp.GetPoints().SetData(numpy_to_vtk(Xt, deep=True))
            point_array(tp, "Displacement_mm", Xt - tree_X0[t])
            write_lps(tp, os.path.join(seq_dir, "%s_%03d.vtp" % (t, i)))
            if i == frames:
                write_lps(pd0, os.path.join(run_dir, t + "_reference.vtp"))
                write_lps(tp, os.path.join(run_dir, t + ".vtp"))
                d = np.linalg.norm(Xt - tree_X0[t], axis=1)
                tree_summary[t] = dict(points=int(len(Xt)), cut_triangles=0, collapsed=dict(
                    displacement_mean_mm=float(d.mean()), displacement_p95_mm=float(np.percentile(d, 95)),
                    displacement_max_mm=float(d.max())))
        if i % 5 == 0 or i == frames:
            log.info("frame %3d/%d  load %5.1f%%  (%.0f s)", i, frames, 100 * lam, time.time() - t_start)
        time.sleep(args.delay / 3)
    write_lps(last, os.path.join(run_dir, "surface.vtp"))
    tumour_summary = None
    if tumour is not None:
        write_lps(tumour, os.path.join(run_dir, "tumour_reference.vtp"))
        write_lps(last_tumour, os.path.join(run_dir, "tumour.vtp"))
        pl = vtk.vtkPolyData()
        pp = vtk.vtkPoints()
        pp.SetData(numpy_to_vtk(np.asarray(path), deep=True))
        pl.SetPoints(pp)
        cells = vtk.vtkCellArray()
        for k in range(len(path) - 1):
            cells.InsertNextCell(2)
            cells.InsertCellPoint(k)
            cells.InsertCellPoint(k + 1)
        pl.SetLines(cells)
        write_lps(pl, os.path.join(seq_dir, "tumour_path.vtp"))
        cols = ("frame,load_percent,volume_percent,collapse_percent,centroid_L,centroid_P,centroid_S,disp_L,disp_P,"
                "disp_S,disp_mm,depth_mm,edge_to_pleura_mm,pleura_L,pleura_P,pleura_S,path_mm,volume_mL,volume_change_percent")
        with open(os.path.join(seq_dir, "tumour_track.csv"), "w") as f:
            f.write(cols + "\n")
            for r in track:
                f.write("%d," % r[0] + ",".join("%.3f" % v for v in r[1:]) + "\n")
        last_row = track[-1]
        tumour_summary = dict(points=int(len(T0)), volume_mL=volume(tumour) / 1000, centroid_mm=T0.mean(0).tolist(),
                              points_outside_lung=0, max_outside_mm=0.0, space="LPS",
                              path_length_mm=last_row[16], frames=len(track),
                              inflated=dict(depth_mm=track[0][11], edge_to_pleura_mm=track[0][12],
                                            closest_pleura_mm=list(track[0][13:16]), volume_mL=volume(tumour) / 1000),
                              collapsed=dict(centroid_mm=list(last_row[4:7]), displacement_mm=list(last_row[7:10]),
                                             displacement_norm_mm=last_row[10], depth_mm=last_row[11],
                                             closest_pleura_mm=list(last_row[13:16]), edge_to_pleura_mm=last_row[12],
                                             volume_mL=volume(last_tumour) / 1000,
                                             volume_change_percent=last_row[18]))
    if collapsed is not None:
        write_lps(collapsed, os.path.join(seq_dir, "target.vtp"))
    if os.path.isfile(os.path.join(out, "hilum_anchor.mrk.json")):
        open(os.path.join(seq_dir, "hilum_anchor.mrk.json"), "w").write(
            open(os.path.join(out, "hilum_anchor.mrk.json")).read())

    summary = dict(kind="collapse", patient=cfg.get("patient"), run_name=args.run, solver="fake",
                   physics=dict(E_Pa=E, q0=0.45, p0_Pa=0.45 * E, nu=0.3, tissue_density_kg_m3=200.0,
                                E_rule=dict(rule="collapse", a=3.5183, b=-0.013229, collapse_percent=pct)),
                   volume_ratio=ratio, collapse_percent=pct, solves=3, failed_solves=0,
                   elapsed_min=(time.time() - t_start) / 60.0, wall=True, wall_max_penetration_mm=0.8,
                   fake=True)
    summary["model"] = "accurate" if own else "fast"
    if tumour_summary is not None:
        summary["tumour"] = tumour_summary
    for t, st in tree_summary.items():
        summary[t] = dict(st, material=materials.get(t, "parenchyma"))
    if tumour_summary is not None:
        summary["tumour"]["material"] = materials.get("tumour", "parenchyma")
    if collapsed is not None:
        err = distances(target_dist, vtk_to_numpy(last.GetPoints().GetData()))
        summary.update(assd_mm=float(err.mean()), mean_err_mm=float(err.mean()),
                       median_err_mm=float(np.median(err)), p95_err_mm=float(np.percentile(err, 95)),
                       max_err_mm=float(err.max()), target_volume_ratio=volume(collapsed) / V0)
    open(os.path.join(run_dir, "summary.json"), "w").write(json.dumps(summary, indent=2))
    log.info("wrote %s/ (surface.vtp, summary.json); sequence written to %s (max displacement %.0f mm)",
             run_dir, seq_dir, math.ceil(dmax))


if __name__ == "__main__":
    main()
