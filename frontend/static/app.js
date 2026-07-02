const viewUpload = document.getElementById("viewUpload");
const viewTable  = document.getElementById("viewTable");
const btnUpload  = document.getElementById("btnUpload");
const btnTable   = document.getElementById("btnTable");
 
const uploadForm = document.getElementById("uploadForm");
const fileInput  = document.getElementById("file");
const fileNameEl = document.getElementById("fileName");
const savedBadge = document.getElementById("savedBadge");
 
const btnRefresh = document.getElementById("btnRefresh");
const searchEl   = document.getElementById("search");
const tbody      = document.getElementById("tbody");
 
function setActive(tab) {
  const uploadOn = tab === "upload";
  viewUpload.classList.toggle("viewActive", uploadOn);
  viewTable.classList.toggle("viewActive", !uploadOn);
 
  btnUpload.classList.toggle("navBtnActive", uploadOn);
  btnTable.classList.toggle("navBtnActive", !uploadOn);
 
  if (!uploadOn) loadRows();
}
 
btnUpload.addEventListener("click", () => setActive("upload"));
btnTable.addEventListener("click",  () => setActive("table"));
 
/* ✅ Only one filename display */
fileInput.addEventListener("change", () => {
  const f = fileInput.files && fileInput.files[0];
  fileNameEl.textContent = f ? f.name : "No file selected";
  savedBadge.textContent = "";
});
 
uploadForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  savedBadge.textContent = "";
 
  const formData = new FormData(uploadForm);
 
  try {
    const res = await fetch("/api/upload", { method: "POST", body: formData });
    const data = await res.json();
 
    if (!res.ok) {
      savedBadge.textContent = data.error ? `Error: ${data.error}` : "Error";
      return;
    }
 
    savedBadge.textContent = "Saved ✅";
    uploadForm.reset();
    fileNameEl.textContent = "No file selected";
  } catch (err) {
    savedBadge.textContent = "Error";
  }
});
 
async function loadRows() {
  try {
    const res = await fetch("/api/rows");
    const data = await res.json();
    const rows = Array.isArray(data.rows) ? data.rows : [];
    renderRows(rows);
  } catch {
    renderRows([]);
  }
}
 
function renderRows(rows) {
  const q = (searchEl.value || "").trim().toLowerCase();
 
  const filtered = q
    ? rows.filter(r => {
        const hay = [
          r.service, r.source, r.user, r.title, r.comment,
          r.sentiment_label, r.csat_score, r.created_at_utc
        ].join(" ").toLowerCase();
        return hay.includes(q);
      })
    : rows;
 
  tbody.innerHTML = "";
 
  for (const r of filtered) {
    const tr = document.createElement("tr");
 
    const cells = [
      r.created_at_utc || "",
      r.service || "",
      r.source || "",
      r.user || "",
      r.title || "",
      r.rating || "",
      r.sentiment_label || "",
      r.csat_score || "",     // ✅ CSAT always displayed if present
      r.comment || "",
    ];
 
    for (const val of cells) {
      const td = document.createElement("td");
      td.textContent = val;
      tr.appendChild(td);
    }
 
    tbody.appendChild(tr);
  }
}
 
btnRefresh?.addEventListener("click", loadRows);
searchEl?.addEventListener("input", () => loadRows());
 
/* initial */
setActive("upload");