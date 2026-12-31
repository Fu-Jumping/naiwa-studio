"""Build and optionally serve the minimalist static GitHub Pages site for Naiwa Studio."""

from __future__ import annotations

import argparse
import functools
import http.server
import os
import re
import shutil
import sys
import uuid
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import APP_VERSION
from app.fs_utils import atomic_write_text, replace_file_with_retry

SITE_SRC_DIR = REPO_ROOT / "site"
ASSETS_SRC_DIR = REPO_ROOT / "assets"
DEFAULT_OUT_DIR = REPO_ROOT / "_local" / "site_dist"
SITE_BUILD_MARKER = ".naiwa-site-build"

CHARACTER_IDS = (
    "naiwa",
    "xiaonaiwa",
    "naidan",
    "naishu",
    "naidou",
    "naigou",
    "naimao",
    "naifen",
)

SHOWCASE_NAMES = (
    "oil_pond_naiwa",
    "azure_xiaonaiwa",
    "felt_naidan",
    "ramen_ukiyoe_naiwa",
    "shuimo_naishu",
    "picnic_group",
    "shuimo_sunglasses_xiaonaiwa",
    "clay_nap_naifen",
    "riso_cafe_naiwa",
)

UI_PREVIEW_NAMES = (
    "ui-preview-main",
    "ui-preview-result",
    "ui-preview-caption",
)

_HTML_REF_RE = re.compile(r'\b(?:src|href|content)="([^"]+)"', re.IGNORECASE)
_JS_ASSET_RE = re.compile(r'"(assets/[^"]+)"')


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(path, "is_junction") and path.is_junction():
            return True
    except OSError:
        return True
    return False


def _assert_no_symlink_or_junction_ancestors(out_dir: Path) -> None:
    """Walk every path prefix from filesystem root to leaf and reject symlinks/junctions."""
    abs_p = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
    parts = abs_p.parts
    if not parts:
        raise ValueError(f"Invalid output directory: {out_dir}")
    cur = Path(parts[0])
    if _is_link_or_junction(cur):
        raise ValueError(f"Refusing symlink/junction in output path: {cur}")
    for part in parts[1:]:
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent
        else:
            cur = cur / part
        if _is_link_or_junction(cur):
            raise ValueError(f"Refusing symlink/junction in output path: {cur}")


