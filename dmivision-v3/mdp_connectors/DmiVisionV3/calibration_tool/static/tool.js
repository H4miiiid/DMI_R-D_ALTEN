const get = id => document.getElementById(id);
const canvas = get("canvas");
const context = canvas.getContext("2d");
const frames = [];
const points = [];
let profile;
let boundary = [];
let landmarks = [];
let landmarkFrame;
let selectedPoint = -1;
let errors = [];
let currentFrame;
let active = false;
let measurementDisplay;
let mode;
let calibrationResolution;

function setMode(next) {
  mode = next;
  get("image-action").textContent = {
    setup: "", reference: "Click a detected box", manual: "Click the new centre",
    boundary: "Click the display corners in order", landmark: "Click four fixed landmarks",
  }[next];
  draw();
}

function openStep(next) {
  if (next !== "monitor" && !currentFrame) {
    message("Upload an image to inspect its detections.", true);
    return;
  }
  if (next === "validate" && !selectedDisplay()) {
    message("Select a monitor with a saved display boundary before validating.", true);
    return;
  }
  for (const button of document.querySelectorAll("[data-step]")) {
    if (button.dataset.step === next) button.setAttribute("aria-current", "step");
    else button.removeAttribute("aria-current");
  }
  for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== next;
  get("measurements").hidden = next === "monitor";
  setMode({monitor: "setup", measure: "reference", validate: "landmark"}[next]);
  if (next === "monitor" && get("saved-calibrations").open) refreshHistory();
}

for (const button of document.querySelectorAll("[data-step], [data-go]")) {
  button.addEventListener("click", () => { if (!active) openStep(button.dataset.step ?? button.dataset.go); });
}

function selectedDisplay() {
  const display = get("displays").value;
  return profile && display ? `${profile.id} / ${display}` : "";
}

function message(text, error = false) {
  get("status").textContent = text;
  get("status").classList.toggle("error", error);
}

async function api(path, method = "GET", data, upload = false) {
  const headers = method === "GET" ? {} : {"X-Calibration-Request": "1"};
  if (data && !upload) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {method, headers, body: upload ? data : JSON.stringify(data)});
  if (response.status === 204) return;
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(Array.isArray(body.detail) ? body.detail.map(item => item.msg).join(". ") :
      body.detail ?? `Calibration Manager request failed (${response.status}).`);
  }
  return body;
}

async function action(work) {
  if (active) return;
  active = true;
  try {
    await work();
  } catch (error) {
    message(error.message, true);
  } finally {
    active = false;
  }
}

function listen(id, event, task) {
  get(id).addEventListener(event, task);
}

function option(label, value) {
  return new Option(label, value);
}

function marker(point, color, label) {
  const [x, y] = point;
  const scale = canvas.width / 960;
  context.fillStyle = color;
  context.strokeStyle = "#10151e";
  context.lineWidth = scale * 2;
  context.beginPath();
  context.arc(x, y, 4.5 * scale, 0, Math.PI * 2);
  context.fill();
  context.stroke();
  if (label) {
    context.font = `bold ${13 * scale}px system-ui`;
    context.strokeText(label, x + 7 * scale, y - 5 * scale);
    context.fillText(label, x + 7 * scale, y - 5 * scale);
  }
}

function drawDetections(elements) {
  const selected = get("elements").selectedIndex - 1;
  const scale = canvas.width / 960;
  for (const [index, element] of elements.entries()) {
    const [x1, y1, x2, y2] = element.box;
    const color = index === selected ? "#c9f47a" : "#62caff";
    context.strokeStyle = color;
    context.lineWidth = scale * (index === selected ? 3 : 1.4);
    context.strokeRect(x1, y1, x2 - x1, y2 - y1);
    marker(element.centre, color);
    const number = String(index + 1);
    context.font = `bold ${13 * scale}px system-ui`;
    const width = Math.max(19 * scale, context.measureText(number).width + 8 * scale);
    const x = Math.min(x1, canvas.width - width);
    const y = Math.max(0, y1 - 18 * scale);
    context.fillStyle = index === selected ? color : "#101c29";
    context.fillRect(x, y, width, 18 * scale);
    context.fillStyle = index === selected ? "#172510" : color;
    context.fillText(number, x + 4 * scale, y + 13 * scale);
  }
}

