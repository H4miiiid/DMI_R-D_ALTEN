const get = id => document.getElementById(id);
const colors = {neutral: "White", red: "Red", yellow: "Yellow"};
let pending = [];
let selected;
let busy = false;

function message(text, error = false) {
  get("status").textContent = text;
  get("status").classList.toggle("error", error);
}

async function request(path, data) {
  const options = data === undefined ? {cache: "no-store"} : {
    method: "POST",
    headers: {"X-Icon-Review": "1", "Content-Type": "application/json"},
    body: JSON.stringify(data),
  };
  const response = await fetch(path, options);
  if (response.status === 204) return;
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof body.detail === "string" ? body.detail : "The icon review request failed.");
  }
  return body;
}

function render() {
  get("workspace").hidden = !selected;
  get("empty").hidden = Boolean(selected);
  get("queue").replaceChildren(...pending.map(item => {
    const row = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = `${item.monitor_name} · ${colors[item.color]}`;
    button.setAttribute("aria-pressed", String(item.id === selected.id));
    button.onclick = () => {
      if (busy) return;
      selected = item;
      get("name").value = "";
      render();
    };
    row.append(button);
    return row;
  }));
  if (selected) {
    get("monitor").textContent = selected.monitor_name;
    get("capture").textContent = new Date(selected.created_at).toLocaleString();
    get("crop").src = `api/pending/${selected.id}/image`;
  }
}

async function refresh() {
  const next = await request("api/pending");
  const existing = next.find(item => item.id === selected?.id);
  if (!existing) get("name").value = "";
  pending = next;
  selected = existing ?? pending[0];
  render();
}

async function action(work) {
  if (busy) return;
  busy = true;
  get("refresh").disabled = true;
  for (const control of get("review").elements) control.disabled = true;
  try {
    await work();
  } catch (error) {
    message(error.message, true);
  } finally {
    busy = false;
    get("refresh").disabled = false;
    for (const control of get("review").elements) control.disabled = false;
  }
}

get("refresh").onclick = () => action(async () => {
  await refresh();
  message("");
});
get("review").onsubmit = event => {
  event.preventDefault();
  if (!selected) return;
  action(async () => {
    const name = get("name").value.trim();
    await request(`api/pending/${selected.id}/approve`, {name});
    message(`Saved “${name}” for ${selected.monitor_name}. V3 loads it on the next capture.`);
    await refresh();
  });
};
get("dismiss").onclick = () => {
  if (!selected) return;
  action(async () => {
    await request(`api/pending/${selected.id}/dismiss`, {});
    await refresh();
    message("Icon dismissed.");
  });
};

action(refresh);
