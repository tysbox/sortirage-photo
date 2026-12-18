/* =====================================================================
   SORTRIAGE — Frontend Application Client (FastAPI + SQLite Live API)
   ===================================================================== */

const state = {
  serverReadOnly: false,
  viewerOnly: false,
  roots: [],
  taxonomy: [],
  facets: { total: 0, unlabeled: 0, cameras: [], extensions: [], tags: {} },
  photos: [],
  photosTotal: 0,
  limit: 120,
  offset: 0,
  selectedPhotoId: null,
  selectedPhotoDetail: null,
  folders: [],
  activeFolderPath: "",
  folderPhotos: [],
  checkedPhotoIds: [],
  stacks: [],
  viewMode: "grid", // "grid" | "board"
  showLeftPane: true,
  showRightPane: true,
  treeEditing: false,
  searchQuery: "",
  statusFilter: "all",
  cameraFilter: "",
  selectedExts: [],
  selectedTiers: [],
  migratedOnly: false,
  selectedTags: [],
  tagLogic: "AND",
  sortBy: "date_desc",
  gridSize: "m",
  otherOpenCats: {},
  transferLogs: ["[READY] Vault Roots を登録すると実フォルダ間移動が使えます。"],
  scanTimer: null,
  memoSaveTimer: null,
  lightboxFullRes: false,
  // Multi-select & tag batch (independent from board's checkedPhotoIds)
  selectedPhotoIds: new Set(),
  lastClickedPhotoId: null,
  copiedTags: JSON.parse(localStorage.getItem("sortriage_copied_tags") || "[]"),
  lastBatchUndo: null,
  cacheStatusTimer: null
};

// PWA Service Worker Registration
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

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
  el._timer = setTimeout(() => el.classList.remove("show"), 2600);
}

function thumbUrl(photo) {
  // photo オブジェクトを受け取り、cached_edge を ?v= に付与してブラウザキャッシュを回避する
  // （移動・ティア変更直後に古い解像度の画像が残らないようにする）
  const id = typeof photo === "object" && photo !== null ? photo.id : photo;
  const v = typeof photo === "object" && photo !== null ? (photo.cached_edge || 0) : 0;
  // モバイル閲覧時はサーバー側オンデマンド縮小 (?w=420) で通信量節約
  const isMobile = window.innerWidth <= 920 || state.viewerOnly;
  return isMobile
    ? `/api/photos/${id}/preview?w=420&v=${v}`
    : `/api/photos/${id}/preview?v=${v}`;
}

function previewUrl(photo) {
  const id = typeof photo === "object" && photo !== null ? photo.id : photo;
  const v = typeof photo === "object" && photo !== null ? (photo.cached_edge || 0) : 0;
  return `/api/photos/${id}/preview?v=${v}`;
}

function tierBadgeInfo(p) {
  const tier = p.root_tier || "B";
  const edge = p.cached_edge || 0;
  return { tier, edge, label: edge > 0 ? `${tier}·${edge}` : tier };
}

/* =====================================================================
   1. REAL RGB / LUM HISTOGRAM COMPUTATION FROM LOADED WEBP IMAGE
   ===================================================================== */
function drawLiveHistogramFromImg(imgEl, canvasEl) {
  if (!imgEl || !canvasEl || !imgEl.naturalWidth) return;
  try {
    const sw = 180;
    const sh = Math.max(1, Math.round((imgEl.naturalHeight / imgEl.naturalWidth) * sw));
    const tmp = document.createElement("canvas");
    tmp.width = sw;
    tmp.height = sh;
    const tctx = tmp.getContext("2d", { willReadFrequently: true });
    tctx.drawImage(imgEl, 0, 0, sw, sh);
    const data = tctx.getImageData(0, 0, sw, sh).data;

    const bins = 64;
    const rB = new Uint32Array(bins);
    const gB = new Uint32Array(bins);
    const bB = new Uint32Array(bins);

    for (let i = 0; i < data.length; i += 4) {
      rB[data[i] >> 2]++;
      gB[data[i + 1] >> 2]++;
      bB[data[i + 2] >> 2]++;
    }

    let maxVal = 1;
    for (let i = 1; i < bins - 1; i++) {
      if (rB[i] > maxVal) maxVal = rB[i];
      if (gB[i] > maxVal) maxVal = gB[i];
      if (bB[i] > maxVal) maxVal = bB[i];
    }

    const ctx = canvasEl.getContext("2d");
    const w = canvasEl.width;
    const h = canvasEl.height;
    ctx.clearRect(0, 0, w, h);

    const drawCurve = (arr, fill, stroke) => {
      ctx.beginPath();
      ctx.moveTo(0, h);
      for (let i = 0; i < bins; i++) {
        const x = (i / (bins - 1)) * w;
        const norm = Math.min(1, arr[i] / (maxVal * 0.9));
        ctx.lineTo(x, h - norm * (h - 2));
      }
      ctx.lineTo(w, h);
      ctx.closePath();
      ctx.fillStyle = fill;
      ctx.fill();
      ctx.strokeStyle = stroke;
      ctx.lineWidth = 1;
      ctx.stroke();
    };

    ctx.globalCompositeOperation = "screen";
    drawCurve(rB, "rgba(242, 123, 140, 0.35)", "rgba(242, 123, 140, 0.85)");
    drawCurve(gB, "rgba(77, 216, 164, 0.35)", "rgba(77, 216, 164, 0.85)");
    drawCurve(bB, "rgba(103, 201, 242, 0.35)", "rgba(103, 201, 242, 0.85)");
    ctx.globalCompositeOperation = "source-over";
  } catch (_) {}
}

/* =====================================================================
   2. DATA FETCHERS (SYNC WITH FASTAPI / SQLITE)
   ===================================================================== */
async function boot() {
  try {
    const status = await api("/api/status");
    state.serverReadOnly = !!status.server_read_only;
    if (state.serverReadOnly) state.viewerOnly = true;
    updateVaultBadge(status);

    await Promise.all([refreshRoots(), refreshTaxonomy(), refreshFacets()]);
    await refreshPhotos(true);
    if (!state.viewerOnly && !state.serverReadOnly) {
      connectLifecycleWebSocket();
    }
    if (status.scan && status.scan.scanning) {
      startScanPolling();
    }
  } catch (e) {
    showToast("サーバー接続エラー: " + e.message);
  }
}

function updateVaultBadge(status) {
  const badge = document.getElementById("vaultStatusBadge");
  if (status.scan && status.scan.scanning) {
    badge.classList.add("scanning");
    badge.textContent = `SCANNING: ${status.scan.processed}/${status.scan.total_found || "?"}`;
  } else {
    badge.classList.remove("scanning");
    badge.textContent = `VAULTS: ${status.roots_online}/${status.roots_total} ONLINE`;
  }
}

async function refreshRoots() {
  const data = await api("/api/roots");
  state.roots = data.roots || [];
  renderRootsPanel();
  const online = state.roots.filter(r => r.online).length;
  const badge = document.getElementById("vaultStatusBadge");
  if (!badge.classList.contains("scanning")) {
    badge.textContent = `VAULTS: ${online}/${state.roots.length} ONLINE`;
  }
}

async function refreshTaxonomy() {
  const data = await api("/api/taxonomy");
  state.taxonomy = data.taxonomy || [];
  renderSortriageTree();
}

async function refreshFacets() {
  // メイン画面（/）は B・C のみ表示（A の写真・件数・集計は /archive 専用）
  state.facets = await api("/api/facets?tiers=B,C");
  renderHeaderMetrics();
  renderFormatChips();
  renderTierChips();
  renderCameraMeters();
  renderSortriageTree();
}

async function refreshPhotos(resetOffset = true) {
  if (resetOffset) {
    state.offset = 0;
  }
  const params = new URLSearchParams();
  if (state.searchQuery.trim()) params.set("q", state.searchQuery.trim());
  if (state.statusFilter !== "all") params.set("status", state.statusFilter);
  if (state.cameraFilter) params.set("camera", state.cameraFilter);
  if (state.selectedExts.length > 0) params.set("exts", state.selectedExts.join(","));
  // メイン画面は常に B・C のみ（A は /archive 専用）。選択ティアは B/C 内での絞り込み。
  const tierScope = ["B", "C", ...state.selectedTiers.filter(t => t !== "B" && t !== "C")];
  params.set("tiers", tierScope.join(","));
  if (state.migratedOnly) params.set("migrated_from", "A");
  if (state.selectedTags.length > 0) {
    params.set("tags", state.selectedTags.join("||"));
    params.set("tag_logic", state.tagLogic);
  }
  params.set("sort", state.sortBy);
  params.set("limit", String(state.limit));
  params.set("offset", String(state.offset));

  const res = await api("/api/photos?" + params.toString());
  state.photosTotal = res.total;
  if (resetOffset) {
    state.photos = res.items;
  } else {
    state.photos = state.photos.concat(res.items);
  }

  if (state.photos.length > 0) {
    const stillExists = state.photos.find(p => p.id === state.selectedPhotoId);
    if (!stillExists) {
      state.selectedPhotoId = state.photos[0].id;
      state.selectedPhotoDetail = state.photos[0];
    } else {
      state.selectedPhotoDetail = stillExists;
    }
  } else {
    state.selectedPhotoId = null;
    state.selectedPhotoDetail = null;
  }

  renderHeaderMetrics();
  renderActiveFilterPills();
  renderPhotoGrid();
  renderInspector();
}

async function refreshBoardData() {
  const [fRes, sRes] = await Promise.all([api("/api/folders"), api("/api/stacks")]);
  state.folders = fRes.folders || [];
  state.stacks = sRes.stacks || [];

  if (state.folders.length > 0) {
    if (!state.folders.some(f => f.path === state.activeFolderPath)) {
      state.activeFolderPath = state.folders[0].path;
    }
    const pRes = await api(
      `/api/photos?folder_path=${encodeURIComponent(state.activeFolderPath)}&limit=300&sort=${state.sortBy}&tiers=B,C`
    );
    state.folderPhotos = pRes.items || [];
  } else {
    state.activeFolderPath = "";
    state.folderPhotos = [];
  }
  renderSortriageBoard();
}

/* =====================================================================
   3. SCAN POLLING
   ===================================================================== */
