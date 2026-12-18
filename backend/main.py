"""
backend/main.py
Sortriage FastAPI サーバー
- 複数フォルダ/SSD (Vault Roots) 管理＆並列スキャン
- 拡張子 (RAW/TIFF/PNG/JPG/WebP) ・EXIF・Sortriage Tree 複合検索
- 単一1200px WebPキャッシュ配信 (+ Android用メモリ縮小 / 100%原寸抽出)
- 実ファイル移動 (Folder Vault Transfer) & Stacking Groups 永続化
- リモート/Android向け 自動Read-Only保護ミドルウェア & PWA配信
"""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

from .config import (
    ALLOW_LAN_EDIT,
    APP_NAME,
    APP_VERSION,
    BASE_DIR,
    IGNORED_DIR_NAMES,
    ensure_data_dirs,
    find_exiftool,
    get_os_name,
)
from .cache_manager import CacheManager
from .database import VaultDB, now_iso
from .scanner import (
    ScanManager,
    cache_webp_path,
    extract_fullres_jpeg_bytes,
    generate_single_webp_cache,
    make_cache_key,
    read_metadata_batch,
    safe_move_file,
)
from .tier_manager import compute_file_sig, find_best_root_for_path, get_tier_spec
from .tag_batch import batch_update_tags
from .lifecycle import init_lifecycle_manager, router as lifecycle_router

DB_PATH, CACHE_DIR = ensure_data_dirs()
db = VaultDB(DB_PATH)
scanner = ScanManager(db, CACHE_DIR)
cache_mgr = CacheManager(db, CACHE_DIR, scanner, ignored_dir_names=IGNORED_DIR_NAMES)

app = FastAPI(title=f"{APP_NAME} Darkroom Vault API", version=APP_VERSION)
auto_shutdown = os.environ.get("SORTRIAGE_AUTO_SHUTDOWN") == "1"
lifecycle = init_lifecycle_manager(scanner, cache_mgr, auto_shutdown)
app.include_router(lifecycle_router)


@app.on_event("startup")
async def lifecycle_startup():
    await lifecycle.start()

FRONTEND_DIR = BASE_DIR / "frontend"
if FRONTEND_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def is_remote_readonly(request: Request) -> bool:
    if ALLOW_LAN_EDIT:
        return request.query_params.get("mode") == "viewer"
    client_host = request.client.host if request.client else ""
    if client_host not in LOCAL_HOSTS:
        return True
    if request.query_params.get("mode") == "viewer":
        return True
    return False


@app.middleware("http")
async def readonly_guard_middleware(request: Request, call_next):
    """Android / LAN等のリモートアクセス時は書き込み系APIを 403 Forbidden で安全遮断する。"""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and is_remote_readonly(request):
        return JSONResponse(
            status_code=403,
            content={"detail": "閲覧専用モード (Android / Remote Read-Only) のため変更操作はロックされています。"},
        )
    return await call_next(request)


# =========================================================
# PWA & ENTRY HTML
# =========================================================
@app.get("/")
def serve_index():
    return FileResponse(str(FRONTEND_DIR / "index.html"))


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(str(FRONTEND_DIR / "manifest.json"), media_type="application/manifest+json")


@app.get("/sw.js")
def serve_sw():
    return FileResponse(str(FRONTEND_DIR / "sw.js"), media_type="application/javascript")


@app.get("/archive")
def serve_archive():
    """A専用ダッシュボード（A一覧のみ・B昇格送信専用UI・Cは一切表示しない）。"""
    return FileResponse(str(FRONTEND_DIR / "archive.html"))


# =========================================================
# SYSTEM STATUS & NATIVE FOLDER PICKER
# =========================================================
@app.get("/api/status")
def api_status(request: Request):
    roots = db.list_roots()
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "os": get_os_name(),
        "exiftool": bool(find_exiftool()),
        "server_read_only": is_remote_readonly(request),
        "data_dir": str(DB_PATH.parent),
        "roots_total": len(roots),
        "roots_online": sum(1 for r in roots if r["online"]),
        "scan": scanner.get_status(),
        "cache": cache_mgr.get_summary(),
    }


