/* =====================================================================
   SORTRIAGE — A-ARCHIVE Dashboard client (A-only list, B promotion send-only)
   Design baseline: sortriage_a_archive_mock_final.html
   ===================================================================== */

const A_PREFIXES = {
  place: "#A/場所/",
  theme: "#A/テーマ/",
  subject: "#A/被写体/",
  other: "#A/その他/"
};

const state = {
  serverReadOnly: false,
  viewerOnly: false,
  roots: [],
  aRoots: [],          // tier='A' roots (view tabs + A-internal move)
  bRoots: [],          // tier='B' online roots (promotion targets only)
  photos: [],
  photosTotal: 0,
  limit: 200,
  offset: 0,
  viewRootId: "ALL_A", // "ALL_A" | root id (number)
  selectedIds: new Set(),
  focusedId: null,
  lastClickedId: null,
  copiedTags: null,    // { place, theme, subject, other }
  lastUndo: null,      // { restoreMap, label } — tags only, NOT file moves
  sentCount: 0,
  isDragging: false,
  q: "",
  format: "",
  dateFrom: "",
  dateTo: "",
  fPlace: "",
  fTheme: "",
  fSubject: "",
  fOther: "",
  untaggedOnly: false,
  sort: "date_desc",
  lbFullRes: false,
  clearFlags: {},
  filterTimer: null,
  scanTimer: null
};

/* ============ PWA & LIFECYCLE ============ */
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

let lifecycleSocket = null;
let lifecycleReconnectTimer = null;

function connectLifecycleWebSocket() {
  if (lifecycleSocket && lifecycleSocket.readyState < 2) return;
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  lifecycleSocket = new WebSocket(`${protocol}//${location.host}/ws/lifecycle`);
  lifecycleSocket.onclose = () => {
    if (lifecycleReconnectTimer) clearTimeout(lifecycleReconnectTimer);
    lifecycleReconnectTimer = setTimeout(() => {
      if (!document.hidden) connectLifecycleWebSocket();
    }, 2000);
  };
  lifecycleSocket.onopen = () => lifecycleSocket.send("ping");
  lifecycleSocket.onerror = () => lifecycleSocket.close();
}

/* ============ API HELPERS ============ */
async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      if (err.detail) detail = err.detail;
    } catch (_) {}
    throw new Error(detail);
  }
  return res.json();
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.remove("show"), 3200);
}

