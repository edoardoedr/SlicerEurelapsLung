# SlicerLungCollapse

A 3D Slicer extension that predicts the collapsed lung (pneumothorax) of a patient loaded in Slicer and shows the collapse as a sequence over the CT. The prediction is the finite element model of [`eurelaps_lung`](https://github.com/edoardoedr/lung_collapse), with its calibrated defaults. The design is in [SLICER_EXTENSION.md](SLICER_EXTENSION.md).

Module **Lung Collapse**, category *Chest*. Tested on Slicer 5.13 (Apple Silicon, arm64) and 5.12 (x86_64).

## Use

1. **Inputs.** Pick a segmentation already in the scene, or load one from files: a `.seg.nrrd`, or a labelmap `.nrrd`, `.nii` or `.nii.gz`. The segmentation needs:
   - the lungs, as one segment per lung or as lobes;
   - the airways;
   - the pulmonary arteries;
   - the pulmonary veins.

   And the **CT** of the inflated lung: required, the run measures the lung density and the emphysema volume on it (limit of compression).

   The side, the lung segments (lobes are merged) and the three trees are pre-selected from the segment names. Optionally, add the real collapsed lung, in the same coordinates, to measure the error.

   **Tumour** (its own section, optional): a closed segment inside the lung to collapse, pre-selected from names such as tumour, tumor, tumore, nodule, lesion, followed through the collapse. It moves with the lung tissue (same stiffness: it does not change the collapse, and it is compressed like the tissue around it) and it is not a model input, so adding or changing it reuses the geometry.
2. **Collapse.** Drive the collapse by one of two quantities; the other one is then a result.
   - **Collapse %:** set it, or take it from the collapsed lung (the default when one is given). E follows it through the calibrated rule, unless unlinked. p0 is shown as the rules' estimate, and the run finds the exact value.
   - **Pressure p0** (e.g. 1600 Pa = 12 mmHg): set p0; E starts at 1200 Pa (fixed in this mode, editable: at a surgical pressure the limit of compression sets the volume, E moves the shape by a few mm). The collapse % is shown as a rough estimate, and the run gives the real one.

   **Lung tissue.** Answer **Emphysema: Yes / No**: your reading of the CT, required before *Apply*. The **limit of compression** is always on (part of the calibrated model since eurelaps_lung 0.3.0: the rules were fitted with it): the lung cannot lose more volume than the air that can leave. The run measures the lung density and the emphysema volume (LAA%−950) on the CT and stops the lung above φ = density / 1050 (+ 0.54 × emphysema volume when *Yes*; with *No* the emphysema volume is not used). It also gives a surgical pressure (12 mmHg = 1600 Pa) a physical equilibrium.

   Also set the position during the collapse and the number of frames.
   In *Advanced*: Poisson's ratio, CT position, wall margin, **surface nodes** (the model's resolution: 480 by default, as the calibration; more nodes = finer and slower, and the E rule is not validated there) and the device.
3. **Apply.**
   - The first run builds the model geometry: surface, hilum, Netgen mesh and wall. That takes about 30 s.
   - A new collapse % on the same inputs reuses the geometry and only re-solves.
4. **Outputs.**
   - The sequence, coloured by displacement or by the error against the collapsed lung, with play and seek.
   - The inflated lung, the real collapsed lung (wireframe), the hilum and its rings.
   - With a tumour: the tumour (green) and its centroid (yellow point) played with the lung, its path (green line) and where it was in the inflated lung (faint green). The lung is then shown half transparent. *Show → Tumour* hides them.
   - A results table: volumes, collapse % reached, E, p0, emphysema (your answer), lung density and emphysema volume from the CT, the smallest volume allowed and how much of the lung reached it, solves, time, wall penetration, the errors (ASSD, mean, median, 95th percentile, max).
   - In the **Tumour** section, one table, inflated next to collapsed: the tumour volume (and its change %), the distance from its edge to the pleura (and its change), and the distance travelled by its centroid through the frames. Frame by frame: `out/runs/<run>/sequence/tumour_track.csv` (LPS).
   - A colour bar (legend) of the lung's colouring, titled with what it shows (displacement or error, mm).

   All the results of a run are in **one folder** of the Data module, named like its sequence browser (e.g. `karl08 L · lateral 50% · 16:31:05`). Each *Apply* makes a new folder: the earlier runs stay, hidden (the eye of their folder shows them again). *Remove results* removes all the runs of the module except the folders you renamed. Deleting a run's folder (or its sequence browser) in the Data module removes the whole run, nothing is left or re-created.
   The side to collapse follows the inputs: the only lung given, else the lung row chosen last; a collapsed lung whose name says the side wins; the note next to the buttons says why.

   Without an output folder, the files go to a temporary folder that is deleted when the scene is closed. *Save outputs…* copies it. On disk each position has its own run folder (`pred_50`, `pred_50_lateral`, `pred_50_prone`).