function startScanPolling() {
  const bar = document.getElementById("scanStatusBar");
  bar.classList.add("visible");
  clearInterval(state.scanTimer);
  state.scanTimer = setInterval(async () => {
    try {
      const s = await api("/api/scan/status");
      const badge = document.getElementById("vaultStatusBadge");
      if (s.scanning) {
        badge.classList.add("scanning");
        badge.textContent = `SCANNING: ${s.processed}/${s.total_found || "?"}`;
        bar.textContent = s.last_message;
      } else {
        clearInterval(state.scanTimer);
        state.scanTimer = null;
        badge.classList.remove("scanning");
        bar.textContent = s.last_message;
        setTimeout(() => bar.classList.remove("visible"), 4500);
        await Promise.all([refreshRoots(), refreshFacets()]);
        await refreshPhotos(true);
        if (state.viewMode === "board") await refreshBoardData();
        showToast(s.last_message);
      }
    } catch (_) {
      clearInterval(state.scanTimer);
      state.scanTimer = null;
    }
  }, 900);
}

/* =====================================================================
   4. RENDER LEFT PANE (VAULT ROOTS, FORMAT CHIPS, CAMERAS, TREE)
   ===================================================================== */
function updatePaneLayout() {
  const ws = document.getElementById("workspace");
  ws.classList.toggle("hide-left", !state.showLeftPane);
  ws.classList.toggle("hide-right", !state.showRightPane);
  document.getElementById("toggleLeftPaneBtn").classList.toggle("active", state.showLeftPane);
  document.getElementById("toggleRightPaneBtn").classList.toggle("active", state.showRightPane);
}

function renderHeaderMetrics() {
  const total = state.facets.total || 0;
  const unlabeled = state.facets.unlabeled || 0;
  const taggedPct = total > 0 ? Math.round(((total - unlabeled) / total) * 100) : 0;

  document.getElementById("metricShowing").textContent = state.photosTotal.toLocaleString();
  document.getElementById("metricTotal").textContent = total.toLocaleString();
  document.getElementById("metricUnlabeled").textContent = unlabeled.toLocaleString();
  document.getElementById("metricProgress").style.width = taggedPct + "%";
  document.getElementById("metricPct").textContent = taggedPct + "%";

  const migEl = document.getElementById("migratedCount");
  if (migEl) migEl.textContent = String(state.facets.migrated_from_a_count || 0);

  document.body.classList.toggle("viewer-only", state.viewerOnly);
  document.getElementById("modeLabel").textContent = state.viewerOnly
    ? (state.serverReadOnly ? "VIEWER ONLY (REMOTE)" : "VIEWER ONLY (LOCKED)")
    : "STUDIO EDIT";
}

