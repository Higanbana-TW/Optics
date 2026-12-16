const form = document.querySelector("#form");
const fileInput = document.querySelector("#file");
const drop = document.querySelector("#drop");
const dropTitle = document.querySelector("#drop-title");
const status = document.querySelector("#status");
const result = document.querySelector("#result");
const convertButton = document.querySelector("#convert");
const sampleButton = document.querySelector("#sample");

const labels = { R2007: "2007", R2004: "2004", R2000: "2000", R12: "R12" };
const dwgVersion = { R12: "r12", R2000: "r2000", R2004: "r2004", R2007: "r2007" };
const dwgMagic = { R12: "AC1009", R2000: "AC1015", R2004: "AC1018", R2007: "AC1021" };
const MAX_BYTES = 40 * 1024 * 1024;
const PYODIDE_INDEX = "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/";

let enginePromise = null;
let downloadUrl = "";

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
  const file = sample ? null : fileInput.files[0];
  if (file && file.size > MAX_BYTES) {
    setStatus("檔案超過 40 MB。", true);
    return;
  }

  convertButton.disabled = true;
  sampleButton.disabled = true;
  try {
    const engine = await loadEngine();
    setStatus(sample ? "正在轉換範例圖…" : "正在轉換，圖越大越久…");
    await paint();
    const payload = sample
      ? await convertSample(engine, versions, formats)
      : await convertFile(engine, file, versions, formats);
    render(payload);
    setStatus("轉換完成，可以下載。");
  } catch (error) {
    setStatus(error.message || "轉換失敗", true);
  } finally {
    convertButton.disabled = false;
    sampleButton.disabled = false;
  }
}

function loadEngine() {
  if (!enginePromise) enginePromise = startEngine().catch((error) => {
    enginePromise = null;
    throw error;
  });
  return enginePromise;
}

async function startEngine() {
  setStatus("正在載入轉換引擎，第一次大約要抓 15 MB…");
  await loadScript(`${PYODIDE_INDEX}pyodide.js`);
  const pyodide = await loadPyodide({ indexURL: PYODIDE_INDEX });
  await pyodide.loadPackage("micropip");
  await pyodide.runPythonAsync(`
import micropip
await micropip.install("ezdxf==1.4.2")
`);
  const source = await fetchText("/converter.py");
  pyodide.FS.writeFile("/home/pyodide/converter.py", source);
  await pyodide.runPythonAsync("import converter");
  await loadScript("/static/wasm/dxf2dwg.js");
  if (typeof createLibreDwg !== "function") {
    throw new Error("DWG 引擎沒有載入。");
  }
  const dwg = await createLibreDwg();
  return { pyodide, dwg };
}

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = src;
    script.onload = () => resolve();
    script.onerror = () => reject(new Error("轉換引擎下載失敗。"));
    document.head.appendChild(script);
  });
}

async function fetchText(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error("轉換程式下載失敗。");
  return response.text();
}

function paint() {
  return new Promise((resolve) => setTimeout(resolve, 30));
}

async function convertSample(engine, versions, formats) {
  const dxf = engine.pyodide.runPython("from converter import sample_dxf_bytes; sample_dxf_bytes()");
  const bytes = toBytes(dxf);
  return finish(engine, bytes, "範例.dxf", "", versions, formats);
}

async function convertFile(engine, file, versions, formats) {
  const raw = new Uint8Array(await file.arrayBuffer());
  const name = file.name || "drawing.dxf";
  const dwg = name.toLowerCase().endsWith(".dwg") || ascii(raw.slice(0, 6)).startsWith("AC");
  if (dwg && !name.toLowerCase().endsWith(".dxf")) {
    const dxf = dwgToDxf(engine.dwg, raw);
    return finish(engine, dxf, name.replace(/\.dwg$/i, ".dxf"), ascii(raw.slice(0, 6)), versions, formats);
  }
  return finish(engine, raw, name, "", versions, formats);
}