def _safe_prepare_out_dir(
    out_dir: Path,
    *,
    force_clean: bool = False,
    prepare_empty: bool = True,
) -> Path:
    _assert_no_symlink_or_junction_ancestors(out_dir)
    resolved = out_dir.resolve()
    repo_resolved = REPO_ROOT.resolve()
    local_resolved = (REPO_ROOT / "_local").resolve()
    site_ci_resolved = (REPO_ROOT / "_site").resolve()
    forbidden = {
        Path(resolved.anchor).resolve(),
        Path.home().resolve(),
        repo_resolved,
    }
    if resolved in forbidden or resolved in repo_resolved.parents:
        raise ValueError(f"Unsafe output directory refused: {resolved}")
    is_inside_repo = repo_resolved in resolved.parents
    if is_inside_repo:
        allowed_repo_out = (
            resolved.is_relative_to(local_resolved) and resolved != local_resolved
        ) or resolved == site_ci_resolved
        if not allowed_repo_out:
            raise ValueError(
                f"Output directory inside repo must be under _local/ or be _site: {resolved}"
            )
    if resolved.exists():
        if not resolved.is_dir():
            raise ValueError(f"Output path exists and is not a directory: {resolved}")
        is_non_empty = any(resolved.iterdir())
        if not is_inside_repo and is_non_empty:
            has_marker = (resolved / SITE_BUILD_MARKER).is_file()
            if not has_marker and not force_clean:
                raise ValueError(
                    f"Refusing to clean non-empty external directory without {SITE_BUILD_MARKER} marker "
                    f"(pass --force-clean to override): {resolved}"
                )
        if prepare_empty:
            shutil.rmtree(resolved)
    if prepare_empty:
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _strip_save_webp(src: Path, dst: Path, *, max_size: tuple[int, int] | None, quality: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        converted = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
        if max_size is not None:
            converted.thumbnail(max_size, Image.Resampling.LANCZOS)
        # Reconstruct clean image without EXIF/XMP/PNG text metadata
        clean = Image.new(converted.mode, converted.size)
        clean.paste(converted)
        clean.save(dst, format="WEBP", quality=quality, method=6)


def _strip_save_jpeg(src: Path, dst: Path, *, quality: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        rgb = im.convert("RGB")
        clean = Image.new("RGB", rgb.size)
        clean.paste(rgb)
        clean.save(dst, format="JPEG", quality=quality, optimize=True)


def _strip_save_png_square(src: Path, dst: Path, *, size: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        resized = im.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        clean = Image.new("RGBA", resized.size)
        clean.paste(resized)
        clean.save(dst, format="PNG", optimize=True)


def _is_local_ref(ref: str) -> bool:
    clean = ref.strip()
    if not clean or clean.startswith(("#", "http://", "https://", "mailto:", "data:")):
        return False
    if clean.endswith((".webp", ".png", ".jpg", ".jpeg", ".ico", ".css", ".js", ".svg")):
        return True
    return clean.startswith("assets/")


def verify_built_site(out_dir: Path) -> None:
    """Ensure rendered output contains zero unresolved placeholders and zero missing local assets."""
    out_resolved = out_dir.resolve()
    index_path = out_resolved / "index.html"
    if not index_path.is_file():
        raise FileNotFoundError(f"Missing built index.html in {out_resolved}")

    for name in ("index.html", "styles.css", "main.js"):
        fp = out_resolved / name
        if not fp.is_file():
            raise FileNotFoundError(f"Missing built site file: {fp}")
        text = fp.read_text(encoding="utf-8")
        if "{{" in text or "}}" in text:
            raise ValueError(f"Unresolved template placeholder found in {name}")

    index_text = index_path.read_text(encoding="utf-8")
    js_text = (out_resolved / "main.js").read_text(encoding="utf-8")

    refs: set[str] = set()
    for match in _HTML_REF_RE.finditer(index_text):
        cand = match.group(1).split("#", 1)[0].split("?", 1)[0].strip()
        if _is_local_ref(cand):
            refs.add(cand)
    for match in _JS_ASSET_RE.finditer(js_text):
        cand = match.group(1).split("#", 1)[0].split("?", 1)[0].strip()
        if cand:
            refs.add(cand)

    missing: list[str] = []
    for rel in sorted(refs):
        target = (out_resolved / rel).resolve()
        if not target.is_relative_to(out_resolved) or not target.is_file():
            missing.append(rel)
    if missing:
        raise FileNotFoundError(f"Missing referenced site assets in {out_resolved}: {missing}")


def _swap_dir_atomic(stage_dir: Path, target_dir: Path) -> None:
    """Swap `stage_dir` into `target_dir`, preserving previous directory on rollback if swap fails."""
    backup_dir: Path | None = None
    had_target = target_dir.exists()
    if had_target:
        backup_dir = target_dir.parent / f".{target_dir.name}.old_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        replace_file_with_retry(target_dir, backup_dir, retries=8, base_delay=0.04)
    try:
        replace_file_with_retry(stage_dir, target_dir, retries=8, base_delay=0.04)
    except BaseException:
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            try:
                replace_file_with_retry(backup_dir, target_dir, retries=6, base_delay=0.03)
            except OSError:
                pass
        raise
    if backup_dir is not None and backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def build_site(out_dir: Path = DEFAULT_OUT_DIR, *, force_clean: bool = False) -> dict[str, int | str]:
    """Build static GitHub Pages output directory from site/ and compressed assets/ into staging, then swap."""
    target = _safe_prepare_out_dir(out_dir, force_clean=force_clean, prepare_empty=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = target.parent / f".{target.name}.staging_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    stage_dir.mkdir(parents=True, exist_ok=False)

    try:
        # Copy core static files, substituting APP_VERSION
        for src in sorted(SITE_SRC_DIR.iterdir()):
            if not src.is_file():
                continue
            dst = stage_dir / src.name
            if src.suffix.lower() in (".html", ".css", ".js", ".xml", ".txt", ".json"):
                content = src.read_text(encoding="utf-8").replace("{{APP_VERSION}}", APP_VERSION)
                dst.write_text(content, encoding="utf-8")
            else:
                shutil.copy2(src, dst)

        (stage_dir / ".nojekyll").write_text("", encoding="utf-8")
        atomic_write_text(stage_dir / SITE_BUILD_MARKER, f"naiwa-site-build v{APP_VERSION}\n", encoding="utf-8")

        # Hero banner + Open Graph JPEG card
        hero_src = ASSETS_SRC_DIR / "hero-banner.png"
        _strip_save_webp(hero_src, stage_dir / "assets" / "hero-banner.webp", max_size=None, quality=88)
        _strip_save_jpeg(hero_src, stage_dir / "assets" / "og-banner.jpg", quality=88)

        # UI screenshots
        for name in UI_PREVIEW_NAMES:
            _strip_save_webp(
                ASSETS_SRC_DIR / f"{name}.png",
                stage_dir / "assets" / f"{name}.webp",
                max_size=(1600, 1600),
                quality=86,
            )

        # Curated showcase samples
        for name in SHOWCASE_NAMES:
            _strip_save_webp(
                ASSETS_SRC_DIR / "showcase" / f"{name}.png",
                stage_dir / "assets" / "showcase" / f"{name}.webp",
                max_size=(760, 1020),
                quality=84,
            )

        # Character front avatars
        for cid in CHARACTER_IDS:
            _strip_save_webp(
                ASSETS_SRC_DIR / "characters" / cid / "front.png",
                stage_dir / "assets" / "characters" / cid / "front.webp",
                max_size=(256, 256),
                quality=86,
            )

        # Favicons
        shutil.copy2(ASSETS_SRC_DIR / "naiwa_studio.ico", stage_dir / "assets" / "favicon.ico")
        _strip_save_png_square(
            ASSETS_SRC_DIR / "characters" / "xiaonaiwa" / "front.png",
            stage_dir / "assets" / "favicon-192.png",
            size=192,
        )

        verify_built_site(stage_dir)
        _swap_dir_atomic(stage_dir, target)
    except BaseException:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    files = [p for p in target.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files)
    return {
        "out_dir": str(target),
        "version": APP_VERSION,
        "file_count": len(files),
        "total_bytes": total_bytes,
    }


def serve_site(out_dir: Path, host: str = "127.0.0.1", port: int = 4173) -> None:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out_dir.resolve()))
    with http.server.ThreadingHTTPServer((host, port), handler) as httpd:
        print(f"Serving Naiwa Studio site at http://{host}:{port}/ (dir={out_dir.resolve()})", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the static GitHub Pages site for Naiwa Studio.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for built site.")
    parser.add_argument(
        "--force-clean",
        action="store_true",
        help="Allow cleaning an existing non-empty external output directory without a .naiwa-site-build marker.",
    )
    parser.add_argument("--serve", action="store_true", help="Serve the built site locally after building.")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind when using --serve.")
    parser.add_argument("--port", type=int, default=4173, help="Port to bind when using --serve.")
    args = parser.parse_args(argv)

    if args.port < 0 or args.port > 65535:
        parser.error("port must be between 0 and 65535")

    summary = build_site(args.out, force_clean=args.force_clean)
    mb = float(summary["total_bytes"]) / (1024 * 1024)
    print(
        f"Built Naiwa Studio site v{summary['version']}: "
        f"{summary['file_count']} files, {mb:.2f} MB -> {summary['out_dir']}"
    )
    if args.serve:
        serve_site(Path(str(summary["out_dir"])), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