@app.get("/api/pick_folder")
def api_pick_folder(request: Request, prompt: str = ""):
    if is_remote_readonly(request):
        raise HTTPException(status_code=403, detail="Read-only mode")
    prompt_text = (prompt or "").strip() or "Sortriage Vault に登録する写真フォルダを選択してください"
    os_name = get_os_name()
    if os_name == "Darwin":
        script = f'POSIX path of (choose folder with prompt "{prompt_text}")'
        try:
            chosen = subprocess.check_output(["osascript", "-e", script], text=True).strip()
            return {"path": chosen}
        except subprocess.CalledProcessError:
            return {"path": ""}
    elif os_name == "Linux":
        # zenity があれば利用、なければ手動入力を案内
        try:
            chosen = subprocess.check_output(
                ["zenity", "--file-selection", "--directory", f"--title={prompt_text}"],
                text=True,
            ).strip()
            return {"path": chosen}
        except Exception:
            return {"path": "", "manual_required": True}
    return {"path": "", "manual_required": True}


# =========================================================
# VAULT ROOTS & SCANNING
# =========================================================
class RootCreateReq(BaseModel):
    path: str
    name: Optional[str] = None
    tier: Optional[str] = "A"
    is_backup: Optional[bool] = False
    scan_now: bool = True


class RootUpdateReq(BaseModel):
    enabled: Optional[bool] = None
    name: Optional[str] = None
    tier: Optional[str] = None
    is_backup: Optional[bool] = None


@app.get("/api/roots")
def api_list_roots():
    return {"roots": db.list_roots()}


@app.post("/api/roots")
def api_add_root(req: RootCreateReq):
    if cache_mgr.is_migrating():
        raise HTTPException(status_code=409, detail="キャッシュ移行中のためスキャンを開始できません。移行完了後に再度お試しください。")
    try:
        root = db.add_root(req.path, req.name, tier=req.tier or "A", is_backup=bool(req.is_backup))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if req.scan_now:
        scanner.start_scan_async(root["id"])
    return {"root": root, "scan": scanner.get_status()}


@app.patch("/api/roots/{root_id}")
def api_update_root(root_id: int, req: RootUpdateReq):
    try:
        root = db.update_root(root_id, enabled=req.enabled, name=req.name, tier=req.tier, is_backup=req.is_backup)
        return {"root": root}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/roots/{root_id}")
def api_delete_root(root_id: int):
    db.delete_root(root_id)
    return {"ok": True}


class ScanReq(BaseModel):
    root_id: Optional[int] = None


@app.post("/api/scan")
def api_start_scan(req: ScanReq):
    if cache_mgr.is_migrating():
        raise HTTPException(status_code=409, detail="キャッシュ移行中のためスキャンを開始できません。移行完了後に再度お試しください。")
    started = scanner.start_scan_async(req.root_id)
    return {"started": started, "scan": scanner.get_status()}


@app.get("/api/scan/status")
def api_scan_status():
    return scanner.get_status()


# =========================================================
# PHOTOS, FACETS & SINGLE 1200px WEBP PREVIEW STREAMING
# =========================================================
@app.get("/api/facets")
def api_facets(tiers: str = ""):
    tier_list = [t.strip().upper() for t in tiers.split(",") if t.strip()] if tiers else None
    return db.get_facets(tiers=tier_list)


