"""
backend/scanner.py
マルチ・ルート並列スキャナ + ExifTool バッチ抽出 + 単一1200px WebPキャッシュ生成エンジン
RAW(.CR3/.CR2/.DNG/.ARW等) / TIFF / PNG / JPEG / WebP に完全対応
- RAWプレビュー抽出の3段フォールバック:
  1. ExifTool (-PreviewImage / -JpgFromRaw / -OtherImage / -ThumbnailImage)
  2. macOS ネイティブ sips (CoreImage RAWデコーダ・追加ソフト不要でCanon CR3対応)
  3. rawpy (LibRaw サムネイル抽出 / ハーフサイズ現像)
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import ExifTags, Image, ImageFile, ImageOps

from .config import (
    CACHE_DIR,
    IGNORED_DIR_NAMES,
    MAX_PREVIEW_EDGE,
    SUPPORTED_EXTS,
    WEBP_QUALITY,
    ensure_data_dirs,
    find_exiftool,
    get_os_name,
    is_raw_ext,
    normalize_ext,
)
from .database import VaultDB, now_iso
from .tier_manager import (
    compute_file_sig,
    delete_cache_webp,
    get_tier_spec,
    match_external_moves,
    replace_cache_for_photo,
)

try:
    import rawpy  # type: ignore
except ImportError:
    rawpy = None

try:
    import tifffile  # type: ignore
except ImportError:
    tifffile = None

Image.MAX_IMAGE_PIXELS = 300_000_000
ImageFile.LOAD_TRUNCATED_IMAGES = True


def find_sips() -> Optional[str]:
    if get_os_name() != "Darwin":
        return None
    for c in (shutil.which("sips"), "/usr/bin/sips"):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def make_cache_key(path: str, file_size: int, mtime_ns: int) -> str:
    h = hashlib.sha1(f"{path}|{file_size}|{mtime_ns}".encode("utf-8", errors="replace")).hexdigest()
    return h


def cache_webp_path(cache_dir: Path, cache_key: str) -> Path:
    sub = cache_dir / cache_key[:2]
    sub.mkdir(parents=True, exist_ok=True)
    return sub / f"{cache_key}.webp"


def _apply_exif_orientation(img: Image.Image, orientation: Optional[int]) -> Image.Image:
    """ExifToolから取得した本体Orientationを安全に適用する。"""
    if orientation == 3:
        return img.rotate(180, expand=True)
    if orientation == 6:
        return img.rotate(270, expand=True)
    if orientation == 8:
        return img.rotate(90, expand=True)
    return img


def _pil_to_8bit_rgb(img: Image.Image) -> Image.Image:
    """16-bit TIFF/PNG や RGBA / グレースケール画像を安全に 8-bit RGB へ正規化する。"""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I", "F"):
        arr = np.asarray(img, dtype=np.float32)
        mx = float(arr.max()) if arr.size else 1.0
        if mx > 255.0:
            scale = 65535.0 if mx > 1.0 else 1.0
            arr = np.clip(arr / scale * 255.0, 0, 255).astype(np.uint8)
        else:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        img = Image.fromarray(arr)
    if img.mode in ("RGBA", "LA", "PA"):
        bg = Image.new("RGB", img.size, (36, 32, 29))  # brownish charcoal background
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _decode_via_sips(filepath: str, max_edge: Optional[int] = None) -> Optional[Image.Image]:
    """macOS標準 sips (CoreImage) を使って .CR3 等を安全にJPEG経由で読み込む。"""
    sips_bin = find_sips()
    if not sips_bin:
        return None
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tmp_path = tf.name
        cmd = [sips_bin, "-s", "format", "jpeg", "-s", "formatOptions", "88"]
        if max_edge:
            cmd += ["-Z", str(max_edge)]
        cmd += [filepath, "--out", tmp_path]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode == 0 and os.path.isfile(tmp_path) and os.path.getsize(tmp_path) > 512:
            with Image.open(tmp_path) as im:
                im.load()
                return _pil_to_8bit_rgb(im.copy())
    except Exception as e:
        print(f"[SORTRIAGE WARN] sips decode failed for {os.path.basename(filepath)}: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def _load_pil_image(
    filepath: str,
    exiftool_bin: Optional[str] = None,
    max_edge: Optional[int] = None,
    orientation: Optional[int] = None,
) -> Optional[Image.Image]:
    """RAW / TIFF / PNG / JPEG / WebP を安全に PIL Image (8-bit RGB) として読み込む。"""
    ext = Path(filepath).suffix.lower()

    # 1. RAWファイル：ExifTool → macOS sips → rawpy の3段フォールバック
    if is_raw_ext(ext):
        et_bin = exiftool_bin or find_exiftool()
        if et_bin:
            for tag in ("-PreviewImage", "-JpgFromRaw", "-OtherImage", "-ThumbnailImage"):
                try:
                    proc = subprocess.run(
                        [et_bin, "-b", tag, filepath],
                        capture_output=True,
                        timeout=20,
                    )
                    if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 1024:
                        with Image.open(io.BytesIO(proc.stdout)) as im:
                            im.load()
                            has_embedded_orient = bool(im.getexif().get(274))
                            rgb = _pil_to_8bit_rgb(im.copy())
                            if not has_embedded_orient and orientation:
                                rgb = _apply_exif_orientation(rgb, orientation)
                            return rgb
                except Exception:
                    continue

        # 2段目: macOS ネイティブ CoreImage (sips) — 追加インストール不要で Canon CR3 をデコード可能
        sips_im = _decode_via_sips(filepath, max_edge=max_edge)
        if sips_im is not None:
            return sips_im

        # 3段目: rawpy (LibRaw)
        if rawpy is not None:
            try:
                with rawpy.imread(filepath) as raw:
                    try:
                        thumb = raw.extract_thumb()
                        if thumb.format == rawpy.ThumbFormat.JPEG:
                            with Image.open(io.BytesIO(thumb.data)) as im:
                                im.load()
                                rgb = _pil_to_8bit_rgb(im.copy())
                                if not im.getexif().get(274) and orientation:
                                    rgb = _apply_exif_orientation(rgb, orientation)
                                return rgb
                    except Exception:
                        pass
                    rgb_arr = raw.postprocess(use_camera_wb=True, half_size=True, output_bps=8)
                    return Image.fromarray(rgb_arr)
            except Exception as e:
                print(f"[SORTRIAGE WARN] rawpy failed for {os.path.basename(filepath)}: {e}")

        print(
            f"[SORTRIAGE ERROR] RAW decode failed: {filepath} "
            f"(exiftool={'OK' if et_bin else 'MISSING'}, "
            f"sips={'OK' if find_sips() else 'N/A'}, "
            f"rawpy={'OK' if rawpy is not None else 'MISSING'})"
        )
        return None

    # 2. TIFF / PNG / JPEG / WebP
    try:
        with Image.open(filepath) as im:
            im.load()
            return _pil_to_8bit_rgb(im.copy())
    except Exception:
        if ext in (".tif", ".tiff") and tifffile is not None:
            try:
                arr = tifffile.imread(filepath)
                if arr.ndim == 2:
                    arr = np.stack([arr, arr, arr], axis=-1)
                elif arr.ndim == 3 and arr.shape[-1] >= 3:
                    arr = arr[..., :3]
                if arr.dtype != np.uint8:
                    arr_f = arr.astype(np.float32)
                    lo, hi = float(arr_f.min()), float(arr_f.max())
                    if hi > lo:
                        arr_u8 = np.clip((arr_f - lo) / (hi - lo) * 255.0, 0, 255).astype(np.uint8)
                    else:
                        arr_u8 = np.zeros_like(arr_f, dtype=np.uint8)
                else:
                    arr_u8 = arr
                return Image.fromarray(arr_u8).convert("RGB")
            except Exception:
                return None
        # macOSなら壊れかけたTIFF等もsipsで救済を試みる
        return _decode_via_sips(filepath, max_edge=max_edge)


def generate_single_webp_cache(
    filepath: str,
    cache_dir: Path,
    cache_key: str,
    exiftool_bin: Optional[str] = None,
    max_edge: int = MAX_PREVIEW_EDGE,
    quality: int = WEBP_QUALITY,
    orientation: Optional[int] = None,
    force: bool = False,
) -> tuple[bool, int, int]:
    """
    単一キャッシュ仕様：長辺1200px WebP を1枚だけ生成する。
    force=True のときは既存 .webp があってもスキップせず再生成する（原子的上書き）。
    """
    out_path = cache_webp_path(cache_dir, cache_key)
    if not force and out_path.exists() and out_path.stat().st_size > 200:
        return True, 0, 0

    im = _load_pil_image(filepath, exiftool_bin=exiftool_bin, max_edge=max_edge, orientation=orientation)
    if im is None:
        return False, 0, 0

    orig_w, orig_h = im.size
    if max(orig_w, orig_h) > max_edge:
        im.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)

    tmp_path = out_path.with_suffix(".tmp.webp")
    try:
        im.save(tmp_path, format="WEBP", quality=quality, method=4)
        os.replace(tmp_path, out_path)
        return True, orig_w, orig_h
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return False, 0, 0


def extract_fullres_jpeg_bytes(filepath: str, exiftool_bin: Optional[str] = None) -> Optional[bytes]:
    """Lightbox『100% 原寸確認』用のオンデマンド原寸JPEG生成（ディスクに保存しない）。"""
    if not os.path.isfile(filepath):
        return None
    et_bin = exiftool_bin or find_exiftool()
    if is_raw_ext(filepath) and et_bin:
        for tag in ("-JpgFromRaw", "-PreviewImage", "-OtherImage"):
            try:
                proc = subprocess.run([et_bin, "-b", tag, filepath], capture_output=True, timeout=20)
                if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 4096:
                    return proc.stdout
            except Exception:
                continue
    im = _load_pil_image(filepath, exiftool_bin=et_bin, max_edge=None)
    if im is None:
        return None
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _format_shutter(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, str):
        return val if val.endswith("s") else f"{val}s"
    try:
        f = float(val)
        if f <= 0:
            return ""
        if f >= 1.0:
            return f"{f:.1f}s".replace(".0s", "s")
        denom = max(1, int(round(1.0 / f)))
        return f"1/{denom}s"
    except Exception:
        return str(val)


def _format_aperture(val: Any) -> str:
    if val is None or val == "":
        return ""
    try:
        return f"f/{float(val):.1f}"
    except Exception:
        return str(val)


def _format_ev(val: Any) -> str:
    if val is None or val == "":
        return ""
    try:
        f = float(val)
        sign = "+" if f > 0 else ""
        return f"{sign}{f:.1f} EV"
    except Exception:
        return str(val)


def _parse_exif_date(raw_dt: Any, fallback_mtime_ns: int) -> str:
    if isinstance(raw_dt, str) and len(raw_dt) >= 10:
        s = raw_dt.strip()
        date_part = s[:10].replace(":", "-")
        time_part = s[11:19] if len(s) >= 16 else "00:00:00"
        return f"{date_part} {time_part}"
    dt = datetime.datetime.fromtimestamp(fallback_mtime_ns / 1e9)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def read_metadata_batch(filepaths: list[str], exiftool_bin: Optional[str]) -> dict[str, dict[str, Any]]:
    """ExifTool で最大80件ずつ一括EXIF取得。未インストール時は Pillow EXIF にフォールバック。"""
    meta_map: dict[str, dict[str, Any]] = {}
    if not filepaths:
        return meta_map

    et_bin = exiftool_bin or find_exiftool()
    if et_bin:
        chunk_size = 80
        for i in range(0, len(filepaths), chunk_size):
            chunk = filepaths[i : i + chunk_size]
            cmd = [
                et_bin,
                "-j",
                "-n",
                "-Model",
                "-LensModel",
                "-LensID",
                "-LensType",
                "-FocalLength",
                "-FNumber",
                "-ExposureTime",
                "-ISO",
                "-ExposureCompensation",
                "-DateTimeOriginal",
                "-CreateDate",
                "-ImageWidth",
                "-ImageHeight",
                "-Orientation",
                "--",
            ] + chunk
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
                if proc.returncode == 0 and proc.stdout.strip():
                    for item in json.loads(proc.stdout):
                        sf = item.get("SourceFile")
                        if not sf:
                            continue
                        st = os.stat(sf)
                        lens = item.get("LensModel") or item.get("LensID") or item.get("LensType") or ""
                        focal = 0.0
                        try:
                            if item.get("FocalLength") is not None:
                                focal = round(float(item["FocalLength"]), 1)
                        except Exception:
                            focal = 0.0
                        iso = 0
                        try:
                            if item.get("ISO") is not None:
                                iso = int(float(str(item["ISO"]).split()[0]))
                        except Exception:
                            iso = 0
                        orient = None
                        try:
                            if item.get("Orientation") is not None:
                                orient = int(item["Orientation"])
                        except Exception:
                            orient = None
                        meta_map[sf] = {
                            "taken_at": _parse_exif_date(item.get("DateTimeOriginal") or item.get("CreateDate"), st.st_mtime_ns),
                            "camera": str(item.get("Model") or "").strip(),
                            "lens": str(lens).strip(),
                            "focal": focal,
                            "aperture": _format_aperture(item.get("FNumber")),
                            "shutter": _format_shutter(item.get("ExposureTime")),
                            "iso": iso,
                            "ev": _format_ev(item.get("ExposureCompensation")),
                            "width": int(item.get("ImageWidth") or 0),
                            "height": int(item.get("ImageHeight") or 0),
                            "orientation": orient,
                        }
            except Exception as e:
                print(f"[SORTRIAGE WARN] exiftool batch metadata error: {e}")

    for fp in filepaths:
        if fp in meta_map:
            continue
        try:
            st = os.stat(fp)
            entry = {
                "taken_at": _parse_exif_date(None, st.st_mtime_ns),
                "camera": "",
                "lens": "",
                "focal": 0.0,
                "aperture": "",
                "shutter": "",
                "iso": 0,
                "ev": "",
                "width": 0,
                "height": 0,
                "orientation": None,
            }
            if not is_raw_ext(fp):
                try:
                    with Image.open(fp) as im:
                        entry["width"], entry["height"] = im.size
                        exif = im.getexif()
                        if exif:
                            tag_by_name = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
                            entry["camera"] = str(tag_by_name.get("Model") or "").strip()
                            if tag_by_name.get("DateTimeOriginal") or tag_by_name.get("DateTime"):
                                entry["taken_at"] = _parse_exif_date(
                                    tag_by_name.get("DateTimeOriginal") or tag_by_name.get("DateTime"),
                                    st.st_mtime_ns,
                                )
                            if tag_by_name.get("LensModel"):
                                entry["lens"] = str(tag_by_name.get("LensModel")).strip()
                except Exception:
                    pass
            meta_map[fp] = entry
        except OSError:
            continue

    return meta_map


def safe_move_file(src_path: str, dst_dir: str) -> str:
    """同一SSD内なら高速リネーム、異なるSSD/ボリューム間ならSHA-256検証付きコピー＆削除で安全移動。"""
    src = Path(src_path)
    dst_folder = Path(dst_dir)
    if not src.is_file():
        raise FileNotFoundError(f"移動元ファイルが見つかりません: {src_path}")
    if not dst_folder.is_dir():
        raise NotADirectoryError(f"移動先フォルダが存在しません: {dst_dir}")

    dst = dst_folder / src.name
    if src.resolve() == dst.resolve():
        return str(dst)

    if dst.exists():
        stem, suffix = src.stem, src.suffix
        idx = 1
        while True:
            cand = dst_folder / f"{stem}_{idx}{suffix}"
            if not cand.exists():
                dst = cand
                break
            idx += 1

    try:
        os.rename(src, dst)
        return str(dst)
    except OSError:
        tmp_dst = dst.with_name(dst.name + ".sortriage_tmp")
        h_src = hashlib.sha256()
        h_dst = hashlib.sha256()
        with open(src, "rb") as f_in, open(tmp_dst, "wb") as f_out:
            while True:
                buf = f_in.read(1024 * 1024)
                if not buf:
                    break
                h_src.update(buf)
                f_out.write(buf)
                h_dst.update(buf)
        shutil.copystat(src, tmp_dst)
        if h_src.hexdigest() != h_dst.hexdigest():
            tmp_dst.unlink(missing_ok=True)
            raise IOError("クロスボリューム移動のSHA-256検証に失敗しました")
        os.replace(tmp_dst, dst)
        src.unlink()
        return str(dst)


class ScanManager:
    def __init__(self, db: VaultDB, cache_dir: Optional[Path] = None):
        self.db = db
        if cache_dir is None:
            _, resolved_cache = ensure_data_dirs()
            self.cache_dir = resolved_cache
        else:
            cache_dir.mkdir(parents=True, exist_ok=True)
            self.cache_dir = cache_dir
        self.exiftool_bin = find_exiftool()
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "scanning": False,
            "current_root": "",
            "total_found": 0,
            "processed": 0,
            "added": 0,
            "updated": 0,
            "removed": 0,
            "errors": 0,
            "last_message": "待機中",
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def set_cache_dir(self, new_cache_dir: Path) -> None:
        """キャッシュ保存先をスレッドセーフに切替える（CacheManager から呼ばれる）。"""
        resolved = Path(new_cache_dir).expanduser().resolve()
        with self._lock:
            resolved.mkdir(parents=True, exist_ok=True)
            self.cache_dir = resolved

    def replace_cache_for_photo(
        self,
        old_cache_key: str,
        new_cache_key: str,
        filepath: str,
        target_tier: str,
        orientation: Optional[int] = None,
    ) -> dict[str, Any]:
        """
        tier_manager.replace_cache_for_photo() への薄いラッパー。
        常に self.cache_dir と self.exiftool_bin を使用する。
        orientation は呼び出し側が事前取得した EXIF Orientation を渡す
        （単枚処理のみ read_metadata_batch([filepath]) で補完可）。
        """
        return replace_cache_for_photo(
            self.cache_dir,
            old_cache_key,
            new_cache_key,
            filepath,
            target_tier,
            lambda fp, cdir, ckey, edge, quality, force: generate_single_webp_cache(
                fp,
                cdir,
                ckey,
                exiftool_bin=self.exiftool_bin,
                max_edge=edge,
                quality=quality,
                orientation=orientation,
                force=force,
            ),
        )

    def start_scan_async(self, root_id: Optional[int] = None) -> bool:
        with self._lock:
            if self._state["scanning"]:
                return False
            self._state.update(
                {
                    "scanning": True,
                    "current_root": "",
                    "total_found": 0,
                    "processed": 0,
                    "added": 0,
                    "updated": 0,
                    "removed": 0,
                    "errors": 0,
                    "last_message": "スキャンを開始しました...",
                }
            )
        t = threading.Thread(target=self.scan_sync, args=(root_id,), daemon=True)
        t.start()
        return True

    def scan_sync(self, root_id: Optional[int] = None) -> dict[str, Any]:
        """
        2フェーズ差分スキャン（アプリ外移動のメタデータ保護対応）:
          Phase 1: オンラインルートのみ探索し、stale/new レコードを収集（オフラインルートは絶対に stale 判定しない）
          Phase 2: tier_manager.match_external_moves() で (file_size, file_sig) 1対1照合し、
                   マッチ分は id 維持 UPDATE（update_photo_moved）＋新ティア解像度の .webp 入替
          Phase 3: 未マッチ stale は DELETE ＋旧 .webp 掃除、未マッチ new は新規登録
        アプリ外移動（別ドライブ間）は「全スキャン」時に自動検知されます。
        """
        # 後から exiftool をインストールしても再検出できるよう毎回確認
        self.exiftool_bin = find_exiftool()
        with self._lock:
            self._state["scanning"] = True
        try:
            roots = self.db.list_roots()
            targets = [r for r in roots if (root_id is None and r["enabled"]) or (r["id"] == root_id)]

            all_stale: list[dict[str, Any]] = []
            all_new: list[dict[str, Any]] = []
            per_root: dict[int, dict[str, Any]] = {}

            # ---------- Phase 1: 探索・収集 ----------
            for root in targets:
                rpath = root["path"]
                rid = root["id"]
                if not os.path.isdir(rpath):
                    # オフライン保護: ディスクに無いルートは絶対に stale 判定・削除しない
                    with self._lock:
                        self._state["last_message"] = f"オフラインのためスキップ: {root['name']}"
                    continue

                with self._lock:
                    self._state["current_root"] = root["name"]
                    self._state["last_message"] = f"探索中: {root['name']} ..."

                discovered: dict[str, tuple[int, int]] = {}
                for dirpath, dirnames, filenames in os.walk(rpath):
                    dirnames[:] = [
                        d for d in dirnames
                        if d not in IGNORED_DIR_NAMES and not d.startswith(".")
                    ]
                    for fn in filenames:
                        if fn.startswith(".") or fn.startswith("._"):
                            continue
                        ext = Path(fn).suffix.lower()
                        if ext not in SUPPORTED_EXTS:
                            continue
                        full = os.path.join(dirpath, fn)
                        try:
                            st = os.stat(full)
                            discovered[full] = (st.st_size, st.st_mtime_ns)
                        except OSError:
                            continue

                with self._lock:
                    self._state["total_found"] += len(discovered)

                with self.db.connect() as conn:
                    existing_rows = conn.execute(
                        "SELECT id, path, file_size, mtime_ns, cache_key, cached_edge, file_sig FROM photos WHERE root_id = ?",
                        (rid,),
                    ).fetchall()
                existing_map = {r["path"]: dict(r) for r in existing_rows}

                # 既存行で file_sig が空のものはディスク上にあればここで補完する
                for pfull, ex in existing_map.items():
                    if not (ex.get("file_sig") or "").strip() and pfull in discovered:
                        sig = compute_file_sig(pfull)
                        if sig:
                            with self.db.connect() as conn:
                                conn.execute("UPDATE photos SET file_sig = ? WHERE id = ?", (sig, ex["id"]))
                            ex["file_sig"] = sig

                stale_records = [
                    {
                        "id": ex["id"],
                        "path": pfull,
                        "file_size": ex["file_size"],
                        "file_sig": ex.get("file_sig") or "",
                        "cache_key": ex["cache_key"],
                        "cached_edge": ex.get("cached_edge") or 0,
                        "src_tier": root["tier"],
                    }
                    for pfull, ex in existing_map.items()
                    if pfull not in discovered
                ]

                new_records = []
                to_index: list[tuple[str, int, int, bool]] = []
                for full, (fsize, mtime_ns) in discovered.items():
                    ex = existing_map.get(full)
                    if ex is None:
                        to_index.append((full, fsize, mtime_ns, True))
                    else:
                        ckey = ex["cache_key"]
                        cpath = cache_webp_path(self.cache_dir, ckey)
                        target_edge = get_tier_spec(root["tier"])["edge"]
                        if (
                            ex["file_size"] != fsize
                            or ex["mtime_ns"] != mtime_ns
                            or not cpath.exists()
                            or (ex.get("cached_edge") or 0) != target_edge
                        ):
                            to_index.append((full, fsize, mtime_ns, False))
                        else:
                            with self._lock:
                                self._state["processed"] += 1

                per_root[rid] = {
                    "root": root,
                    "existing_map": existing_map,
                    "stale_records": stale_records,
                    "to_index": to_index,
                }
                all_stale.extend(stale_records)

            # ---------- Phase 2: アプリ外移動の1対1照合 ----------
            # 別ドライブ間のアプリ外移動は全ルートスキャン時（root_id is None）のみ照合し、
            # 1ルート指定スキャンでは同一ルート内移動のみを対象にする。
            if root_id is None:
                # 新規発見ファイルの仮レコード（file_sig はディスクから即時計算）
                for rid, info in per_root.items():
                    root = info["root"]
                    for full, fsize, mtime_ns, is_new in info["to_index"]:
                        if not is_new:
                            continue
                        all_new.append(
                            {
                                "root_id": rid,
                                "root_tier": root["tier"],
                                "path": full,
                                "file_size": fsize,
                                "mtime_ns": mtime_ns,
                                "file_sig": compute_file_sig(full),
                            }
                        )
                matched_pairs, unmatched_stale, unmatched_new = match_external_moves(all_stale, all_new)
            else:
                info = next(iter(per_root.values()), None)
                if info is not None:
                    root = info["root"]
                    for full, fsize, mtime_ns, is_new in info["to_index"]:
                        if not is_new:
                            continue
                        all_new.append(
                            {
                                "root_id": root["id"],
                                "root_tier": root["tier"],
                                "path": full,
                                "file_size": fsize,
                                "mtime_ns": mtime_ns,
                                "file_sig": compute_file_sig(full),
                            }
                        )
                    # 同一ルート内移動のみ照合
                    matched_pairs, unmatched_stale, unmatched_new = match_external_moves(
                        info["stale_records"], all_new
                    )
                else:
                    matched_pairs, unmatched_stale, unmatched_new = [], [], []

            stale_by_id = {rec["id"]: rec for rec in all_stale}
            matched_stale_ids = {pair[0]["id"] for pair in matched_pairs}
            matched_new_paths = {pair[1]["path"] for pair in matched_pairs}

            # マッチ分（アプリ外移動）: id 維持 UPDATE ＋新ティア解像度の .webp 入替
            for stale_rec, new_rec in matched_pairs:
                self._apply_external_move(stale_rec, new_rec)

            # ---------- Phase 3: 未マッチ分の処理 ----------
            # 未マッチ stale: DB から DELETE ＋旧 .webp 掃除
            for rid, info in per_root.items():
                for rec in info["stale_records"]:
                    if rec["id"] in matched_stale_ids:
                        continue
                    with self.db.connect() as conn:
                        conn.execute("DELETE FROM photos WHERE id = ?", (rec["id"],))
                    delete_cache_webp(self.cache_dir, rec["cache_key"])
                    with self._lock:
                        self._state["removed"] += 1

            # 未マッチ new / 既存更新分: 従来どおりのバッチ生成・登録
            for rid, info in per_root.items():
                root = info["root"]
                remaining = [
                    item for item in info["to_index"]
                    if not (item[3] and item[0] in matched_new_paths)
                ]
                if remaining:
                    self._scan_root_batch(rid, root, remaining)
                self.db.mark_root_scanned(rid)

            with self._lock:
                err_suffix = f", エラー: {self._state['errors']}" if self._state["errors"] else ""
                self._state["last_message"] = (
                    f"スキャン完了 (新規: {self._state['added']}, 更新: {self._state['updated']}, "
                    f"削除: {self._state['removed']}, 外部移動: {len(matched_pairs)}{err_suffix})"
                )
        finally:
            with self._lock:
                self._state["scanning"] = False
        return self.get_status()

    def _apply_external_move(self, stale_rec: dict[str, Any], new_rec: dict[str, Any]) -> None:
        """
        アプリ外移動マッチ分: 旧 .webp を保護しつつ新ティア解像度へ入替し、id 維持 UPDATE する。
        migrated_from は A→B のときだけ "A" を記録、B→A のときは "" へリセット、
        それ以外（A↔A / B↔B / B→C）では None（既存値維持）とする。
        """
        new_path = new_rec["path"]
        fsize = new_rec["file_size"]
        mtime_ns = new_rec["mtime_ns"]
        new_ckey = make_cache_key(new_path, fsize, mtime_ns)
        meta = read_metadata_batch([new_path], self.exiftool_bin).get(new_path, {})
        res = self.replace_cache_for_photo(
            stale_rec["cache_key"],
            new_ckey,
            new_path,
            new_rec["root_tier"],
            orientation=meta.get("orientation"),
        )
        src_tier = stale_rec.get("src_tier") or ""
        dst_tier = new_rec.get("root_tier") or ""
        if src_tier == "A" and dst_tier == "B":
            migrated_from = "A"
        elif src_tier == "B" and dst_tier == "A":
            migrated_from = ""
        else:
            migrated_from = None
        if res["ok"]:
            self.db.update_photo_moved(
                stale_rec["id"],
                new_path,
                os.path.dirname(new_path),
                new_rec["root_id"],
                new_ckey,
                res["cached_edge"],
                new_rec["file_sig"],
                file_size=fsize,
                mtime_ns=mtime_ns,
                migrated_from=migrated_from,
                # width/height は既存値を保持（sips 縮小デコード値で上書きしない）
            )
            with self._lock:
                self._state["updated"] += 1
                self._state["last_message"] = f"アプリ外移動を検出しメタデータを保護: {os.path.basename(new_path)}"
        else:
            # 新 .webp 生成失敗: 旧 .webp は保護済み。DB は新パスへ UPDATE し、
            # cached_edge=0 として次回スキャンで再試行させる。
            self.db.update_photo_moved(
                stale_rec["id"],
                new_path,
                os.path.dirname(new_path),
                new_rec["root_id"],
                new_ckey,
                0,
                new_rec["file_sig"],
                file_size=fsize,
                mtime_ns=mtime_ns,
                migrated_from=migrated_from,
            )
            with self._lock:
                self._state["errors"] += 1

    def _scan_root_batch(self, rid: int, root: dict[str, Any], to_index: list[tuple[str, int, int, bool]]) -> None:
        """新規・更新ファイルのバッチ生成（ティア解像度・file_sig・cached_edge 対応）。"""
        spec = get_tier_spec(root["tier"])
        target_edge = spec["edge"]
        target_quality = spec["quality"]

        meta_map = read_metadata_batch([t[0] for t in to_index], self.exiftool_bin)
        max_workers = min(8, max(2, os.cpu_count() or 4))

        def _process_one(item: tuple[str, int, int, bool]) -> dict[str, Any]:
            full, fsize, mtime_ns, is_new = item
            ckey = make_cache_key(full, fsize, mtime_ns)
            meta = meta_map.get(full, {})
            ok, cw, ch = generate_single_webp_cache(
                full,
                self.cache_dir,
                ckey,
                exiftool_bin=self.exiftool_bin,
                max_edge=target_edge,
                quality=target_quality,
                orientation=meta.get("orientation"),
                force=True,
            )
            w = meta.get("width") or cw
            h = meta.get("height") or ch
            return {
                "full": full,
                "fsize": fsize,
                "mtime_ns": mtime_ns,
                "is_new": is_new,
                "ckey": ckey,
                "ok": ok,
                "meta": meta,
                "width": w,
                "height": h,
                "file_sig": compute_file_sig(full),
                "cached_edge": target_edge if ok else 0,
            }

        ts = now_iso()
        batch_records: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_process_one, it) for it in to_index]
            for fut in as_completed(futures):
                res = fut.result()
                batch_records.append(res)
                with self._lock:
                    self._state["processed"] += 1
                    if not res["ok"]:
                        self._state["errors"] += 1
                    self._state["last_message"] = (
                        f"{root['name']}: {self._state['processed']}/{self._state['total_found']} 処理中"
                    )
                if len(batch_records) >= 50:
                    self._commit_batch(rid, batch_records, ts)
                    batch_records.clear()

        if batch_records:
            self._commit_batch(rid, batch_records, ts)

    def _commit_batch(self, root_id: int, records: list[dict[str, Any]], ts: str) -> None:
        added_n = 0
        updated_n = 0
        with self.db.connect() as conn:
            for r in records:
                full = r["full"]
                fn = os.path.basename(full)
                title = Path(fn).stem
                folder = os.path.dirname(full)
                ext = normalize_ext(fn)
                m = r["meta"]
                if r["is_new"]:
                    conn.execute(
                        """
                        INSERT INTO photos(
                            root_id, path, folder_path, filename, title, ext,
                            file_size, mtime_ns, cache_key, taken_at,
                            camera, lens, focal, aperture, shutter, iso, ev,
                            width, height, cached_edge, file_sig, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(path) DO UPDATE SET
                            file_size = excluded.file_size,
                            mtime_ns = excluded.mtime_ns,
                            cache_key = excluded.cache_key,
                            taken_at = excluded.taken_at,
                            camera = excluded.camera,
                            lens = excluded.lens,
                            focal = excluded.focal,
                            aperture = excluded.aperture,
                            shutter = excluded.shutter,
                            iso = excluded.iso,
                            ev = excluded.ev,
                            width = excluded.width,
                            height = excluded.height,
                            cached_edge = excluded.cached_edge,
                            file_sig = excluded.file_sig,
                            updated_at = excluded.updated_at
                        """,
                        (
                            root_id, full, folder, fn, title, ext,
                            r["fsize"], r["mtime_ns"], r["ckey"], m.get("taken_at", ""),
                            m.get("camera", ""), m.get("lens", ""), float(m.get("focal") or 0.0),
                            m.get("aperture", ""), m.get("shutter", ""), int(m.get("iso") or 0),
                            m.get("ev", ""), int(r["width"] or 0), int(r["height"] or 0),
                            int(r.get("cached_edge") or 0), str(r.get("file_sig") or ""),
                            ts, ts,
                        ),
                    )
                    added_n += 1
                else:
                    conn.execute(
                        """
                        UPDATE photos
                        SET file_size=?, mtime_ns=?, cache_key=?, taken_at=?,
                            camera=?, lens=?, focal=?, aperture=?, shutter=?, iso=?, ev=?,
                            width=?, height=?, cached_edge=?, file_sig=?, updated_at=?
                        WHERE path=?
                        """,
                        (
                            r["fsize"], r["mtime_ns"], r["ckey"], m.get("taken_at", ""),
                            m.get("camera", ""), m.get("lens", ""), float(m.get("focal") or 0.0),
                            m.get("aperture", ""), m.get("shutter", ""), int(m.get("iso") or 0),
                            m.get("ev", ""), int(r["width"] or 0), int(r["height"] or 0),
                            int(r.get("cached_edge") or 0), str(r.get("file_sig") or ""),
                            ts, full,
                        ),
                    )
                    updated_n += 1
        with self._lock:
            self._state["added"] += added_n
            self._state["updated"] += updated_n