function draw() {
  context.clearRect(0, 0, canvas.width, canvas.height);
  if (!currentFrame) return;
  context.drawImage(currentFrame.image, 0, 0);
  context.lineWidth = Math.max(1, canvas.width / 640);
  for (const display of profile?.displays ?? []) {
    const polygon = display.polygon.map(([x, y]) => [x * (canvas.width - 1), y * (canvas.height - 1)]);
    context.strokeStyle = display.id === get("displays").value ? "#76ddcb" : "#b9d1e8";
    context.beginPath();
    context.moveTo(...polygon[0]);
    polygon.slice(1).forEach(point => context.lineTo(...point));
    context.closePath();
    context.stroke();
  }
  if (mode === "setup" || mode === "reference" || mode === "manual") drawDetections(currentFrame.elements);
  boundary.forEach((point, index) => marker(point, "#76ddcb", String(index + 1)));
  points.forEach((item, index) => {
    if (item.frame === currentFrame.id) marker(item.pixel, item.role === "fit" ? "#b4f08c" : "#f8bf68", `P${index + 1}`);
  });
  if (landmarkFrame === currentFrame.id) landmarks.forEach((point, index) => marker(point, "#f5a8e6", `L${index + 1}`));
  if (get("px").value !== "" && get("py").value !== "") {
    marker([get("px").valueAsNumber, get("py").valueAsNumber], "#ffffff");
  }
}

function chooseFrame(id) {
  currentFrame = frames.find(frame => frame.id === id);
  get("frames").value = id;
  get("frames").disabled = !frames.length;
  get("remove-frame").disabled = !currentFrame;
  get("workspace").dataset.empty = String(!currentFrame);
  get("canvas").hidden = !currentFrame;
  get("empty-view").hidden = Boolean(currentFrame);
  get("reference").reset();
  resetPoint();
  boundary = [];
  if (currentFrame) {
    canvas.width = currentFrame.width;
    canvas.height = currentFrame.height;
  }
  const elements = currentFrame?.elements ?? [];
  get("elements").replaceChildren(option(elements.length ? "Choose a box" : "No detected boxes", ""), ...elements.map(
    (item, index) => option(`Box ${index + 1} · ` + [item.kind, item.name, item.value].filter(Boolean).join(" · ") +
      ` (${item.centre.map(num => num.toFixed(1)).join(", ")})`, index)));
  get("elements").disabled = !elements.length;
  const frameInfo = currentFrame ? [currentFrame.label, `${elements.length} detected boxes`] : [];
  if (currentFrame && !currentFrame.calibration_size_matches) {
    frameInfo.push(calibrationResolution ? `Calibration uses ${calibrationResolution} px` : "Configure a setup to save points");
  }
  get("element-frame").textContent = frameInfo.join(" · ");
  get("image-count").textContent = currentFrame ? `${currentFrame.width} × ${currentFrame.height} px` : "0 images";
  get("manage-images").hidden = !frames.length;
  updateMarkers();
}

function updateMarkers() {
  get("clear-boundary").hidden = !boundary.length;
  get("clear-landmarks").hidden = !landmarks.length;
  get("boundary-count").textContent = `${boundary.length} new corners`;
  get("landmark-count").textContent = `${landmarks.length} of 4 landmarks`;
  draw();
}

function refreshFrames(id) {
  get("frames").replaceChildren(...frames.map((frame, index) => option(`${index + 1}. ${frame.label}`, frame.id)));
  chooseFrame(id);
}

function updateProfile(next, displayId) {
  profile = next;
  get("profile-id").value = next.id;
  get("profile-name").value = next.name;
  get("display-control").hidden = next.displays.length !== 2;
  get("profile-editor").hidden = false;
  get("profile-editor").open = !next.displays.length;
  get("new-display").hidden = next.displays.length !== 1;
  get("displays").replaceChildren(...next.displays.map(display => option(display.id, display.id)));
  if (!next.displays.length) get("displays").append(option("Register a display boundary", ""));
  get("displays").value = displayId ?? next.primary_display_id ?? next.displays[0]?.id ?? "";
  selectDisplay();
}