function finish(engine, dxfBytes, filename, headerVersion, versions, formats) {
  engine.pyodide.globals.set("dxf_in", dxfBytes);
  engine.pyodide.globals.set("name_in", filename);
  engine.pyodide.globals.set("versions_in", versions);
  engine.pyodide.runPython(`
from converter import ConversionError, downgrade_dxf
try:
    result = downgrade_dxf(bytes(dxf_in), name_in, list(versions_in))
    browser_error = ""
    browser_files = []
    for item in result.files:
        browser_files.append({
            "filename": item.filename,
            "version": item.version,
            "format": item.fmt,
            "entities": item.entities,
            "exploded": dict(item.exploded),
            "warnings": list(item.warnings),
            "data": bytes(item.data),
        })
    browser_meta = {
        "source_name": result.source_name,
        "source_version": result.source_version,
        "source_entities": result.source_entities,
        "layouts": list(result.layouts),
        "warnings": list(result.warnings),
        "report": result.report_text(),
    }
except ConversionError as exc:
    browser_error = str(exc)
`);
  const error = engine.pyodide.globals.get("browser_error");
  const message = error ? String(error) : "";
  if (message) throw new Error(message);

  const meta = asObject(engine.pyodide.globals.get("browser_meta").toJs({ dict_converter: Object.fromEntries }));
  const dxfFiles = asList(engine.pyodide.globals.get("browser_files").toJs({ dict_converter: Object.fromEntries }));
  const packed = [];
  let report = String(meta.report || "");
  for (const item of dxfFiles) {
    const data = toBytes(item.data);
    const warnings = asList(item.warnings);
    const exploded = asObject(item.exploded);
    if (formats.includes("dxf")) {
      packed.push({ ...item, data, warnings, exploded });
    }
    if (formats.includes("dwg")) {
      const dwg = dxfToDwg(engine.dwg, data, item.version);
      const dwgWarnings = warnings.slice();
      if (dwg.note) dwgWarnings.push(dwg.note);
      const filename = String(item.filename).replace(/\.dxf$/i, ".dwg");
      packed.push({
        filename,
        version: item.version,
        format: "dwg",
        entities: item.entities,
        exploded,
        warnings: dwgWarnings,
        data: dwg.data,
      });
      report += `\n${filename}  圖元 ${item.entities}\n由 DXF 寫成 DWG ${labels[item.version] || item.version}\n`;
    }
  }
  report += "\n";
  const publicFiles = packed.map((item) => ({
    filename: String(item.filename),
    version: String(item.version),
    format: String(item.format),
    entities: Number(item.entities),
    exploded: item.exploded,
    warnings: item.warnings.map(String),
  }));
  const zipFiles = packed.map((item) => ({ name: String(item.filename), data: item.data }));
  zipFiles.push({ name: "轉換報告.txt", data: new TextEncoder().encode(report) });
  const zip = zipStore(zipFiles);
  if (downloadUrl) URL.revokeObjectURL(downloadUrl);
  downloadUrl = URL.createObjectURL(new Blob([zip], { type: "application/zip" }));
  const stem = filename.replace(/\.(dwg|dxf)$/i, "") || "drawing";
  return {
    source_name: String(meta.source_name || filename),
    source_version: headerVersion || String(meta.source_version || ""),
    source_entities: Number(meta.source_entities || 0),
    layouts: asList(meta.layouts).map(String),
    warnings: asList(meta.warnings).map(String),
    download: downloadUrl,
    downloadName: `${stem}_ZWCAD2008.zip`,
    files: publicFiles,
  };
}

function dwgToDxf(mod, bytes) {
  unlink(mod, "/in.dwg");
  unlink(mod, "/out.dxf");
  mod.FS.writeFile("/in.dwg", bytes);
  mod.ccall("dwg_to_dxf_file", "number", ["string", "string"], ["/in.dwg", "/out.dxf"]);
  const out = readOut(mod, "/out.dxf");
  unlink(mod, "/in.dwg");
  unlink(mod, "/out.dxf");
  if (!out || out.length < 32) throw new Error("這個 DWG 讀不出來。");
  return out;
}