function renderRootsPanel() {
  const wrap = document.getElementById("rootsList");
  wrap.innerHTML = "";
  if (state.roots.length === 0) {
    wrap.innerHTML = `<div style="font-size:11px; color:var(--text-dim); padding:4px;">フォルダ未登録です。下の「選択...」またはパス入力で写真フォルダを登録してください。</div>`;
    return;
  }

  state.roots.forEach(r => {
    const item = document.createElement("div");
    item.className = "root-item" + (r.enabled ? "" : " disabled");
    item.title = `${r.path} (${r.online ? "ONLINE" : "OFFLINE"})`;
    const tierCls = `tier-${(r.tier || "B").toLowerCase()}`;
    item.innerHTML = `
      <div class="root-left">
        <input type="checkbox" ${r.enabled ? "checked" : ""} style="cursor:pointer;" />
        <span class="root-status-dot ${r.online ? "" : "offline"}"></span>
        <span class="root-name">${r.name}</span>
      </div>
      <div class="root-right">
        <span class="tier-badge ${tierCls}" title="プレビュー解像度ティア">${r.tier || "B"}</span>
        ${r.is_backup ? `<span class="backup-badge" title="バックアップ専用（横断検索OFF）">BACKUP</span>` : ""}
        <select class="mini-select root-tier-edit edit-only" data-act="tier" title="ティア変更（キャッシュ再生成）">
          <option value="A" ${r.tier === "A" ? "selected" : ""}>A</option>
          <option value="B" ${r.tier === "B" ? "selected" : ""}>B</option>
          <option value="C" ${r.tier === "C" ? "selected" : ""}>C</option>
        </select>
        <span class="root-cnt">${r.photo_count}</span>
        <button class="mini-tree-btn edit-only" data-act="scan" title="このフォルダを差分スキャン">↻</button>
        <button class="mini-tree-btn del edit-only" data-act="del" title="Vault登録から解除（実ファイルは削除しません）">×</button>
      </div>
    `;

    const cb = item.querySelector('input[type="checkbox"]');
    cb.onchange = async () => {
      if (state.viewerOnly) {
        cb.checked = r.enabled;
        return;
      }
      try {
        await api(`/api/roots/${r.id}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: cb.checked })
        });
        await Promise.all([refreshRoots(), refreshFacets()]);
        await refreshPhotos(true);
        if (state.viewMode === "board") await refreshBoardData();
      } catch (e) {
        showToast("切替エラー: " + e.message);
      }
    };

    const scanBtn = item.querySelector('[data-act="scan"]');
    if (scanBtn) {
      scanBtn.onclick = async () => {
        try {
          await api("/api/scan", { method: "POST", body: JSON.stringify({ root_id: r.id }) });
          startScanPolling();
        } catch (e) {
          showToast(e.message);
        }
      };
    }

    const tierSel = item.querySelector('[data-act="tier"]');
    if (tierSel) {
      tierSel.onchange = async () => {
        const nextTier = tierSel.value;
        if (nextTier === r.tier) return;
        if (!confirm(`「${r.name}」のティアを ${r.tier} → ${nextTier} に変更しますか？\nこのフォルダのキャッシュを新解像度へ再生成します。`)) {
          tierSel.value = r.tier;
          return;
        }
        try {
          await api(`/api/roots/${r.id}`, { method: "PATCH", body: JSON.stringify({ tier: nextTier }) });
          await api("/api/scan", { method: "POST", body: JSON.stringify({ root_id: r.id }) });
          await refreshRoots();
          startScanPolling();
          showToast(`ティアを ${nextTier} に変更し、キャッシュ再生成を開始しました`);
        } catch (e) {
          tierSel.value = r.tier;
          showToast("ティア変更エラー: " + e.message);
        }
      };
    }

    const delBtn = item.querySelector('[data-act="del"]');
    if (delBtn) {
      delBtn.onclick = async () => {
        if (!confirm(`「${r.name}」の登録を解除しますか？（SSD上の実ファイルは削除されません）`)) return;
        await api(`/api/roots/${r.id}`, { method: "DELETE" });
        await Promise.all([refreshRoots(), refreshFacets()]);
        await refreshPhotos(true);
        showToast(`登録を解除しました: ${r.name}`);
      };
    }

    wrap.appendChild(item);
  });
}

function renderFormatChips() {
  const wrap = document.getElementById("extChips");
  wrap.innerHTML = "";
  const exts = state.facets.extensions || [];
  if (exts.length === 0) {
    wrap.innerHTML = `<span style="font-size:10.5px; color:var(--text-dim);">RAW / TIFF / PNG / JPG / WEBP</span>`;
    return;
  }

  exts.forEach(item => {
    const btn = document.createElement("button");
    const active = state.selectedExts.includes(item.ext);
    btn.className = "filter-chip ext-chip" + (active ? " active" : "");
    btn.innerHTML = `<span>${item.ext}</span><span class="ext-cnt">${item.count}</span>`;
    btn.onclick = () => {
      if (active) {
        state.selectedExts = state.selectedExts.filter(e => e !== item.ext);
      } else {
        state.selectedExts.push(item.ext);
      }
      renderFormatChips();
      refreshPhotos(true);
    };
    wrap.appendChild(btn);
  });
}

function renderTierChips() {
  const wrap = document.getElementById("tierChips");
  if (!wrap) return;
  wrap.innerHTML = "";
  const tiers = state.facets.tiers || [];
  // メイン画面では A（300px）を表示しない（/archive 専用）
  const defs = [
    { tier: "B", label: "B·1200" },
    { tier: "C", label: "C·2400" },
  ];
  defs.forEach(d => {
    const found = tiers.find(t => t.tier === d.tier);
    const count = found ? found.count : 0;
    const active = state.selectedTiers.includes(d.tier);
    const btn = document.createElement("button");
    btn.className = "filter-chip tier-chip" + (active ? " active" : "");
    btn.innerHTML = `<span>${d.label}</span><span class="ext-cnt">${count}</span>`;
    btn.onclick = () => {
      if (active) state.selectedTiers = state.selectedTiers.filter(t => t !== d.tier);
      else state.selectedTiers.push(d.tier);
      renderTierChips();
      refreshPhotos(true);
    };
    wrap.appendChild(btn);
  });
}

function renderCameraMeters() {
  const cams = state.facets.cameras || [];
  const maxC = Math.max(...cams.map(c => c.count), 1);
  const wrap = document.getElementById("cameraMeters");
  wrap.innerHTML = "";
  if (cams.length === 0) {
    wrap.innerHTML = `<span style="font-size:10.5px; color:var(--text-dim);">スキャン後に機材統計が表示されます</span>`;
    return;
  }

  cams.forEach(c => {
    const div = document.createElement("div");
    div.className = "exif-meter-item" + (state.cameraFilter === c.camera ? " active" : "");
    div.innerHTML = `
      <div class="exif-meter-top">
        <span class="exif-meter-name">${c.camera}</span>
        <span class="exif-meter-count">${c.count}</span>
      </div>
      <div class="exif-meter-bar"><span style="width:${(c.count / maxC) * 100}%"></span></div>
    `;
    div.onclick = () => {
      state.cameraFilter = (state.cameraFilter === c.camera) ? "" : c.camera;
      renderCameraMeters();
      refreshPhotos(true);
    };
    wrap.appendChild(div);
  });
}

async function saveTaxonomyToServer(renameOld = null, renameNew = null) {
  await api("/api/taxonomy", {
    method: "PUT",
    body: JSON.stringify({
      taxonomy: state.taxonomy,
      rename_old: renameOld,
      rename_new: renameNew
    })
  });
  await refreshFacets();
  await refreshPhotos(true);
}

function renderSortriageTree() {
  const tagCounts = state.facets.tags || {};
  const treeWrap = document.getElementById("tagTreeContainer");
  treeWrap.className = state.treeEditing ? "tree-editing" : "";
  treeWrap.innerHTML = "";
  document.getElementById("addCategoryBar").style.display = state.treeEditing ? "flex" : "none";

  state.taxonomy.forEach((group, gIdx) => {
    const gDiv = document.createElement("div");
    gDiv.className = "tag-tree-group";

    const header = document.createElement("div");
    header.className = "tag-group-header";
    header.innerHTML = `
      <div class="tag-group-left"><span>▾</span><span>${group.group}</span></div>
      <div class="tag-group-actions">
        <button class="mini-tree-btn" data-act="add-item">＋項目</button>
        <button class="mini-tree-btn del" data-act="del-group">×</button>
      </div>
    `;
    header.querySelector(".tag-group-left").onclick = () => gDiv.classList.toggle("collapsed");

    const addItemBtn = header.querySelector('[data-act="add-item"]');
    if (addItemBtn) {
      addItemBtn.onclick = async (e) => {
        e.stopPropagation();
        const label = prompt(`「${group.group}」に追加する新しいタグ項目名:`);
        if (!label || !label.trim()) return;
        const clean = label.trim().replace(/^#/, "");
        const fullTag = clean.startsWith(group.prefix.replace(/^#/, "")) ? "#" + clean : group.prefix + clean;
        if (!group.items.includes(fullTag)) {
          group.items.push(fullTag);
          await saveTaxonomyToServer();
          showToast(`Sortriage Tree に追加: ${fullTag}`);
        }
      };
    }

    const delGroupBtn = header.querySelector('[data-act="del-group"]');
    if (delGroupBtn) {
      delGroupBtn.onclick = async (e) => {
        e.stopPropagation();
        if (state.taxonomy.length <= 1) return showToast("最低1つの分類が必要です");
        state.taxonomy.splice(gIdx, 1);
        await saveTaxonomyToServer();
        showToast(`分類「${group.group}」を削除しました`);
      };
    }

    gDiv.appendChild(header);

    const children = document.createElement("div");
    children.className = "tag-children";

    group.items.forEach((tag, tIdx) => {
      const cnt = tagCounts[tag] || 0;
      const shortLabel = tag.startsWith(group.prefix) ? tag.slice(group.prefix.length) : tag;
      const node = document.createElement("div");
      node.className = "tag-node" + (state.selectedTags.includes(tag) ? " active" : "");
      node.innerHTML = `
        <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${shortLabel}</span>
        <div class="tag-node-right">
          <span class="cnt">${cnt}</span>
          <div class="node-edit-btns">
            <button class="mini-tree-btn" data-act="rename" title="項目名を変更">✎</button>
            <button class="mini-tree-btn del" data-act="delete" title="項目を削除">×</button>
          </div>
        </div>
      `;

      node.onclick = (e) => {
        if (e.target.closest(".node-edit-btns")) return;
        if (state.selectedTags.includes(tag)) {
          state.selectedTags = state.selectedTags.filter(t => t !== tag);
        } else {
          state.selectedTags.push(tag);
        }
        renderSortriageTree();
        refreshPhotos(true);
      };

      const renBtn = node.querySelector('[data-act="rename"]');
      if (renBtn) {
        renBtn.onclick = async (e) => {
          e.stopPropagation();
          const nextName = prompt("新しいタグ項目名:", shortLabel);
          if (!nextName || !nextName.trim()) return;
          const newFull = group.prefix + nextName.trim().replace(/^#/, "");
          group.items[tIdx] = newFull;
          state.selectedTags = state.selectedTags.map(x => (x === tag ? newFull : x));
          await saveTaxonomyToServer(tag, newFull);
          showToast(`タグ名を「${nextName.trim()}」へ更新しました`);
        };
      }

      const delBtn = node.querySelector('[data-act="delete"]');
      if (delBtn) {
        delBtn.onclick = async (e) => {
          e.stopPropagation();
          group.items.splice(tIdx, 1);
          state.selectedTags = state.selectedTags.filter(x => x !== tag);
          await saveTaxonomyToServer();
          showToast(`項目「${shortLabel}」を削除しました`);
        };
      }

      children.appendChild(node);
    });

    gDiv.appendChild(children);
    treeWrap.appendChild(gDiv);
  });
}

/* =====================================================================
   5. RENDER CENTER CONTACT SHEET GRID (PAGINATED FOR 50,000+ ITEMS)
   ===================================================================== */
function renderActiveFilterPills() {
  const wrap = document.getElementById("activeFilterPills");
  const pills = [];

  if (state.statusFilter !== "all") {
    pills.push({ label: `Status: ${state.statusFilter}`, cls: "", clear: () => { state.statusFilter = "all"; } });
  }
  state.selectedExts.forEach(ext => {
    pills.push({
      label: `Format: ${ext}`,
      cls: "cyan",
      clear: () => { state.selectedExts = state.selectedExts.filter(e => e !== ext); }
    });
  });
  if (state.cameraFilter) {
    pills.push({ label: `Camera: ${state.cameraFilter}`, cls: "cyan", clear: () => { state.cameraFilter = ""; } });
  }
  state.selectedTiers.forEach(t => {
    pills.push({
      label: `Tier: ${t}`,
      cls: "cyan",
      clear: () => { state.selectedTiers = state.selectedTiers.filter(x => x !== t); }
    });
  });
  if (state.migratedOnly) {
    pills.push({
      label: "A→B移行組",
      cls: "amber",
      clear: () => { state.migratedOnly = false; syncMigratedChip(); }
    });
  }
  state.selectedTags.forEach(t => {
    pills.push({
      label: t,
      cls: "",
      clear: () => { state.selectedTags = state.selectedTags.filter(x => x !== t); }
    });
  });

  if (pills.length === 0) {
    wrap.innerHTML = `<span style="color:var(--text-dim); font-family:var(--font-mono);">SORTRIAGE ARCHIVE // CROSS-DIRECTORY VIEW</span>`;
    return;
  }

  wrap.innerHTML = "";
  pills.forEach(p => {
    const span = document.createElement("span");
    span.className = "active-badge " + p.cls;
    span.innerHTML = `${p.label} <strong>×</strong>`;
    span.onclick = () => {
      p.clear();
      renderFormatChips();
      renderTierChips();
      renderCameraMeters();
      renderSortriageTree();
      refreshPhotos(true);
    };
    wrap.appendChild(span);
  });
}

function fmtBadgeClass(ext) {
  if (ext === "DNG") return "dng";
  if (ext === "TIFF") return "tiff";
  if (ext === "PNG") return "png";
  return "";
}

function renderPhotoGrid() {
  const grid = document.getElementById("photoGrid");
  grid.className = `photo-grid size-${state.gridSize}`;
  grid.innerHTML = "";

  if (state.photos.length === 0) {
    const msg = state.roots.length === 0
      ? "左上の「Vault Roots」から写真フォルダ（SSD・ローカル）を登録してスキャンしてください。"
      : "条件に一致する写真がありません。フィルターや Vault Roots の ON/OFF を確認してください。";
    grid.innerHTML = `<div style="grid-column:1/-1; padding:56px 24px; text-align:center; color:var(--text-dim);">${msg}</div>`;
    document.getElementById("loadMoreBar").style.display = "none";
    return;
  }

  const frag = document.createDocumentFragment();
  state.photos.forEach(p => {
    const isMultiSel = state.selectedPhotoIds.has(p.id);
    const card = document.createElement("article");
    card.className = "photo-card"
      + (p.id === state.selectedPhotoId ? " selected" : "")
      + (isMultiSel ? " multi-selected" : "")
      + (p.migrated_from === "A" ? " migrated-from-a" : "");
    card.dataset.id = p.id;

    const statusText = p.status === "done" ? "FINAL" : (p.status === "wip" ? "WIP" : "STOCK");
    const statusCls = p.status === "done" ? "done" : (p.status === "wip" ? "wip" : "");
    const starsStr = "★".repeat(p.rating) + "☆".repeat(5 - p.rating);
    const exifHud = [p.focal ? `${p.focal}mm` : "", p.aperture || ""].filter(Boolean).join(" · ") || p.ext;

    const isFromA = p.migrated_from === "A";
    const normalTags = (p.tags || []).filter(t => !t.startsWith("#A/"));
    const tagsHtml = normalTags.length > 0
      ? normalTags.slice(0, 3).map(t => `<span class="mini-tag">${t.split("/").pop()}</span>`).join("") +
        (normalTags.length > 3 ? `<span class="mini-tag">+${normalTags.length - 3}</span>` : "")
      : `<span class="mini-tag unlabeled">#未ラベリング</span>`;

    card.innerHTML = `
      <div class="thumb-box">
        <img src="${thumbUrl(p)}" alt="${p.title}" loading="lazy" decoding="async" />
        <input type="checkbox" class="sel-checkbox" ${isMultiSel ? "checked" : ""} title="複数選択に追加" />
        <div class="thumb-top-hud">
          <span class="fmt-badge ${fmtBadgeClass(p.ext)}">${p.ext}</span>
          <span class="tier-badge ${`tier-${(p.root_tier || "b").toLowerCase()}`} tier-badge-sm" title="ティア·キャッシュ解像度">${tierBadgeInfo(p).label}</span>
          ${isFromA ? `<span class="from-a-badge" title="A→B移行組（#A/ 旧タグ保持中）">FROM A</span>` : ""}
          <span class="exif-hud-pill">${exifHud}</span>
        </div>
        <div class="thumb-bottom-hud">
          <span class="stars-mini">${starsStr}</span>
          <span class="status-dot ${statusCls}">${statusText}</span>
        </div>
      </div>
      <div class="card-body">
        <div class="card-title-row">
          <span class="card-title">${p.title}</span>
          <span class="card-date">${(p.taken_at || "").slice(5, 10)}</span>
        </div>
        <div class="card-tags">${tagsHtml}</div>
      </div>
    `;

    const selCb = card.querySelector(".sel-checkbox");
    selCb.onclick = (e) => {
      e.stopPropagation();
      if (selCb.checked) state.selectedPhotoIds.add(p.id);
      else state.selectedPhotoIds.delete(p.id);
      card.classList.toggle("multi-selected", selCb.checked);
      renderTagBatchBar();
    };

    card.onclick = (e) => {
      if (e.metaKey || e.ctrlKey) {
        // Cmd/Ctrl+click: toggle in multi-selection
        if (state.selectedPhotoIds.has(p.id)) state.selectedPhotoIds.delete(p.id);
        else state.selectedPhotoIds.add(p.id);
        state.lastClickedPhotoId = p.id;
        renderPhotoGrid();
        renderTagBatchBar();
        return;
      }
      if (e.shiftKey && state.lastClickedPhotoId != null) {
        // Shift+click: range select from lastClickedPhotoId in displayed order
        const ids = state.photos.map(x => x.id);
        const a = ids.indexOf(state.lastClickedPhotoId);
        const b = ids.indexOf(p.id);
        if (a >= 0 && b >= 0) {
          for (let i = Math.min(a, b); i <= Math.max(a, b); i++) {
            state.selectedPhotoIds.add(ids[i]);
          }
          renderPhotoGrid();
          renderTagBatchBar();
          return;
        }
      }
      // Normal click: single selection
      state.selectedPhotoIds.clear();
      state.selectedPhotoIds.add(p.id);
      state.lastClickedPhotoId = p.id;
      state.selectedPhotoId = p.id;
      state.selectedPhotoDetail = p;
      grid.querySelectorAll(".photo-card.selected").forEach(el => el.classList.remove("selected"));
      card.classList.add("selected");
      renderInspector();
      renderTagBatchBar();
      if (window.innerWidth <= 920) {
        document.getElementById("paneRight").classList.add("mobile-open");
      }
    };
    card.ondblclick = () => {
      state.selectedPhotoId = p.id;
      state.selectedPhotoDetail = p;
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
      `さらに読み込む (${state.photos.length.toLocaleString()} / ${state.photosTotal.toLocaleString()} 件表示中)`;
  }
}

/* =====================================================================
   6. RENDER RIGHT INSPECTOR (STICKY PREVIEW + CATEGORY DROPDOWNS)
   ===================================================================== */
async function persistSelectedPhoto(patch) {
  const p = state.selectedPhotoDetail;
  if (!p || state.viewerOnly) return;
  try {
    const updated = await api(`/api/photos/${p.id}`, {
      method: "PATCH",
      body: JSON.stringify(patch)
    });
    Object.assign(p, updated);
    const inList = state.photos.find(x => x.id === p.id);
    if (inList) Object.assign(inList, updated);
    await refreshFacets();
    renderPhotoGrid();
    renderInspector();
  } catch (e) {
    showToast("保存エラー: " + e.message);
  }
}

function renderInspector() {
  const p = state.selectedPhotoDetail;
  const imgEl = document.getElementById("inspectorImg");
  if (!p) {
    imgEl.removeAttribute("src");
    document.getElementById("inspTitle").textContent = "写真未選択";
    document.getElementById("inspStickyExif").textContent = "-";
    document.getElementById("inspPath").textContent = "-";
    document.getElementById("inspExifGrid").innerHTML = "";
    document.getElementById("catDropdownList").innerHTML = "";
    document.getElementById("inspAssignedTags").innerHTML = "";
    const legacyWrap0 = document.getElementById("inspLegacyTags");
    if (legacyWrap0) { legacyWrap0.style.display = "none"; legacyWrap0.innerHTML = ""; }
    document.getElementById("inspMemo").value = "";
    return;
  }

  imgEl.onload = () => drawLiveHistogramFromImg(imgEl, document.getElementById("inspectorHistoCanvas"));
  imgEl.src = previewUrl(p);

  document.getElementById("inspTitle").textContent = p.title;
  const tb = tierBadgeInfo(p);
  document.getElementById("inspStickyExif").textContent =
    [`${tb.label}`, p.ext, p.camera, p.focal ? `${p.focal}mm` : "", p.aperture, p.shutter, p.iso ? `ISO${p.iso}` : ""]
      .filter(Boolean).join(" · ");
  document.getElementById("inspPath").textContent = p.path;

  const resStr = p.width && p.height ? `${p.width}×${p.height}` : "-";
  document.getElementById("inspExifGrid").innerHTML = `
    <div class="exif-cell"><div class="k">Camera</div><div class="v">${p.camera || "-"}</div></div>
    <div class="exif-cell"><div class="k">Lens</div><div class="v">${p.lens || "-"}</div></div>
    <div class="exif-cell"><div class="k">Focal</div><div class="v">${p.focal ? p.focal + "mm" : "-"}</div></div>
    <div class="exif-cell"><div class="k">Aperture</div><div class="v">${p.aperture || "-"}</div></div>
    <div class="exif-cell"><div class="k">Shutter</div><div class="v">${p.shutter || "-"}</div></div>
    <div class="exif-cell"><div class="k">ISO / Res</div><div class="v">${p.iso ? "ISO" + p.iso : resStr}</div></div>
  `;

  document.querySelectorAll("#inspStars .star-btn").forEach(btn => {
    const s = parseInt(btn.dataset.star, 10);
    btn.classList.toggle("lit", s <= p.rating);
  });
  document.getElementById("viewerStarsDisplay").style.display = state.viewerOnly ? "block" : "none";
  document.getElementById("viewerStarsDisplay").textContent = "★".repeat(p.rating) + "☆".repeat(5 - p.rating);
  document.getElementById("inspStatusSelect").value = p.status;

  // Category Dropdowns (Blank + Tree Options + Other)
  const ddList = document.getElementById("catDropdownList");
  ddList.innerHTML = "";

  state.taxonomy.forEach(cat => {
    const row = document.createElement("div");
    row.className = "cat-select-row";

    const matchedTag = (p.tags || []).find(t => t.startsWith(cat.prefix)) || "";
    const isCustomValue = matchedTag && !cat.items.includes(matchedTag);

    const lbl = document.createElement("div");
    lbl.className = "cat-select-label";
    lbl.innerHTML = `<span>${cat.group}</span><span style="font-family:var(--font-mono); font-size:9.5px; color:var(--text-dim);">${cat.prefix}</span>`;
    row.appendChild(lbl);

    const sel = document.createElement("select");
    sel.className = "cat-select" + (matchedTag ? " has-value" : "");

    const optBlank = document.createElement("option");
    optBlank.value = "";
    optBlank.textContent = "（空欄 / 未選択）";
    sel.appendChild(optBlank);

    cat.items.forEach(item => {
      const opt = document.createElement("option");
      opt.value = item;
      opt.textContent = item.startsWith(cat.prefix) ? item.slice(cat.prefix.length) : item;
      if (matchedTag === item) opt.selected = true;
      sel.appendChild(opt);
    });

    if (isCustomValue) {
      const optCurCustom = document.createElement("option");
      optCurCustom.value = matchedTag;
      optCurCustom.textContent = `★ ${matchedTag.slice(cat.prefix.length)} (カスタム)`;
      optCurCustom.selected = true;
      sel.appendChild(optCurCustom);
    }

    const optOther = document.createElement("option");
    optOther.value = "__OTHER__";
    optOther.textContent = "その他（自由入力...）";
    if (state.otherOpenCats[cat.id]) optOther.selected = true;
    sel.appendChild(optOther);

    sel.onchange = async () => {
      if (state.viewerOnly) return;
      const val = sel.value;
      if (val === "__OTHER__") {
        state.otherOpenCats[cat.id] = true;
        renderInspector();
        return;
      }
      state.otherOpenCats[cat.id] = false;
      const nextTags = (p.tags || []).filter(t => !t.startsWith(cat.prefix));
      if (val) nextTags.push(val);
      await persistSelectedPhoto({ tags: nextTags });
      showToast(val ? `${cat.group}: ${val.split("/").pop()} を設定` : `${cat.group}: 空欄に戻しました`);
    };

    row.appendChild(sel);

    if (state.otherOpenCats[cat.id] && !state.viewerOnly) {
      const customWrap = document.createElement("div");
      customWrap.className = "other-custom-row";
      customWrap.innerHTML = `
        <input type="text" class="other-custom-input" placeholder="${cat.prefix}の自由タグを入力..." />
        <button class="other-custom-btn">確定</button>
      `;
      const inp = customWrap.querySelector("input");
      const btn = customWrap.querySelector("button");
      const applyCustom = async () => {
        const raw = inp.value.trim().replace(/^#/, "");
        if (!raw) return;
        const newTag = cat.prefix + raw;
        const nextTags = (p.tags || []).filter(t => !t.startsWith(cat.prefix));
        nextTags.push(newTag);
        state.otherOpenCats[cat.id] = false;
        await persistSelectedPhoto({ tags: nextTags });
        showToast(`カスタムタグ設定: ${newTag}`);
      };
      btn.onclick = applyCustom;
      inp.onkeydown = (e) => { if (e.key === "Enter") applyCustom(); };
      row.appendChild(customWrap);
    }

    ddList.appendChild(row);
  });

  const tagsWrap = document.getElementById("inspAssignedTags");
  tagsWrap.innerHTML = "";
  (p.tags || []).filter(t => !t.startsWith("#A/")).forEach(tag => {
    const chip = document.createElement("span");
    chip.className = "assigned-tag-chip";
    chip.innerHTML = `<span>${tag}</span><button class="edit-only" title="解除">×</button>`;
    const delBtn = chip.querySelector("button");
    if (delBtn) {
      delBtn.onclick = async () => {
        await persistSelectedPhoto({ tags: p.tags.filter(t => t !== tag) });
      };
    }
    tagsWrap.appendChild(chip);
  });

  // 旧タグ（A引継）: #A/ 名前空間は Sortriage Tree / 正規タグ欄に混ぜず、ここに別色チップで表示
  const legacyWrap = document.getElementById("inspLegacyTags");
  if (legacyWrap) {
    const legacyTags = (p.tags || []).filter(t => t.startsWith("#A/"));
    if (legacyTags.length > 0) {
      legacyWrap.style.display = "block";
      legacyWrap.innerHTML = `<div class="pane-section-title"><span>旧タグ（A引継）</span></div><div class="legacy-tag-list"></div>`;
      const list = legacyWrap.querySelector(".legacy-tag-list");
      legacyTags.forEach(tag => {
        const chip = document.createElement("span");
        chip.className = "legacy-tag-chip";
        chip.textContent = tag;
        list.appendChild(chip);
      });
    } else {
      legacyWrap.style.display = "none";
      legacyWrap.innerHTML = "";
    }
  }

  document.getElementById("inspMemo").value = p.memo || "";
}

/* =====================================================================
   7. SORTRIAGE BOARD (LEFT: REAL FOLDER TRANSFER / RIGHT: STACKS & NOTES)
   ===================================================================== */
async function executeMoveFiles(photoIds, targetFolder) {
  if (!photoIds.length || !targetFolder || state.viewerOnly) return;
  try {
    const res = await api("/api/transfer/move", {
      method: "POST",
      body: JSON.stringify({ photo_ids: photoIds, target_folder: targetFolder })
    });
    const stamp = new Date().toTimeString().slice(0, 5);
    state.transferLogs.unshift(`[${stamp}] ${res.moved_count}件 → ${targetFolder}`);
    if (res.errors && res.errors.length > 0) {
      state.transferLogs.unshift(`[WARN] 移動失敗 ${res.errors.length}件: ${res.errors[0].error}`);
    }
    state.checkedPhotoIds = [];
    await refreshBoardData();
    await refreshPhotos(true);
    showToast(`${res.moved_count}件の実ファイルを移動しました`);
  } catch (e) {
    showToast("移動エラー: " + e.message);
  }
}

function renderSortriageBoard() {
  // LEFT SPLIT: FOLDERS
  const bucketsWrap = document.getElementById("folderBuckets");
  const targetSel = document.getElementById("targetFolderSelect");
  bucketsWrap.innerHTML = "";
  targetSel.innerHTML = "";

  // メイン画面の移動先から A ルートを除外（B→A 差し戻し不要方針）
  const bcFolders = state.folders.filter(fld => {
    const root = state.roots.find(r => r.id === fld.root_id);
    return !root || (root.tier || "B") !== "A";
  });

  bcFolders.forEach(fld => {
    const opt = document.createElement("option");
    opt.value = fld.path;
    opt.textContent = fld.name;
    targetSel.appendChild(opt);

    const card = document.createElement("div");
    card.className = "folder-bucket" + (state.activeFolderPath === fld.path ? " active" : "");
    card.innerHTML = `
      <div class="fb-top">
        <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">📁 ${fld.name}</span>
        <span class="fb-count">${fld.count}</span>
      </div>
      <div class="fb-path">${fld.path}</div>
    `;
    card.onclick = async () => {
      state.activeFolderPath = fld.path;
      state.checkedPhotoIds = [];
      const pRes = await api(`/api/photos?folder_path=${encodeURIComponent(fld.path)}&limit=300&sort=${state.sortBy}&tiers=B,C`);
      state.folderPhotos = pRes.items || [];
      renderSortriageBoard();
    };

    card.ondragover = (e) => {
      if (state.viewerOnly || !fld.online) return;
      e.preventDefault();
      card.classList.add("drag-over");
    };
    card.ondragleave = () => card.classList.remove("drag-over");
    card.ondrop = (e) => {
      e.preventDefault();
      card.classList.remove("drag-over");
      if (state.viewerOnly) return;
      const pid = parseInt(e.dataTransfer.getData("text/photo-id"), 10);
      if (pid) executeMoveFiles([pid], fld.path);
    };

    bucketsWrap.appendChild(card);
  });

  const fileListWrap = document.getElementById("folderFileList");
  fileListWrap.innerHTML = "";
  if (state.folderPhotos.length === 0) {
    fileListWrap.innerHTML = `<div style="padding:28px; text-align:center; color:var(--text-dim);">このフォルダに表示可能なファイルがありません。</div>`;
  } else {
    state.folderPhotos.forEach(p => {
      const row = document.createElement("div");
      row.className = "folder-file-row" + (p.id === state.selectedPhotoId ? " selected" : "");
      row.draggable = !state.viewerOnly;
      const checked = state.checkedPhotoIds.includes(p.id) ? "checked" : "";
      row.innerHTML = `
        <input type="checkbox" class="edit-only" ${checked} style="cursor:pointer;" />
        <img src="${thumbUrl(p)}" alt="${p.title}" loading="lazy" />
        <div class="ff-info">
          <div class="ff-title">${p.title}</div>
          <div class="ff-meta">${p.ext} · ${p.filename}</div>
        </div>
        <button class="board-btn edit-only" data-act="to-stack">＋Stack</button>
      `;

      const cb = row.querySelector('input[type="checkbox"]');
      if (cb) {
        cb.onclick = (e) => {
          e.stopPropagation();
          if (cb.checked) state.checkedPhotoIds.push(p.id);
          else state.checkedPhotoIds = state.checkedPhotoIds.filter(id => id !== p.id);
        };
      }
      row.onclick = () => {
        state.selectedPhotoId = p.id;
        state.selectedPhotoDetail = p;
        renderInspector();
        fileListWrap.querySelectorAll(".folder-file-row.selected").forEach(el => el.classList.remove("selected"));
        row.classList.add("selected");
      };
      row.ondragstart = (e) => e.dataTransfer.setData("text/photo-id", String(p.id));
      const toStk = row.querySelector('[data-act="to-stack"]');
      if (toStk) {
        toStk.onclick = async (e) => {
          e.stopPropagation();
          await pinPhotoToFirstStack(p.id);
        };
      }
      fileListWrap.appendChild(row);
    });
  }

  document.getElementById("transferLogBox").innerHTML = state.transferLogs
    .slice(0, 4).map(l => `<div>${l}</div>`).join("");

  // RIGHT SPLIT: STACKING GROUPS & MULTIPLE THINKING NOTES
  const stackWrap = document.getElementById("stackWorkspace");
  stackWrap.innerHTML = "";

  state.stacks.forEach(stk => {
    const card = document.createElement("div");
    card.className = "stack-group-card";

    card.ondragover = (e) => {
      if (state.viewerOnly) return;
      e.preventDefault();
      card.classList.add("drag-over");
    };
    card.ondragleave = () => card.classList.remove("drag-over");
    card.ondrop = async (e) => {
      e.preventDefault();
      card.classList.remove("drag-over");
      if (state.viewerOnly) return;
      const pid = parseInt(e.dataTransfer.getData("text/photo-id"), 10);
      if (pid) {
        await api(`/api/stacks/${stk.id}/photos`, { method: "POST", body: JSON.stringify({ photo_id: pid }) });
        await refreshBoardData();
        showToast(`スタック「${stk.name}」に追加しました`);
      }
    };

    const header = document.createElement("div");
    header.className = "stack-group-header";
    header.innerHTML = `
      <div class="stack-name-wrap">
        <span class="stack-badge">STACK · ${stk.photos.length}枚</span>
        <input type="text" class="stack-name-input" value="${stk.name}" />
      </div>
      <div style="display:flex; gap:5px; flex-shrink:0;">
        <button class="board-btn" data-act="toggle-collapse">${stk.collapsed ? "展開表示" : "重ね表示"}</button>
        <button class="board-btn edit-only" data-act="add-current">＋選択写真</button>
        <button class="board-btn edit-only" data-act="del-stack" style="color:var(--accent-rose);">×</button>
      </div>
    `;

    let nameTimer = null;
    const nameInp = header.querySelector(".stack-name-input");
    nameInp.oninput = () => {
      clearTimeout(nameTimer);
      nameTimer = setTimeout(() => {
        api(`/api/stacks/${stk.id}`, { method: "PATCH", body: JSON.stringify({ name: nameInp.value }) }).catch(() => {});
      }, 450);
    };

    header.querySelector('[data-act="toggle-collapse"]').onclick = async () => {
      await api(`/api/stacks/${stk.id}`, { method: "PATCH", body: JSON.stringify({ collapsed: !stk.collapsed }) });
      await refreshBoardData();
    };

    const addCurBtn = header.querySelector('[data-act="add-current"]');
    if (addCurBtn) {
      addCurBtn.onclick = async () => {
        if (!state.selectedPhotoId) return;
        await api(`/api/stacks/${stk.id}/photos`, { method: "POST", body: JSON.stringify({ photo_id: state.selectedPhotoId }) });
        await refreshBoardData();
        showToast(`選択中の写真を「${stk.name}」に追加しました`);
      };
    }

    const delStkBtn = header.querySelector('[data-act="del-stack"]');
    if (delStkBtn) {
      delStkBtn.onclick = async () => {
        if (!confirm(`スタック「${stk.name}」を削除しますか？（写真データは消えません）`)) return;
        await api(`/api/stacks/${stk.id}`, { method: "DELETE" });
        await refreshBoardData();
      };
    }
    card.appendChild(header);

    const deck = document.createElement("div");
    deck.className = "stack-deck-area" + (stk.collapsed ? " collapsed-stack" : "");
    if (stk.photos.length === 0) {
      deck.innerHTML = `<div style="padding:14px; font-size:11.5px; color:var(--text-dim);">左ウィンドウから写真をドラッグ＆ドロップするか、「＋選択写真」でスタックを構築してください。</div>`;
    } else {
      stk.photos.forEach((p, idx) => {
        const item = document.createElement("div");
        item.className = "stack-photo-item";
        item.innerHTML = `
          <span class="stack-order-pill">#${idx + 1}</span>
          <button class="stack-remove-btn edit-only" title="スタックから外す">×</button>
          <img src="${thumbUrl(p)}" alt="${p.title}" loading="lazy" />
          <div class="stack-photo-label">${p.title}</div>
        `;
        item.onclick = async (e) => {
          if (e.target.closest(".stack-remove-btn")) return;
          state.selectedPhotoId = p.id;
          state.selectedPhotoDetail = await api(`/api/photos/${p.id}`);
          renderInspector();
        };
        const rm = item.querySelector(".stack-remove-btn");
        if (rm) {
          rm.onclick = async (e) => {
            e.stopPropagation();
            await api(`/api/stacks/${stk.id}/photos/${p.id}`, { method: "DELETE" });
            await refreshBoardData();
          };
        }
        deck.appendChild(item);
      });
    }
    card.appendChild(deck);

    // Multiple Thinking Notes
    const notesSec = document.createElement("div");
    notesSec.className = "stack-notes-section";
    notesSec.innerHTML = `
      <div class="stack-notes-header">
        <span>📝 紐付け思考メモ (${stk.notes.length}件)</span>
        <button class="board-btn edit-only" data-act="add-note" style="padding:2px 7px; font-size:10.5px;">＋ 思考メモを追加</button>
      </div>
      <div class="stack-notes-grid"></div>
    `;
    const addNoteBtn = notesSec.querySelector('[data-act="add-note"]');
    if (addNoteBtn) {
      addNoteBtn.onclick = async () => {
        await api(`/api/stacks/${stk.id}/notes`, {
          method: "POST",
          body: JSON.stringify({ title: `思考メモ #${stk.notes.length + 1}`, body: "" })
        });
        await refreshBoardData();
      };
    }

    const notesGrid = notesSec.querySelector(".stack-notes-grid");
    stk.notes.forEach(note => {
      const nCard = document.createElement("div");
      nCard.className = "thinking-note-card";
      nCard.innerHTML = `
        <div class="tn-top">
          <input type="text" class="tn-title-input" value="${note.title}" />
          <button class="mini-tree-btn del edit-only" title="削除">×</button>
        </div>
        <textarea class="tn-body-textarea" placeholder="組写真の意図、仕上げレシピ、展示メモ...">${note.body}</textarea>
      `;
      let nt = null;
      const saveNote = () => {
        clearTimeout(nt);
        nt = setTimeout(() => {
          api(`/api/stack_notes/${note.id}`, {
            method: "PATCH",
            body: JSON.stringify({
              title: nCard.querySelector(".tn-title-input").value,
              body: nCard.querySelector(".tn-body-textarea").value
            })
          }).catch(() => {});
        }, 450);
      };
      nCard.querySelector(".tn-title-input").oninput = saveNote;
      nCard.querySelector(".tn-body-textarea").oninput = saveNote;
      const delN = nCard.querySelector("button");
      if (delN) {
        delN.onclick = async () => {
          await api(`/api/stack_notes/${note.id}`, { method: "DELETE" });
          await refreshBoardData();
        };
      }
      notesGrid.appendChild(nCard);
    });

    card.appendChild(notesSec);
    stackWrap.appendChild(card);
  });
}

async function pinPhotoToFirstStack(photoId) {
  if (!photoId || state.viewerOnly) return;
  const sRes = await api("/api/stacks");
  state.stacks = sRes.stacks || [];
  if (state.stacks.length === 0) {
    await api("/api/stacks", { method: "POST", body: JSON.stringify({ name: "セレクト・スタック #1", initial_photo_id: photoId }) });
  } else {
    await api(`/api/stacks/${state.stacks[0].id}/photos`, { method: "POST", body: JSON.stringify({ photo_id: photoId }) });
  }
  await switchView("board");
  showToast("Sortriage Stack へ追加しました");
}

/* =====================================================================
   8. LIGHTBOX (+ ON-DEMAND 100% FULL-RES) & RESIZE SLIDER
   ===================================================================== */
function openLightbox() {
  const p = state.selectedPhotoDetail;
  if (!p) return;
  state.lightboxFullRes = false;
  const idx = state.photos.findIndex(x => x.id === p.id);
  const lbImg = document.getElementById("lbImg");
  lbImg.classList.remove("zoom-full");
  lbImg.src = previewUrl(p);
  document.getElementById("lbCounter").textContent = `${idx >= 0 ? idx + 1 : 1} / ${state.photosTotal}`;
  document.getElementById("lbTitle").textContent = `${p.title} (${p.filename})`;
  const tb = tierBadgeInfo(p);
  document.getElementById("lbExif").textContent =
    [`${tb.label}`, p.ext, p.camera, p.lens, p.focal ? `${p.focal}mm` : "", p.aperture, p.shutter, p.iso ? `ISO ${p.iso}` : ""]
      .filter(Boolean).join(" | ");
  // Tier A（300px予備保管）のときは原本確認導線を目立たせる
  const lowRes = p.root_tier === "A" || (p.cached_edge > 0 && p.cached_edge <= 300);
  document.getElementById("lbFullResBtn").classList.toggle("lb-emphasis", lowRes);
  document.getElementById("lbMemo").textContent = p.memo || "（制作構想メモ未入力）";
  document.getElementById("lbFullResBtn").textContent = "🔍 100% 原寸確認";
  document.getElementById("lightbox").classList.add("open");
}

function stepPhoto(delta) {
  if (state.photos.length === 0) return;
  const idx = state.photos.findIndex(p => p.id === state.selectedPhotoId);
  const nextIdx = (idx + delta + state.photos.length) % state.photos.length;
  state.selectedPhotoId = state.photos[nextIdx].id;
  state.selectedPhotoDetail = state.photos[nextIdx];
  renderPhotoGrid();
  renderInspector();
  if (document.getElementById("lightbox").classList.contains("open")) openLightbox();
}

(function initInspectorResizer() {
  const resizer = document.getElementById("inspectorResizer");
  const topBox = document.getElementById("inspectorStickyTop");
  let dragging = false;
  resizer.addEventListener("mousedown", (e) => { e.preventDefault(); dragging = true; resizer.classList.add("dragging"); });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const newH = Math.max(84, Math.min(320, e.clientY - 48));
    document.documentElement.style.setProperty("--insp-preview-h", newH + "px");
    topBox.style.height = newH + "px";
  });
  window.addEventListener("mouseup", () => { if (dragging) { dragging = false; resizer.classList.remove("dragging"); } });
})();

/* =====================================================================
   9. EVENT BINDINGS & KEYBOARD SHORTCUTS
   ===================================================================== */
async function switchView(mode) {
  state.viewMode = mode;
  document.getElementById("tabGrid").classList.toggle("active", mode === "grid");
  document.getElementById("tabBoard").classList.toggle("active", mode === "board");
  document.getElementById("gridViewport").style.display = (mode === "grid") ? "block" : "none";
  document.getElementById("boardViewport").classList.toggle("active", mode === "board");
  if (mode === "board") await refreshBoardData();
}

document.getElementById("tabGrid").onclick = () => switchView("grid");
document.getElementById("tabBoard").onclick = () => switchView("board");

document.getElementById("toggleLeftPaneBtn").onclick = () => {
  if (window.innerWidth <= 920) document.getElementById("paneLeft").classList.toggle("mobile-open");
  else { state.showLeftPane = !state.showLeftPane; updatePaneLayout(); }
};
document.getElementById("toggleRightPaneBtn").onclick = () => {
  if (window.innerWidth <= 920) document.getElementById("paneRight").classList.toggle("mobile-open");
  else { state.showRightPane = !state.showRightPane; updatePaneLayout(); }
};

document.getElementById("modeToggleBtn").onclick = () => {
  if (state.serverReadOnly) {
    showToast("リモート/Android接続中のため閲覧専用ロックは解除できません");
    return;
  }
  state.viewerOnly = !state.viewerOnly;
  renderHeaderMetrics();
  renderInspector();
  if (state.viewMode === "board") renderSortriageBoard();
  showToast(state.viewerOnly ? "閲覧専用モードプレビューに切替" : "PCスタジオ編集モードに復帰");
};

// Vault Roots actions
document.getElementById("pickFolderBtn").onclick = async () => {
  try {
    const res = await api("/api/pick_folder");
    if (res.path) {
      document.getElementById("newRootPathInput").value = res.path;
    } else if (res.manual_required) {
      showToast("フォルダの絶対パスを入力欄に貼り付けて「＋登録」を押してください");
    }
  } catch (e) {
    showToast(e.message);
  }
};

document.getElementById("addRootBtn").onclick = async () => {
  const inp = document.getElementById("newRootPathInput");
  const path = inp.value.trim();
  if (!path) return showToast("登録するフォルダパスを入力してください");
  const tier = document.getElementById("newRootTierSelect").value;
  const isBackup = document.getElementById("newRootBackupChk").checked;
  try {
    await api("/api/roots", { method: "POST", body: JSON.stringify({ path, tier, is_backup: isBackup, scan_now: true }) });
    inp.value = "";
    document.getElementById("newRootBackupChk").checked = false;
    await refreshRoots();
    startScanPolling();
    showToast(`Vault Root を登録し、スキャンを開始しました (Tier ${tier}${isBackup ? " / BACKUP" : ""})`);
  } catch (e) {
    showToast("登録エラー: " + e.message);
  }
};

document.getElementById("scanAllRootsBtn").onclick = async () => {
  try {
    await api("/api/scan", { method: "POST", body: JSON.stringify({ root_id: null }) });
    startScanPolling();
  } catch (e) {
    showToast(e.message);
  }
};

// Search & Filters
let searchTimer = null;
document.getElementById("searchInput").oninput = (e) => {
  state.searchQuery = e.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => refreshPhotos(true), 240);
};
document.getElementById("clearSearchBtn").onclick = () => {
  state.searchQuery = "";
  document.getElementById("searchInput").value = "";
  refreshPhotos(true);
};

document.querySelectorAll("#statusChips .filter-chip").forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll("#statusChips .filter-chip").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    state.statusFilter = btn.dataset.status;
    refreshPhotos(true);
  };
});

document.getElementById("clearExtBtn").onclick = () => {
  state.selectedExts = [];
  renderFormatChips();
  refreshPhotos(true);
};

document.getElementById("clearTierBtn").onclick = () => {
  state.selectedTiers = [];
  renderTierChips();
  refreshPhotos(true);
};

// A→B 移行組（FROM A）UI
function syncMigratedChip() {
  const btn = document.getElementById("migratedFilterBtn");
  if (btn) btn.classList.toggle("active", state.migratedOnly);
}
document.getElementById("migratedFilterBtn").onclick = () => {
  state.migratedOnly = !state.migratedOnly;
  syncMigratedChip();
  refreshPhotos(true);
};
document.getElementById("selectMigratedBtn").onclick = () => {
  const migratedIds = state.photos.filter(p => p.migrated_from === "A").map(p => p.id);
  migratedIds.forEach(id => state.selectedPhotoIds.add(id));
  renderPhotoGrid();
  renderTagBatchBar();
  showToast(`A→B移行組 ${migratedIds.length}枚を一括選択しました`);
};
document.getElementById("clearMigratedBtn").onclick = async () => {
  const targets = state.migratedOnly
    ? state.photos.filter(p => p.migrated_from === "A")
    : state.photos.filter(p => p.migrated_from === "A" && state.selectedPhotoIds.has(p.id));
  if (targets.length === 0) {
    showToast("整理できる FROM A カードがありません（移行組フィルタまたは選択を使用してください）");
    return;
  }
  const removeATags = document.getElementById("removeATagsChk").checked;
  const msg = removeATags
    ? `${targets.length}枚の移行組表示を解除し、#A/ 旧タグも削除しますか？（正規タグは保持されます）`
    : `${targets.length}枚の移行組表示を解除しますか？（#A/ 旧タグは保持されます）`;
  if (!confirm(msg)) return;
  try {
    const res = await api("/api/photos/clear_migrated", {
      method: "POST",
      body: JSON.stringify({ photo_ids: targets.map(p => p.id), remove_a_tags: removeATags })
    });
    showToast(`整理完了: ${res.updated_count}枚を通常色へ戻しました` +
      (removeATags ? `（#A/ 旧タグ ${res.removed_tag_count}件削除）` : "（旧タグ保持）"));
    await refreshFacets();
    await refreshPhotos(true);
    renderPhotoGrid();
    renderInspector();
  } catch (e) {
    showToast("整理完了エラー: " + e.message);
  }
};

document.querySelectorAll("#tagLogicToggle button").forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll("#tagLogicToggle button").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    state.tagLogic = btn.dataset.logic;
    refreshPhotos(true);
  };
});