function selectDisplay() {
  get("display-id").value = get("displays").value;
  get("primary").checked = Boolean(get("displays").value && get("displays").value === profile?.primary_display_id);
  get("current-monitor").textContent = [profile?.name, get("displays").value].filter(Boolean).join(" / ");
  boundary = [];
  clearResult();
  updateMarkers();
}

async function refreshRegistry(selected = "") {
  const entries = await api("api/profiles");
  const placeholder = option("Choose a monitor", "");
  placeholder.disabled = true;
  get("registry").replaceChildren(placeholder, ...entries.map(item => option(item.name, item.id)),
    option("Register a new monitor…", "*"));
  get("registry").value = selected;
}

async function refreshHistory() {
  const container = get("history");
  container.textContent = "Loading saved calibrations…";
  try {
    const groups = await api("api/calibration-library");
    if (!groups.length) {
      container.textContent = "No saved calibrations.";
      return;
    }
    container.replaceChildren(...groups.map(group => {
      const section = document.createElement("section");
      const heading = document.createElement("h3");
      heading.textContent = group.name;
      section.append(heading);
      for (const entry of group.entries) {
        const row = document.createElement("div");
        row.className = "entry";
        const time = document.createElement("time");
        time.dateTime = entry.created_at ?? entry.file_modified_at;
        const date = new Date(time.dateTime).toLocaleString(undefined, {
          day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
        });
        time.textContent = entry.file_modified_at ? `File modified ${date}` : date;
        const summary = document.createElement("span");
        summary.textContent = [entry.display, entry.status,
          entry.max_mm == null ? "" : `Max ${entry.max_mm.toFixed(2)} mm`].filter(Boolean).join(" · ");
        row.append(time, summary);
        section.append(row);
      }
      return section;
    }));
  } catch (error) {
    container.textContent = error.message;
  }
}

function setPixel([x, y]) {
  get("px").value = x.toFixed(2);
  get("py").value = y.toFixed(2);
  draw();
}

function resetPoint() {
  selectedPoint = -1;
  get("elements").selectedIndex = 0;
  get("save-point").textContent = "Add point";
  get("new-point").hidden = true;
}

function clearResult() {
  errors = [];
  get("result").hidden = true;
  showPoints();
}

function pointAction(label, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.addEventListener("click", handler);
  return button;
}

function showPoints() {
  const fitCount = points.filter(point => point.role === "fit").length;
  get("fit-progress").textContent = `${fitCount} calibration`;
  get("check-progress").textContent = `${points.length - fitCount} validation`;
  get("point-count").textContent = [points.length ? measurementDisplay : "", `${fitCount} fit`,
    `${points.length - fitCount} checks`].filter(Boolean).join(" · ");
  get("points").replaceChildren(...points.map((point, index) => {
    const row = document.createElement("tr");
    const frameIndex = frames.findIndex(frame => frame.id === point.frame);
    const format = pair => pair.map(value => value.toFixed(2)).join(", ");
    for (const value of [frameIndex + 1, point.role === "fit" ? "Calibration" : "Validation",
      format(point.pixel), format(point.physical_mm), errors[index]?.toFixed(2) ?? "—"]) {
      row.insertCell().textContent = value;
    }
    row.insertCell().append(pointAction("Edit", () => {
      if (active) return;
      openStep("measure");
      chooseFrame(point.frame);
      selectedPoint = index;
      setPixel(point.pixel);
      get("mmx").value = point.physical_mm[0];
      get("mmy").value = point.physical_mm[1];
      get("role").value = point.role;
      get("save-point").textContent = "Update point";
      get("new-point").hidden = false;
    }), pointAction("Remove", () => {
      if (active) return;
      points.splice(index, 1);
      resetPoint();
      clearResult();
      draw();
    }));
    return row;
  }));
}