function dxfToDwg(mod, bytes, version) {
  unlink(mod, "/in.dxf");
  unlink(mod, "/out.dwg");
  mod.FS.writeFile("/in.dxf", bytes);
  mod.ccall(
    "dxf_to_dwg_file",
    "number",
    ["string", "string", "string"],
    ["/in.dxf", "/out.dwg", dwgVersion[version]],
  );
  const out = readOut(mod, "/out.dwg");
  unlink(mod, "/in.dxf");
  unlink(mod, "/out.dwg");
  const magic = out ? ascii(out.slice(0, 6)) : "";
  if (!out || out.length < 64 || magic !== dwgMagic[version]) {
    throw new Error(`${labels[version] || version} DWG 寫出失敗。`);
  }
  return { data: out, note: "" };
}

function readOut(mod, path) {
  if (!mod.FS.analyzePath(path).exists) return null;
  return mod.FS.readFile(path);
}

function unlink(mod, path) {
  if (mod.FS.analyzePath(path).exists) mod.FS.unlink(path);
}

function ascii(bytes) {
  return new TextDecoder("latin1").decode(bytes);
}

function toBytes(value) {
  if (value instanceof Uint8Array) return value;
  if (value && typeof value.toJs === "function") return toBytes(value.toJs());
  return new Uint8Array(value);
}

function asList(value) {
  if (!value) return [];
  if (Array.isArray(value)) return value;
  if (typeof value.toJs === "function") return asList(value.toJs());
  return Array.from(value);
}

function asObject(value) {
  if (!value) return {};
  if (value instanceof Map) return Object.fromEntries(value);
  if (typeof value === "object" && !Array.isArray(value)) return value;
  return {};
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
  download.download = payload.downloadName || "";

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
    const exploded = Object.entries(file.exploded || {});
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

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let index = 0; index < 256; index += 1) {
    let crc = index;
    for (let bit = 0; bit < 8; bit += 1) crc = crc & 1 ? 0xedb88320 ^ (crc >>> 1) : crc >>> 1;
    table[index] = crc >>> 0;
  }
  return table;
})();

function crc32(bytes) {
  let crc = 0xffffffff;
  for (const byte of bytes) crc = CRC_TABLE[(crc ^ byte) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

function zipStore(files) {
  const local = [];
  const central = [];
  let offset = 0;
  const encoder = new TextEncoder();
  for (const file of files) {
    const name = encoder.encode(file.name);
    const data = file.data;
    const crc = crc32(data);
    const header = new DataView(new ArrayBuffer(30));
    header.setUint32(0, 0x04034b50, true);
    header.setUint16(4, 20, true);
    header.setUint16(6, 0x0800, true);
    header.setUint16(8, 0, true);
    header.setUint32(14, crc, true);
    header.setUint32(18, data.length, true);
    header.setUint32(22, data.length, true);
    header.setUint16(26, name.length, true);
    const localBytes = concat(new Uint8Array(header.buffer), name, data);
    local.push(localBytes);
    const centralHeader = new DataView(new ArrayBuffer(46));
    centralHeader.setUint32(0, 0x02014b50, true);
    centralHeader.setUint16(4, 20, true);
    centralHeader.setUint16(6, 20, true);
    centralHeader.setUint16(8, 0x0800, true);
    centralHeader.setUint32(16, crc, true);
    centralHeader.setUint32(20, data.length, true);
    centralHeader.setUint32(24, data.length, true);
    centralHeader.setUint16(28, name.length, true);
    centralHeader.setUint32(42, offset, true);
    central.push(concat(new Uint8Array(centralHeader.buffer), name));
    offset += localBytes.length;
  }
  const centralBytes = concat(...central);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, files.length, true);
  end.setUint16(10, files.length, true);
  end.setUint32(12, centralBytes.length, true);
  end.setUint32(16, offset, true);
  return concat(...local, centralBytes, new Uint8Array(end.buffer));
}

function concat(...parts) {
  const size = parts.reduce((total, part) => total + part.length, 0);
  const out = new Uint8Array(size);
  let cursor = 0;
  for (const part of parts) {
    out.set(part, cursor);
    cursor += part.length;
  }
  return out;
}