document.getElementById("treeEditToggleBtn").onclick = (e) => {
  state.treeEditing = !state.treeEditing;
  e.target.classList.toggle("editing", state.treeEditing);
  e.target.textContent = state.treeEditing ? "✓ 完了" : "✎ 編集";
  renderSortriageTree();
};

document.getElementById("addCategoryBtn").onclick = async () => {
  const inp = document.getElementById("newCategoryInput");
  const name = inp.value.trim();
  if (!name) return;
  const slug = name.replace(/[^\w\u3040-\u30ff\u4e00-\u9faf]/g, "");
  state.taxonomy.push({ id: "cat_" + Date.now(), group: name, prefix: `#${slug}/`, items: [] });
  inp.value = "";
  await saveTaxonomyToServer();
  showToast(`新規分類「${name}」を追加しました`);
};

document.getElementById("resetFiltersBtn").onclick = () => {
  state.searchQuery = "";
  document.getElementById("searchInput").value = "";
  state.statusFilter = "all";
  state.cameraFilter = "";
  state.selectedExts = [];
  state.selectedTiers = [];
  state.migratedOnly = false;
  syncMigratedChip();
  state.selectedTags = [];
  document.querySelectorAll("#statusChips .filter-chip").forEach(b => b.classList.toggle("active", b.dataset.status === "all"));
  renderFormatChips();
  renderTierChips();
  renderCameraMeters();
  renderSortriageTree();
  refreshPhotos(true);
};