listen("uploads", "change", () => action(async () => {
  const input = get("uploads");
  try {
    for (const file of input.files) {
      message(`Analyzing ${file.name} with V3…`);
      const query = profile ? `?profile_id=${encodeURIComponent(profile.id)}` : "";
      const result = await api(`api/images${query}`, "POST", file, true);
      if (frames.some(frame => frame.id === result.id)) {
        throw new Error(`${file.name} is already loaded. Use a frame showing another screen.`);
      }
      const image = new Image();
      image.src = `api/images/${result.id}`;
      await image.decode();
      frames.push({...result, image, label: file.name});
      refreshFrames(result.id);
      get("models").textContent = "Recognition ready";
      get("models").dataset.state = "ready";
      message(`Loaded ${file.name} · ${result.elements.length} detected elements`);
    }
  } finally {
    input.value = "";
  }
}));
listen("frames", "change", event => chooseFrame(event.target.value));
listen("remove-frame", "click", () => action(async () => {
  if (!currentFrame) return;
  const {id} = currentFrame;
  if ((points.some(point => point.frame === id) || landmarkFrame === id)
      && !window.confirm("Remove this image and its draft points?")) return;
  await api(`api/images/${id}`, "DELETE");
  frames.splice(frames.findIndex(frame => frame.id === id), 1);
  for (let index = points.length - 1; index >= 0; index--) {
    if (points[index].frame === id) points.splice(index, 1);
  }
  if (landmarkFrame === id) {
    landmarks = [];
    landmarkFrame = undefined;
    get("fixed").checked = false;
  }
  refreshFrames(frames[0]?.id ?? "");
  clearResult();
}));
listen("zoom", "input", event => {
  const zoom = `${event.target.valueAsNumber * 100}%`;
  canvas.style.width = zoom;
  get("zoom-level").textContent = zoom;
});
listen("elements", "change", event => {
  if (currentFrame && event.target.value !== "") {
    setPixel(currentFrame.elements[Number(event.target.value)].centre);
  } else {
    get("px").value = "";
    get("py").value = "";
    draw();
  }
});
for (const id of ["px", "py"]) listen(id, "input", draw);

function canUseCalibrationFrame() {
  if (currentFrame?.calibration_size_matches) return true;
  message(calibrationResolution
    ? `For calibration, use a ${calibrationResolution} px image from the configured camera setup.`
    : "Configure a calibration setup for this camera before adding measurements.", true);
  return false;
}

canvas.addEventListener("click", event => {
  if (!currentFrame || active) return;
  const rect = canvas.getBoundingClientRect();
  const point = [Math.min(canvas.width - 1, (event.clientX - rect.left) * canvas.width / rect.width),
    Math.min(canvas.height - 1, (event.clientY - rect.top) * canvas.height / rect.height)];
  switch (mode) {
    case "setup":
      return;
    case "boundary":
      if (boundary.length < 16) boundary.push(point);
      break;
    case "landmark":
      if (!canUseCalibrationFrame()) return;
      if (landmarkFrame && landmarkFrame !== currentFrame.id) {
        message("Mark all four landmarks on the same frame. Clear the selection to change frames.", true);
        return;
      }
      landmarkFrame = currentFrame.id;
      if (landmarks.length < 4) {
        landmarks.push(point);
        get("fixed").checked = false;
        clearResult();
      }
      break;
    case "manual":
      setPixel(point);
      break;
    default: {
      const match = currentFrame.elements.filter(({box: [x1, y1, x2, y2]}) =>
        x1 <= point[0] && point[0] <= x2 && y1 <= point[1] && point[1] <= y2)
        .sort((a, b) => distance(a.centre, point) - distance(b.centre, point))[0];
      if (match) {
        get("elements").value = currentFrame.elements.indexOf(match);
        setPixel(match.centre);
      } else {
        message("Select a detected box or switch to manual centre selection.");
      }
    }
  }
  updateMarkers();
});

function distance(a, b) {
  return Math.hypot(a[0] - b[0], a[1] - b[1]);
}

