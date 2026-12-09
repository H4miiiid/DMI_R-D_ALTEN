# V3 implementation plan — YOLO26n for the vision blocks

**Status (2026-11-27).** The operator accepted the fine-tuned detector replay
and asked for this implementation plan. This step is documentation only.
The next implementation step is V3-I1 below, after explicit operator approval.
Read [AGENTS.md](AGENTS.md) for repository instructions and authorization rules.
Use [STATE.md](STATE.md) for accepted behavior and evidence.

## Starting point and scope

- **Required checkpoint.** Use the operator-supplied **fine-tuned YOLO26n**
  at `outputs/v3_preflight/models/best_yolo26n.pt`.
  Its verified SHA-256 is
  `65133d0c7667e1b20bf3dee7fd1a996491cdefb0fb311953a3eb806e45d8cd17`.
  The checkpoint class IDs 0 through 3 are `box`, `button`, `input field`, and
  `title`. Use the pinned CPU environment and report the actual runtime
  settings. Start with the replay's 640 input, confidence 0.20, IoU 0.45, FP32,
  and one inference thread. If the checkpoint is missing or its hash differs,
  stop and report the path or hash issue before inference. A replacement
  checkpoint requires operator approval.
- Retain the [six-video replay](runs/V3/yolo26n_ft/summary.json) and
  [TWINS Train Data replay](runs/V3/yolo26n_ft/train_data/summary.json) as
  immutable evidence. Detector-only means were 50.5 ms and 52.1 ms per frame.
  The first replay found all 60 spot-checked points and produced title predictions
  over the baked-in SENSE HUD in 265 frames. The Train Data replay detected the
  sampled buttons and titles and missed all four sampled value areas as input
  fields. Fine-tuning overlap and generalization remain unverified. End-to-end
  detector, recognition and block timing still need measurement.
- The V3 detector supplies the observations for the V3 Start block. Keep the
  existing V1/V2 detection, default choices, existing block configuration,
  accepted calibration and robot lifecycle. No training, package publication,
  hardware operation, or default-engine change is authorized by this plan.

## Code ownership

Use the existing `dmi_computer_vision/src/dmi/v3/` package as the vision owner.
Reuse the detector adapter, native-coordinate observations, streaming runner and
geometry association primitives where they fit. Keep the offline experiment
entrypoints in `dmi_computer_vision/scripts/`. Introduce these responsibilities
as they are approved, using small modules:

- `adapters.py` and `observations.py` own checkpoint inference, original-frame
  coordinates and typed observations. Add title arbitration in the observation
  stage, before recognition.
- `recognition.py` owns crop-only Tesseract and icon naming. Reuse the existing
  Tesseract engine and shared icon assets. The V3 adapter owns its own settings
  and resource lifecycle.
- `capture.py` owns the one-shot deadline, sampling, cancellation and result
  collection. Keep association and reduction in `locking.py` or a small sibling
  module, with an explicit V3 one-shot policy. Keep the existing experiment's
  whole-recording occurrence logic available for reproducing prior results.
- `snapshot.py` owns the versioned result, and `projection.py` owns the V3
  calibration selection and statuses. Reuse the shared fitting and projection
  math under `dmi_robot_master/integration/shared/calibration/`. Store calibration
  files under the ignored durable `dmi_robot_config/local/` hierarchy.
- The local `dmivision-1.1.0/mdp_connectors/DmiVision/` connector and
  `dmi-vision-v2/dmi_vision_v2/capture.py` are the block and worker references.
  Add a thin V3 adapter at the chosen connector entry point. Keep one acquisition
  owner and one detector instance per worker. Reuse capture ownership,
  cancellation and file-announcement behavior where appropriate. Confirm the
  actual deployment package, MDP Link SDK, Python environment and signing path
  before changing or packaging the connector. Keep local package source copies
  and existing connector versions intact during planning.

## Detection, recognition and five-second capture contract

1. **Coordinates.** The Start input declares `SENSE` or `TWINS` separately
   from camera index, bridge or file selection. Analyze each selected **full**
   source frame with YOLO at 640. For 2304×1728, the default centered letterbox
   produces 640×480 image content with 80 pixels of padding above and below.
   Record the actual resize and padding, invert them once, and clip to native
   frame bounds. Retain native bounding boxes for all classes to associate
   detections, crop, and draw annotations. Calculate and export centre points
   only for `button` and `input field`. Round exported `centre_px` coordinates to
   the nearest whole pixel. For SENSE, use these same rounded coordinates for
   projection in the calibration image basis.