document.getElementById("sortSelect").onchange = (e) => { state.sortBy = e.target.value; refreshPhotos(true); };
document.getElementById("gridSizeSelect").onchange = (e) => { state.gridSize = e.target.value; renderPhotoGrid(); };
document.getElementById("loadMoreBtn").onclick = () => { state.offset += state.limit; refreshPhotos(false); };

// Inspector bindings
document.querySelectorAll("#inspStars .star-btn").forEach(btn => {
  btn.onclick = () => {
    if (!state.selectedPhotoDetail || state.viewerOnly) return;
    const val = parseInt(btn.dataset.star, 10);
    const next = state.selectedPhotoDetail.rating === val ? 0 : val;
    persistSelectedPhoto({ rating: next });
  };
});

document.getElementById("inspStatusSelect").onchange = (e) => persistSelectedPhoto({ status: e.target.value });

document.getElementById("inspMemo").oninput = (e) => {
  if (!state.selectedPhotoDetail || state.viewerOnly) return;
  const val = e.target.value;
  clearTimeout(state.memoSaveTimer);
  state.memoSaveTimer = setTimeout(() => persistSelectedPhoto({ memo: val }), 550);
};

document.getElementById("inspPath").onclick = () => {
  const txt = document.getElementById("inspPath").textContent;
  navigator.clipboard?.writeText(txt);
  showToast("ファイルパスをコピーしました");
};