function esc(str) {
  const s = (str === null || str === undefined) ? "" : String(str);
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

/* ============ #A/ NAMESPACE HELPERS ============ */
function aTagValue(tag, prefix) {
  // prefix 長でスライスするため値に「/」を含んでも壊れない
  return tag.startsWith(prefix) ? tag.slice(prefix.length) : null;
}

function aFieldsOf(p) {
  const out = { place: "", theme: "", subject: "", other: "" };
  (p.tags || []).forEach(t => {
    for (const [key, pref] of Object.entries(A_PREFIXES)) {
      const v = aTagValue(t, pref);
      if (v !== null) { out[key] = v; break; }
    }
  });
  return out;
}

function isUntaggedA(p) {
  const f = aFieldsOf(p);
  return !f.place && !f.theme && !f.subject && !f.other;
}

function thumbUrl(p) {
  return `/api/photos/${p.id}/preview?v=${p.cached_edge || 0}`;
}

/* ============ BOOT ============ */
async function boot() {
  try {
    const status = await api("/api/status");
    state.serverReadOnly = !!status.server_read_only;
    if (state.serverReadOnly) state.viewerOnly = true;
    await refreshRoots();
    await refreshPhotos(true);
    if (!state.viewerOnly && !state.serverReadOnly) {
      connectLifecycleWebSocket();
    }
    if (status.scan && status.scan.scanning) startScanPolling();
  } catch (e) {
    showToast("サーバー接続エラー: " + e.message);
  }
  renderAll();
}

async function refreshRoots() {
  const data = await api("/api/roots");
  state.roots = data.roots || [];
  state.aRoots = state.roots.filter(r => (r.tier || "B") === "A");
  state.bRoots = state.roots.filter(r => (r.tier || "B") === "B" && r.online);
  // 表示中のAルートが消えた場合は全ドライブへ戻す
  if (state.viewRootId !== "ALL_A" && !state.aRoots.some(r => r.id === state.viewRootId)) {
    state.viewRootId = "ALL_A";
  }
}

function startScanPolling() {
  clearInterval(state.scanTimer);
  state.scanTimer = setInterval(async () => {
    try {
      const s = await api("/api/scan/status");
      if (!s.scanning) {
        clearInterval(state.scanTimer);
        state.scanTimer = null;
        await refreshRoots();
        await refreshPhotos(true);
        renderAll();
        showToast(s.last_message || "スキャン完了");
      }
    } catch (_) {
      clearInterval(state.scanTimer);
      state.scanTimer = null;
    }
  }, 1200);
}

/* ============ DATA FETCH ============ */
async function refreshPhotos(resetOffset = true) {
  if (resetOffset) state.offset = 0;
  const params = new URLSearchParams();
  params.set("tiers", "A"); // A専用画面: A のみ（B・Cは一切出さない）
  if (state.viewRootId !== "ALL_A") params.set("root_ids", String(state.viewRootId));
  if (state.q.trim()) params.set("q", state.q.trim());
  if (state.format) params.set("exts", state.format);
  if (state.dateFrom) params.set("date_from", state.dateFrom);
  if (state.dateTo) params.set("date_to", state.dateTo);
  if (state.fPlace.trim()) params.set("a_place", state.fPlace.trim());
  if (state.fTheme.trim()) params.set("a_theme", state.fTheme.trim());
  if (state.fSubject.trim()) params.set("a_subject", state.fSubject.trim());
  if (state.fOther.trim()) params.set("a_other", state.fOther.trim());
  if (state.untaggedOnly) params.set("untagged_a", "true");
  params.set("sort", state.sort);
  params.set("limit", String(state.limit));
  params.set("offset", String(state.offset));

  const res = await api("/api/photos?" + params.toString());
  state.photosTotal = res.total;
  state.photos = resetOffset ? res.items : state.photos.concat(res.items);

  const loadedIds = new Set(state.photos.map(p => p.id));
  state.selectedIds = new Set([...state.selectedIds].filter(id => loadedIds.has(id)));
  if (state.focusedId === null || !loadedIds.has(state.focusedId)) {
    state.focusedId = state.photos.length ? state.photos[0].id : null;
  }
  if (state.lastClickedId !== null && !loadedIds.has(state.lastClickedId)) {
    state.lastClickedId = state.focusedId;
  }
}

/* ============ FILTERING HELPERS ============ */
function targetIds() {
  if (state.selectedIds.size > 0) return [...state.selectedIds];
  if (state.focusedId !== null) return [state.focusedId];
  return [];
}

function firstTargetId() {
  const ids = targetIds();
  return ids.length ? ids[0] : null;
}

/* ============ RENDER: TOOLBAR ROW 3 (A TABS + B PROMOTE) ============ */
function extractDragIds(e) {
  const raw = e.dataTransfer ? e.dataTransfer.getData("text/plain") : "";
  const ids = [];
  if (raw) {
    raw.split(",").forEach(s => {
      const n = parseInt(s, 10);
      if (!isNaN(n)) ids.push(n);
    });
  }
  if (!ids.length) ids = targetIds();
  return ids;
}

function renderDriveTabs() {
  const row = document.getElementById("driveTabsRow");
  row.innerHTML = "";

  // LEFT ZONE: A-only view tabs & A↔A D&D targets
  const zoneA = document.createElement("div");
  zoneA.className = "bar-zone";
  const lblA = document.createElement("span");
  lblA.className = "drv-label";
  lblA.textContent = "A一覧 / A内D&D移動:";
  zoneA.appendChild(lblA);

  const allBtn = document.createElement("button");
  allBtn.type = "button";
  allBtn.className = "dest-tab" + (state.viewRootId === "ALL_A" ? " active" : "");
  allBtn.innerHTML = `<span>A全ドライブ</span><span class="dest-cnt">${state.photosTotal}</span>`;
  allBtn.onclick = async () => {
    state.viewRootId = "ALL_A";
    await refreshPhotos(true);
    renderAll();
  };
  zoneA.appendChild(allBtn);

  state.aRoots.forEach(r => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "dest-tab" + (state.viewRootId === r.id ? " active" : "");
    const online = r.online ? "" : " (OFF)";
    btn.title = `クリック: ${r.name}${online} を表示 / カードD&D: ${r.name} へA内移動（300px維持）`;
    btn.innerHTML = `<span>${esc(r.name)}${online}</span>`;
    btn.onclick = async () => {
      state.viewRootId = r.id;
      await refreshPhotos(true);
      renderAll();
    };
    btn.ondragover = (e) => {
      if (state.viewerOnly || !r.online) return;
      e.preventDefault();
      btn.classList.add("drag-over");
    };
    btn.ondragleave = () => btn.classList.remove("drag-over");
    btn.ondrop = async (e) => {
      e.preventDefault();
      btn.classList.remove("drag-over");
      state.isDragging = false;
      if (state.viewerOnly) return;
      if (!r.online) { showToast(`${r.name} はオフラインのため移動できません`); return; }
      await moveWithinA(r, extractDragIds(e));
    };
    zoneA.appendChild(btn);
  });
  row.appendChild(zoneA);

  // SEPARATOR
  const sep = document.createElement("span");
  sep.className = "zone-sep edit-only";
  row.appendChild(sep);

  // RIGHT ZONE: B promotion DROP / 1-CLICK SEND targets (NO view switch, NO C)
  const zoneB = document.createElement("div");
  zoneB.className = "bar-zone bar-zone-b edit-only";
  const lblB = document.createElement("span");
  lblB.className = "drv-label b-lbl";
  lblB.textContent = "Bへ昇格（D&D または 選択してクリック）:";
  zoneB.appendChild(lblB);

  const hasTargets = targetIds().length > 0;
  state.bRoots.forEach(r => {
    const bBtn = document.createElement("button");
    bBtn.type = "button";
    bBtn.className = "b-drop-btn" + (hasTargets ? "" : " is-idle");
    bBtn.title = `選択中またはドロップした写真を ${r.name} (1200px) へ昇格送信します（※B一覧への画面切替はしません）`;
    bBtn.innerHTML = `<span>↗ ${esc(r.name)}</span>`;
    bBtn.onclick = () => promoteToB(r, targetIds());
    bBtn.ondragover = (e) => {
      if (state.viewerOnly) return;
      e.preventDefault();
      bBtn.classList.add("drag-over");
    };
    bBtn.ondragleave = () => bBtn.classList.remove("drag-over");
    bBtn.ondrop = async (e) => {
      e.preventDefault();
      bBtn.classList.remove("drag-over");
      state.isDragging = false;
      if (state.viewerOnly) return;
      await promoteToB(r, extractDragIds(e));
    };
    zoneB.appendChild(bBtn);
  });
  if (state.bRoots.length === 0) {
    const none = document.createElement("span");
    none.className = "drv-label";
    none.textContent = "オンラインのBルートなし";
    zoneB.appendChild(none);
  }
  row.appendChild(zoneB);
}

/* ============ RENDER: GRID ============ */
function fmtCls(ext) {
  if (ext === "DNG") return "dng";
  if (ext === "TIFF") return "tiff";
  if (ext === "PNG") return "png";
  return "";
}

