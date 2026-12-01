# ScanTailor-Web

The scanner controls physical capture and abort. Any active member can
process pages, request rescans, and finish a cleaned book. Application admins
can delete a scan from its editor after confirming the job and page count.
Deletion removes the scan pages and ScanTailor files. The linked library book
and its published variants stay available. See the [library permissions](permissions.md).

ScanTailor-Web is a multi-user subsystem within the Django modular monolith. Its
database state is authoritative; web clients do not coordinate directly with
workers or with one another. Originals and prior scan-page versions are retained,
while every processing stage writes a new derived artifact and provenance.

## Processing pipeline

Each `(scan job, page, stage)` has a persistent `ScanTailorStageState` containing
its input lineage, parameters, algorithm/version, revision, worker job, output and
preview identifiers, checksums, timestamps, and status. The ordered stages are
(#195):

1. Deskew — a port of upstream `SkewFinder` (#195 step 4, `core/deskew.py`): Otsu
   binarisation, removal of horizontal shadows, a coarse search in 1° steps over
   ±7° and a binary search to 0.1°. Below upstream's confidence threshold (2.0) the
   page is left unrotated and the editor says so. Manual mode sets the angle
   directly (±45°). Angles are degrees, **positive = clockwise**. It reads the
   page's active raw version directly.
2. Select Content — a port of upstream `ContentBoxFinder` (#195 step 5,
   `core/content_box.py`): at 150 dpi, Wolf binarisation, removal of page-edge
   shadows, despeckling, content blocks from the largest whitespace rectangles, a
   text mask, and side-by-side trimming of strips that lie closer to the shadows than
   to the text. Modes: auto, manual (the box as drawn) and disabled (the whole page).
   An automatic box grows by 5 pixels at 150 dpi, stopping at the image boundary
   and the page outline from Deskew. A page without detected content keeps the
   whole page. The expanded size is recorded in millimetres and used by Margins.
3. Dewarping — upstream Scan Tailor's cylindrical-surface model (#195 step 6,
   `core/cylindrical.py`): a top and a bottom X-spline follow the text block, and
   the page between them is unrolled as a cylinder (`CylindricalSurfaceDewarper`,
   with upstream's depth perception, 1 to 3, default 2). Modes are off, auto and
   manual. The output keeps the input's size. Auto detection is not ported yet
   (step 6b): until then it takes the top and bottom baselines found by the earlier
   baseline detector, and a page without text lines stays unchanged and says so.
   Manual curves are limited to 64 control points each, within one page size of the
   page; other curves, an invalid model or a failed render leave the page unchanged
   with a `dewarp_warning`. Measurements: [`measurements/dewarping-acceptance.md`](measurements/dewarping-acceptance.md).
4. Margins — a port of upstream `page_layout` (#208, `core/page_layout.py`): one
   common page size for the job. Each page's *hard size* is its content plus its
   hard margins (millimetres, default 10/5/10/5 mm left/top/right/bottom); the
   common size is the largest hard width and height over the pages aligned with the
   others. Every aligned page is padded to it: the hard margin is a minimum and the
   rest (*soft margins*) is split by the page's alignment (3 × 3, default top
   centre). A page with "Align with other pages" off keeps its own size and does not
   change the others. A page without content is a point in the middle of the page
   (upstream `adaptContentRect`), so it gets the common size cut from around its
   centre. Sizes are physical: pages of different dpi come out the same size in mm.
5. Output/Binarization — Otsu, Sauvola, Wolf, Fox, Window, Grad, and copy modes,
   plus draggable text/picture zones with independent algorithms.

There is no Fix Orientation and no Page Split stage: the scanner delivers upright
single pages (owner decision in #195, superseding #55). Dewarping runs before
Margins, unlike upstream Scan Tailor where it is part of Output; Margins therefore
sees the dewarped content.

Issue #195 replaces these stages with ports of the upstream Scan Tailor algorithms,
one stage per PR. Until a stage is ported it keeps the behaviour described here;
[`third-party/scantailor-port.md`](third-party/scantailor-port.md) records the
status and divergences of each stage.

The default dewarping model corrects perspective on flat pages; it does not
correct book-spine curvature. An opt-in baseline curvature model is described below.
The four perspective control points only define the correction
(which quadrilateral becomes an upright rectangle); the output canvas holds the
whole transformed input, so content outside the points and the Margins padding
are kept (`opencv-v2`). A near-degenerate quad (a corner at or beyond the
vanishing line, a canvas reaching more than one input size past the quad, or a
canvas over twice the input's pixel count) is not rendered: the page is passed
through unchanged with `dewarp_correction="rejected_degenerate_quad"` and the
reason in `dewarp_warning`. Every run records `dewarp_applied`
(`perspective` or `passthrough`) and resets the warp-geometry parameters it did
not produce, so a passthrough never leaves an earlier warp looking current. In `auto` mode (`opencv-v3`) the quad comes from the
text: the fitted topmost and bottommost text lines give the top/bottom edges and
robust fits through the outer line ends give the sides (a ragged side mirrors the
aligned one). A page outline contour is the fallback. An already-upright page is
passed through without resampling (`dewarp_correction="none_needed"`). When
nothing is found, the result records `dewarp_mode="auto_fallback"` with a
`dewarp_warning`.

### Opt-in baseline curvature (`baseline-curvature-v1`)

Perspective remains the default. Selecting **Dewarp model: curvature** opts one
page into `baseline_curvature`; a batch applies it only when explicitly selected.
This model straightens curved text lines with a vertical displacement field. It
does not reconstruct a 3D page surface or correct horizontal foreshortening.
Inspect the Result preview before finishing. Real photographed-book acceptance
remains open; [the recorded measurements](measurements/curvature-acceptance.md)
are synthetic.

Automatic estimation tracks text bands in 25 vertical strips of an image reduced
to at most 1200 pixels on its longest edge, robustly fits quadratic curves, and
records nine source-coordinate control points per baseline in `curvature_curves`.
Between baselines, the renderer interpolates vertical displacement using OpenCV
`remap`. Output retains the input width and adds paper-colour padding above/below
to retain the input, including content outside the baselines. Corrections below
two pixels pass through without resampling.

**Edit detected baselines** copies geometry into authored `dewarp_curves` and
switches to manual mode. Select a baseline to drag its points or edit numeric y
coordinates; add/remove baselines as needed. Only authored geometry travels back
to the server. Manual geometry survives batch application with Preserve manual
exceptions and produces identical output when replayed. Changing to perspective
uses the existing quad editor and algorithm again.

Manual input is bounded to 2–32 non-crossing baselines with 3–17 finite points
each, ordered in x and inside the image. Baselines must stay at least two pixels
apart. Displacement is limited to the smaller of 512 pixels and 15% of the input
height. Unsafe geometry or unreliable estimation keeps the normalized input and
records a visible `dewarp_warning` and `dewarp_applied="passthrough"`. Bypass keeps
the existing normalized-PNG byte-copy policy. Every run clears stale derived
geometry; selected model/version and actual applied transform are separate.

Remap coordinate arrays are at most 512×512, with bounded source crops; there are
no full-resolution float maps. Paper estimation and preview generation resize
before making additional copies. Full source/output images still consume memory
proportional to page size. Tests exercise actual decoding, remapping, PNG output
and previews on 24-megapixel grayscale/RGB pages.

### Output zones (`opencv-zones-v2`)

`zone_mode="auto"` detects multiple continuous-tone/halftone picture regions and
groups the remaining glyphs into text blocks using OpenCV morphology and connected
components. Detection runs on an image at most 1200 pixels on its longest edge,
then maps rectangles back to source coordinates. The detector is a heuristic,
not semantic recognition: inspect illustrated pages before finishing them.

Text regions default to Sauvola; picture regions default to `copy`. Picture copy
keeps the normalized source pixels, including RGB colours even if `keep_color`
is false. It never converts a photograph to grayscale and then merely relabels
the result RGB. `keep_color` protects picture and unclassified source pixels;
only text regions are binarized, and the composed output stays RGB. It overrides
the picture algorithm to `copy`, which is recorded in the result. Pictures win
overlapping text regions. Outside regions, the selected output algorithm runs;
`zone_mode="off"` deliberately uses that algorithm over the whole page.

The worker records `resolved_zones` (`kind`, `box`, `source`) and the detector
version. Choose **Edit detected regions** to make an explicit manual list. The
editor supports adding, deleting, changing type, dragging/resizing, and numeric
coordinates for up to 64 regions. Manual `zones` are recorded as human choices
and survive batch application with **Preserve manual exceptions** enabled.
Old `text_box` and `picture_box` parameters remain readable; a rerun records the
equivalent list. Automatic runs redetect from the current input instead of
reusing geometry after an upstream change. Derived detection metadata is never
submitted as editable parameters.

Layout detection allocates arrays only at reduced resolution. Thresholding uses
768-pixel tiles with a local-window halo capped at 253 pixels; Otsu retains a
global threshold. Full-size source/output Pillow images remain necessary, but
there are no page-sized float or component-label arrays. Values an algorithm
needs page-wide (Otsu's T, Wolf's Min/Smax, Su's contrast cutoff) are computed
over the whole page or zone before the tiles (#225). On a detection or processing error,
the normalized source is copied and the result records `output_applied="copy_fallback"`
and `output_warning`. `output_mode="copy"` bypasses zoning and thresholding.
Successful execution alone does not establish output quality.

CI runs a real Tesseract English acceptance case on a synthetic illustrated page:
text character-error rate must be at most 5%, no worse than whole-page output by
more than one percentage point, and picture pixel error must be below 15% of the
whole-page result. The local Tesseract 5.5.2 run measured 0% CER for both paths,
with picture detail retained. This is a repeatable layout regression, not proof
of OCR quality on photographed books or the hackerspace AI server.

### Output algorithms and settings (#225, `opencv-zones-v5`)

m is the local mean and s the local standard deviation in the window around a
pixel. A pixel turns white when its gray value is above its threshold T. The
editor shows only the settings of the selected algorithm (with zones: of the
output, text and picture algorithms), explains each one, and gives a recommended
range. The range is guidance only. A typed value outside it is saved and applied,
with a note. Only technical limits clamp, and the note says so: window 3–501 px
(the tile halo bounds memory), Wolf bounds 0–255, r ≥ 1.

| Algorithm | T | Settings (default) | Source |
|---|---|---|---|
| Otsu | one T for the page, from the histogram | none | upstream `binarizeOtsu` |
| Sauvola | `m · (1 + k · (s / r − 1))` | window (35), `sauvola_k` (0.34), `r` (128) | upstream `binarizeSauvola`, as in ScanTailor Advanced |
| Wolf | `m − k · (m − Min) · (1 − s / Smax)` | window, `wolf_k` (0.3), `wolf_lower_bound` (1), `wolf_upper_bound` (254) | upstream `binarizeWolf`, as in ScanTailor Advanced |
| Fox | `0.88 · m − k · s` | window, `fox_k` (0.2) | project-specific; no upstream or published source known |
| Window | `m · (1 − k / 2)` | window, `window_k` (0.33) | project-specific; similar in spirit to Bradley & Roth (2007) |
| Su | `E_mean + E_std / 2` of the stroke-edge pixels in the window | window, `su_min_edge_ratio` (1.0) | Su, Lu & Tan (2010), added by #225 |
| Grad | Otsu of the image XOR Otsu of the gradient magnitude | none | project-specific, experimental |
| Copy | no binarization | none | — |

- **Window size** is in pixels of the full-resolution image. Use about one to
  three text line heights, roughly 25–75 px at 300 dpi or 50–150 px at 600 dpi.
  A smaller window follows uneven light more closely but can hollow out thick
  strokes. A larger one behaves more like a global threshold.
- **Each algorithm has its own k.** Before #225 one `k` (default 0.33) was shared.
  A page saved with only `k` keeps using it for Sauvola, Wolf, Fox and Window
  until its own coefficient is set, so its result does not change (except Fox,
  whose formula changed, see below). Wolf and
  Window used to clamp k to 0..1 silently. They now apply it as typed. Both
  formulas are monotonic in k: a larger k gives less black.
- **Wolf** computes Min (the darkest gray value) and Smax (the largest local
  deviation) once over the page or zone, not per tile. A pixel is black only if
  gray < T. Below `wolf_lower_bound` it is always black, and above
  `wolf_upper_bound` always white. A completely white tile stays white (issue
  #225 finding 1), and tiled output equals whole-page output.
- **Fox changed in #225.** It used to be `T = m − max(|k| · s, 0.12 · m)`. Below
  |k| ≈ 1 the 12 % floor decided and k had no effect. Above that, T fell quickly
  until the page turned white. Now the 12 % offset is fixed and k adds Niblack's
  contrast term on top (`T = 0.88 · m − k · s`). k acts at every value and is
  monotonic. Negative k gives bolder text, and the sign of k now matters. On a
  photographed thesis page (window 51 px) the black share fell steadily from
  3.9 % at k = −0.5 to 2.7 % at 0, 2.3 % at 0.2, 1.2 % at 1, and 0 at 5.
- **Su** (B. Su, S. Lu, C. L. Tan, "Binarization of historical document images
  using the local maximum and minimum", DAS 2010, doi:10.1145/1815330.1815351)
  computes the contrast image `(max − min) / (max + min + ε)` over 3×3 and marks
  the high-contrast pixels (Otsu on the contrast, computed once per page) as
  stroke edges. A pixel is black when its window holds at least
  `N_min = su_min_edge_ratio × window` edge pixels and its gray value is below
  `E_mean + E_std / 2` of those edge pixels. Elsewhere T is undefined and the
  pixel is white. The paper uses ≤. Here equality stays white, as upstream Wolf
  does, so the paper side of a sharp edge stays white. It handles uneven light
  and stains well, because it reacts to contrast and not to brightness.
  Checked on four photographed pages, two from a cookbook and two from a thesis
  (3264×2448 and 3456×4608 camera images, not part of the repository). The result
  was clean text with no black areas, and tiled output equals whole-page output.
  It takes about 1–1.6 s per page, against 0.3–0.6 s for Sauvola.
- **Not added:** Howe (2013) needs a graph-cut solver (max-flow over a Laplacian
  energy) and automatic tuning of two parameters per image. That is a dependency
  and runtime cost out of proportion for the second algorithm, so Su is the only
  addition. **Mokji** (upstream `binarizeMokji` / `BinaryThreshold::mokjiThreshold`)
  computes one global threshold from an edge co-occurrence matrix. It cannot fix
  uneven light any better than Otsu, which the editor already offers, and neither
  ScanTailor nor ScanTailor Advanced offers it in Output. It is not ported.

### Threshold histogram

The Output input pane overlays a histogram of the input, like a camera's. The
worker computes it from the previous stage's result, scaled to at most 960 px
(the browser preview size). Only an input that is already smaller is used as it
is. It uses the selected algorithm and settings, so it reflects an edit once
the edit's autosave has run the stage again. While an edit is not yet applied the
overlay is hidden. Local windows (and with them Su's `N_min`) are scaled by
preview edge / full-resolution edge, so they cover the same part of the page as
at full resolution; the caption shows the window used on the preview.

- Otsu: one orange line at T.
- Sauvola, Wolf, Fox, Window, Su: T is a value per pixel. The overlay shades its
  10th–90th percentile band and marks the median. For Su the caption also says
  which share of pixels has a T (near text only).
- Grad: the line marks the intensity part (the Otsu T of the image).
- The caption also gives the black share of the result on the preview, which
  makes algorithms and settings easy to compare for one book.

Counts use a logarithmic scale. For zoned pages the overlay describes the
selected output algorithm on the unzoned preview.

Pillow, NumPy, OpenCV, and scikit-image provide the image operations. Processing
runs as durable worker jobs. Successful stages record input/output dimensions so
browser geometry can be mapped between full-resolution source coordinates and a
scaled display. Stage previews are bounded to 960 pixels; the first stage still
uses the preserved capture as its input because it has no predecessor preview.

### Editing in any order: input fingerprints (#205)

Settings can be edited on any stage in any order. A stage row keeps two things
apart: `parameters` holds the settings the user wants; the result in the output
fields carries the fingerprint of what produced it: `applied_input_sha256` (the
predecessor's `output_sha256`, or the page version's checksum for Deskew),
`applied_parameters` (the parameters as that run recorded them) and
`applied_revision`. `status` holds only run states (unknown = not run, queued,
running, success, failed); there is no stored "invalidated" state.

- **Current** is derived (`scantailor.stage_result_is_current`): the last run
  succeeded, its settings equal the current ones (compared on the stage's setting
  keys, `scantailor.STAGE_SETTING_KEYS`, so values the worker records do not count),
  its input fingerprint equals `scantailor.stage_input_fingerprint` now, and the
  predecessor is current. A result that is not current is *stale*, with the reason
  "settings changed, not applied", "input changed" or, for Margins, "common page
  size changed" (#208: an aligned page's Margins input fingerprint also covers the
  job's common page size, see below).
- **Waiting** (`scantailor.stage_waiting_for`): the first earlier stage without a
  current result. A stage cannot run before it.
- **Saving stores settings only.** An edit (autosaved by the editor, #209) stores the
  parameters, bumps the stage's revision and clears its error. It queues a job only
  if every earlier stage is current and this stage's result is not; otherwise the
  response has `"job": null` and `"waiting_for": "<stage>"`. Posting the settings the
  stage already has is no edit at all (#209, see below). Editing settings back to the values
  of the existing result makes it current again without a job (the result's
  recorded parameters are restored). Other stages' settings and results are never
  touched.
- **Chaining.** When a stage succeeds, the next stage of the page is queued if its
  result is stale, with its saved settings (defaults if it was never edited). So an
  edit to Deskew re-runs the later stages that depended on it, and Margins edited
  before Deskew ran runs once Deskew, Select Content and Dewarping are done. A job
  whose predecessor changed after it was queued does not fail: it is closed as
  superseded (`waiting_for` in its details) and the stage keeps its previous result.
  After parking, readiness is checked again: with several workers the predecessor
  may have finished (and skipped the still-queued row) in between, so a stage that
  can run by then is queued at once instead of waiting forever.
- **Batch apply** ("Apply to…", ▶) follows the same rules per page; each applied
  page reports its `waiting_for`.
- A replacement scan page rebinds Deskew to the new active version, which changes
  its input fingerprint: every stage of the page becomes stale, and finishing never
  uses a stale Output result. Old page versions and artifacts are kept.

Workers read the upstream transform ops and sizes from the upstream results'
`applied_parameters`, never from settings edited since. The editor derives the same
state from a page's rows (`stageReadiness` in `frontend/scantailor-workspace.ts`), so
live updates of one row update every stage of the page. Migration 0053 records the
fingerprint of every existing successful result (nothing current re-runs) and turns
the old `invalidated` rows into "not run".

The editor shows the editable source (**Input**, with the geometry handles) and the
stage's current result (**Result**) side by side (#206); below 900 px a toggle picks
one and a successful run selects Result. The result pane never shows a stale result
as current: without a current result it gives the same reason as the status line.
Worker fallback warnings appear beside the preview when the stage has a current
result. Updates work through
both live events and compatibility polling.

## Margins: the common page size (#208)

The Margins stage is the pipeline's one cross-page dependency.

- **Settings** (stage parameters): `left_mm`, `top_mm`, `right_mm`, `bottom_mm`,
  `align_x` (`left`/`center`/`right`), `align_y` (`top`/`center`/`bottom`) and
  `align_with_others`. Pixel settings written before #208 (`margin`, `left`, ...)
  are converted with the page dpi; explicit pixel canvases (`canvas_width`,
  `canvas_height`) are no longer supported and are dropped on the next run.
- **Aggregate.** `scantailor.margins_aggregate(job)` computes the common size from
  the job's Select Content results (content size in pixels and dpi, or an empty
  box) and Margins settings in one query, and returns it with a stable fingerprint.
  It is not stored on the job. A page counts once its Select Content has a result;
  while that result is re-run, the previous one keeps counting until it is replaced,
  so a re-run on one page does not make every other page stale meanwhile.
  A page declared blank (#219) never counts: its Margins renders a white page of
  the common size instead, so a noisy blank page cannot enlarge every other page.
- **Part of the input fingerprint (#205).** For a page aligned with the others,
  `stage_input_fingerprint` of its Margins row is a sha256 of the predecessor's
  `output_sha256` and the aggregate fingerprint
  (`scantailor.margins_input_fingerprint`). A change of the common size therefore
  makes every aligned page's Margins stale through the normal mechanism (reason
  "common page size changed"), and its Output follows by itself. The aggregate costs
  one query over the job's Select Content and Margins rows, so code deriving the
  state of many pages computes it once per request and attaches it to the rows
  (`link_page_states(..., aggregate)`, `attach_margins_aggregate`; the workspace
  list, the live-update feeds and "Apply to…" do this); a single page's view or
  thumbnail computes it only when its Margins row has an aligned result. The editor
  cannot recompute the hash: Margins rows carry the server's `input_sha256`, the
  `input_basis_sha256` (predecessor output) it was built from and
  `common_size_changed`.
- **Each run** records what it used: `aggregate_size_mm`, `aggregate_fingerprint`
  (empty for a page not aligned with the others), `hard_margins_mm`/`_px`,
  `soft_margins_mm`/`_px`, `hard_size_mm`, `content_size_mm`, `page_size_mm`,
  `resolved_canvas_width/height` and the `pad` op. Hard margins are rounded to whole
  pixels per side, so pages of one dpi have exactly the same pixel size.
- **Re-queueing.** #205's chaining only runs a page's own next stage, but a change
  on page A must re-run Margins on pages B..N. After every successful Select Content
  or Margins run, after a Margins edit and once after a Margins "Apply to…" batch,
  `scantailor.requeue_stale_margins(job)` computes the aggregate once and queues, as
  one batch at the back of the queue, the aligned pages' Margins results that are no
  longer current, through `request_stage_job_if_ready`. The re-run keeps the stage
  revision (it is not an edit) and its `ProcessingJob` carries
  `details.trigger = "margins_aggregate_changed"`; chaining then re-runs Output. A
  page whose earlier stages are not current is not queued (or, if edited after it
  was queued, its job is closed as waiting): it runs when its chain reaches Margins.
  Nothing is ever written as failed. Margins rows that are queued or running take
  the current aggregate when they run.

The editor's Margins options show four millimetre fields with "Link top and bottom"
and "Link left and right", "Align with other pages", the 3 × 3 alignment grid and,
after a run, the page size, the common size and the page's soft margins. They sit
beside #206's input and result panes; the status line and the result pane give
#205's readiness messages. Margins are set in the fields only: upstream's draggable
margin lines are not ported, so the input pane has no Margins overlay.

## Pipeline architecture: transforms, not images (#195 step 2)

Upstream Scan Tailor passes an `ImageTransformation` and parameters from filter to
filter and renders full-resolution pixels only in Output. ScanTailor-Web now does the
same:

- **Working image, made once.** When a page version is committed, a background job
  (`scan_images.generate_page_image_job`) decodes the scan once and stores a
  `ScanPageImage`: a lossless working image at about 150 dpi (long edge at least
  1600 px and at most 2400 px, never upscaled) and a 400 px JPEG thumbnail. Versions
  are immutable, so these files never change. A stage that runs before the job
  finished builds the image itself. The editor's Deskew input preview never decodes
  the scan in the request: when the image is missing it queues the job (once; a
  short-lived Redis marker deduplicates repeated requests), looks again (an inline
  queue or a fast worker may already be done) and otherwise answers
  `503 input preview not ready` with `Retry-After: 2`. The editor then reloads the
  image with backoff (1, 2, 4, then 8 s; about a minute in total) and shows it as
  soon as it is ready. If its diagnostic request finds the image already available,
  it reloads it at once.
- **Stages 1-4 record a transform op.** Deskew, Select Content, Dewarping and Margins
  run detection on their working-resolution input and store one op in
  `parameters["transform"]`, in the full-resolution coordinates of their input
  (`rotate`, `crop`, `perspective`, `curvature`, `pad` or `identity`; see
  `core/scan_transform.py`). All other parameters (content box, quad, curves,
  margins) stay in full-resolution coordinates too, and every run records
  `input_width/height` and `output_width/height` at full resolution, computed from
  the ops without rendering anything.
- **Working-resolution artifacts.** Each of these stages stores its output at working
  resolution (`work.png`, PNG compression level 1), which is the next stage's input,
  and a JPEG preview (`preview.jpg`). They never decode or write the full scan.
- **Output renders once.** The Output stage composes every upstream op and renders
  the untouched original once at full resolution, then binarises it
  (`output.png`, with the scan's DPI) and writes a working-resolution `preview.png`.
  Auto-detected zones are found on the working image and stored at full resolution.
- **Scales agree.** An op applied at working resolution previews what Output renders
  (`tests/test_scan_transform.py` checks every op against a downscaled full render).
  Scaling uses pixel-centre coordinates.

Migration 0050 invalidates every processed stage of jobs that can still be
processed (open, capturing, paused, raw scan), because stages processed before this
change have no recorded op; they re-run once. Finalizing, complete and cancelled
jobs reject stage re-runs, so their results are kept as they are. The migration
does not create `ScanPageImage` rows (that would decode every scan); existing pages
get them on first open, or ahead of time with
`manage.py backfill_scan_page_images` (see `docs/operations.md`). `scripts/benchmark_scanning.py`
times the `page_image` step and each stage on this pipeline.

## Serving and scheduling (#195 step 2b)

- **Immutable artifact URLs.** Page thumbnails and stage previews carry a content
  token (`?v=`): the stage revision and output checksum, or `page-<version>` for the
  working image. A URL with the current token is answered with
  `Cache-Control: private, max-age=31536000, immutable`; any other request
  revalidates by ETag (`private, max-age=0, must-revalidate`). The workspace computes thumbnail tokens from rows it already
  loads. With `BOOK_SCANNER_SCAN_ARTIFACT_ACCEL_PREFIX` set, Django only checks the
  session and nginx sends the file (`deploy/nginx/book-scanner.conf`).
- **Delta state for polling.** Without `EventSource` the workspace polls
  `GET /scan/jobs/{id}/workspace/state/?since=<cursor>` every 5 s instead of the whole
  workspace. It returns only stage rows updated since the cursor (minus a 30 s
  overlap, so a late commit is not missed), never writes, and uses the
  `(scan_job, updated_at)` index. The SSE stream was already incremental.
- **Lazy thumbnails.** Page thumbnails load lazily; the virtualised strip follows in
  the workspace redesign (step 3).
- **No invalidation writes.** An edit writes only its own row; whether later stages
  are stale is derived from fingerprints (#205). A replacement scan is two `UPDATE`s
  for the page's rows.
- **Priority.** A single-page edit is queued at the front of the RQ queue; "apply to
  pages" is dispatched as jobs of eight pages at the back, so the page being edited
  never waits behind a batch (upstream `ProcessingTaskQueue`). Every page keeps its
  own `ProcessingJob` and revision check.
- **Worker pool.** Workers keep OpenCV and BLAS single-threaded; run one per core
  (`deploy/systemd/README.md`).
- **No in-worker image cache.** RQ forks a fresh work horse per job, so an
  in-process LRU (upstream `ThumbnailPixmapCache`) would always be empty. The
  working images make a stage's decode cheap instead (about 10 ms in
  `scripts/benchmark_scanning.py`).

## Disk use: superseded revisions are deleted (#204)

Every saved edit gives a stage a new revision, and each revision that runs writes its
own `scan-jobs/<job>/<page>/<stage>/v<revision>/` folder (working image or
full-resolution output, preview, strip thumbnail). These files are derived and
regenerable, so only the revision a `ScanTailorStageState` row points at is kept
(`core/scan_artifact_pruning.py`). That is the row's applied result (#205), which
may be older than its current revision: a stale result (settings edited but not
applied, or input changed) keeps its files while the row refers to them, so editing
the settings back makes it current again without a job. A file stays whenever any stage row names it in
`input_storage_identifier`, `output_storage_identifier` or
`preview_storage_identifier` (a thumbnail stays with the output beside it). Only
files in the stage layout are ever deleted: the raw scanner pages, covers and logs in
the same `scan-jobs/<job>/` folder are originals and are never touched. Deletion goes
through the storage backend; a failure is logged and never fails the job.

- **Commit.** When a stage run commits, the files of the stage's earlier revisions
  are deleted. A lower revision is never written again, so this needs no lock. The
  run also rebinds the stage to its upstream stage's current output, so earlier
  upstream revisions only this row still named are deleted as well.
- **Closed jobs.** A stage job closed as superseded or failed deletes the files of
  its own revision folder, under the stage row's lock (the lock a commit takes),
  unless a row refers to them.
- **Sweep.** `manage.py prune_scan_artifacts` deletes every unreferenced stage file
  under `scan-jobs/` older than an hour (`--min-age-seconds`), including crashed
  workers' `.partial` copies and the folders of deleted jobs. `--dry-run` prints the
  file and byte count and deletes nothing. A listing failure (more than `--limit`
  entries, unreadable folder) exits with an error before anything is deleted. `deploy/systemd/book-scanner-scan-prune.timer`
  runs it hourly with `--enqueue`, so a worker does the work.
- **Job end.** When a finish has put the cleaned PDF into the library, and when a
  job is cancelled (in a worker), the job's stage rows lose their output and preview
  references and their applied fingerprint (`applied_*`), and return to status
  `unknown` (not run); then all its stage files are deleted. No result is current
  any more (#205), so a job reopened for a re-finish reruns its stages.
- **Free-space guard.** A stage save (single page or batch) or an ensure (#209) is
  refused before anything is saved or queued while the scan storage volume has less than
  `BOOK_SCANNER_SCANTAILOR_MIN_FREE_BYTES` free (default 1 GiB, `0` disables). The
  response is `507` with a plain-text sentence starting "Disk almost full", which
  the editor shows as its error message.

## Automatic runs and cancellation (#209)

The editor has no "Save and run" button: the stage being shown runs by itself. All of
this works on #205's derived state: a stage runs when its result is not current and
every earlier stage of the page has a current result.

- **Ensure on open.** Selecting a page or stage posts
  `POST /scan/jobs/{id}/pages/{page}/stages/{stage}/ensure/`
  (`scantailor.ensure_stage_result`). It returns the stage with #205's derived fields
  and an `outcome`:
  - `current`: the result is current (`stage_result_is_current`); nothing is queued.
  - `waiting`, with `waiting_for` (`stage_waiting_for`): an earlier stage has no
    current result; nothing is queued. That stage's successful run queues this one
    (chaining, `queue_ready_successor`).
  - `queued` or `running`: a job of the current revision exists and is returned. A
    second request, or a second editor, gets the same job.
  - `failed`: the current settings already failed on this input and are not run again
    by opening the stage. Editing the settings, or a new result of the predecessor
    (chaining), runs it again.
  - Otherwise the stale result is queued once, through `request_stage_job_if_ready`,
    at the front of the queue.

  The page's rows are read under the stage row's lock and linked in memory
  (`link_page_states`), with the job's common page size (#208) computed at most once.
  Like a save, the request is refused with `507` while the scan volume is almost full.
- **Autosave.** Every stage's options are saved 0.6 s after the last change. This
  includes the content box, the dewarping curves, the margins in millimetres and
  "Align with other pages" (#208), and the output zones. A drag is saved when it is
  released. Only a draft that differs from the saved settings is sent, so view toggles
  (keep grid, link margins) save nothing. Opening another page or stage before the
  autosave ran saves the change for the page and stage it was made on, after any save
  still in flight. "Revert to saved" drops a change that has not been saved yet; pressed
  while a save is in flight, it shows the settings that save stores once it is done. A
  concurrent edit is still detected by `expected_revision` (409). The conflict reloads
  the latest values and drops any pending change.
- **No-op saves.** A post whose settings equal the stored ones is compared on
  `stage_settings` (`STAGE_SETTING_KEYS`), not on the raw `parameters`. Worker-recorded
  keys therefore never make it a change. It returns the stage with `unchanged: true`
  and status 200, with no new revision and no job. Settings edited back to the values
  of the existing result are a new revision that is current at once, without a job
  (#205).
- **One job per stage.** The row's `worker_job_id` names the only job that may run and
  commit the stage. Queueing a new job (an edit, an ensure, chaining, a batch)
  replaces it there. The job it replaces is closed as superseded at once if it is
  still queued. A running one stops at its next cancellation check, and in any case
  #205's claim check at start and commit discards it.
- **Cancellation.** A running job checks, under the same rule as its commit
  (`_locked_if_current`: same revision, status `running`, same `worker_job_id`),
  whether it is still the stage's current run. It checks between input load, run,
  encode, hash and publish, between tiles of Output's thresholding, after Output's
  full-resolution render and zone detection, and every 64 columns of the
  full-resolution dewarp sampling (`core/stage_cancel.py`). A superseded run stops with
  a superseded job result. Its temporary files are deleted, and #204's closed-job
  cleanup deletes whatever its revision folder holds that no row refers to.
- **Status line and result pane.** While a change waits for its autosave or is being
  saved, both say "Saving…", or "Restarting with new settings…" if a run of the older
  settings is active. The previous result stays in the result pane, dimmed under the
  spinner (#206). While the stage runs, they say "Running…" or "Restarting with new
  settings…" (status line) and "Queued" or "Running" (result pane). "Settings not
  applied yet." only appears when a change could not be saved (the error is shown
  first).
- **Merge order.** Save replies, ensure replies and live updates can arrive in any
  order. For example, the live "success" of a run can come before the save request's
  reply, which still says "queued". The editor never replaces a stage row with an
  older one: the higher revision wins, then the later `updated_at` (set on every
  write), then the further status for equal timestamps (`isOlderStageState`).

## Page Split removed (#195)

Page Split and `ScanJob.capture_layout` (#55) were removed in #195. Migration 0049
deletes existing `page_split` stage rows and relinks the remaining stages in the
new order. On jobs that still accept processing (open, capturing, paused, raw
scan) it marks every stage that had been queued, run or failed as invalidated
with a new revision, so those jobs re-run once. Finalizing, complete and
cancelled jobs keep their stage statuses, revisions and outputs: the lifecycle
refuses stage re-runs in those states, and the outputs are the history behind
the published book. When a replacement page reopens a complete job (raw scan,
re-finish needed), that page becomes stale as usual and the re-finish reuses
the other pages' recorded outputs. (Since #204 a successful finish deletes the stage
files and clears the results, so a job finished after that reruns its stages for a
re-finish.) Raw page versions are untouched. The
migration rehearsal's integrity check expects exactly the deleted `page_split`
rows to disappear.
Job creation (`POST /scan/jobs/` and `PUT /api/scanner/v1/jobs/{id}`) still accepts
`capture_layout: single_page` and ignores it, and rejects `spread`.

## Scan job list (#226, #227)

The HTML scan-job list (`/scan/jobs/?view=html`) opens each job in the editor (also
**Raw scans**). Per job it shows the scanner OPF's title, authors, ISBN and language
(with values the automatic completion added, see `docs/scanner-protocol.md`), the page
count and a derived pipeline status. The stored `ScanJob.state` alone cannot say how far a
scan has come (processing never changes it, a web job never leaves `capturing`), so the
label is the earliest unfinished step, derived from existing data
(`core/scan_job_status.py`):

| Label | Condition (first that applies) |
|---|---|
| Cancelled | state `cancelled` |
| OCR queued / OCR running / OCR'd | state `complete` and the newest OCR job for the scan |
| Complete | state `complete` (no OCR, or OCR failed: see the badge) |
| Finalizing | state `finalizing` |
| Paused | state `paused` |
| Capturing | no pages yet, or a scanner job before `capture-complete` |
| N / M rendered | some pages, not all, have a successful (or blank-skipped) Output stage |
| Rendered | every page has one |
| Metadata available | nothing rendered yet; a scanner OPF or a linked Book exists |
| Captured | nothing rendered yet and no metadata |

"Rendered" counts recorded Output results; whether each is still current is decided in the
editor. The status can go backwards (a replaced page re-queues its stages). Badges show
conditions that can occur at any step: **failed** (a failed stage, finalization or OCR
job), **waiting for review** (an open review task, e.g. from identification or the
provider check), **rescan open**, **re-finish needed** and the whole-book run state.

The list never loads pages: one annotated job query (page count, newest scanner OPF, run,
rescan and review flags as subqueries), one aggregate over stage states, one query for
finalization jobs and one for OCR jobs, whatever the number of jobs and pages
(`test_scan_job_list_query_count_does_not_grow_with_jobs_or_pages`).

"Create scan job" is hidden in the list ("maybe later"): the scanner creates jobs. The
form is kept, commented out, in `scan_jobs.html`, and `POST /scan/jobs/` still creates web
jobs for the session API. Neither the editor nor the list uploads pages or starts
identification by hand: the scanner uploads pages (`POST /scan/jobs/{id}/pages/` remains
for the session API) and identification runs automatically.

## Run all stages

Use **Run all** below the stage list to check every page through Output.
Confirmation shows the page and stage counts and about how many stage jobs it will
run: every page stage without a current result. The button is disabled, with the
reason, while the scan storage free-space guard refuses new work. The worker
keeps current results and uses each page's saved settings, including manual
settings. It checks the whole book at each stage before moving on, so Margins
sees the current content sizes. Each chunk goes to the back of the queue so an
interactive edit can run between chunks.

The editor shows progress and offers **Cancel run**. Cancelled runs preserve
completed results and stop at the next processing checkpoint. A later run skips
those current results. The scan storage free-space guard can block new runs or
stop a run between chunks. Run all waits for work already running in another worker and reuses its result.
If that work exceeds the worker timeout, the run reports the incomplete stages.

## Declared blank pages

In the editor, choose **Mark page as blank** and confirm against the scan preview.
Select Content can suggest reviewing an empty detection. Use **Blank pages only**
to find declarations and **Clear blank declaration** to resume normal processing.
The action records the actor, active raw version, previous value and timestamp.
A stale edit returns a revision conflict, and other open editors receive the change
through the workspace event stream.

Deskew, Select Content, Dewarping and Output report `skipped` with reason
`declared_blank`. A blank page does not contribute to the common page size.
Margins renders it as a full-resolution white image at that size. Until there is
a measurable common size, Margins uses the raw page dimensions. Finalization and
OCR input preserve page order and use the white image. The OCR service still
receives the page because its interface accepts a complete document.

The original scan and logical page number are preserved. Declaring the page blank
cancels open or claimed rescans, and a new raw version clears the declaration.
Changing a declaration after finalization marks previous library derivatives
stale and returns the job to **re-finish needed**.

The declaration is stored as `ScanPage.page_disposition` (#219), one of `normal`,
`blank` and `excluded`. Only `blank` is built: a blank page stays a real page of the
book, so the PDF keeps it and printed page numbers stay aligned. `excluded` (a
duplicate shot, a hand, a calibration frame: not part of the book, dropped from the
PDF) is reserved for later and refused by the API for now. Detection never sets the
disposition; Select Content's "no content" result only suggests it.

`POST /scan/jobs/{job}/pages/{page}/blank/` takes `{"disposition": "blank" | "normal"}`
(or the older `{"declared_blank": true | false}`), the `version_id` of the active raw
version the reviewer saw, and the page's current stage `revisions`. A changed raw
version or any stale revision answers 409. Each change writes a
`ScanPageDispositionEvent` (page, raw version, actor, previous and new disposition,
reason `declared`, or `raw_version_replaced` without an actor when a rescan cleared
it) and bumps the revision of every stage row of the page.

## Browser workspace

One page per job (#195 step 3, #228):

- **Editor** (`/scan/jobs/{id}/editor/`): upstream Scan Tailor's main window. The
  job list, raw scans, the scanner's QR code (`/j/{id}`) and every redirect after a
  form post open it; `?page=<id>&stage=<stage>` opens a page and stage. It fills the
  browser viewport with three columns. **Request rescan** and **Finish…** (see
  "Rescan and finish in the editor" below) replace the old job overview:
  - *header*: the job title, a link to the library book once one is linked, "Raw
    scan" for a `captured` job, the scanner's completeness check (gaps in the printed
    page numbers) when it found any, "Re-finish needed", **Finish…** while the job
    can be finished, and a link to the last finalization's status;
  - *left*: the numbered stage list (1 Deskew … 5 Output) with a ▶ button per stage
    that runs it for every page with each page's own settings (upstream "Launch
    batch processing"). A stage batch starts only that stage and reruns any
    existing downstream results made stale on the same page. Below are the options of the selected stage with "Revert to saved"
    (there is no save button: edits are autosaved, see "Automatic runs and cancellation") and "Apply to…" (selected pages, all pages, this page only, this page and the
    following ones, or every other page counted from this one, optionally keeping
    pages with manual settings), and a
    status bar with the stage's hint (upstream strings where they exist) and the
    live-update state. Edits in the options are saved by themselves 0.6 s after the
    last change (#209); until then the status line says "Saving…" (or "Restarting
    with new settings…" while a run of the older settings is active). Otherwise the
    status line is derived from the stage's state (#205): "Waiting for Select
    Content", "Running…", "stale: input changed", "Failed: …". "Settings not applied
    yet." only remains when a change could not be saved;
  - *middle*: the preview canvas, in two panes (#206): on the left the stage's
    *input* with its editable overlay (deskew grid, content box, dewarp curves,
    output zones), on the right this stage's *result*. After a run the result pane
    updates in place without leaving the stage. Only a current result is shown
    (#205); otherwise the pane gives the status line's reason: "Saving…",
    "Queued"/"Running", "Waiting for Deskew", "Stale: input changed", "Failed: …",
    "Not run yet" or, after a failed save, "Settings not applied yet". While a change
    is being saved and while the stage is queued or running, the result the pane was
    showing stays, dimmed under a spinner, until the new one arrives (#209); a stale
    result that is not being recomputed is never shown. The input pane is
    not reloaded while an overlay is being dragged. Both panes share zoom and pan,
    the result centred where the input is. Below 900 px width only one pane fits:
    an Input/Result toggle picks it, keeps the choice across pages and stages,
    switches to the result when a run finishes and back to the input when the
    deskew angle or another setting is edited. The wheel zooms around the cursor,
    dragging the background pans, Fit and 1:1 reset the view. Zoom sets the image's layout size
    and pan only translates it, so overlays and their handles keep working at any
    zoom; handles capture their own pointer events. Ctrl+Wheel is reserved for
    stage gestures (deskew rotation). The image is the stage's working-resolution
    preview (about 150 dpi); full-resolution tiles are not part of this step;
  - *right*: the page strip. It is virtualised (only the rows in view exist in the
    DOM) and its thumbnails load lazily from tokenised, immutable URLs: the
    output of the furthest current stage (each stage run writes a 400 px
    `thumbnail.jpg`), or the page's working-image thumbnail if no stage is current. Under
    each: the page number and file name, and one small numbered icon per stage: grey
    (not started), grey ring (waiting for an earlier stage), amber and pulsing
    (queued or running), green (done), green ring (stale result), blue (done with
    manual settings), red (failed); the tooltip names the stage and the error, the
    stage it waits for or the stale reason. A sort selector offers "Natural order",
    "Order by increasing width" and "Order by increasing height" (content box for
    Select Content, output size otherwise). Click selects a page, Ctrl/Cmd-click
    toggles, Shift-click selects a range; Home, End, PgUp (or Q), PgDown (or W) and
    the arrow keys move between pages, and "Keep current page in view" scrolls the
    strip along (upstream ThumbnailSequence and MainWindow behaviour). Two badges
    on the thumbnail mark pages that need attention (#228): **Rescan** (a rescan is
    requested or claimed by the scanner: work on the page is lost when the
    replacement arrives) and **Page no.?** (the active version is a rescan whose
    printed page number the scanner's OCR could not confirm and the operator kept
    anyway, `page_number_verified: false`: check that it is the right page). There is
    no badge for a verified page number; it calls for no action.

The **old job overview** (`/scan/jobs/{id}/workspace/`) is retired (#228). Its
per-page stage grid duplicated the editor; its upload form is not needed (the
scanner uploads pages; generic clients use `POST /scan/jobs/{id}/pages/`); the
manual "Resolve book identity" form is replaced by the automatic step of #227, and
the scanner metadata moves to the job list (#227). The URL keeps working: an HTML
request redirects to the editor (keeping a `?page=` UUID), a JSON request still
answers the page and stage state.

### Rescan and finish in the editor

**Request rescan** (canvas toolbar) asks for a reason in a dialog and posts it as
JSON to `POST /scan/pages/{page_id}/rescan/` with the CSRF header: the same
`ScanTodo` (type `rescan`) the old overview form created, with the same
permission check (an active member, the job in `open`, `capturing`, `paused`,
`captured` or `complete`) and, for a scanner job, the `rescan_flag` line in
`scan.jsonl`. A page with an open request cannot be requested again (the button
reads "Rescan requested"), and a page declared blank cannot be requested at all.
Other open editors see the marker without reloading: whenever the job's rescan
todos change (a request, the scanner's claim, a replacement completing it) the
workspace event stream, and the polling fallback, carry `pages` with every page's
`open_rescan_todos` and `page_number_verified`. The todo token is part of the job
row query, so an idle tick costs no extra query.

**Finish…** (left column, while the job is `open`, `capturing`, `paused` or
`captured`) opens a confirmation dialog and then posts to
`POST /scan/jobs/{id}/finish/`, the same view the overview used, with
`create_cleaned_variant: true`, `auto_ocr` from "Submit cleaned PDF to OCR" and an
optional OCR `language` (engine and model stay the server's defaults). The dialog
says what happens to the library book: it is the linked Book, or the Book linked or
created from the scanner's OPF, or, when neither exists, finish starts the
bibliographic identification and the editor goes to its review (finish again once
the book is identified). It says why finish is refused before sending anything,
from the editor's live page data:

- pages without a current Output result (a page declared blank needs its Margins
  result); a stale result does not count, as on the server;
- pages with an open or claimed rescan;
- no pages at all.

Each reason names the pages (the first ten) and has a "Show page" button. The
server stays authoritative: its refusal (`400` with `error` and, for missing
output, `missing_pages`) is shown in the dialog. On success the editor goes to the
finalization status page (`/scan-finalizations/{id}/`), where packaging and the
optional OCR run in workers; the editor header links the last finalization.

*Decision: finish is blocked while rescans are open.* `scan_pipeline` refuses
finish while any `ScanTodo` is `open` or `claimed` ("outstanding scan todos must be
resolved"), and #228 keeps that. A requested rescan says the page is wrong;
finishing would put the wrong page into the library and the replacement would
immediately make the book stale again (re-finish needed). To finish without the
replacement, cancel the rescan (`POST /scan/todos/{id}/cancel/`) or declare the page
blank, which cancels it.

What finish should ultimately trigger (OCR with a local AI model on the c-base
production machine, and which OCR options are the defaults) is not designed yet;
#228 only moves today's finalization into the editor.

**Deskew** (upstream `deskew::ImageView` and `OptionsWidget`): the input preview turns
live in the browser (a CSS rotation about the page centre) while the angle changes;
nothing is sent per frame. A semi-transparent 20 px grid with a blue cross through the
centre stays fixed while the page turns ("Keep the grid visible" switches it to
"only while rotating"; the choice is remembered per browser). Two round handles on
arcs at the page edges rotate the page by dragging; Ctrl+Wheel turns by 0.1° and
Ctrl+Shift+Wheel by 0.05° per notch; the angle field accepts typing and the mouse
wheel. A change switches the page to Manual and is saved 0.6 s after the last
movement, or when a handle is released, as upstream commits on release. Choosing
Auto discards the manual angle and detects again. The options show what the stage
did, for example "Angle 1.30° clockwise (auto, confidence 12.4)" or "Angle 0.00°,
no change: detection confidence 1.3 is below 2.0". The server applies the same
rotation the browser previews (`scan_transform.rotate(-angle)`); a fixture shared
by `tests/test_deskew.py` and `frontend/editor-shell.test.ts` checks both.

**Select Content** (upstream `select_content::ImageView`): the content box is drawn in
auto and manual mode alike, as a translucent blue rectangle over the stage input.
Dragging an edge moves only that edge and dragging a corner its two edges, by exactly
the pointer movement in page coordinates, whatever the zoom or pan; the box keeps a
minimum of 10 screen pixels and stays on the page. Dragging inside the box pans the
page. Releasing a handle makes the box manual and saves it, as upstream commits on
release. Auto, Manual and Disabled are radio buttons; the options show the content
size, e.g. "Content 151.0 × 233.2 mm (892 × 1377 px, auto)". The page strip can be
sorted by content width or height.

**Dewarping** (upstream `DewarpingView`): the input view shows the model as upstream
draws it, a 30 × 30 blue grid that follows the cylinder, translucent white beyond its
left and right edges, and the red control points of the top and bottom curves. Drag a
middle point to move it; drag an end point to turn and scale its whole curve about the
other end; click a curve to add a point there (and drag it); press Del or D over a
middle point to remove it. The grid follows every movement in the browser (a
TypeScript twin of the model, checked against the server with
`tests/fixtures/dewarp_model_cases.json`); releasing saves the curves and makes an
auto model manual, as upstream does. Off, Auto and Manual are radio buttons; the
depth-perception slider redraws the grid live and saves on release.

The editor also keeps:

- direct content-box, dewarp-point, and output-zone manipulation;
- typed controls for deskew, margins, output algorithms, and threshold settings;
- revision-conflict detection that reloads current values instead of overwriting;
- live stage status, error, revision, and preview availability updates over SSE,
  with delta polling when `EventSource` is unavailable.

Interact.js supplies drag/resize behavior. TypeScript, Vite, Vitest, and jsdom
provide strict compilation, production bundling, and coordinate/parameter tests.
The browser sends only editable inputs back to Django; dimensions, resolved
geometry, hashes, and other worker-generated provenance are never echoed as user
parameters.

## HTTP contracts

- `GET /scan/jobs/<job_id>/editor/` — the editor (HTML).
- `GET /scan/jobs/<job_id>/workspace/` — JSON page/stage state; an HTML request
  redirects to the editor (the job overview is retired, #228).
- `GET /scan/jobs/<job_id>/workspace/state/?since=<cursor>` — polling fallback:
  changed stage rows plus `pages` (rescan markers of every page).
- `GET /scan/jobs/<job_id>/workspace/events/` — authenticated SSE state stream.
  The first event (including reconnects) contains all stages; later events contain
  changed stages only. `pages` (rescan markers) is sent on the first event and
  whenever the job's rescan todos change (#228). Unchanged ticks send periodic keep-alive comments without
  reloading full stage models or serializing JSON. See the [300-page event polling
  measurements](measurements/scantailor-workspace-events.md) for the PostgreSQL
  fingerprint path, portable token fallback, and remaining database scan cost.
- `GET /scan/jobs/<job_id>/pages/<page_id>/stages/` — ordered stage state.
- `GET|POST /scan/jobs/<job_id>/pages/<page_id>/stages/<stage>/` — read/update one
  stage; POST accepts `expected_revision` and returns `409` on a conflict. A `202`
  answers `{"stage", "job", "waiting_for"}`; `job` is `null` when the stage waits
  for an earlier stage or its result is already current (#205).
- `POST /scan/jobs/<job_id>/stages/<stage>/batch/` — apply parameters to selected
  page IDs or all pages, optionally preserving manual exceptions; every applied page
  reports its `waiting_for`, and `jobs` lists only the jobs actually queued.
- `POST /scan/jobs/<job_id>/pages/<page_id>/blank/` — declare or clear a blank page
  (#219, see [Declared blank pages](#declared-blank-pages)); `409` on a stale
  revision or raw version, `400` for `excluded`.

Every stage row carries `applied_input_sha256`, `applied_revision`,
`settings_applied` and, for Deskew, `input_sha256` (the active version's checksum),
from which clients derive current/waiting/stale. Page-level responses (workspace,
stage list, single stage) also include the derived `current`, `waiting_for`,
`waiting_for_label` and `stale_reason`.
- `GET /scan/jobs/<job_id>/pages/<page_id>/stages/<stage>/preview/` — stage output
  preview; `?input=true` resolves the correct predecessor/input artifact.

All routes require authentication. Mutations also require an active local profile
and an editable scan-job state.

## Frontend development

Node 22.12 or newer is required:

```bash
npm ci
npm run check
npm test
npm run build
```

The generated ES module is committed under
`src/ebook_server/core/static/core/dist/` so Python packaging and collectstatic do
not require Node at deployment time. CI rebuilds it and rejects an uncommitted
bundle difference.

## Deployment notes

Serve Django through ASGI for asynchronous SSE connections. The endpoint sends
`X-Accel-Buffering: no`; reverse proxies must also permit streaming responses and
use an idle timeout longer than the configured stream lifetime. The defaults poll
persistent state once per second and reconnect after 45 iterations. Configure
them with:

- `BOOK_SCANNER_SCANTAILOR_EVENT_STREAM_INTERVAL_SECONDS`
- `BOOK_SCANNER_SCANTAILOR_EVENT_STREAM_MAX_EVENTS`

Enable `book-scanner-scan-prune.timer` (see `deploy/systemd/README.md`) so stage files
left behind by crashed workers or deleted jobs are swept; the free-space guard is
`BOOK_SCANNER_SCANTAILOR_MIN_FREE_BYTES`.

The infrastructure suite verifies authentication, prompt initial and updated
events, unbuffered Nginx proxying, and client disconnect recovery against a real
Uvicorn/PostgreSQL deployment boundary. The browser suite also exercises concurrent
editors and a synthetic scan-to-library workflow against an HTTP OCR contract
fixture. Recognition quality against the hackerspace AI server remains a separate
site-connected acceptance requirement.