2. **Title selection.** Keep the highest detector-confidence eligible title
   per observed screen on each frame, with a deterministic tie-break. Use
   source-verified display bounds or unambiguous display association for
   eligibility. Reject off-screen HUD candidates before ranking. For TWINS,
   two distinct display/page scopes can each have a title. Two proposals for
   the same screen compete. If scope or display bounds cannot be established
   reliably, keep the affected title unconfirmed and record the ambiguity.
   No title text or known profile is needed to rank the proposals. Keep
   rejected candidates in diagnostics and run OCR only on surviving crops.
3. **Recognition.** Use the recognition-only PP-OCRv6 Tiny model on detected
   title, button and input-field crops. For buttons, run both crop OCR and
   template matching where a candidate glyph is present. Use legible label
   text for text buttons. On a display with a recognized Driver ID title,
   export the digit alone for numeric keypad labels such as `8tuv`. Use the
   observed keypad layout to leave nonnumeric reads on numeric cells null.
   Keep the full reading in diagnostics. Use the reviewed template's filename
   stem for an icon-only button such as the Settings wrench. For conflicting
   text and icon evidence, use a reviewed deterministic rule and leave unclear
   names null. Run template matching alone on `box` regions and put the icon
   stem in `values`. Use crop OCR for input-field `values`,
   preserving strings, leading zeros and visible punctuation. Remove the
   trailing blinking cursor from the exported field value and retain the raw
   OCR reading in diagnostics. Missing or unreliable reads remain null. A box
   with no supported icon stays a detected box with a null value. Use the V3
   template inventory from `dmi_computer_vision/data/icons/`, including the
   level, mode and power icons, `settings.bmp`, `close.bmp` and the four arrow
   templates. Match supported assets against detected crops and export the
   matching filename stem. Navigation templates apply to buttons. Button
   matches supply `name` and box matches supply `values`. Use the
   recorded footage to identify which templates can be tested and report
   which icons were actually observed and recognized. A confident Settings
   match produces `settings`. Scope the inventory by version. The existing
   shared loader scans this directory recursively, so verify that V1/V2
   retain their accepted template inventory.
4. **Sampling.** Start a monotonic five-second acquisition budget at the
   code block's Start action. Use up to ten **distinct** frames by choosing
   one pseudorandom sampling target in each 500 ms interval. Record the seed in
   the snapshot and actual frame IDs and capture times in diagnostics. Use a
   fresh frame at each target, without queuing the whole feed. Keep camera and
   bridge reads and OCR bounded by the remaining budget. Prepare the detector
   at connector startup where possible
   and measure cold startup separately. Schedule recognition within the remaining
   budget, batching compatible crops only when measured faster. Record an OCR
   vote only for a distinct frame with a completed read. Report the actual count
   at timeout, EOF, low frame rate or a dropped interval. Recorded-file tests use
   a five-second source interval and demonstrate the wall-clock deadline
   separately.
5. **Reduce to one result per object.** Associate samples by display/page scope,
   detector class and compatible native geometry. Distinct nearby buttons that
   share a name keep distinct IDs. Split or reset tracks on a page or display
   change and publish the latest coherently observed occurrence. Average the
   native box edges from consistent detections. For buttons and input fields,
   this gives the arithmetic mean of their native centres before rounding.
   Keep tracks across missed detections within the same occurrence. Strong
   overlap can preserve identity through detector jitter. Apply the tighter
   geometry consistency check before averaging. Report sample counts and
   geometry jitter in diagnostics. Begin with at least three distinct
   consistent samples to confirm geometry. For strings/icon IDs, use a strict
   majority of valid readings with at least two agreeing observations as the
   initial policy. If a field value
   changes, use recent coherent evidence for that value or leave it null.
   Aggregate detector confidence with the median over the supporting
   detections. Keep per-frame detections and OCR/template evidence in
   diagnostics. Never combine captures, displays, stale observations or
   distinct occurrences.