function renderGrid() {
  const grid = document.getElementById("indexGrid");
  grid.innerHTML = "";
  hideLoupe();

  document.getElementById("countStat").innerHTML =
    `表示 <strong>${state.photos.length}</strong> / ${state.photosTotal}`;

  const sentPill = document.getElementById("sentCountPill");
  sentPill.textContent = `B送信済 ${state.sentCount}`;
  sentPill.classList.toggle("show", state.sentCount > 0);

  document.body.classList.toggle("viewer-only", state.viewerOnly);
  document.getElementById("modeLabel").textContent = state.viewerOnly ? "VIEWER ONLY" : "EDIT";

  document.getElementById("formatFilter").classList.toggle("active", Boolean(state.format));
  document.getElementById("dateFrom").classList.toggle("active", Boolean(state.dateFrom));
  document.getElementById("dateTo").classList.toggle("active", Boolean(state.dateTo));
  document.getElementById("untaggedBtn").classList.toggle("active", state.untaggedOnly);
  document.getElementById("ffPlaceWrap").classList.toggle("has-val", Boolean(state.fPlace.trim()));
  document.getElementById("ffThemeWrap").classList.toggle("has-val", Boolean(state.fTheme.trim()));
  document.getElementById("ffSubjectWrap").classList.toggle("has-val", Boolean(state.fSubject.trim()));
  document.getElementById("ffOtherWrap").classList.toggle("has-val", Boolean(state.fOther.trim()));

  if (!state.photos.length) {
    grid.innerHTML = `<div class="empty-state">条件に一致する Aカテゴリ写真がありません。「A全ドライブ」タブまたは「条件クリア」を押してください。</div>`;
    document.getElementById("loadMoreBar").style.display = "none";
    return;
  }

  const hasCopied = Boolean(state.copiedTags && Object.values(state.copiedTags).some(v => v));
  const frag = document.createDocumentFragment();

  state.photos.forEach(p => {
    const sel = state.selectedIds.has(p.id);
    const foc = state.focusedId === p.id;
    const card = document.createElement("article");
    card.className = "idx-card" + (sel ? " selected" : "") + (foc ? " focused" : "");
    card.draggable = !state.viewerOnly;
    card.dataset.id = p.id;

    const f = aFieldsOf(p);
    const dateFull = (p.taken_at || "").slice(2, 16);
    const dateMob = (p.taken_at || "").slice(5, 10);
    const driveShort = (p.root_name || "").replace("Drive", "D");

    const line = (keyCls, keyTxt, val, hideMob) =>
      `<div class="tag-line${hideMob ? " hide-mobile" : ""}">` +
        `<span class="tag-key ${keyCls}">${keyTxt}</span>` +
        `<span class="tag-val${val ? "" : " empty"}">${val ? esc(val) : "—"}</span>` +
      `</div>`;

    card.innerHTML =
      `<div class="card-attr-top">` +
        `<div class="attr-head-row">` +
          `<div class="attr-head-left">` +
            `<span class="sel-box" title="複数選択"></span>` +
            `<span class="fmt-pill ${fmtCls(p.ext)}">${esc(p.ext)}</span>` +
            (isUntaggedA(p) ? `<span class="untagged-flag">未</span>` : "") +
          `</div>` +
          `<span class="date-mono">${esc(dateFull)}</span>` +
          `<span class="mobile-short-date">${esc(dateMob)}</span>` +
        `</div>` +
        `<div class="tag-rows-grid">` +
          line("place", "場", f.place, false) +
          line("theme", "テ", f.theme, false) +
          line("subject", "被", f.subject, true) +
          line("other", "他", f.other, true) +
        `</div>` +
      `</div>` +
      `<div class="card-thumb-box">` +
        `<img src="${thumbUrl(p)}" alt="${esc(p.filename)}" loading="lazy" decoding="async" />` +
        `<span class="card-res-corner">A·300</span>` +
        `<div class="card-quick-acts">` +
          `<button type="button" class="cq-btn" data-cq="copy" title="この写真の4項目タグをコピー">C</button>` +
          `<button type="button" class="cq-btn${hasCopied ? " paste-ready" : ""}" data-cq="paste" title="コピー中のタグをこの写真へ貼付">貼</button>` +
        `</div>` +
      `</div>` +
      `<div class="thumb-foot">` +
        `<span class="fn">${esc(p.filename)}</span>` +
        `<span class="drv">${esc(driveShort)}</span>` +
      `</div>`;

    card.addEventListener("mouseenter", () => {
      if (!canHover || state.isDragging) return;
      clearTimeout(loupeTimer);
      loupeTimer = setTimeout(() => showLoupeForCard(card, p), 90);
    });
    card.addEventListener("mouseleave", hideLoupe);

    card.addEventListener("dragstart", (e) => {
      if (state.viewerOnly) { e.preventDefault(); return; }
      state.isDragging = true;
      hideLoupe();
      card.classList.add("dragging");
      const dragIds = state.selectedIds.has(p.id) ? [...state.selectedIds] : [p.id];
      if (!state.selectedIds.has(p.id)) {
        state.selectedIds = new Set([p.id]);
        state.focusedId = p.id;
      }
      e.dataTransfer.setData("text/plain", dragIds.join(","));
      e.dataTransfer.effectAllowed = "move";
    });
    card.addEventListener("dragend", () => {
      state.isDragging = false;
      card.classList.remove("dragging");
      document.querySelectorAll(".drag-over").forEach(el => el.classList.remove("drag-over"));
    });

    card.querySelector('[data-cq="copy"]').onclick = (e) => {
      e.stopPropagation();
      state.focusedId = p.id;
      if (!state.selectedIds.has(p.id)) state.selectedIds = new Set([p.id]);
      copyTags(p.id);
    };
    card.querySelector('[data-cq="paste"]').onclick = async (e) => {
      e.stopPropagation();
      if (!state.copiedTags) {
        showToast("先にコピー元の写真で「C」を押してタグをコピーしてください");
        return;
      }
      const targets = state.selectedIds.has(p.id) ? [...state.selectedIds] : [p.id];
      await pasteTags("merge", targets);
    };

    card.querySelector(".sel-box").onclick = (e) => {
      e.stopPropagation();
      if (state.viewerOnly) return;
      if (state.selectedIds.has(p.id)) state.selectedIds.delete(p.id);
      else state.selectedIds.add(p.id);
      state.focusedId = p.id;
      state.lastClickedId = p.id;
      renderAll();
    };

    card.onclick = (e) => {
      if (e.shiftKey && state.lastClickedId !== null && !state.viewerOnly) {
        const iA = state.photos.findIndex(x => x.id === state.lastClickedId);
        const iB = state.photos.findIndex(x => x.id === p.id);
        if (iA !== -1 && iB !== -1) {
          for (let j = Math.min(iA, iB); j <= Math.max(iA, iB); j++) state.selectedIds.add(state.photos[j].id);
        } else {
          state.selectedIds.add(p.id);
        }
      } else if ((e.metaKey || e.ctrlKey) && !state.viewerOnly) {
        if (state.selectedIds.has(p.id)) state.selectedIds.delete(p.id);
        else state.selectedIds.add(p.id);
      } else {
        state.selectedIds = new Set([p.id]);
      }
      state.focusedId = p.id;
      state.lastClickedId = p.id;
      renderAll();
    };

    card.ondblclick = () => {
      state.focusedId = p.id;
      if (!state.selectedIds.has(p.id)) state.selectedIds = new Set([p.id]);
      openLightbox();
    };

    frag.appendChild(card);
  });

  grid.appendChild(frag);

  const hasMore = state.photos.length < state.photosTotal;
  const bar = document.getElementById("loadMoreBar");
  bar.style.display = hasMore ? "flex" : "none";
  if (hasMore) {
    document.getElementById("loadMoreBtn").textContent =
      `もっと読む (${state.photos.length.toLocaleString()} / ${state.photosTotal.toLocaleString()} 件表示中)`;
  }
}