document.getElementById("pinToBoardBtn").onclick = () => pinPhotoToFirstStack(state.selectedPhotoId);

document.querySelectorAll(".pipe-btn[data-tool]").forEach(btn => {
  btn.onclick = async () => {
    if (!state.selectedPhotoId) return;
    try {
      const res = await api("/api/handoff", {
        method: "POST",
        body: JSON.stringify({ photo_id: state.selectedPhotoId, target: btn.dataset.tool })
      });
      if (res.path) navigator.clipboard?.writeText(res.path);
      showToast(res.message || "実行しました");
    } catch (e) {
      showToast(e.message);
    }
  };
});

// Board controls
document.getElementById("newFolderBtn").onclick = async () => {
  if (!state.activeFolderPath) return showToast("先に Vault Root を登録してください");
  const name = prompt(`作成先: ${state.activeFolderPath}\n新しいサブフォルダ名:`);
  if (!name || !name.trim()) return;
  try {
    await api("/api/folders/create", {
      method: "POST",
      body: JSON.stringify({ parent_path: state.activeFolderPath, folder_name: name.trim() })
    });
    await refreshBoardData();
    showToast(`サブフォルダ「${name.trim()}」を作成しました`);
  } catch (e) {
    showToast(e.message);
  }
};

document.getElementById("moveSelectedFilesBtn").onclick = () => {
  const target = document.getElementById("targetFolderSelect").value;
  const ids = state.checkedPhotoIds.length > 0 ? state.checkedPhotoIds : (state.selectedPhotoId ? [state.selectedPhotoId] : []);
  executeMoveFiles(ids, target);
};

