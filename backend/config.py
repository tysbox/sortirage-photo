"""
backend/config.py
Sortriage 設定・対応拡張子・データ保存先・外部ツール検出
"""

from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path
from typing import Optional

APP_NAME = "SORTRIAGE"
APP_VERSION = "1.0.0"

# 対応拡張子（RAW + TIFF + PNG + JPEG + WebP）
RAW_EXTS = {
    ".cr3", ".cr2", ".crw", ".dng", ".arw", ".nef", ".nrw",
    ".raf", ".orf", ".rw2", ".pef", ".srw", ".iiq", ".3fr",
}
STANDARD_EXTS = {
    ".tif", ".tiff", ".png", ".jpg", ".jpeg", ".webp",
}
SUPPORTED_EXTS = RAW_EXTS | STANDARD_EXTS

# スキャン時に除外するシステム・隠しディレクトリ名
IGNORED_DIR_NAMES = {
    ".git", ".svn", ".hg", "__pycache__", "node_modules",
    ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
    "$RECYCLE.BIN", "System Volume Information", "@eaDir",
    ".sortriage_data", ".photovault",
}

# 単一WebPキャッシュ仕様（長辺1200px 1種類のみ）
MAX_PREVIEW_EDGE = 1200
WEBP_QUALITY = 80

# Vault Root 3段階プレビュー解像度（Tier A/B/C）は tier_manager.py で一元管理
from .tier_manager import PREVIEW_TIERS  # noqa: E402  (再エクスポート: 定義の二重管理を避ける)

# データディレクトリ（環境変数 SORTRIAGE_DATA_DIR で外付けSSD上等に変更可能）
BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = Path(os.environ.get("SORTRIAGE_DATA_DIR", str(BASE_DIR / ".sortriage_data"))).expanduser().resolve()
DB_PATH = DEFAULT_DATA_DIR / "sortriage.db"
CACHE_DIR = DEFAULT_DATA_DIR / "cache"

# サーバー動作フラグ（run.py から環境変数経由で設定）
ALLOW_LAN_EDIT = os.environ.get("SORTRIAGE_ALLOW_LAN_EDIT", "0") == "1"


def ensure_data_dirs(data_dir: Optional[Path] = None) -> tuple[Path, Path]:
    target = (data_dir or DEFAULT_DATA_DIR).expanduser().resolve()
    db_path = target / "sortriage.db"
    cache_dir = target / "cache"
    target.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return db_path, cache_dir


def normalize_ext(path_or_ext: str) -> str:
    """拡張子をUI・フィルタ表示用の統一大文字名へ正規化する。"""
    ext = Path(path_or_ext).suffix.lower() if "." in Path(path_or_ext).name else path_or_ext.lower()
    if not ext.startswith("."):
        ext = "." + ext
    if ext in (".tif", ".tiff"):
        return "TIFF"
    if ext in (".jpg", ".jpeg"):
        return "JPG"
    return ext.lstrip(".").upper()


def is_raw_ext(path_or_ext: str) -> bool:
    ext = Path(path_or_ext).suffix.lower() if "." in Path(path_or_ext).name else path_or_ext.lower()
    if not ext.startswith("."):
        ext = "." + ext
    return ext in RAW_EXTS


def find_exiftool() -> Optional[str]:
    candidates = [
        shutil.which("exiftool"),
        "/opt/homebrew/bin/exiftool",
        "/usr/local/bin/exiftool",
        "/usr/bin/exiftool",
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def get_os_name() -> str:
    return platform.system()  # "Darwin", "Linux", "Windows"