/* ============ RENDER: DOCK ============ */
function renderDock() {
  const cnt = targetIds().length;
  const ct = state.copiedTags;
  const hasCopied = Boolean(ct && Object.values(ct).some(v => v));

  document.getElementById("selBadge").textContent = `選択 ${cnt}枚`;
  document.getElementById("clearSelBtn").disabled = cnt === 0;
  document.getElementById("loadFocusedBtn").disabled = firstTargetId() === null;
  document.getElementById("applyTagBtn").disabled = cnt === 0;
  document.getElementById("copyBtn").disabled = firstTargetId() === null;
  document.getElementById("pasteMergeBtn").disabled = cnt === 0 || !hasCopied;
  document.getElementById("pasteReplaceBtn").disabled = cnt === 0 || !hasCopied;
  document.getElementById("moveDriveBtn").disabled = cnt === 0;

  const undoBtn = document.getElementById("undoBtn");
  undoBtn.disabled = !state.lastUndo;
  undoBtn.title = state.lastUndo
    ? `元に戻す: ${state.lastUndo.label}（タグ編集のみ・移動は対象外）`
    : "戻せる操作はありません（Undo対象はタグ編集・コピペのみ）";

  const cb = document.getElementById("copiedBox");
  cb.classList.toggle("has-data", hasCopied);
  if (hasCopied) {
    let html = `<span style="color:var(--accent-gold); font-family:var(--font-mono); font-weight:700;">コピー中:</span>`;
    if (ct.place) html += `<span class="ltag place">場:${esc(ct.place)}</span>`;
    if (ct.theme) html += `<span class="ltag theme">テ:${esc(ct.theme)}</span>`;
    if (ct.subject) html += `<span class="ltag subject">被:${esc(ct.subject)}</span>`;
    if (ct.other) html += `<span class="ltag other">他:${esc(ct.other)}</span>`;
    html += `<button type="button" class="tb-btn" id="clearCopiedBtn" style="padding:0 4px; font-size:9.5px;">×</button>`;
    cb.innerHTML = html;
    document.getElementById("clearCopiedBtn").onclick = () => {
      state.copiedTags = null;
      renderAll();
    };
  } else {
    cb.textContent = "コピー中: なし";
  }

  populateBSelectors();
}

function populateBSelectors() {
  // Bottom dock direct 1-click B buttons (NO native disabled — D&D must keep working)
  const cluster = document.getElementById("dockBPromoteCluster");
  cluster.innerHTML = `<span class="dock-group-label b-lbl">Bへ昇格:</span>`;
  const hasTargets = targetIds().length > 0;
  state.bRoots.forEach(r => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "dock-btn cyan" + (hasTargets ? "" : " is-idle");
    btn.textContent = `↗ ${r.name}`;
    btn.title = `選択中の写真を ${r.name} (1200px) へ昇格送信`;
    btn.onclick = () => promoteToB(r, targetIds());
    cluster.appendChild(btn);
  });
  if (state.bRoots.length === 0) {
    const none = document.createElement("span");
    none.className = "dock-group-label";
    none.textContent = "オンラインのBルートなし";
    cluster.appendChild(none);
  }

  // Lightbox B target select
  const lbSel = document.getElementById("lbPromoteBSelect");
  const prev = lbSel.value;
  lbSel.innerHTML = state.bRoots
    .map(r => `<option value="${r.id}">→ ${esc(r.name)} (1200px)</option>`)
    .join("");
  if (prev) lbSel.value = prev;
}

