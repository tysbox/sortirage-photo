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
from .database import VaultDB
from .scanner import (
    ScanManager,
    cache_webp_path,
    extract_fullres_jpeg_bytes,
    generate_single_webp_cache,
    safe_move_file,
)
from .tag_batch import batch_update_tags

DB_PATH, CACHE_DIR = ensure_data_dirs()
db = VaultDB(DB_PATH)
scanner = ScanManager(db, CACHE_DIR)
cache_mgr = CacheManager(db, CACHE_DIR, scanner, ignored_dir_names=IGNORED_DIR_NAMES)

app = FastAPI(title=f"{APP_NAME} Darkroom Vault API", version=APP_VERSION)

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

# サーバーシャットダウン管理
shutdown_server_process = None

def stop_server():
    global shutdown_server_process
    if shutdown_server_process is not None:
        try:
            shutdown_server_process.terminate()
            shutdown_server_process = None
        except:
            pass
    return {'ok': True, 'message': 'サーバーを停止しました'}

# /api/shutdown エンドポイント
@app.route('/api/shutdown', methods=['GET'])
def api_shutdown():
    result = stop_server()
    return jsonify(result)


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
    scan_now: bool = True


class RootUpdateReq(BaseModel):
    enabled: Optional[bool] = None
    name: Optional[str] = None


@app.get("/api/roots")
def api_list_roots():
    return {"roots": db.list_roots()}


@app.post("/api/roots")
def api_add_root(req: RootCreateReq):
    if cache_mgr.is_migrating():
        raise HTTPException(status_code=409, detail="キャッシュ移行中のためスキャンを開始できません。移行完了後に再度お試しください。")
    try:
        root = db.add_root(req.path, req.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if req.scan_now:
        scanner.start_scan_async(root["id"])
    return {"root": root, "scan": scanner.get_status()}


@app.patch("/api/roots/{root_id}")
def api_update_root(root_id: int, req: RootUpdateReq):
    try:
        root = db.update_root(root_id, enabled=req.enabled, name=req.name)
        return {"root": root}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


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
def api_facets():
    return db.get_facets()


@app.get("/api/photos")
def api_query_photos(
    q: str = "",
    status: str = "all",
    camera: str = "",
    exts: str = "",
    tags: str = "",
    tag_logic: str = "AND",
    folder_path: str = "",
    sort: str = "date_desc",
    limit: int = Query(120, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    ext_list = [e.strip() for e in exts.split(",") if e.strip()] if exts else None
    tag_list = [t.strip() for t in tags.split("||") if t.strip()] if tags else None
    return db.query_photos(
        q=q,
        status=status,
        camera=camera,
        exts=ext_list,
        tags=tag_list,
        tag_logic=tag_logic,
        folder_path=folder_path,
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
def api_photo_preview(photo_id: int, w: Optional[int] = Query(None, ge=120, le=1200)):
    """
    単一1200px WebPキャッシュを配信。
    Android等から ?w=400 を指定された場合のみメモリ上で軽量リサイズして返却（ディスク追加消費ゼロ）。
    """
    p = db.get_photo(photo_id)
    if not p:
        raise HTTPException(status_code=404, detail="Photo not found")

    active_cache_dir = cache_mgr.get_cache_dir()
    cpath = cache_webp_path(active_cache_dir, p["cache_key"])
    if not cpath.exists():
        if os.path.isfile(p["path"]):
            ok, _, _ = generate_single_webp_cache(p["path"], active_cache_dir, p["cache_key"], exiftool_bin=scanner.exiftool_bin)
            if not ok:
                raise HTTPException(status_code=404, detail="Preview generation failed")
        else:
            raise HTTPException(status_code=404, detail="Offline file and cache missing")

    if w is not None and w < 1200:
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
    target_dir = str(Path(req.target_folder).expanduser().resolve())
    if not os.path.isdir(target_dir):
        raise HTTPException(status_code=400, detail=f"移動先フォルダがオンラインではありません: {target_dir}")

    # 移動先が属する root_id を特定
    roots = db.list_roots()
    target_root_id: Optional[int] = None
    best_len = -1
    for r in roots:
        rp = r["path"]
        if target_dir == rp or target_dir.startswith(rp + os.sep):
            if len(rp) > best_len:
                best_len = len(rp)
                target_root_id = r["id"]
    if target_root_id is None:
        raise HTTPException(status_code=400, detail="移動先フォルダは登録済み Vault Roots 配下である必要があります")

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
            db.update_photo_location(pid, new_path, target_dir, target_root_id)
            moved.append({"id": pid, "old_path": p["path"], "new_path": new_path})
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



# サーバーシャットダウン用のグローバル変数
shutdown_flag = False

def stop_server_process():
    global shutdown_flag
    shutdown_flag = True
    return {'ok': True, 'message': 'シャットダウン要求を受け付けました'}

# /api/shutdown エンドポイント
@app.route('/api/shutdown', methods=['GET'])
def api_shutdown():
    result = shutdown_server_process()
    return jsonify(result)