document.getElementById("createStackGroupBtn").onclick = async () => {
  const name = prompt("新しいスタックグループ名:", `組写真企画 #${state.stacks.length + 1}`);
  if (!name || !name.trim()) return;
  await api("/api/stacks", {
    method: "POST",
    body: JSON.stringify({ name: name.trim(), initial_photo_id: state.selectedPhotoId })
  });
  await refreshBoardData();
  showToast(`新規スタック「${name.trim()}」を作成しました`);
};

// Lightbox & Help
document.getElementById("inspectorPreviewWrap").onclick = openLightbox;
document.getElementById("lbCloseBtn").onclick = () => document.getElementById("lightbox").classList.remove("open");
document.getElementById("lbPrevBtn").onclick = () => stepPhoto(-1);
document.getElementById("lbNextBtn").onclick = () => stepPhoto(1);
document.getElementById("lbFullResBtn").onclick = () => {
  const p = state.selectedPhotoDetail;
  if (!p) return;
  const lbImg = document.getElementById("lbImg");
  if (!state.lightboxFullRes) {
    state.lightboxFullRes = true;
    lbImg.src = `/api/photos/${p.id}/full`;
    lbImg.classList.add("zoom-full");
    document.getElementById("lbFullResBtn").textContent = "📐 画面フィットに戻す";
    showToast("元データから 100% 原寸をオンデマンド読込中...");
  } else {
    state.lightboxFullRes = false;
    lbImg.src = previewUrl(p);
    lbImg.classList.remove("zoom-full");
    document.getElementById("lbFullResBtn").textContent = "🔍 100% 原寸確認";
    const lowRes = p.root_tier === "A" || (p.cached_edge > 0 && p.cached_edge <= 300);
    document.getElementById("lbFullResBtn").classList.toggle("lb-emphasis", lowRes);
  }
};

document.getElementById("helpBtn").onclick = () => document.getElementById("helpModal").classList.add("open");
document.getElementById("closeHelpBtn").onclick = () => document.getElementById("helpModal").classList.remove("open");