function renderAll() {
  renderDriveTabs();
  renderGrid();
  renderDock();
}

/* ============ HOVER 4x LOUPE ============ */
const canHover = window.matchMedia && window.matchMedia("(hover: hover) and (pointer: fine)").matches;
const loupeEl = document.getElementById("hoverLoupe");
let loupeTimer = null;

function hideLoupe() {
  clearTimeout(loupeTimer);
  loupeEl.classList.remove("visible");
}

function showLoupeForCard(cardEl, p) {
  if (!canHover || state.isDragging) return;
  if (document.getElementById("lightbox").classList.contains("open")) return;
  if (document.getElementById("helpModal").classList.contains("open")) return;

  const rect = cardEl.getBoundingClientRect();
  const popW = Math.round(Math.min(390, Math.max(300, rect.width * 2.15)));
  loupeEl.style.width = popW + "px";

  const f = aFieldsOf(p);
  document.getElementById("loupeFn").textContent = p.filename;
  document.getElementById("loupeDate").textContent = p.taken_at || "";
  document.getElementById("loupeImg").src = thumbUrl(p);
  document.getElementById("loupeExif").textContent =
    [p.ext, p.camera, p.lens, p.focal ? `${p.focal}mm` : "", p.aperture, p.shutter, p.iso ? `ISO${p.iso}` : "", p.root_name]
      .filter(Boolean).join(" · ");

  const tWrap = document.getElementById("loupeTags");
  if (isUntaggedA(p)) {
    tWrap.innerHTML = `<span class="ltag" style="background:var(--accent-amber-dim); color:var(--accent-amber);">未タグ</span>`;
  } else {
    let html = "";
    if (f.place) html += `<span class="ltag place">場: ${esc(f.place)}</span>`;
    if (f.theme) html += `<span class="ltag theme">テ: ${esc(f.theme)}</span>`;
    if (f.subject) html += `<span class="ltag subject">被: ${esc(f.subject)}</span>`;
    if (f.other) html += `<span class="ltag other">他: ${esc(f.other)}</span>`;
    tWrap.innerHTML = html;
  }

  loupeEl.classList.add("visible");
  const popH = loupeEl.offsetHeight || Math.round(popW * 0.72 + 70);
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const gap = 10;

  let left = rect.right + gap;
  if (left + popW > vw - 8) left = rect.left - popW - gap;
  if (left < 8) left = Math.max(8, Math.min(vw - popW - 8, rect.left + rect.width / 2 - popW / 2));

  let top = rect.top + rect.height / 2 - popH / 2;
  if (top + popH > vh - 120) top = vh - popH - 120;
  if (top < 12) top = 12;

  loupeEl.style.left = Math.round(left) + "px";
  loupeEl.style.top = Math.round(top) + "px";
}

/* ============ TAG OPERATIONS (batch_tags with Undo) ============ */
function clearEditInputs() {
  ["inPlace", "inTheme", "inSubject", "inOther"].forEach(id => {
    const el = document.getElementById(id);
    el.value = "";
    el.placeholder = el.dataset.origPh || el.placeholder;
    state.clearFlags[id] = false;
    const cb = document.querySelector(`[data-clear="${id}"]`);
    if (cb) cb.classList.remove("armed");
  });
}

async function applyFreeTags() {
  const ids = targetIds();
  if (state.viewerOnly) return;
  if (!ids.length) {
    showToast("タグを適用する写真を選択してください");
    return;
  }

  const vPlace = document.getElementById("inPlace").value.trim();
  const vTheme = document.getElementById("inTheme").value.trim();
  const vSubject = document.getElementById("inSubject").value.trim();
  const vOther = document.getElementById("inOther").value.trim();

  const fields = {};
  let hasOp = false;
  const spec = [
    ["place", vPlace, state.clearFlags.inPlace],
    ["theme", vTheme, state.clearFlags.inTheme],
    ["subject", vSubject, state.clearFlags.inSubject],
    ["other", vOther, state.clearFlags.inOther]
  ];
  spec.forEach(([key, val, clearArmed]) => {
    if (val !== "") { fields[key] = val; hasOp = true; }
    else if (clearArmed) { fields[key] = ""; hasOp = true; }
  });

  if (!hasOp) {
    showToast("下欄に「場所／テーマ／被写体／その他」の文字を入力してください");
    return;
  }

  try {
    const res = await api("/api/archive/batch_tags", {
      method: "POST",
      body: JSON.stringify({ photo_ids: ids, mode: "merge", fields })
    });
    state.lastUndo = { restoreMap: res.previous_tags, label: `タグ一括適用 (${res.updated_count}枚)` };
    clearEditInputs();
    await refreshPhotos(false);
    renderAll();
    showToast(`${res.updated_count}枚へ #A/ タグを適用しました [⌘Zで戻せます]`);
  } catch (e) {
    showToast("タグ適用エラー: " + e.message);
  }
}

async function loadFocusedTagsToInputs() {
  const id = firstTargetId();
  if (id === null) return;
  const p = state.photos.find(x => x.id === id);
  if (!p) return;
  clearEditInputs();
  const f = aFieldsOf(p);
  document.getElementById("inPlace").value = f.place;
  document.getElementById("inTheme").value = f.theme;
  document.getElementById("inSubject").value = f.subject;
  document.getElementById("inOther").value = f.other;
  showToast(`${p.filename} のタグを下欄へ読み込みました`);
}