@app.get("/api/photos")
def api_query_photos(
    q: str = "",
    status: str = "all",
    camera: str = "",
    exts: str = "",
    tags: str = "",
    tag_logic: str = "AND",
    folder_path: str = "",
    tiers: str = "",
    date_from: str = "",
    date_to: str = "",
    migrated_from: str = "",
    untagged_a: bool = False,
    a_place: str = "",
    a_theme: str = "",
    a_subject: str = "",
    a_other: str = "",
    sort: str = "date_desc",
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    ext_list = [e.strip() for e in exts.split(",") if e.strip()] if exts else None
    tag_list = [t.strip() for t in tags.split("||") if t.strip()] if tags else None
    tier_list = [t.strip().upper() for t in tiers.split(",") if t.strip()] if tiers else None
    return db.query_photos(
        q=q,
        status=status,
        camera=camera,
        exts=ext_list,
        tags=tag_list,
        tag_logic=tag_logic,
        folder_path=folder_path,
        tiers=tier_list,
        date_from=date_from or None,
        date_to=date_to or None,
        migrated_from=migrated_from or None,
        untagged_a=untagged_a,
        a_place=a_place,
        a_theme=a_theme,
        a_subject=a_subject,
        a_other=a_other,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@app.get("/api/photos/{photo_id}")
def api_get_photo(photo_id: int):
    p = db.get_photo(photo_id)
    if not p:
        raise HTTPException(status_code=404, detail="Photo not found")
    return p


class PhotoUpdateReq(BaseModel):
    rating: Optional[int] = None
    status: Optional[str] = None
    memo: Optional[str] = None
    title: Optional[str] = None
    tags: Optional[list[str]] = None


@app.patch("/api/photos/{photo_id}")
def api_update_photo(photo_id: int, req: PhotoUpdateReq):
    try:
        updated = db.update_photo(
            photo_id,
            rating=req.rating,
            status=req.status,
            memo=req.memo,
            title=req.title,
            tags=req.tags,
        )
        return updated
    except KeyError:
        raise HTTPException(status_code=404, detail="Photo not found")


@app.get("/api/photos/{photo_id}/preview")
def api_photo_preview(photo_id: int, w: Optional[int] = Query(None, ge=120, le=2400)):
    """
    ティア別解像度（300/1200/2400px）の WebPキャッシュを配信。
    Android等から ?w= を指定された場合のみメモリ上で軽量リサイズして返却（ディスク追加消費ゼロ）。
    """
    p = db.get_photo(photo_id)
    if not p:
        raise HTTPException(status_code=404, detail="Photo not found")

    active_cache_dir = cache_mgr.get_cache_dir()
    cpath = cache_webp_path(active_cache_dir, p["cache_key"])
    if not cpath.exists():
        if os.path.isfile(p["path"]):
            # 欠損時のオンデマンド再生成: 必ず cache_mgr.get_cache_dir() と所属ルートのティア仕様を使う
            spec = get_tier_spec(p.get("root_tier") or "B")
            meta = read_metadata_batch([p["path"]], scanner.exiftool_bin).get(p["path"], {})
            ok, _, _ = generate_single_webp_cache(
                p["path"],
                active_cache_dir,
                p["cache_key"],
                exiftool_bin=scanner.exiftool_bin,
                max_edge=spec["edge"],
                quality=spec["quality"],
                orientation=meta.get("orientation"),
            )
            if not ok:
                raise HTTPException(status_code=404, detail="Preview generation failed")
            with db.connect() as conn:
                conn.execute(
                    "UPDATE photos SET cached_edge = ? WHERE id = ? AND cached_edge < ?",
                    (spec["edge"], photo_id, spec["edge"]),
                )
        else:
            raise HTTPException(status_code=404, detail="Offline file and cache missing")

    cached_edge = int(p.get("cached_edge") or 0)
    if w is not None and (not cached_edge or w < cached_edge):
        try:
            with Image.open(cpath) as im:
                if max(im.size) > w:
                    im.thumbnail((w, w), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="WEBP", quality=76, method=3)
                return Response(
                    content=buf.getvalue(),
                    media_type="image/webp",
                    headers={"Cache-Control": "public, max-age=86400"},
                )
        except Exception:
            pass

    return FileResponse(
        str(cpath),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/photos/{photo_id}/full")
def api_photo_fullres(photo_id: int):
    """Lightbox『100% 原寸確認』用のオンデマンド抽出エンドポイント。"""
    p = db.get_photo(photo_id)
    if not p:
        raise HTTPException(status_code=404, detail="Photo not found")
    if not os.path.isfile(p["path"]):
        raise HTTPException(status_code=404, detail="元ストレージがオフラインのため原寸表示できません")
    data = extract_fullres_jpeg_bytes(p["path"], exiftool_bin=scanner.exiftool_bin)
    if not data:
        raise HTTPException(status_code=500, detail="原寸プレビューの展開に失敗しました")
    return Response(content=data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# =========================================================
# TAXONOMY (SORTRIAGE TREE)
# =========================================================
class TaxonomySaveReq(BaseModel):
    taxonomy: list[dict[str, Any]]
    rename_old: Optional[str] = None
    rename_new: Optional[str] = None


@app.get("/api/taxonomy")
def api_get_taxonomy():
    return {"taxonomy": db.get_taxonomy()}


@app.put("/api/taxonomy")
def api_save_taxonomy(req: TaxonomySaveReq):
    if req.rename_old and req.rename_new:
        db.rename_tag_globally(req.rename_old, req.rename_new)
    saved = db.save_taxonomy(req.taxonomy)
    return {"taxonomy": saved}


# =========================================================
# FOLDERS & PHYSICAL FILE TRANSFER (SORTING BOARD LEFT)
# =========================================================
@app.get("/api/folders")
def api_list_folders():
    return {"folders": db.list_folders()}


class FolderCreateReq(BaseModel):
    parent_path: str
    folder_name: str


@app.post("/api/folders/create")
def api_create_folder(req: FolderCreateReq):
    parent = Path(req.parent_path).expanduser().resolve()
    if not parent.is_dir():
        raise HTTPException(status_code=400, detail="親フォルダが存在しません")
    clean_name = req.folder_name.strip().replace("/", "_").replace("\\", "_")
    if not clean_name:
        raise HTTPException(status_code=400, detail="フォルダ名を入力してください")
    new_dir = parent / clean_name
    new_dir.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "path": str(new_dir), "folders": db.list_folders()}


class MoveFilesReq(BaseModel):
    photo_ids: list[int]
    target_folder: str


@app.post("/api/transfer/move")
def api_move_files(req: MoveFilesReq):
    # 排他ガード: スキャン中・キャッシュ移行中は 409 Conflict で安全に拒否する
    if scanner.get_status().get("scanning"):
        raise HTTPException(status_code=409, detail="スキャン実行中のためファイル移動できません。完了後に再度お試しください。")
    if cache_mgr.is_migrating():
        raise HTTPException(status_code=409, detail="キャッシュ移行中のためファイル移動できません。移行完了後に再度お試しください。")

    target_dir = str(Path(req.target_folder).expanduser().resolve())
    if not os.path.isdir(target_dir):
        raise HTTPException(status_code=400, detail=f"移動先フォルダがオンラインではありません: {target_dir}")

    # 移動先が属する Vault Root を厳密特定（/Volumes/SSD と /Volumes/SSD2 の誤一致防止）
    target_root = find_best_root_for_path(target_dir, db.list_roots())
    if target_root is None:
        raise HTTPException(status_code=400, detail="移動先フォルダは登録済み Vault Roots 配下である必要があります")
    target_root_id = target_root["id"]

    moved = []
    errors = []
    for pid in req.photo_ids:
        p = db.get_photo(pid)
        if not p:
            continue
        if p["folder_path"] == target_dir:
            continue
        try:
            new_path = safe_move_file(p["path"], target_dir)
            st = os.stat(new_path)
            fsize, mtime_ns = st.st_size, st.st_mtime_ns
            new_cache_key = make_cache_key(new_path, fsize, mtime_ns)

            # 移動先ルートのティア解像度で新 .webp 生成 → 成功時のみ旧 .webp 削除
            # （必ず cache_mgr.get_cache_dir() を渡す。失敗時は旧 .webp 保護＋cached_edge=0）
            meta = read_metadata_batch([new_path], scanner.exiftool_bin).get(new_path, {})
            res = scanner.replace_cache_for_photo(
                p["cache_key"],
                new_cache_key,
                new_path,
                target_root["tier"],
                orientation=meta.get("orientation"),
            )
            # A→B 移動時のみ migrated_from="A" を記録（B→A は "" へリセット、それ以外は既存維持）
            src_tier = p.get("root_tier") or ""
            dst_tier = target_root.get("tier") or ""
            if src_tier == "A" and dst_tier == "B":
                migrated_from = "A"
            elif src_tier == "B" and dst_tier == "A":
                migrated_from = ""
            else:
                migrated_from = None
            db.update_photo_moved(
                pid,
                new_path,
                target_dir,
                target_root_id,
                new_cache_key,
                res["cached_edge"],
                compute_file_sig(new_path, fsize),
                file_size=fsize,
                mtime_ns=mtime_ns,
                migrated_from=migrated_from,
                # width/height は既存値を保持（sips -Z 縮小値で上書きしない）
            )
            moved.append({"id": pid, "old_path": p["path"], "new_path": new_path, "cached_edge": res["cached_edge"]})
        except Exception as e:
            errors.append({"id": pid, "error": str(e)})

    return {"ok": True, "moved_count": len(moved), "moved": moved, "errors": errors}


# =========================================================
# STACKING GROUPS & MULTIPLE THINKING NOTES (BOARD RIGHT)
# =========================================================
class StackCreateReq(BaseModel):
    name: str
    initial_photo_id: Optional[int] = None


class StackUpdateReq(BaseModel):
    name: Optional[str] = None
    collapsed: Optional[bool] = None


class StackPhotoReq(BaseModel):
    photo_id: int


class StackNoteCreateReq(BaseModel):
    title: str = "思考メモ"
    body: str = ""


class StackNoteUpdateReq(BaseModel):
    title: Optional[str] = None
    body: Optional[str] = None


@app.get("/api/stacks")
def api_list_stacks():
    return {"stacks": db.list_stacks()}


@app.post("/api/stacks")
def api_create_stack(req: StackCreateReq):
    return {"stack": db.create_stack(req.name, req.initial_photo_id)}


@app.patch("/api/stacks/{stack_id}")
def api_update_stack(stack_id: int, req: StackUpdateReq):
    try:
        return {"stack": db.update_stack(stack_id, name=req.name, collapsed=req.collapsed)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Stack not found")


@app.delete("/api/stacks/{stack_id}")
def api_delete_stack(stack_id: int):
    db.delete_stack(stack_id)
    return {"ok": True}


@app.post("/api/stacks/{stack_id}/photos")
def api_add_stack_photo(stack_id: int, req: StackPhotoReq):
    db.add_photo_to_stack(stack_id, req.photo_id)
    return {"ok": True}


@app.delete("/api/stacks/{stack_id}/photos/{photo_id}")
def api_remove_stack_photo(stack_id: int, photo_id: int):
    db.remove_photo_from_stack(stack_id, photo_id)
    return {"ok": True}


@app.post("/api/stacks/{stack_id}/notes")
def api_add_stack_note(stack_id: int, req: StackNoteCreateReq):
    return {"note": db.add_stack_note(stack_id, req.title, req.body)}


@app.patch("/api/stack_notes/{note_id}")
def api_update_stack_note(note_id: int, req: StackNoteUpdateReq):
    try:
        return {"note": db.update_stack_note(note_id, title=req.title, body=req.body)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Note not found")


@app.delete("/api/stack_notes/{note_id}")
def api_delete_stack_note(note_id: int):
    db.delete_stack_note(note_id)
    return {"ok": True}


# =========================================================
# STUDIO PIPELINE HANDOFF (FINDER / AFFINITY / EXTERNAL)
# =========================================================
class HandoffReq(BaseModel):
    photo_id: int
    target: str  # "finder" | "affinity" | "layer_studio" | "greycard"


@app.post("/api/handoff")
def api_handoff(req: HandoffReq):
    p = db.get_photo(req.photo_id)
    if not p:
        raise HTTPException(status_code=404, detail="Photo not found")
    fpath = p["path"]
    if not os.path.exists(fpath):
        raise HTTPException(status_code=400, detail="対象ストレージがオフラインです")

    os_name = get_os_name()
    if req.target == "finder":
        if os_name == "Darwin":
            subprocess.Popen(["open", "-R", fpath])
            return {"ok": True, "message": f"Finderで表示しました: {p['filename']}"}
        elif os_name == "Linux":
            subprocess.Popen(["xdg-open", os.path.dirname(fpath)])
            return {"ok": True, "message": f"フォルダを開きました: {os.path.dirname(fpath)}"}
    elif req.target == "affinity":
        if os_name == "Darwin":
            for cand in [
                "/Applications/Affinity.app",
                "/Applications/Affinity Photo 2.app",
                "/Applications/Affinity Photo.app",
            ]:
                if os.path.exists(cand):
                    subprocess.Popen(["open", "-a", cand, fpath])
                    return {"ok": True, "message": f"{os.path.basename(cand)} で開きました: {p['filename']}"}
            return {"ok": False, "message": "Affinity アプリが見つかりませんでした"}
    elif req.target in ("layer_studio", "greycard"):
        return {
            "ok": True,
            "path": fpath,
            "message": f"パスを準備しました（クリップボードへコピー済み）: {fpath}",
        }

    return {"ok": False, "message": f"未対応の連携先です: {req.target}"}


# =========================================================
# MULTI-SELECT TAG BATCH (COPY / PASTE / UNDO)
# =========================================================
class BatchTagsReq(BaseModel):
    photo_ids: list[int]
    tags: list[str] = []
    mode: str = "merge"  # "merge" | "replace" | "restore"
    restore_map: Optional[dict[str, list[str]]] = None


@app.post("/api/photos/batch_tags")
def api_batch_tags(req: BatchTagsReq):
    if req.mode not in ("merge", "replace", "restore"):
        raise HTTPException(status_code=400, detail=f"未対応のモードです: {req.mode} (merge / replace / restore)")
    if not req.photo_ids:
        raise HTTPException(status_code=400, detail="対象の写真が選択されていません")
    if req.mode == "restore" and not req.restore_map:
        raise HTTPException(status_code=400, detail="mode='restore' には restore_map が必要です")
    try:
        category_prefixes = [c.get("prefix", "") for c in db.get_taxonomy() if c.get("prefix")]
        res = batch_update_tags(
            db,
            req.photo_ids,
            tags=req.tags,
            mode=req.mode,
            category_prefixes=category_prefixes,
            restore_map=req.restore_map,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, **res}


# =========================================================
# A-ARCHIVE: #A/ NAMESPACE FREE-TEXT TAG BATCH (ISOLATED 4 FIELDS)
# =========================================================
A_TAG_PREFIXES = {
    "place": "#A/場所/",
    "theme": "#A/テーマ/",
    "subject": "#A/被写体/",
    "other": "#A/その他/",
}


def _escape_like(v: str) -> str:
    return v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _a_tag_value(tag: str, prefix: str) -> str:
    """#A/<項目>/<値> から値を抽出する。prefix 長でスライスするため値に / を含んでも壊れない。"""
    return tag[len(prefix):] if tag.startswith(prefix) else ""


class ArchiveBatchTagsReq(BaseModel):
    photo_ids: list[int]
    mode: str = "merge"  # "merge" | "replace" | "restore"
    fields: Optional[dict[str, Optional[str]]] = None
    restore_map: Optional[dict[str, list[str]]] = None


@app.post("/api/archive/batch_tags")
def api_archive_batch_tags(req: ArchiveBatchTagsReq):
    """
    A画面の自由入力 4 項目（#A/場所/・#A/テーマ/・#A/被写体/・#A/その他/）の安全一括更新。
    - fields の値: null=維持 / ""=該当項目のみ削除 / 非空=該当項目のみ置換
    - mode="replace": #A/ 名前空間の 4 項目だけを完全置換（非 #A/ の正規タグは保持）
    - mode="restore": restore_map の変更前 #A/ タグ配列へ完全復元（Undo用）
    正規タグ（#A/ 以外）は絶対に壊さない。photos.updated_at も更新する。
    """
    if req.mode not in ("merge", "replace", "restore"):
        raise HTTPException(status_code=400, detail=f"未対応のモードです: {req.mode} (merge / replace / restore)")
    if not req.photo_ids:
        raise HTTPException(status_code=400, detail="対象の写真が選択されていません")
    if req.mode == "restore" and req.restore_map is None:
        raise HTTPException(status_code=400, detail="mode='restore' には restore_map が必要です")
    if req.mode in ("merge", "replace") and req.fields is None:
        raise HTTPException(status_code=400, detail="mode='merge' / 'replace' には fields が必要です")

    unique_ids = list(dict.fromkeys(int(pid) for pid in req.photo_ids))
    ts = now_iso()
    previous_tags: dict[str, list[str]] = {}
    missing_ids: list[int] = []
    updated_count = 0

    with db.connect() as conn:
        for pid in unique_ids:
            exists = conn.execute("SELECT 1 FROM photos WHERE id = ?", (pid,)).fetchone()
            if not exists:
                missing_ids.append(pid)
                continue

            rows = conn.execute(
                "SELECT tag FROM photo_tags WHERE photo_id = ? AND tag LIKE '#A/%'",
                (pid,),
            ).fetchall()
            old_a_tags = sorted(r["tag"] for r in rows)
            previous_tags[str(pid)] = old_a_tags

            if req.mode == "restore":
                restore_tags = sorted(
                    {t.strip() for t in (req.restore_map or {}).get(str(pid), []) if t and t.strip()}
                )
                keep_tags = [t for t in restore_tags if t.startswith("#A/")]
            else:
                # 現在の #A/ タグを項目別に分解
                current: dict[str, Optional[str]] = {k: None for k in A_TAG_PREFIXES}
                for t in old_a_tags:
                    for key, pref in A_TAG_PREFIXES.items():
                        if t.startswith(pref):
                            current[key] = _a_tag_value(t, pref)
                            break

                if req.mode == "replace":
                    for key in A_TAG_PREFIXES:
                        v = req.fields.get(key)
                        current[key] = "" if v is None else str(v).strip()
                else:  # merge
                    for key in A_TAG_PREFIXES:
                        if key not in req.fields:
                            continue  # キー未指定は既存値を維持
                        v = req.fields[key]
                        if v is None:
                            continue  # null は既存値を維持
                        current[key] = str(v).strip()  # "" なら削除、非空なら置換

                keep_tags = []
                for key, pref in A_TAG_PREFIXES.items():
                    v = current.get(key)
                    if v:
                        keep_tags.append(pref + v)
                keep_tags = sorted(set(keep_tags))

            # #A/ のみを原子的に入れ替える（正規タグは触らない）
            conn.execute(
                "DELETE FROM photo_tags WHERE photo_id = ? AND tag LIKE '#A/%'",
                (pid,),
            )
            if keep_tags:
                conn.executemany(
                    "INSERT OR IGNORE INTO photo_tags(photo_id, tag) VALUES (?, ?)",
                    [(pid, t) for t in keep_tags],
                )
            conn.execute("UPDATE photos SET updated_at = ? WHERE id = ?", (ts, pid))
            updated_count += 1

    return {
        "ok": True,
        "updated_count": updated_count,
        "missing_ids": missing_ids,
        "previous_tags": previous_tags,
        "mode": req.mode,
    }


# =========================================================
# A→B MIGRATED FLAG (整理完了)
# =========================================================
class ClearMigratedReq(BaseModel):
    photo_ids: list[int]
    remove_a_tags: bool = False


@app.post("/api/photos/clear_migrated")
def api_clear_migrated(req: ClearMigratedReq):
    """A→B 移行組の migrated_from フラグを解除する（任意で #A/ 旧タグも一括削除）。"""
    if not req.photo_ids:
        raise HTTPException(status_code=400, detail="対象の写真が選択されていません")
    res = db.clear_migrated_flag(req.photo_ids, remove_a_tags=req.remove_a_tags)
    return {"ok": True, **res}


# =========================================================
# WEBP CACHE FOLDER (VIEW / CHANGE / SAFE MIGRATE)
# =========================================================
@app.get("/api/cache/info")
def api_cache_info():
    return cache_mgr.get_info()


@app.get("/api/cache/status")
def api_cache_status():
    return cache_mgr.get_status()


class CacheChangeReq(BaseModel):
    target_path: str = ""
    mode: str = "move"  # "move" | "copy" | "switch_only" | "reset_default"


@app.post("/api/cache/change")
def api_cache_change(req: CacheChangeReq):
    try:
        return cache_mgr.apply_change(req.target_path, req.mode)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"キャッシュ保存先の変更に失敗しました: {e}")


@app.post("/api/cache/open")
def api_cache_open():
    cache_dir = cache_mgr.get_cache_dir()
    if not cache_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"キャッシュフォルダが存在しません: {cache_dir}")
    os_name = get_os_name()
    if os_name == "Darwin":
        subprocess.Popen(["open", str(cache_dir)])
    elif os_name == "Linux":
        subprocess.Popen(["xdg-open", str(cache_dir)])
    else:
        raise HTTPException(status_code=400, detail=f"未対応のOSです: {os_name}")
    return {"ok": True, "path": str(cache_dir)}