window.addEventListener("keydown", (e) => {
  const tag = document.activeElement.tagName;
  const isTyping = (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT");

  if (e.key === "Escape") {
    document.getElementById("lightbox").classList.remove("open");
    document.getElementById("helpModal").classList.remove("open");
    document.getElementById("paneLeft").classList.remove("mobile-open");
    document.getElementById("paneRight").classList.remove("mobile-open");
    return;
  }
  if (isTyping) return;

  if (e.key === "/") { e.preventDefault(); document.getElementById("searchInput").focus(); }
  else if (e.key === "?") { document.getElementById("helpModal").classList.toggle("open"); }
  else if (e.key === "[") { state.showLeftPane = !state.showLeftPane; updatePaneLayout(); }
  else if (e.key === "]") { state.showRightPane = !state.showRightPane; updatePaneLayout(); }
  else if (e.key === "Tab") { e.preventDefault(); switchView(state.viewMode === "grid" ? "board" : "grid"); }
  else if (e.key === " ") {
    e.preventDefault();
    const lb = document.getElementById("lightbox");
    if (lb.classList.contains("open")) lb.classList.remove("open");
    else openLightbox();
  }
  else if (e.key === "ArrowRight") { e.preventDefault(); stepPhoto(1); }
  else if (e.key === "ArrowLeft") { e.preventDefault(); stepPhoto(-1); }
  else if (e.key === "ArrowDown") { e.preventDefault(); stepPhoto(3); }
  else if (e.key === "ArrowUp") { e.preventDefault(); stepPhoto(-3); }
  else if (!state.viewerOnly && ["0", "1", "2", "3", "4", "5"].includes(e.key)) {
    persistSelectedPhoto({ rating: parseInt(e.key, 10) });
    showToast(`レーティング設定: ★${e.key}`);
  }
  else if (!state.viewerOnly && (e.key === "s" || e.key === "S") && state.selectedPhotoDetail) {
    const order = ["unstarted", "wip", "done"];
    const next = order[(order.indexOf(state.selectedPhotoDetail.status) + 1) % order.length];
    persistSelectedPhoto({ status: next });
    showToast(`ステータス変更: ${next.toUpperCase()}`);
  }
  else if (!state.viewerOnly && (e.key === "b" || e.key === "B")) {
    pinPhotoToFirstStack(state.selectedPhotoId);
  }
});

/* =====================================================================
   10. MULTI-SELECT TAG BATCH (COPY / PASTE / UNDO)
   ===================================================================== */
function saveCopiedTags() {
  localStorage.setItem("sortriage_copied_tags", JSON.stringify(state.copiedTags));
}

function getBatchTargetIds() {
  if (state.selectedPhotoIds.size > 0) return [...state.selectedPhotoIds];
  if (state.selectedPhotoId != null) return [state.selectedPhotoId];
  return [];
}

async function executeBatchTags(mode) {
  if (state.viewerOnly) return;
  const ids = getBatchTargetIds();
  if (ids.length === 0) { showToast("対象の写真を選択してください"); return; }
  if (mode !== "restore" && state.copiedTags.length === 0) { showToast("コピーされたタグがありません [C]"); return; }
  if (mode === "restore" && !state.lastBatchUndo) { showToast("元に戻せる操作がありません"); return; }

  const body = { photo_ids: ids, mode };
  if (mode === "restore") {
    body.restore_map = state.lastBatchUndo.previousTags;
  } else {
    body.tags = state.copiedTags;
  }

  try {
    const res = await api("/api/photos/batch_tags", {
      method: "POST",
      body: JSON.stringify(body)
    });
    if (mode !== "restore") {
      state.lastBatchUndo = {
        photoIds: ids,
        previousTags: res.previous_tags || {}
      };
    } else {
      state.lastBatchUndo = null;
    }
    const modeLabel = mode === "merge" ? "追記" : (mode === "replace" ? "上書き" : "復元");
    showToast(`タグ一括${modeLabel}: ${res.updated_count}枚に適用` +
      (res.missing_ids.length ? ` (欠損${res.missing_ids.length}件)` : ""));
    await refreshFacets();
    await refreshPhotos(true);
    renderTagBatchBar();
  } catch (e) {
    showToast("一括タグ適用エラー: " + e.message);
  }
}

function copyTagsFromSelection() {
  if (state.viewerOnly) return;
  const p = state.selectedPhotoDetail;
  // #A/ プレフィックスの旧タグはコピー対象から除外（FROM A から通常 B/C 写真への拡散防止）
  const normalTags = (p ? (p.tags || []) : []).filter(t => !t.startsWith("#A/"));
  if (!p || !normalTags.length) { showToast("コピーするタグがありません"); return; }
  state.copiedTags = [...normalTags];
  saveCopiedTags();
  renderTagBatchBar();
  showToast(`タグをコピー: ${state.copiedTags.length}件`);
}

function clearCopiedTags() {
  state.copiedTags = [];
  saveCopiedTags();
  renderTagBatchBar();
}

function clearMultiSelection() {
  state.selectedPhotoIds.clear();
  renderPhotoGrid();
  renderTagBatchBar();
}

function renderTagBatchBar() {
  const bar = document.getElementById("tagBatchBar");
  if (!bar) return;
  const selCount = state.selectedPhotoIds.size;
  const visible = !state.viewerOnly && (state.copiedTags.length > 0 || selCount >= 2 || state.lastBatchUndo);
  bar.style.display = visible ? "flex" : "none";
  if (!visible) return;

  const copiedWrap = document.getElementById("tbbCopied");
  copiedWrap.innerHTML = "";
  state.copiedTags.forEach(t => {
    const chip = document.createElement("span");
    chip.className = "tbb-copied-chip";
    chip.innerHTML = `<span>${t}</span><button title="このタグを削除">×</button>`;
    chip.querySelector("button").onclick = () => {
      state.copiedTags = state.copiedTags.filter(x => x !== t);
      saveCopiedTags();
      renderTagBatchBar();
    };
    copiedWrap.appendChild(chip);
  });

  document.getElementById("tbbCount").textContent = `選択中: ${selCount}枚`;
  document.getElementById("tbbPasteMerge").disabled = state.copiedTags.length === 0 || selCount === 0;
  document.getElementById("tbbPasteReplace").disabled = state.copiedTags.length === 0 || selCount === 0;
  document.getElementById("tbbUndo").style.display = state.lastBatchUndo ? "inline-block" : "none";
}

document.getElementById("copyTagsBtn").onclick = copyTagsFromSelection;
document.getElementById("tbbClearSel").onclick = clearMultiSelection;
document.getElementById("tbbPasteMerge").onclick = () => executeBatchTags("merge");
document.getElementById("tbbPasteReplace").onclick = () => executeBatchTags("replace");
document.getElementById("tbbUndo").onclick = () => executeBatchTags("restore");

/* =====================================================================
   11. WEBP CACHE STORAGE MODAL
   ===================================================================== */
function fmtBytes(b) {
  if (!b || b <= 0) return "0 B";
  if (b >= 1024 ** 3) return (b / 1024 ** 3).toFixed(2) + " GB";
  if (b >= 1024 ** 2) return (b / 1024 ** 2).toFixed(1) + " MB";
  if (b >= 1024) return (b / 1024).toFixed(1) + " KB";
  return b + " B";
}

function cacheSourceLabel(src) {
  if (src === "ui") return "UI指定";
  if (src === "cli_env") return "起動時--data-dir";
  return "デフォルト";
}

async function refreshCacheInfo() {
  try {
    const info = await api("/api/cache/info");
    document.getElementById("cacheInfoPath").textContent = info.path;
    const srcEl = document.getElementById("cacheInfoSource");
    srcEl.textContent = cacheSourceLabel(info.source);
    srcEl.className = "cache-badge" + (info.source === "ui" ? " ui" : "");
    const onEl = document.getElementById("cacheInfoOnline");
    onEl.textContent = info.online ? "ONLINE" : "OFFLINE";
    onEl.className = "cache-badge " + (info.online ? "online" : "offline");
    document.getElementById("cacheInfoCount").textContent = info.file_count.toLocaleString() + " 枚";
    document.getElementById("cacheInfoSize").textContent = fmtBytes(info.total_bytes);
    document.getElementById("cacheInfoFree").textContent = fmtBytes(info.free_bytes);
    renderCacheMigration(info.migration);
    return info;
  } catch (e) {
    showToast("キャッシュ情報取得エラー: " + e.message);
  }
}

function renderCacheMigration(mig) {
  const box = document.getElementById("cacheMigrationBox");
  if (!mig || !mig.migrating) {
    box.style.display = "none";
    stopCachePolling();
    return;
  }
  box.style.display = "flex";
  const pct = mig.total_files > 0 ? Math.round((mig.processed_files / mig.total_files) * 100) : 0;
  document.getElementById("cacheProgressFill").style.width = pct + "%";
  document.getElementById("cacheMigrationMsg").textContent =
    `${mig.last_message} (${pct}%)`;
}

function startCachePolling() {
  stopCachePolling();
  state.cacheStatusTimer = setInterval(async () => {
    try {
      const st = await api("/api/cache/status");
      renderCacheMigration(st);
      if (!st.migrating) {
        stopCachePolling();
        await refreshCacheInfo();
        showToast(st.last_message || "キャッシュ移行が完了しました");
        await refreshPhotos(true);
      }
    } catch (_) {
      stopCachePolling();
    }
  }, 800);
}

function stopCachePolling() {
  if (state.cacheStatusTimer) {
    clearInterval(state.cacheStatusTimer);
    state.cacheStatusTimer = null;
  }
}

function openCacheModal() {
  document.getElementById("cacheModal").classList.add("open");
  refreshCacheInfo();
  api("/api/cache/status").then(st => {
    if (st.migrating) startCachePolling();
  }).catch(() => {});
}

document.getElementById("cacheSettingsBtn").onclick = openCacheModal;
document.getElementById("closeCacheModalBtn").onclick = () => {
  document.getElementById("cacheModal").classList.remove("open");
  stopCachePolling();
};
document.getElementById("cacheModal").onclick = (e) => {
  if (e.target === document.getElementById("cacheModal")) {
    document.getElementById("cacheModal").classList.remove("open");
    stopCachePolling();
  }
};
document.getElementById("cacheOpenBtn").onclick = async () => {
  try {
    await api("/api/cache/open", { method: "POST" });
    showToast("キャッシュフォルダをFinderで開きました");
  } catch (e) {
    showToast("フォルダを開けませんでした: " + e.message);
  }
};
document.getElementById("cacheRefreshBtn").onclick = refreshCacheInfo;
document.getElementById("cachePickBtn").onclick = async () => {
  try {
    const res = await api("/api/pick_folder?prompt=" + encodeURIComponent("WebPキャッシュの保存先フォルダを選択してください"));
    if (res.path) document.getElementById("cacheTargetInput").value = res.path;
    else if (res.manual_required) showToast("フォルダの絶対パスを入力欄に貼り付けてください");
  } catch (e) {
    showToast("フォルダ選択エラー: " + e.message);
  }
};
document.getElementById("cacheApplyBtn").onclick = async () => {
  const targetPath = document.getElementById("cacheTargetInput").value.trim();
  const mode = document.querySelector('input[name="cacheMode"]:checked').value;
  if (!targetPath) { showToast("新しいキャッシュフォルダのパスを入力してください"); return; }
  try {
    const res = await api("/api/cache/change", {
      method: "POST",
      body: JSON.stringify({ target_path: targetPath, mode })
    });
    if (res.started_async) {
      showToast("キャッシュ移行を開始しました（バックグラウンド処理）");
      startCachePolling();
    } else {
      showToast("キャッシュ保存先を切り替えました");
      await refreshCacheInfo();
    }
  } catch (e) {
    showToast("キャッシュ変更エラー: " + e.message);
  }
};
document.getElementById("cacheResetBtn").onclick = async () => {
  try {
    await api("/api/cache/change", {
      method: "POST",
      body: JSON.stringify({ target_path: "", mode: "reset_default" })
    });
    showToast("キャッシュ保存先をデフォルトに戻しました");
    document.getElementById("cacheTargetInput").value = "";
    await refreshCacheInfo();
  } catch (e) {
    showToast("リセットエラー: " + e.message);
  }
};

/* =====================================================================
   12. KEYBOARD SHORTCUTS (TAG BATCH)
   ===================================================================== */
window.addEventListener("keydown", (e) => {
  if (state.viewerOnly) return;
  const tag = document.activeElement.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (e.metaKey || e.ctrlKey) {
    if ((e.key === "z" || e.key === "Z") && state.lastBatchUndo) {
      e.preventDefault();
      executeBatchTags("restore");
    }
    return;
  }
  if (e.key === "c" || e.key === "C") {
    copyTagsFromSelection();
  } else if (e.key === "v" || e.key === "V") {
    e.preventDefault();
    executeBatchTags(e.shiftKey ? "replace" : "merge");
  } else if (e.key === "Escape") {
    const lbOpen = document.getElementById("lightbox").classList.contains("open");
    const modalOpen = document.getElementById("helpModal").classList.contains("open")
      || document.getElementById("cacheModal").classList.contains("open");
    if (!lbOpen && !modalOpen && state.selectedPhotoIds.size > 0) {
      clearMultiSelection();
    }
  }
});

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
  lifecycleSocket.onopen = () => {
    lifecycleSocket.send("ping");
  };
  lifecycleSocket.onerror = () => lifecycleSocket.close();
}

async function requestManualShutdown(force = false) {
  const res = await fetch("/api/shutdown", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ force })
  });
  if (res.status === 409) {
    let detail = "スキャンまたはキャッシュ移行中です";
    try {
      const body = await res.json();
      detail = body.detail || body.message || detail;
    } catch (_) {}
    showToast(detail);
    if (window.confirm(detail + " 中断して終了しますか？")) {
      await requestManualShutdown(true);
    }
    return;
  }
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = body.detail || detail;
    } catch (_) {}
    throw new Error(detail);
  }
  showToast("終了しました。このタブ（ウィンドウ）を閉じてください。");
  try { window.close(); } catch (_) {}
}

document.getElementById("quitAppBtn").onclick = async () => {
  if (state.viewerOnly) return;
  try {
    await requestManualShutdown(false);
  } catch (e) {
    showToast("終了エラー: " + e.message);
  }
};

boot();
