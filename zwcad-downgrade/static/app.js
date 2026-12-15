const form = document.querySelector("#form");
const fileInput = document.querySelector("#file");
const drop = document.querySelector("#drop");
const dropTitle = document.querySelector("#drop-title");
const status = document.querySelector("#status");
const result = document.querySelector("#result");
const convertButton = document.querySelector("#convert");
const sampleButton = document.querySelector("#sample");

const labels = { R2007: "2007", R2004: "2004", R2000: "2000", R12: "R12" };

fileInput.addEventListener("change", () => {
  const file = fileInput.files[0];
  dropTitle.textContent = file ? file.name : "把 DWG 或 DXF 拖到這裡";
});

["dragenter", "dragover"].forEach((name) => {
  drop.addEventListener(name, (event) => {
    event.preventDefault();
    drop.classList.add("hot");
  });
});

["dragleave", "drop"].forEach((name) => {
  drop.addEventListener(name, (event) => {
    event.preventDefault();
    drop.classList.remove("hot");
  });
});

drop.addEventListener("drop", (event) => {
  const file = event.dataTransfer.files[0];
  if (!file) return;
  const transfer = new DataTransfer();
  transfer.items.add(file);
  fileInput.files = transfer.files;
  dropTitle.textContent = file.name;
});

form.addEventListener("submit", (event) => {
  event.preventDefault();
  send(false);
});

sampleButton.addEventListener("click", () => send(true));

async function send(sample) {
  const versions = [...form.querySelectorAll("input[name=version]:checked")].map((item) => item.value);
  const formats = [...form.querySelectorAll("input[name=format]:checked")].map((item) => item.value);
  if (!versions.length || !formats.length) {
    setStatus("請至少選一個版本和一種格式。", true);
    return;
  }
  if (!sample && !fileInput.files[0]) {
    setStatus("請先選擇 DWG 或 DXF。", true);
    return;
  }
  const body = new FormData();
  body.set("versions", versions.join(","));
  body.set("formats", formats.join(","));
  body.set("sample", sample ? "1" : "0");
  if (!sample) body.set("upload", fileInput.files[0]);

  convertButton.disabled = true;
  sampleButton.disabled = true;
  setStatus(sample ? "正在轉換範例圖…" : "正在轉換，圖越大越久…");
  try {
    const response = await fetch("/api/convert", { method: "POST", body });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || "轉換失敗");
    render(payload);
    setStatus("轉換完成，可以下載。");
  } catch (error) {
    setStatus(error.message || "轉換失敗", true);
  } finally {
    convertButton.disabled = false;
    sampleButton.disabled = false;
  }
}

function setStatus(message, isError) {
  status.textContent = message;
  status.classList.toggle("error", Boolean(isError));
}

function render(payload) {
  result.hidden = false;
  document.querySelector("#result-title").textContent = payload.source_name;
  const download = document.querySelector("#download");
  download.href = payload.download;
  download.setAttribute("download", "");

  const summary = document.querySelector("#summary");
  summary.replaceChildren();
  addPair(summary, "來源版本", payload.source_version);
  addPair(summary, "圖元", String(payload.source_entities));
  addPair(summary, "配置", (payload.layouts || []).join("、") || "（無）");

  const warnings = document.querySelector("#warnings");
  warnings.replaceChildren();
  for (const warning of payload.warnings || []) {
    const item = document.createElement("li");
    item.textContent = warning;
    warnings.appendChild(item);
  }

  const files = document.querySelector("#files");
  files.replaceChildren();
  for (const file of payload.files) {
    const row = document.createElement("article");
    row.className = "file";
    const title = document.createElement("strong");
    title.textContent = file.filename;
    const meta = document.createElement("div");
    const bits = [`${labels[file.version] || file.version} ${file.format.toUpperCase()}`, `${file.entities} 個圖元`];
    const exploded = Object.entries(file.exploded || []);
    if (exploded.length) {
      bits.push("已改寫 " + exploded.map(([name, count]) => `${name}×${count}`).join("、"));
    }
    meta.textContent = bits.join(" · ");
    const list = document.createElement("ul");
    for (const warning of file.warnings || []) {
      const item = document.createElement("li");
      item.textContent = warning;
      list.appendChild(item);
    }
    const copy = document.createElement("div");
    copy.append(title, meta, list);
    row.append(copy);
    files.appendChild(row);
  }
}

function addPair(list, name, value) {
  const term = document.createElement("dt");
  term.textContent = name;
  const detail = document.createElement("dd");
  detail.textContent = value;
  list.append(term, detail);
}