function copyTags(explicitId) {
  const id = (typeof explicitId === "number") ? explicitId : firstTargetId();
  const p = (id !== null) ? state.photos.find(x => x.id === id) : null;
  if (!p) return;
  if (isUntaggedA(p)) {
    showToast(`${p.filename} にはタグがありません`);
    return;
  }
  state.copiedTags = aFieldsOf(p);
  renderAll();
  const f = state.copiedTags;
  const joined = [
    f.place ? A_PREFIXES.place + f.place : "",
    f.theme ? A_PREFIXES.theme + f.theme : "",
    f.subject ? A_PREFIXES.subject + f.subject : "",
    f.other ? A_PREFIXES.other + f.other : ""
  ].filter(Boolean).join(" / ");
  showToast(`コピー済: ${joined}`);
}

async function pasteTags(mode, explicitIds) {
  const ids = explicitIds || targetIds();
  const ct = state.copiedTags;
  if (!ids.length || !ct || state.viewerOnly) return;

  const fields = {};
  if (mode === "replace") {
    fields.place = ct.place || "";
    fields.theme = ct.theme || "";
    fields.subject = ct.subject || "";
    fields.other = ct.other || "";
  } else {
    if (ct.place) fields.place = ct.place;
    if (ct.theme) fields.theme = ct.theme;
    if (ct.subject) fields.subject = ct.subject;
    if (ct.other) fields.other = ct.other;
  }

  try {
    const res = await api("/api/archive/batch_tags", {
      method: "POST",
      body: JSON.stringify({ photo_ids: ids, mode: "merge", fields })
    });
    state.lastUndo = { restoreMap: res.previous_tags, label: `タグ${mode === "replace" ? "上書き" : "追記"} (${res.updated_count}枚)` };
    await refreshPhotos(false);
    renderAll();
    showToast(`${res.updated_count}枚へ${mode === "replace" ? "完全上書き" : "スマート追記"}しました [⌘Zで戻せます]`);
  } catch (e) {
    showToast("タグ貼付エラー: " + e.message);
  }
}

async function undoLast() {
  if (!state.lastUndo || state.viewerOnly) return;
  try {
    const res = await api("/api/archive/batch_tags", {
      method: "POST",
      body: JSON.stringify({
        photo_ids: Object.keys(state.lastUndo.restoreMap).map(Number),
        mode: "restore",
        restore_map: state.lastUndo.restoreMap
      })
    });
    showToast(`元に戻しました: ${state.lastUndo.label} (${res.updated_count}枚)`);
    state.lastUndo = null;
    await refreshPhotos(false);
    renderAll();
  } catch (e) {
    showToast("Undo エラー: " + e.message);
  }
}

/* ============ FILE MOVES (NOT undoable) ============ */
async function moveWithinA(destRoot, explicitIds) {
  const ids = explicitIds || targetIds();
  if (!ids.length || state.viewerOnly) return;
  const toMove = ids.filter(id => {
    const p = state.photos.find(x => x.id === id);
    return p && p.root_id !== destRoot.id;
  });
  if (!toMove.length) {
    showToast(`選択中の写真はすでに ${destRoot.name} にあります`);
    return;
  }
  try {
    const res = await api("/api/transfer/move", {
      method: "POST",
      body: JSON.stringify({ photo_ids: toMove, target_folder: destRoot.path })
    });
    if (res.errors && res.errors.length > 0) {
      showToast(`移動失敗 ${res.errors.length}件: ${res.errors[0].error}`);
    } else {
      showToast(`${res.moved_count}枚を ${destRoot.name} へ移動（300px・#A/タグ維持 / 移動はUndo対象外）`);
    }
    state.selectedIds.clear();
    await refreshRoots();
    await refreshPhotos(true);
    renderAll();
  } catch (e) {
    showToast("A内移動エラー: " + e.message);
  }
}

async function promoteToB(destRoot, explicitIds) {
  const ids = explicitIds || targetIds();
  if (!ids.length || state.viewerOnly) return;
  const valid = ids.filter(id => state.photos.some(x => x.id === id));
  if (!valid.length) {
    showToast("昇格対象の A 写真を選択してください");
    return;
  }
  if (valid.length > 1) {
    if (!confirm(`${valid.length}枚を ${destRoot.name} (1200px) へ昇格送信しますか？\n（実ファイル移動のため Undo 対象外です）`)) return;
  }
  try {
    const res = await api("/api/transfer/move", {
      method: "POST",
      body: JSON.stringify({ photo_ids: valid, target_folder: destRoot.path })
    });
    if (res.errors && res.errors.length > 0) {
      showToast(`昇格失敗 ${res.errors.length}件: ${res.errors[0].error}`);
    } else {
      state.sentCount += res.moved_count;
      const p0 = state.photos.find(x => x.id === valid[0]);
      const f0 = p0 ? aFieldsOf(p0) : null;
      const tagNote = f0 && (f0.place || f0.theme) ? `引継: ${[f0.place, f0.theme].filter(Boolean).join(", ")}` : "旧タグなし";
      showToast(`${res.moved_count}枚を ${destRoot.name} (1200px) へ昇格送信（FROM A / ${tagNote} / メイン画面で確認可）`);
    }
    document.getElementById("lightbox").classList.remove("open");
    state.selectedIds.clear();
    await refreshRoots();
    await refreshPhotos(true);
    renderAll();
  } catch (e) {
    showToast("B昇格エラー: " + e.message);
  }
}