listen("registry", "change", event => action(async () => {
  const identity = event.target.value;
  if (identity === "*") {
    profile = undefined;
    get("layout").reset();
    get("display-control").hidden = true;
    get("displays").replaceChildren();
    get("new-display").hidden = true;
    get("current-monitor").textContent = "Registering a new monitor";
    get("profile-editor").hidden = false;
    get("profile-editor").open = true;
    boundary = [];
    setMode("setup");
    clearResult();
    updateMarkers();
    get("profile-name").focus();
    return;
  }
  const next = await api(`api/profiles/${encodeURIComponent(identity)}`);
  updateProfile(next);
  setMode("setup");
  message(`Loaded ${next.name}`);
}));
listen("saved-calibrations", "toggle", () => { if (get("saved-calibrations").open) refreshHistory(); });
listen("displays", "change", selectDisplay);
listen("clear-boundary", "click", () => { boundary = []; updateMarkers(); });
listen("mark-boundary", "click", () => {
  if (!currentFrame) return message("Upload an image before marking the display boundary.", true);
  setMode("boundary");
  get("viewport").scrollIntoView({block: "nearest"});
});
listen("new-display", "click", () => {
  if (!profile || profile.displays.length >= 2) return message("This profile can contain up to two displays.", true);
  get("display-id").value = profile.displays.some(display => display.id === "display-2") ? "display-1" : "display-2";
  get("primary").checked = false;
  boundary = [];
  updateMarkers();
});
listen("manual-centre", "click", () => {
  setMode("manual");
  get("viewport").scrollIntoView({block: "nearest"});
});
listen("layout", "submit", event => {
  event.preventDefault();
  action(async () => {
    const name = get("profile-name").value.trim();
    const slug = name.normalize("NFKD").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
    const id = get("profile-id").value || (/^[a-z]/.test(slug) ? slug : `monitor-${slug}`).slice(0, 64);
    const displayId = get("display-id").value || "display-1";
    const existing = profile?.id === id ? profile : undefined;
    const region = existing?.displays.find(display => display.id === displayId);
    if (!boundary.length && !region) throw new Error("Mark the display corners in perimeter order on a reference image.");
    const polygon = boundary.length ? boundary.map(([x, y]) => [x / (canvas.width - 1), y / (canvas.height - 1)]) : region.polygon;
    const displays = [...(existing?.displays ?? [])];
    const index = displays.findIndex(display => display.id === displayId);
    if (index === -1) displays.push({id: displayId, polygon});
    else displays[index] = {id: displayId, polygon};
    const primary = get("primary").checked ? displayId : existing?.primary_display_id;
    const next = await api("api/profile", "PUT", {id, name, displays,
      primary_display_id: primary, expected_revision: existing?.layout_revision ?? 0});
    updateProfile(next, displayId);
    setMode("setup");
    message(`Saved display boundary for ${next.name}`);
    await refreshRegistry(next.id);
  });
});

listen("new-point", "click", () => { get("reference").reset(); resetPoint(); draw(); });
listen("reference", "submit", event => {
  event.preventDefault();
  if (active) return;
  if (!currentFrame) return message("Upload a reference image first.", true);
  if (!canUseCalibrationFrame()) return;
  const display = selectedDisplay();
  if (!display) return message("Load or save the monitor's display boundary first.", true);
  if (points.length && measurementDisplay !== display) {
    return message("Select the original display or clear the previous measurements.", true);
  }
  measurementDisplay = display;
  const number = id => get(id).valueAsNumber;
  if (!Number.isFinite(number("px")) || !Number.isFinite(number("py"))) {
    return message("Select a detected element or set a pixel centre manually.", true);
  }
  const role = get("role").value;
  const point = {frame: currentFrame.id, pixel: [number("px"), number("py")],
    physical_mm: [number("mmx"), number("mmy")], role: get("role").value};
  if (selectedPoint < 0) points.push(point);
  else points[selectedPoint] = point;
  get("reference").reset();
  get("role").value = role;
  setMode("reference");
  resetPoint();
  clearResult();
  draw();
});
listen("clear-points", "click", () => {
  if (active || (points.length && !window.confirm("Clear all measured reference points?"))) return;
  points.length = 0;
  measurementDisplay = undefined;
  get("reference").reset();
  resetPoint();
  clearResult();
  draw();
});
listen("clear-landmarks", "click", () => {
  landmarks = [];
  landmarkFrame = undefined;
  get("fixed").checked = false;
  clearResult();
  updateMarkers();
});
listen("threshold", "input", clearResult);

