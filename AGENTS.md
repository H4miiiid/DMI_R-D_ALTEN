# DMI repository instructions

## Read before working

- Read [PLAN.md](PLAN.md) before any V3 implementation. It is the source of
  truth for module ownership, technical contracts, implementation order and
  acceptance checks. Use [STATE.md](STATE.md) for accepted behavior and evidence,
  and [TEST_FEEDBACK.md](TEST_FEEDBACK.md) for operator feedback.
- Before editing, inspect actual HEAD, Git status, the working diff and owning
  code. The V1/V2 preservation reference is `1201b74`. Keep subsequent user work,
  ignored local assets and calibration files. The historical V1/V2 implementation
  roadmap is available in Git at `1201b74:PLAN.md`.
- The current work is documentation only. V3-I1 awaits explicit implementation
  approval.

## V3 implementation steps

Use the detailed steps and acceptance checks in [PLAN.md](PLAN.md#implementation-steps-and-acceptance).

1. **V3-I1** — Detector and display-scoped title selection.
2. **V3-I2** — Crop recognition.
3. **V3-I3** — Five-second capture and JSON.
4. **V3-I4** — Direct SENSE projection.
5. **V3-I5** — TWINS pixel-only output.
6. **V3-I6** — Code-block integration.
7. **V3-I7** — Host acceptance.

Use the fine-tuned YOLO26n checkpoint at
`outputs/v3_preflight/models/best_yolo26n.pt`. Verify its SHA-256 against
PLAN before use. Follow PLAN for the centre-coordinate schema and the
V3 icon inventory.

## Authorization and review

- Implement only the step the user explicitly authorizes. Run its focused
  checks and authorized replays yourself. The user is the sole V3 reviewer.
  Do not invoke code reviewers, step checkers, other subagents or separate
  Codex processes for V3 review.
- Give the user a short report with the scope, checkpoint and settings where
  applicable, inputs, actual results and timings, failures, limitations and
  evidence paths. Stop for review before starting any other step.
- If the user finds issues, fix them within the same step, rerun the affected
  checks and return a revised report for review. If the user approves, wait
  for their request to update `STATE.md`, commit and push the approved work.
  They may give those instructions with their approval. Stage only the approved
  files, report the commit and push outcome, and start another step only after
  explicit authorization.
- For separately requested V1/V2 runtime work, retain the two independent
  read-only reviewer gates in `.codex/agents/code_review.toml` and
  `.codex/agents/step_checker.toml`. Obtain both verdicts on the final candidate
  before requesting user acceptance.

## Implementation boundaries

- Keep V1/V2 behavior, defaults, schemas, connectors, accepted mapping/action
  scope, motor and return-home flow, and historical evidence intact. Read the
  latest SENSE fixed-setup exception in STATE before touching its owning code.
  V3 results are observations and carry no motion authorization.
- Keep one acquisition owner, bounded buffers and explicit resource cleanup.
  Put V3 vision code in `dmi_computer_vision/src/dmi/v3/`. Reuse existing shared
  utilities and the established connector lifecycle. Follow PLAN for native
  frame coordinates, model scope, icon inventory and monitor-specific projection.
- Use recordings or fake sources for offline checks. Training, live capture,
  physical calibration, robot operations, deployment and default changes each
  require their corresponding authorization. Keep runtime checks out of
  documentation-only work.
- Keep original recordings, sidecars, reference files and reviewed runs
  immutable. Keep generated V3 evidence under the existing `runs/V3/` with a
  unique run folder for each authorized run. Keep scratch, model caches,
  untracked tests and deployment calibration local and ignored. Leave
  already-tracked tests tracked and preserve the local package source copies.