6. **Completion and publication.** Return one snapshot at the deadline or file
   end. Emit available observations as partial when evidence or coverage is
   incomplete, even if the deadline arrives without a confirmed element. Use
   `complete` only with an independently defined coverage checklist that all
   required classes and elements satisfy. Otherwise report stable observations
   with unknown total coverage. Atomically save JSON before setting the ready
   signal and announcing the file. Separate capture timing from bounded
   serialization, cleanup and announcement timing. Ferma, link loss or close
   cancel the active generation, discard late replies and release source,
   detector and OCR resources. Keep publication and state changes synchronized.

## Versioned JSON for the Start block

Use a V3 snapshot envelope containing schema version, capture ID, monitor
type, source and frame basis, detector identity/hash, completion status and
reason, calibration status/ID, and sampling coverage. Each row has an element
ID, one native `class`, at most one `name` and one `values` reading:

```json
{
  "element_id": "element_001",
  "display_id": "twins_right",
  "class": "button",
  "name": "settings",
  "values": null,
  "centre_px": [1201, 900],
  "centre_mm": null,
  "confidence": 0.93
}
```

The example is illustrative. `name` applies to titles and buttons. `values`
is a string or null and applies to input fields and boxes. Only `button` and
`input field` rows include `centre_px` and `centre_mm`. On SENSE, project these
two classes from their exported `centre_px` with the configured homography and
round each `centre_mm` coordinate to one decimal place. On TWINS, keep
`centre_px` and set `centre_mm` to null. Omit both centre keys from `box` and
`title` rows. Keep averaged native box extents in each element row. Keep per-frame readings,
association and supporting frame IDs in diagnostic metadata outside the saved
result JSON. Include `observation_only`.
Confidence, geometry, a name or a projection cannot grant robot authority.
The block's existing Verifica text, icon and scenario functions read through a
V3 schema adapter and stay scoped to the saved result.

## Calibration design

- **SENSE.** The operator reports successful physical testing and authorizes
  direct millimetre conversion in V3. Use the operator-tested homography for
  the configured SENSE setup. The current recorded-map default in
  `TapperWare_Flet/dmi_runtime.py` is
  `dmi_robot_config/local/step10_sense_offline/driver03.candidate.json`.
  Resolve the configured artifact and read its existing homography once when
  loading the projector. For SENSE, apply that matrix directly to each rounded
  button or input-field `centre_px` and record its calibration ID. Skip live
  prechecks, alignment/registration, re-fitting and coverage validation before
  conversion. A missing or unreadable matrix or a non-finite projection yields
  null with the relevant error. Keep the existing artifact and V1/V2 lifecycle
  intact. The result is a coordinate observation.
- **TWINS.** Export native pixel centres for buttons and input fields, with
  their `centre_mm` set to null. Report calibration as unavailable. Keep the
  Driver ID reference in `TapperWare_Flet/DmiPositions.json` out of the V3 fit
  and projection path.
  TWINS fitting is deferred until the operator supplies approved coordinates
  and separately authorizes calibration work. The duplicate `[185, 70]` for
  `TWINS_4` and `TWINS_DEL` is recorded for that future review.

## Implementation steps and acceptance