/* ============ LIGHTBOX ============ */
function openLightbox() {
  hideLoupe();
  if (!state.photos.length) return;
  const idx = Math.max(0, state.photos.findIndex(x => x.id === state.focusedId));
  const p = state.photos[idx];
  state.focusedId = p.id;
  state.lbFullRes = false;

  const img = document.getElementById("lbImg");
  img.src = thumbUrl(p);
  img.classList.add("soft-300");

  const badge = document.getElementById("lbBadge");
  badge.classList.remove("full");
  badge.textContent = "A·300px キャッシュ（ピント確認は「100% 原寸確認」）";
  document.getElementById("lbFullBtn").textContent = "🔍 100% 原寸確認";

  document.getElementById("lbCounter").textContent = `${idx + 1} / ${state.photos.length}`;
  document.getElementById("lbTitle").textContent = `${p.filename}  [${p.root_name || ""}]`;
  document.getElementById("lbExif").textContent =
    [p.ext, p.taken_at, p.camera, p.lens, p.focal ? `${p.focal}mm` : "", p.aperture, p.shutter, p.iso ? `ISO${p.iso}` : "", p.width && p.height ? `${p.width}×${p.height}` : ""]
      .filter(Boolean).join(" | ");

  const f = aFieldsOf(p);
  let tHtml = "";
  if (isUntaggedA(p)) {
    tHtml = `<span class="ltag" style="background:var(--accent-amber-dim); color:var(--accent-amber);">未タグ</span>`;
  } else {
    if (f.place) tHtml += `<span class="ltag place">場: ${esc(f.place)}</span>`;
    if (f.theme) tHtml += `<span class="ltag theme">テ: ${esc(f.theme)}</span>`;
    if (f.subject) tHtml += `<span class="ltag subject">被: ${esc(f.subject)}</span>`;
    if (f.other) tHtml += `<span class="ltag other">他: ${esc(f.other)}</span>`;
  }
  document.getElementById("lbTags").innerHTML = tHtml;
  populateBSelectors();
  document.getElementById("lightbox").classList.add("open");
}

function stepFocus(delta) {
  if (!state.photos.length) return;
  const idx = state.photos.findIndex(p => p.id === state.focusedId);
  const nIdx = (idx === -1 ? 0 : idx + delta + state.photos.length) % state.photos.length;
  state.focusedId = state.photos[nIdx].id;
  state.selectedIds = new Set([state.focusedId]);
  renderAll();
  if (document.getElementById("lightbox").classList.contains("open")) openLightbox();
}

/* ============ EVENT BINDINGS ============ */
["inPlace", "inTheme", "inSubject", "inOther"].forEach(id => {
  const el = document.getElementById(id);
  el.dataset.origPh = el.placeholder;
  el.addEventListener("input", () => {
    if (el.value.trim()) {
      state.clearFlags[id] = false;
      el.placeholder = el.dataset.origPh;
      const cb = document.querySelector(`[data-clear="${id}"]`);
      if (cb) cb.classList.remove("armed");
    }
  });
  el.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); applyFreeTags(); }
  });
});

document.querySelectorAll("[data-clear]").forEach(btn => {
  btn.onclick = () => {
    const id = btn.dataset.clear;
    const el = document.getElementById(id);
    el.value = "";
    state.clearFlags[id] = !state.clearFlags[id];
    btn.classList.toggle("armed", state.clearFlags[id]);
    el.placeholder = state.clearFlags[id] ? "【空欄で消去】" : el.dataset.origPh;
    showToast(state.clearFlags[id] ? "「タグ適用」時にこの項目を空欄へ消去します" : "消去指定を解除しました");
  };
});

function bindFilterInput(id, key) {
  document.getElementById(id).oninput = (e) => {
    state[key] = e.target.value;
    clearTimeout(state.filterTimer);
    state.filterTimer = setTimeout(async () => {
      await refreshPhotos(true);
      renderAll();
    }, 240);
  };
}
bindFilterInput("qInput", "q");
bindFilterInput("fPlace", "fPlace");
bindFilterInput("fTheme", "fTheme");
bindFilterInput("fSubject", "fSubject");
bindFilterInput("fOther", "fOther");

document.getElementById("clearQBtn").onclick = async () => {
  state.q = "";
  document.getElementById("qInput").value = "";
  await refreshPhotos(true);
  renderAll();
};
document.getElementById("formatFilter").onchange = async (e) => {
  state.format = e.target.value;
  await refreshPhotos(true);
  renderAll();
};
document.getElementById("dateFrom").onchange = async (e) => {
  state.dateFrom = e.target.value;
  await refreshPhotos(true);
  renderAll();
};
document.getElementById("dateTo").onchange = async (e) => {
  state.dateTo = e.target.value;
  await refreshPhotos(true);
  renderAll();
};
document.getElementById("sortSelect").onchange = async (e) => {
  state.sort = e.target.value;
  await refreshPhotos(true);
  renderAll();
};
document.getElementById("untaggedBtn").onclick = async () => {
  state.untaggedOnly = !state.untaggedOnly;
  await refreshPhotos(true);
  renderAll();
};
document.getElementById("selectAllBtn").onclick = () => {
  // 現在画面に読み込み済みの表示分のみを選択（全件ではない）
  state.photos.forEach(p => state.selectedIds.add(p.id));
  renderAll();
  showToast(`表示中 ${state.photos.length}枚を選択しました`);
};
document.getElementById("resetFilterBtn").onclick = async () => {
  state.q = ""; state.format = ""; state.dateFrom = ""; state.dateTo = "";
  state.fPlace = ""; state.fTheme = ""; state.fSubject = ""; state.fOther = "";
  state.untaggedOnly = false;
  ["qInput", "formatFilter", "dateFrom", "dateTo", "fPlace", "fTheme", "fSubject", "fOther"].forEach(id => {
    document.getElementById(id).value = "";
  });
  await refreshPhotos(true);
  renderAll();
};

document.getElementById("modeBtn").onclick = () => {
  if (state.serverReadOnly) {
    showToast("リモート/Android接続中のため閲覧専用ロックは解除できません");
    return;
  }
  state.viewerOnly = !state.viewerOnly;
  renderAll();
  showToast(state.viewerOnly ? "VIEWER ONLY（閲覧専用ロック・B昇格も非表示）" : "EDIT モードに復帰");
};