On karl01 (Apple M2, Slicer 5.13 arm64), a whole run with the geometry, 40 % collapse and 10 frames takes 45 s.

## Installation

Add the `LungCollapse` folder to *Edit → Application settings → Modules → Additional module paths*, or build the extension. The first *Apply* offers to install:

- **torch**, from the *PyTorch* extension (Extensions Manager). On a Mac, use the **Apple Silicon** build of Slicer. The Intel build gets only torch 2.2.2, and the PyTorch extension then downgrades Slicer's numpy to 1.x.
- **eurelaps_lung** and its prediction dependencies (pyacvd, netgen-mesher), with pip, from `eurelaps-lung @ git+https://github.com/edoardoedr/lung_collapse.git@v0.4.0` (the pinned tag: tumour tracking, `physics.materials`). Another source can be set with the environment variable `LUNGCOLLAPSE_PACKAGE_SPEC` or the setting `LungCollapse/PackageSpec`, for example a local folder or a wheel.

Slicer's VTK is used; no second VTK is installed. The extension checks this.

**OpenMP.** pykdtree, which pyacvd uses, and torch each bundle their own OpenMP runtime, and in one process they abort or deadlock. The prediction therefore runs in two processes ([run_predict.py](LungCollapse/LungCollapseLib/run_predict.py)): the geometry in one, the forward run in the other.

## Layout

| File | What it does |
|---|---|
| `LungCollapse/LungCollapse.py` | Widget, parameter node, Logic (`run(params, progress_callback, done_callback)`), self-test |
| `LungCollapse/Resources/UI/LungCollapse.ui` | the interface |
| `LungCollapseLib/inputs.py` | loading files, segment guessing, lobe merge (union + closing), closed surfaces in RAS, checks |
| `LungCollapseLib/workfolder.py` | output or temporary work folder, deletion, save, geometry hash |
| `LungCollapseLib/process.py` | the `QProcess`, progress from the log lines |
| `LungCollapseLib/run_predict.py` | process entry point of the real prediction |
| `LungCollapseLib/fake_predict.py` | a stand-in with the same outputs, without the package (`LUNGCOLLAPSE_BACKEND=fake`, used by the self-test) |
| `LungCollapseLib/outputs.py` | sequence, models, markups and results table into the scene |
| `LungCollapseLib/dependencies.py` | first-use installation |

Self-test: *Developer mode → Reload and Test*, or `LungCollapseTest().runTest()`. It uses a synthetic chest and the fake backend.

## The rules

The calibrated rules come from the package (`eurelaps_lung.predict.rules()`, the file `eurelaps_lung/data/rules.json`):

- **E rule:** log₁₀ E = a + b × collapse % (0.3.0: a 3.5183, b −0.013229; 13 patients, collapse 23–86 %, fitted with the hilum on the inflated lung and the limit of compression).
- **q0 rule, for the estimates:** log₁₀ q0 = a + b × collapse %, with q0 = p0 / E.

After new fits, `main_calibrate.py --make-default` rewrites the file, and the package gets a new version that this extension pins (`PACKAGE_VERSION`). To try another rule file without a new version, set `EURELAPS_RULES=FILE` in Slicer's environment.

## Model and limits

- The stiffness comes from the collapse % through a rule calibrated on 13 patients, collapse 23–86 %, supine CT to supine collapse. Outside that range it is an extrapolation, and the module says so.
- A collapse position other than the CT's (lateral decubitus, prone) is modelled as the patient turned with the lung inflated, then collapsed, as in the operating room (eurelaps_lung 0.3.1): the pleural gradient of the new position is released, the inflated shape is the supine CT's. The rule was not validated in that position.
- The tumour is passive (the lung's stiffness): its position follows the model's displacement field, which was calibrated on the shape of the lung surface, not on internal points.
- The hilum is taken from the inflated lung. When a ring centre is more than 50 mm from the hilum, a warning is shown: check the rings.
- The airways, arteries and veins are all required.
- The limit of compression uses one φ for the whole lung; the trapped share of the emphysematous air (0.54) is a cohort estimate made at the end of a pneumothorax, an upper value for a deflation with suction. The pressure-driven mode with the limit is not validated against surgical CTs.

## Dependencies and licenses

| Package | License | Source |
|---|---|---|
| numpy, scipy, VTK | BSD | Slicer |
| torch (CPU) | BSD | PyTorch extension |
| eurelaps-lung | Apache-2.0 | pip, pinned tag |
| netgen-mesher (+ netgen-occt) | LGPL-2.1 | pip |
| pyacvd | MIT | pip |
| pykdtree | LGPL-3.0+ | pip |
| pyvista | MIT | pip (through pyacvd) |

There is no GPL code on the prediction path. The LGPL packages are installed separately with pip; they are neither bundled nor modified.

## License

Apache License 2.0 ([LICENSE](LICENSE)), as the package `eurelaps-lung`.
