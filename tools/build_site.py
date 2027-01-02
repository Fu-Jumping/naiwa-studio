"""Build and optionally serve the minimalist static GitHub Pages site for Naiwa Studio."""

from __future__ import annotations

import argparse
import functools
import http.server
import re
import shutil
import socket
import sys
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import APP_VERSION

SITE_SRC_DIR = REPO_ROOT / "site"
ASSETS_SRC_DIR = REPO_ROOT / "assets"
DEFAULT_OUT_DIR = REPO_ROOT / "_local" / "site_dist"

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
_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")


def _safe_prepare_out_dir(out_dir: Path) -> Path:
    if out_dir.is_symlink() or (hasattr(out_dir, "is_junction") and out_dir.is_junction()):
        raise ValueError(f"Refusing symlink/junction output directory: {out_dir}")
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
    if repo_resolved in resolved.parents:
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
        shutil.rmtree(resolved)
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
        bg = Image.new("RGBA", (size, size), (255, 255, 255, 255))
        clean = Image.alpha_composite(bg, resized)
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
        if _PLACEHOLDER_RE.search(text):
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


def build_site(out_dir: Path = DEFAULT_OUT_DIR) -> dict[str, int | str]:
    """Build static GitHub Pages output directory from site/ and compressed assets/."""
    target = _safe_prepare_out_dir(out_dir)

    # Copy core static files, substituting APP_VERSION
    for src in sorted(SITE_SRC_DIR.iterdir()):
        if not src.is_file():
            continue
        dst = target / src.name
        if src.suffix.lower() in (".html", ".css", ".js", ".xml", ".txt", ".json"):
            content = src.read_text(encoding="utf-8").replace("{{APP_VERSION}}", APP_VERSION)
            dst.write_text(content, encoding="utf-8")
        else:
            shutil.copy2(src, dst)

    (target / ".nojekyll").write_text("", encoding="utf-8")

    # Hero banner + Open Graph JPEG card
    hero_src = ASSETS_SRC_DIR / "hero-banner.png"
    _strip_save_webp(hero_src, target / "assets" / "hero-banner.webp", max_size=None, quality=88)
    _strip_save_jpeg(hero_src, target / "assets" / "og-banner.jpg", quality=88)

    # UI screenshots
    for name in UI_PREVIEW_NAMES:
        _strip_save_webp(
            ASSETS_SRC_DIR / f"{name}.png",
            target / "assets" / f"{name}.webp",
            max_size=(1600, 1600),
            quality=86,
        )

    # Curated showcase samples
    for name in SHOWCASE_NAMES:
        _strip_save_webp(
            ASSETS_SRC_DIR / "showcase" / f"{name}.png",
            target / "assets" / "showcase" / f"{name}.webp",
            max_size=(760, 1020),
            quality=84,
        )

    # Character front avatars
    for cid in CHARACTER_IDS:
        _strip_save_webp(
            ASSETS_SRC_DIR / "characters" / cid / "front.png",
            target / "assets" / "characters" / cid / "front.webp",
            max_size=(256, 256),
            quality=86,
        )

    # Favicons
    shutil.copy2(ASSETS_SRC_DIR / "naiwa_studio.ico", target / "assets" / "favicon.ico")
    _strip_save_png_square(
        ASSETS_SRC_DIR / "characters" / "xiaonaiwa" / "front.png",
        target / "assets" / "favicon-192.png",
        size=192,
    )

    verify_built_site(target)

    files = [p for p in target.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files)
    return {
        "out_dir": str(target),
        "version": APP_VERSION,
        "file_count": len(files),
        "total_bytes": total_bytes,
    }


def _create_site_server(out_dir: Path, host: str = "127.0.0.1", port: int = 4173) -> http.server.ThreadingHTTPServer:
    class _SiteRequestHandler(http.server.SimpleHTTPRequestHandler):
        extensions_map = {
            **http.server.SimpleHTTPRequestHandler.extensions_map,
            ".webp": "image/webp",
        }

    handler = functools.partial(_SiteRequestHandler, directory=str(out_dir.resolve()))
    family = socket.AF_INET6 if ":" in host else socket.AF_INET

    class _SiteHTTPServer(http.server.ThreadingHTTPServer):
        address_family = family

    return _SiteHTTPServer((host, port), handler)


def _format_site_url(host: str, port: int) -> str:
    display_host = f"[{host}]" if ":" in host else host
    return f"http://{display_host}:{port}/"


def serve_site(out_dir: Path, host: str = "127.0.0.1", port: int = 4173) -> None:
    with _create_site_server(out_dir, host=host, port=port) as httpd:
        bound_host, bound_port = httpd.server_address[:2]
        url = _format_site_url(str(bound_host), int(bound_port))
        print(f"Serving Naiwa Studio site at {url} (dir={out_dir.resolve()})", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the static GitHub Pages site for Naiwa Studio.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for built site.")
    parser.add_argument("--serve", action="store_true", help="Serve the built site locally after building.")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind when using --serve.")
    parser.add_argument("--port", type=int, default=4173, help="Port to bind when using --serve.")
    args = parser.parse_args(argv)

    if args.port < 0 or args.port > 65535:
        parser.error("port must be between 0 and 65535")

    summary = build_site(args.out)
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