document.getElementById("dockCollapseBtn").onclick = function () {
  const col = document.getElementById("actionDock").classList.toggle("mobile-collapsed");
  this.textContent = col ? "タグ欄 ▴" : "タグ欄 ▾";
};

document.getElementById("clearSelBtn").onclick = () => { state.selectedIds.clear(); renderAll(); };
document.getElementById("loadFocusedBtn").onclick = loadFocusedTagsToInputs;
document.getElementById("applyTagBtn").onclick = applyFreeTags;
document.getElementById("copyBtn").onclick = () => copyTags();
document.getElementById("pasteMergeBtn").onclick = () => pasteTags("merge");
document.getElementById("pasteReplaceBtn").onclick = () => pasteTags("replace");
document.getElementById("undoBtn").onclick = undoLast;
document.getElementById("moveDriveBtn").onclick = () => {
  const rid = parseInt(document.getElementById("moveDriveSelect").value, 10);
  const r = state.aRoots.find(x => x.id === rid);
  if (!r) return;
  if (!r.online) { showToast(`${r.name} はオフラインのため移動できません`); return; }
  moveWithinA(r, targetIds());
};
document.getElementById("loadMoreBtn").onclick = async () => {
  state.offset += state.limit;
  await refreshPhotos(false);
  renderAll();
};

// Lightbox
document.getElementById("lbCloseBtn").onclick = () => document.getElementById("lightbox").classList.remove("open");
document.getElementById("lbPrevBtn").onclick = () => stepFocus(-1);
document.getElementById("lbNextBtn").onclick = () => stepFocus(1);
document.getElementById("lbFinderBtn").onclick = async () => {
  const p = state.photos.find(x => x.id === state.focusedId);
  if (!p) return;
  try {
    const res = await api("/api/handoff", {
      method: "POST",
      body: JSON.stringify({ photo_id: p.id, target: "finder" })
    });
    showToast(res.message || "Finderで表示しました");
  } catch (e) {
    showToast(e.message);
  }
};
document.getElementById("lbFullBtn").onclick = () => {
  const p = state.photos.find(x => x.id === state.focusedId);
  if (!p) return;
  const img = document.getElementById("lbImg");
  const badge = document.getElementById("lbBadge");
  state.lbFullRes = !state.lbFullRes;
  if (state.lbFullRes) {
    img.src = `/api/photos/${p.id}/full`;
    img.classList.remove("soft-300");
    badge.classList.add("full");
    badge.textContent = "100% 原寸確認中（オンデマンド展開）";
    document.getElementById("lbFullBtn").textContent = "📐 A·300pxに戻す";
  } else {
    img.src = thumbUrl(p);
    img.classList.add("soft-300");
    badge.classList.remove("full");
    badge.textContent = "A·300px キャッシュ（ピント確認は「100% 原寸確認」）";
    document.getElementById("lbFullBtn").textContent = "🔍 100% 原寸確認";
  }
};
document.getElementById("lbPromoteBBtn").onclick = () => {
  const rid = parseInt(document.getElementById("lbPromoteBSelect").value, 10);
  const r = state.bRoots.find(x => x.id === rid);
  if (r && state.focusedId !== null) promoteToB(r, [state.focusedId]);
};

document.getElementById("helpBtn").onclick = () => { hideLoupe(); document.getElementById("helpModal").classList.add("open"); };
document.getElementById("closeHelpBtn").onclick = () => document.getElementById("helpModal").classList.remove("open");
document.getElementById("gridScroll").addEventListener("scroll", hideLoupe, { passive: true });

// Keyboard shortcuts
window.addEventListener("keydown", (e) => {
  const tag = document.activeElement ? document.activeElement.tagName : "";
  const typing = (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT");

  if (e.key === "Escape") {
    if (document.getElementById("lightbox").classList.contains("open")) { document.getElementById("lightbox").classList.remove("open"); return; }
    if (document.getElementById("helpModal").classList.contains("open")) { document.getElementById("helpModal").classList.remove("open"); return; }
    if (state.selectedIds.size > 0) { state.selectedIds.clear(); renderAll(); }
    return;
  }
  if (typing) return;

  const kl = e.key.toLowerCase();
  if (e.key === "/") { e.preventDefault(); document.getElementById("qInput").focus(); }
  else if (e.key === "?") { document.getElementById("helpModal").classList.toggle("open"); }
  else if (e.key === " ") {
    e.preventDefault();
    const lb = document.getElementById("lightbox");
    if (lb.classList.contains("open")) lb.classList.remove("open");
    else openLightbox();
  }
  else if (e.key === "ArrowRight") { e.preventDefault(); stepFocus(1); }
  else if (e.key === "ArrowLeft") { e.preventDefault(); stepFocus(-1); }
  else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    const g = document.getElementById("indexGrid");
    const cols = Math.max(1, getComputedStyle(g).gridTemplateColumns.trim().split(/\s+/).length);
    stepFocus(e.key === "ArrowDown" ? cols : -cols);
  }
  else if ((e.metaKey || e.ctrlKey) && kl === "a" && !state.viewerOnly) {
    e.preventDefault();
    state.photos.forEach(p => state.selectedIds.add(p.id));
    renderAll();
    showToast(`表示中 ${state.selectedIds.size}枚を選択しました`);
  }
  else if ((e.metaKey || e.ctrlKey) && kl === "z" && !state.viewerOnly) {
    if (state.lastUndo) { e.preventDefault(); undoLast(); }
  }
  else if (!e.metaKey && !e.ctrlKey && !state.viewerOnly && kl === "c") copyTags();
  else if (!e.metaKey && !e.ctrlKey && !state.viewerOnly && kl === "v") pasteTags(e.shiftKey ? "replace" : "merge");
});

boot();