listen("evaluate", "submit", event => {
  event.preventDefault();
  action(async () => {
    clearResult();
    const display = get("displays").value;
    if (!profile || !display) throw new Error("Load or save the monitor's display boundary first.");
    if (measurementDisplay !== selectedDisplay()) throw new Error("Select the display used for these measurements.");
    const fitCount = points.filter(point => point.role === "fit").length;
    if (fitCount < 4 || points.length - fitCount < 3) {
      throw new Error("Add at least four calibration points and three independent validation points.");
    }
    if (landmarks.length !== 4) throw new Error("Mark four static landmarks.");
    const result = await api("api/calibrations", "POST", {profile_id: profile.id,
      layout_revision: profile.layout_revision, display_id: display, references: points,
      landmark_frame: landmarkFrame, landmarks, fixed_reference: get("fixed").checked,
      evaluation_max_mm: get("threshold").valueAsNumber});
    const fit = result.fit_errors_mm.slice();
    const checks = result.check_errors_mm.slice();
    errors = points.map(item => (item.role === "fit" ? fit : checks).shift());
    showPoints();
    const statuses = {active: "Calibration saved for Avvia", evaluation_only: "Saved for evaluation only",
      rejected: "Rejected"};
    const card = get("result");
    card.className = `result ${result.status}`;
    get("result-status").textContent = statuses[result.status];
    get("metrics").replaceChildren(...[["Mean", "mean_mm"], ["Median", "median_mm"],
      ["RMSE", "rmse_mm"], ["Maximum", "max_mm"]].flatMap(([label, key]) => {
      const term = document.createElement("dt");
      const value = document.createElement("dd");
      term.textContent = label;
      value.textContent = `${result.metrics[key].toFixed(2)} mm`;
      return [term, value];
    }));
    const rejected = result.rejection_reason?.startsWith("independent_error")
      ? "The maximum independent error exceeds the selected threshold."
      : "Review and correct the excluded fit measurements before evaluating again.";
    get("details").textContent = `Fit coverage ${(result.fit_coverage * 100).toFixed(1)}%. ` +
      (result.status === "rejected" ? rejected : `Revision ${result.revision.slice(0, 12)}.`);
    card.hidden = false;
    message(statuses[result.status], result.status === "rejected");
    if (get("saved-calibrations").open) refreshHistory();
  });
});

setMode("setup");
chooseFrame("");
showPoints();
refreshRegistry().catch(error => message(error.message, true));
action(async () => {
  const data = await api("api/setup").catch(error => {
    get("required-size").textContent = "Camera setup could not be loaded.";
    get("models").textContent = "Setup required";
    get("models").dataset.state = "error";
    throw error;
  });
  const setup = data.setup;
  calibrationResolution = setup?.resolution.join(" × ");
  get("required-size").textContent = calibrationResolution
    ? `Detection supports different image sizes. For this calibration setup, use ${calibrationResolution} px.`
    : "Detection supports different image sizes. Set up a camera before saving a calibration.";
  get("setup").textContent = setup
    ? `${setup.id} · ${calibrationResolution} px · ${setup.physical_frame.id} ` +
      `(${setup.physical_frame.origin}, X ${setup.physical_frame.x_direction}, Y ${setup.physical_frame.y_direction})`
    : "No calibration setup for the configured source.";
  get("operational").textContent = `Avvia uses calibrations within the existing ${data.operational_max_mm} mm operational accuracy limit.`;
  get("alignment").textContent = `Alignment-change threshold: ${data.alignment_change_threshold_mm} mm, set in connector configuration.`;
  get("models").textContent = "Preparing recognition models…";
  api("api/prepare", "POST").then(() => {
    get("models").textContent = "Recognition ready";
    get("models").dataset.state = "ready";
  }).catch(error => {
    get("models").textContent = error.message + " Upload an image to retry.";
    get("models").dataset.state = "error";
  });
});