Implement one approved step at a time. Each step defines what the agent will
deliver, what to verify and what to bring back for review. The user reviews
each step directly, without subagents. If they find an issue, fix and retest
the same step, then submit it again. After approval, update `STATE.md`, commit
and push only when the user requests those actions. Get explicit authorization
before starting the next step. Follow the handoff rules in
[AGENTS.md](AGENTS.md#authorization-and-review).

### V3-I1 — Detector and display-scoped title selection

- Use the existing V3 detector adapter for the pinned checkpoint. Keep model
  input, inverse letterbox and native centre calculation for buttons and
  input fields testable independently of OCR, calibration and the connector.
- Filter title candidates by eligible display scope, then rank each scope by
  detector confidence. Retain the unfiltered predictions for diagnosis. Record
  how the replay establishes display scope, including the HUD exclusions for
  previously annotated footage.
- Verify native box and point transforms for landscape, wide and short frames.
  Exercise two titles on one screen, equal scores, HUD outside the screen,
  unassigned scope and two valid TWINS titles on separate displays. Replay
  approved SENSE and TWINS examples and show that the selected title renders
  over the original frame.
- Report detector settings, class coverage, duplicates suppressed, ambiguous
  cases, native geometry examples and CPU timing.

### V3-I2 — Crop recognition

- Read each surviving title and each detected input field with PP-OCRv6 Tiny.
  Evaluate both crop OCR and template matching for buttons and use templates
  alone for boxes. Preserve raw recognition evidence internally and use the
  rules in the capture contract to choose the exported reading.
- Use the V3 inventory in `dmi_computer_vision/data/icons/` and verify the V1/V2
  template scope. Test Settings and other icons actually visible in the
  recordings, including box and button examples where available. Include an
  unrelated glyph, a text-only button, an ambiguous match, a blank field and
  a field with leading zeros.
- Replay the six Driver ID, Level and Main sources from
  [the frozen selection](runs/V3/preflight/driver_level_main.json), plus approved
  Train Data samples. Distinguish missed detector proposals from OCR or template
  errors on detected crops. Report exact text and icon results, recognition
  latency and known gaps, including the Train Data value regions.

### V3-I3 — Five-second capture and JSON

- Implement the one-shot sampler and reducer. Use a fake clock and fake frames
  to test reproducible sampling, the five-second monotonic deadline, ten
  distinct frames when available and partial output on EOF or missed intervals.
  Use recorded input to verify the five-second source interval separately.
- Test same-title value changes, transitions, duplicate button labels, an
  ambiguous display, slow recognition, late worker replies and cancellation.
  Round-trip the schema and exercise atomic output and an empty partial result.
  Assert that only buttons and input fields carry either centre key, while
  all four classes keep the geometry needed for tracking and annotation.
  Verify that one object across ten frames produces one JSON row and that
  its rounded centre comes from the arithmetic mean of the supporting centres.
  Check that evidence survives only within its capture and occurrence.
- Report time to first observation, actual sample counts, deadline misses,
  mean/P95 for acquisition, detector, OCR and templates, and wall time to a
  saved result. Include an example partial and an example with confirmed
  elements. A complete result additionally needs independently checked coverage.

### V3-I4 — Direct SENSE projection

- Load the operator-tested matrix and project the rounded SENSE button and field
  centres directly using shared homography math. Use the approved V3-I3 compact
  SENSE JSON files for the offline conversion and write the millimetres to new
  snapshots. Keep the input snapshots and the calibration artifact intact.
- Compare known input points and their outputs with direct evaluation of the
  same saved matrix, rounded to one decimal place. Test a missing or unreadable
  artifact and a non-finite projection. Verify that conversion does not depend on a live precheck.
- Report the calibration ID, source-pixel examples, resulting millimetres and
  any null projections. Keep the result's observation-only status explicit.

### V3-I5 — TWINS pixel-only output

- Verify that TWINS exports pixel centres and null `centre_mm` for buttons and
  input fields even when an old TWINS reference or SENSE map is present.
  Check monitor selection, JSON round trips and omission of both centre keys
  for boxes and titles.
- Report the TWINS result and deferred calibration. This step does not depend
  on the operator supplying new coordinates.

### V3-I6 — Code-block integration

- Bind the approved V3 capture adapter to the chosen connector entry point,
  with explicit monitor type at Start. Keep a single acquisition owner.
  Adapt Avvia/Ferma and Verifica to the saved V3 result while preserving the
  existing V2 entry point and block behavior.
- With mocked MDP Link and recorded inputs, verify file and preview handoff,
  ready and partial signals, cancellation, concurrent Start, link loss and
  late replies. Check that Verifica uses the latest successfully saved capture
  and that failed file announcement leaves the local result available.
- Report how the block selects V3, result paths, test evidence and any
  integration assumptions still requiring host validation.

### V3-I7 — Host acceptance

- After separate approval, verify deployment in the intended MDP Link host
  with recorded sources first. Confirm SDK, Python and package/signing
  compatibility, then run Avvia, inspect the announced JSON and execute
  Verifica for text, icon and scenario.
- Measure cold and warm timing through file announcement and verify
  cancellation and cleanup on the host. Report any host criteria that could
  not be checked. Live capture, physical calibration and robot operations
  each remain separately authorized activities.
