"""
tier_manager.py
SORTRIAGE — Vault Root 単位の 3段階プレビュー解像度（Tier A / B / C）および
フォルダ移動時のキャッシュ入替・アプリ外移動検知（メタデータ保護）ヘルパー

配置先: backend/tier_manager.py（プロジェクト直下に置いても動作します）
依存: Python標準ライブラリのみ（追加pipインストール不要）
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

PREVIEW_TIERS: dict[str, dict[str, Any]] = {
    "A": {"label": "予備保管", "edge": 300, "quality": 72},
    "B": {"label": "作品化候補", "edge": 1200, "quality": 80},
    "C": {"label": "作品化済", "edge": 2400, "quality": 86},
}

# 既存DBマイグレーション時に既存1200pxキャッシュを誤って縮小しないための既定値
LEGACY_DEFAULT_TIER = "B"
# 新規Vault Root登録フォームの推奨初期値（必要に応じてUI側で変更可）
NEW_ROOT_DEFAULT_TIER = "A"

SIG_CHUNK_BYTES = 65536  # 64 KB
SIG_FULL_THRESHOLD = SIG_CHUNK_BYTES * 2  # 128 KB


def validate_tier(tier: str) -> str:
    """'A' / 'B' / 'C' を検証して大文字で返す。不正値は ValueError。"""
    if not isinstance(tier, str):
        raise ValueError(f"不正なティア指定です: {tier!r} (A / B / C のみ許可)")
    t = tier.strip().upper()
    if t not in PREVIEW_TIERS:
        raise ValueError(f"不正なティア指定です: {tier!r} (A / B / C のみ許可)")
    return t


def get_tier_spec(tier: str) -> dict[str, Any]:
    """ティア仕様 {'tier', 'label', 'edge', 'quality'} を返す。"""
    t = validate_tier(tier)
    spec = PREVIEW_TIERS[t]
    return {
        "tier": t,
        "label": str(spec["label"]),
        "edge": int(spec["edge"]),
        "quality": int(spec["quality"]),
    }


def make_cache_key(path: str, file_size: int, mtime_ns: int) -> str:
    """backend/scanner.py と同一仕様のキャッシュキー（SHA-1）。"""
    return hashlib.sha1(
        f"{path}|{file_size}|{mtime_ns}".encode("utf-8", errors="replace")
    ).hexdigest()


def compute_file_sig(filepath: str, file_size: Optional[int] = None) -> str:
    """
    アプリ外移動（Finder等）で同一ファイルを安全に検知するための軽量署名（SHA-1）。
    仕様（固定）:
      - 128KB (131072 bytes) 以下: 'FULL|<size>|' + 全バイト を SHA-1
      - 128KB 超:                  'EDGE|<size>|' + 先頭64KB + '|' + 末尾64KB を SHA-1
    ファイルが見つからない・読み取れない場合は空文字 '' を返す。
    """
    try:
        size = os.path.getsize(filepath) if file_size is None else int(file_size)
        if size < 0:
            return ""
        h = hashlib.sha1()
        with open(filepath, "rb") as f:
            if size <= SIG_FULL_THRESHOLD:
                h.update(f"FULL|{size}|".encode("ascii"))
                while True:
                    buf = f.read(SIG_CHUNK_BYTES)
                    if not buf:
                        break
                    h.update(buf)
            else:
                head = f.read(SIG_CHUNK_BYTES)
                f.seek(max(0, size - SIG_CHUNK_BYTES))
                tail = f.read(SIG_CHUNK_BYTES)
                h.update(f"EDGE|{size}|".encode("ascii"))
                h.update(head)
                h.update(b"|")
                h.update(tail)
        return h.hexdigest()
    except OSError:
        return ""


def _resolve_shard_webp(cache_dir: Path, cache_key: str) -> Optional[Path]:
    """cache_dir 配下の 2文字シャード WebP パスを安全検証付きで返す。"""
    if (
        not cache_key
        or len(cache_key) < 3
        or "/" in cache_key
        or "\\" in cache_key
        or ".." in cache_key
    ):
        return None
    base = Path(cache_dir).resolve()
    target = (base / cache_key[:2] / f"{cache_key}.webp").resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def delete_cache_webp(cache_dir: Path, cache_key: str) -> bool:
    """
    不要になった旧 cache_key の .webp を削除し、親の2文字シャードが空になれば掃除する。
    """
    base = Path(cache_dir).resolve()
    target = _resolve_shard_webp(base, cache_key)
    if target is None or not target.is_file():
        return False
    deleted = False
    try:
        target.unlink()
        deleted = True
    except OSError:
        return False

    shard_dir = target.parent
    if shard_dir != base and shard_dir.is_dir():
        try:
            if not any(shard_dir.iterdir()):
                shard_dir.rmdir()
        except OSError:
            pass
    return deleted


def replace_cache_for_photo(
    cache_dir: Path,
    old_cache_key: str,
    new_cache_key: str,
    filepath: str,
    target_tier: str,
    generate_fn: Callable[[str, Path, str, int, int, bool], tuple[bool, int, int]],
) -> dict[str, Any]:
    """
    写真移動・ティア変更時に『新解像度 .webp 生成 → 成功時のみ旧 .webp 削除』を安全に行う。

    generate_fn の引数契約:
      generate_fn(filepath, cache_dir, cache_key, max_edge, quality, force)
        -> (ok: bool, orig_width: int, orig_height: int)

    挙動:
      - old_cache_key == new_cache_key の場合: force=True で同一ファイルへ上書き (os.replace) し、削除は行わない。
      - old_cache_key != new_cache_key の場合: 新 .webp が生成・存在確認できてから旧 .webp を削除する。
      - 新 .webp 生成に失敗した場合: 旧 .webp を保護して残し、cached_edge=0 を返す（次回スキャンで再試行）。
    """
    spec = get_tier_spec(target_tier)
    edge = spec["edge"]
    quality = spec["quality"]
    base = Path(cache_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)

    ok, width, height = generate_fn(
        filepath, base, new_cache_key, edge, quality, True
    )
    new_path = _resolve_shard_webp(base, new_cache_key)
    new_exists = bool(
        ok and new_path is not None and new_path.is_file() and new_path.stat().st_size > 0
    )

    if not new_exists:
        return {
            "ok": False,
            "tier": spec["tier"],
            "cached_edge": 0,
            "old_deleted": False,
            "width": 0,
            "height": 0,
        }

    old_deleted = False
    if old_cache_key and old_cache_key != new_cache_key:
        old_deleted = delete_cache_webp(base, old_cache_key)

    return {
        "ok": True,
        "tier": spec["tier"],
        "cached_edge": edge,
        "old_deleted": old_deleted,
        "width": int(width or 0),
        "height": int(height or 0),
    }


def match_external_moves(
    stale_records: Iterable[dict[str, Any]],
    new_records: Iterable[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    オンライン Vault Roots 間で消えたファイル (stale_records) と新規発見ファイル (new_records) を
    (file_size, file_sig) で厳密に 1対1 照合し、アプリ外移動ペアを検出する。

    各 dict の必須キー:
      - stale_records: 'id', 'file_size', 'file_sig'（それ以外のキーはそのまま保持）
      - new_records:   'path', 'file_size', 'file_sig'（それ以外のキーはそのまま保持）

    重複コピーが同じ署名で複数存在する場合は曖昧さを避けるため照合せず、unmatched として返す。
    """
    stale_list = list(stale_records)
    new_list = list(new_records)

    stale_by_sig: dict[tuple[int, str], list[int]] = {}
    for idx, rec in enumerate(stale_list):
        sz = int(rec.get("file_size") or 0)
        sig = str(rec.get("file_sig") or "").strip()
        if sz > 0 and sig:
            stale_by_sig.setdefault((sz, sig), []).append(idx)

    new_by_sig: dict[tuple[int, str], list[int]] = {}
    for idx, rec in enumerate(new_list):
        sz = int(rec.get("file_size") or 0)
        sig = str(rec.get("file_sig") or "").strip()
        if sz > 0 and sig:
            new_by_sig.setdefault((sz, sig), []).append(idx)

    matched_stale_idx: set[int] = set()
    matched_new_idx: set[int] = set()
    matched_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for key, s_indices in stale_by_sig.items():
        n_indices = new_by_sig.get(key)
        if n_indices and len(s_indices) == 1 and len(n_indices) == 1:
            si = s_indices[0]
            ni = n_indices[0]
            matched_stale_idx.add(si)
            matched_new_idx.add(ni)
            matched_pairs.append((stale_list[si], new_list[ni]))

    unmatched_stale = [rec for idx, rec in enumerate(stale_list) if idx not in matched_stale_idx]
    unmatched_new = [rec for idx, rec in enumerate(new_list) if idx not in matched_new_idx]
    return matched_pairs, unmatched_stale, unmatched_new


def find_best_root_for_path(
    target_dir: str,
    roots: Iterable[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """
    target_dir を配下に持つ最も深い（パス長が最大の）Vault Root dict を返す。
    '/Volumes/SSD' と '/Volumes/SSD2' の誤一致を防ぐため Path.relative_to() を使用。
    """
    tgt = Path(target_dir).expanduser().resolve()
    best_root: Optional[dict[str, Any]] = None
    best_depth = -1

    for r in roots:
        raw_path = r.get("path")
        if not raw_path:
            continue
        rp = Path(str(raw_path)).expanduser().resolve()
        try:
            tgt.relative_to(rp)
        except ValueError:
            continue
        depth = len(rp.parts)
        if depth > best_depth:
            best_depth = depth
            best_root = r

    return best_root
